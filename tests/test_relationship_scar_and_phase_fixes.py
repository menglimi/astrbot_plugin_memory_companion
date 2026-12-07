"""回归测试：伤痕权重极性、陪伴 V2 关系权威让位、关系动量恢复与人物分量证据修复。

覆盖四条缺陷链：
  1) core/importance.py：_scar_weight 仅在存在真实冲突/痛点/负向情绪时计分，
     正向亲密、承诺、待办、创作与单纯修复/安慰记忆不得被误标为伤痕；
  2) core/astrbot_compat.py + core/service.py：识别陪伴插件 V2（companion_v2）
     原生标记与关系投影，让位给陪伴插件并停止注入矛盾的「你们还不太熟」兜底提示；
  3) core/service.py：被动召回旧记忆不得扣除关系动量，历史 -0.3 卡死状态可自然恢复并晋升，
     且 _collect_and_queue_emotional_events 对同一记忆具备冷却去重并过滤旧库正向误标；
  4) core/store.py：人物分量计算排除被动记忆召回的 scar_touched 惩罚，
     并将 0..100 的 intensity 正确归一到 0..1。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.astrbot_compat import detect_private_companion_request  # noqa: E402
from core.importance import ImportanceEvaluator  # noqa: E402
from core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    utc_now,
)
from core.service import MemoryCompanionService  # noqa: E402
from core.store import MemoryStore  # noqa: E402


class ScarWeightPolarityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = ImportanceEvaluator()

    def test_happy_affectionate_memory_gets_zero_scar_weight(self) -> None:
        record = MemoryRecord(
            id="m-happy",
            memory_type="conversation_summary",
            content="今天聊得很开心，我们彼此都很信任和在意对方，还分享了喜欢的小零食。",
            metadata={"sentiment": "positive"},
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertEqual(0.0, dims["scar_weight"])
        self.assertGreaterEqual(dims["emotional_weight"], 0.46)

    def test_promise_open_loop_and_creative_memories_never_become_scars(self) -> None:
        record = MemoryRecord(
            id="m-promise",
            memory_type="conversation_summary",
            content="约定好周末一起继续写完这个角色设定和剧情文档，答应你不会忘记。",
            metadata={
                "open_loops": [{"topic": "周末写完角色设定", "kind": "promise"}],
                "creative_threads": ["角色剧情线"],
            },
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertEqual(0.0, dims["scar_weight"])
        self.assertGreaterEqual(dims["promise_weight"], 0.45)

    def test_pure_repair_and_comfort_memories_stay_below_scar_thresholds(self) -> None:
        neutral_repair = MemoryRecord(
            id="m-repair-neutral",
            memory_type="conversation_summary",
            content="今天把话说开了，彼此道歉并和好了，也好好安慰了对方。",
            metadata={},
        )
        positive_repair = MemoryRecord(
            id="m-repair-positive",
            memory_type="conversation_summary",
            content="我们和好了，谢谢你耐心安慰我，现在心里很安心。",
            metadata={"sentiment": "positive"},
        )
        neutral_dims = self.evaluator.persona_dimensions(neutral_repair)
        positive_dims = self.evaluator.persona_dimensions(positive_repair)
        self.assertLess(neutral_dims["scar_weight"], 0.30)
        self.assertEqual(0.0, positive_dims["scar_weight"])

    def test_positive_sentiment_caps_mild_conflict_mention_below_highlight(self) -> None:
        record = MemoryRecord(
            id="m-resolved-happy",
            memory_type="conversation_summary",
            content="虽然以前有过一点小误会，但今天聊起来大家都很开心很放松。",
            metadata={"sentiment": "positive"},
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertLess(dims["scar_weight"], 0.45)

    def test_genuine_conflict_and_hurt_memory_keeps_high_scar_weight(self) -> None:
        record = MemoryRecord(
            id="m-real-scar",
            memory_type="conversation_summary",
            content="那天我们大吵了一架，觉得特别受伤也很委屈，甚至难过到哭了。",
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
        dims = self.evaluator.persona_dimensions(record)
        self.assertEqual("conflict", dims["relationship_phase"])
        self.assertGreaterEqual(dims["scar_weight"], 0.55)


class CompanionV2DetectionAndYieldTests(unittest.TestCase):
    @staticmethod
    def _bare_service() -> MemoryCompanionService:
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service._relationship_phase_state = {}
        return service

    def test_detect_private_companion_request_recognizes_v2_markers(self) -> None:
        plain_req = SimpleNamespace(
            system_prompt="你是一个友善的助手。",
            prompt="你好",
            extra_user_content_parts=[],
            contexts=[],
        )
        plain = detect_private_companion_request(plain_req)
        self.assertFalse(plain["has_any"])
        self.assertFalse(plain["has_v2"])
        self.assertFalse(plain["has_v2_relationship_context"])

        v2_private_req = SimpleNamespace(
            system_prompt="<!-- companion_v2_native_profile:start -->\n【当前私聊关系资料】\n称呼：小木\n【角色当前状态】\n心情愉快",
            prompt="晚安",
            extra_user_content_parts=[],
            contexts=[],
        )
        detected = detect_private_companion_request(v2_private_req)
        self.assertTrue(detected["has_any"])
        self.assertTrue(detected["has_v2"])
        self.assertTrue(detected["has_v2_native"])
        self.assertTrue(detected["has_v2_relationship_context"])
        self.assertFalse(detected["has_state"])
        self.assertIn("【当前私聊关系资料】", detected["v2_markers"])

        v2_group_req = SimpleNamespace(
            system_prompt="",
            prompt="",
            extra_user_content_parts=[SimpleNamespace(text="【当前群聊发言者】\n成员甲\n【群聊参与参考】")],
            contexts=[],
        )
        detected_group = detect_private_companion_request(v2_group_req)
        self.assertTrue(detected_group["has_any"])
        self.assertTrue(detected_group["has_v2"])
        self.assertTrue(detected_group["has_v2_relationship_context"])
        self.assertTrue(detected_group["has_v2_group_context"])
        self.assertTrue(detected_group["has_group_context"])

    def test_v2_relationship_context_suppresses_acquaintance_hint_and_phase_writes(self) -> None:
        service = self._bare_service()
        calls = {"get": 0, "save": 0}
        service._get_relationship_phase = MethodType(
            lambda _self, _ctx: calls.__setitem__("get", calls["get"] + 1)
            or {"phase": "acquaintance", "momentum": 0.0, "current_address_phase": ""},
            service,
        )
        service._save_relationship_phase_state = MethodType(
            lambda _self: calls.__setitem__("save", calls["save"] + 1),
            service,
        )

        ctx = SessionContext(
            session_id="qq:FriendMessage:u-v2",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-v2",
            message_id="msg-v2-1",
        )
        v2_req = SimpleNamespace(
            system_prompt="【当前私聊关系资料】\n关系：亲密好友\n【相处背景】\n已经认识很久了",
            extra_user_content_parts=[],
            contexts=[],
        )
        companion_state = detect_private_companion_request(v2_req)

        hint = service._address_hint_for_injection(
            ctx,
            companion_state=companion_state,
            req=v2_req,
        )
        self.assertEqual("", hint)
        self.assertNotIn("你们还不太熟", hint)

        service._update_address_evolution(ctx, "亲爱的", companion_state=companion_state, req=v2_req)
        service._maybe_record_persona_touch(
            ctx,
            [SearchResult(MemoryRecord(id="m1", metadata={"emotional_weight": 0.8, "relationship_weight": 0.7}), score=1.0)],
            emotional_tone="warm",
            companion_state=companion_state,
            req=v2_req,
        )
        self.assertFalse(
            service._update_relationship_phase_momentum(
                ctx,
                touch_type="warm",
                companion_state=companion_state,
                req=v2_req,
            )
        )
        self.assertEqual({"get": 0, "save": 0}, calls)

    def test_v2_event_projection_yields_without_bypassing_v1_attestation(self) -> None:
        service = self._bare_service()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-v2-ev",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-v2-ev",
            message_id="msg-v2-2",
        )
        v2_event = SimpleNamespace(
            private_companion_context={
                "relationship_projection": {
                    "authority": "private_companion.v2.relationship_profile",
                    "version": "v2",
                    "role_relation": "挚友",
                    "preferred_address": "小木",
                }
            }
        )
        # V1 安全认证通道不受影响
        MemoryCompanionService._apply_companion_relationship_projection(ctx, event=v2_event)
        self.assertEqual("", ctx.relationship_authority_source)
        # V2 让位生效：不注入「你们还不太熟」
        self.assertEqual("", service._address_hint_for_injection(ctx, event=v2_event))

        # 若同时配置了锁定称呼，优先保留锁定称呼提示
        ctx.preferred_address = "小木"
        ctx.preferred_address_locked = True
        locked_hint = service._address_hint_for_injection(ctx, event=v2_event)
        self.assertIn("只使用这一项", locked_hint)
        self.assertIn("小木", locked_hint)


class RelationshipMomentumAndEmotionCooldownTests(unittest.TestCase):
    def _make_phase_service(self) -> tuple[MemoryCompanionService, dict[str, dict]]:
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service._relationship_phase_state = {}
        service._emotional_event_queue = {}
        service._EMOTIONAL_EVENT_MAX_PER_SESSION = 10
        service._EMOTIONAL_EVENT_TTL = 3600.0
        service._emotional_event_last_cleanup = 0.0
        service._memory_recall_emotion_cooldown = {}
        service._save_relationship_phase_state = MethodType(lambda _self: None, service)
        return service, service._relationship_phase_state

    def test_recalled_scar_memory_never_subtracts_relationship_momentum(self) -> None:
        service, _ = self._make_phase_service()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-recall",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-recall",
            message_id="turn-scar-1",
        )
        scar_only = [
            SearchResult(
                MemoryRecord(
                    id="m-scar",
                    content="之前大吵了一架很受伤",
                    metadata={"scar_weight": 0.85, "emotional_weight": 0.2, "relationship_weight": 0.1},
                ),
                score=0.9,
            )
        ]
        service._maybe_record_persona_touch(ctx, scar_only, emotional_tone="neutral")
        state = service._get_relationship_phase(ctx)
        self.assertEqual(0.0, state["momentum"])
        self.assertEqual(0, state["touch_count"])

        # 直接以 memory_recall 来源调用 scar 触动也不得扣动量
        self.assertTrue(
            service._update_relationship_phase_momentum(
                ctx,
                message_id="turn-scar-direct",
                touch_type="scar",
                scar_w=0.85,
                origin="memory_recall",
            )
        )
        self.assertEqual(0.0, state["momentum"])

    def test_mixed_recall_and_legacy_negative_pit_recover_and_promote(self) -> None:
        service, _ = self._make_phase_service()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-trapped",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-trapped",
            message_id="turn-0",
        )
        state = service._get_relationship_phase(ctx)
        # 复现旧 bug 导致会话长期卡死在 acquaintance / -0.3 的状态
        state["phase"] = "acquaintance"
        state["momentum"] = -0.3
        state["touch_count"] = 60

        mixed_results = [
            SearchResult(
                MemoryRecord(
                    id="m-old-scar",
                    content="以前吵过一次架",
                    metadata={"scar_weight": 0.72, "emotional_weight": 0.3, "relationship_weight": 0.2},
                ),
                score=0.8,
            ),
            SearchResult(
                MemoryRecord(
                    id="m-warm",
                    content="平时聊天很开心很温暖",
                    metadata={"scar_weight": 0.0, "emotional_weight": 0.75, "relationship_weight": 0.65},
                ),
                score=0.9,
            ),
        ]

        # 第一次正向互动即脱离 -0.3 泥潭
        ctx.message_id = "turn-recover-1"
        service._maybe_record_persona_touch(ctx, mixed_results, emotional_tone="warm")
        self.assertGreater(state["momentum"], 0.0)

        # 连续健康正向对话可顺利晋升 acquaintance -> familiar -> close
        for idx in range(2, 22):
            ctx.message_id = f"turn-recover-{idx}"
            service._maybe_record_persona_touch(ctx, mixed_results, emotional_tone="warm")

        self.assertIn(state["phase"], {"familiar", "close", "intimate", "deeply_bonded"})
        self.assertNotEqual("acquaintance", state["phase"])

        # 高阶段（如 close）遇到真实交互负动量时，单次正向触动只平滑减半负动量，而非瞬间清零
        high_ctx = SessionContext(
            session_id="qq:FriendMessage:u-high-phase",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-high-phase",
            message_id="turn-high-1",
        )
        high_state = service._get_relationship_phase(high_ctx)
        high_state["phase"] = "close"
        high_state["momentum"] = -0.20
        high_state["touch_count"] = 20
        self.assertTrue(
            service._update_relationship_phase_momentum(
                high_ctx,
                message_id="turn-high-1",
                touch_type="warm",
                emotional_w=0.6,
            )
        )
        # -0.20 * 0.5 + (0.025 + 0.6 * 0.015) = -0.10 + 0.034 = -0.066
        self.assertLess(high_state["momentum"], 0.0)
        self.assertGreater(high_state["momentum"], -0.10)

    def test_emotion_event_collection_filters_stale_scars_and_dedupes_within_cooldown(self) -> None:
        service, _ = self._make_phase_service()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-emo",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-emo",
            message_id="msg-1",
        )
        # 1) 旧库正向记忆（带历史遗留高 scar_weight）不再发 scar_touched，而是走 warm_memory
        stale_positive = SearchResult(
            MemoryRecord(
                id="m-stale-pos",
                content="我们聊得很开心，很信任彼此。",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u-emo",
                subject=EntityRef(kind="user", id="u-emo"),
                object=EntityRef(kind="bot", id="bot-1"),
                metadata={
                    "scar_weight": 0.68,
                    "emotional_weight": 0.65,
                    "relationship_weight": 0.55,
                    "relationship_phase": "closeness",
                    "sentiment": "positive",
                },
            ),
            score=0.9,
        )
        events_first = service._collect_and_queue_emotional_events(ctx, [stale_positive], emotional_tone="warm")
        self.assertEqual(1, len(events_first))
        self.assertEqual("warm_memory", events_first[0]["event_type"])

        # 2) 真实冲突伤痕记忆在冷却窗口内跨不同 message_id 只发射一次
        genuine_scar = SearchResult(
            MemoryRecord(
                id="m-real-conflict",
                content="之前吵架让我很受伤很委屈。",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u-emo",
                subject=EntityRef(kind="user", id="u-emo"),
                object=EntityRef(kind="bot", id="bot-1"),
                metadata={
                    "scar_weight": 0.78,
                    "emotional_weight": 0.70,
                    "relationship_weight": 0.50,
                    "relationship_phase": "conflict",
                    "sentiment": "negative",
                },
            ),
            score=0.95,
        )
        ctx.message_id = "msg-scar-1"
        emitted_1 = service._collect_and_queue_emotional_events(ctx, [genuine_scar])
        self.assertEqual(1, len(emitted_1))
        self.assertEqual("scar_touched", emitted_1[0]["event_type"])
        self.assertIn("|recall:", emitted_1[0]["dedupe_key"])

        for turn in range(2, 7):
            ctx.message_id = f"msg-scar-{turn}"
            self.assertEqual([], service._collect_and_queue_emotional_events(ctx, [genuine_scar]))

        # 3) 冷却过期后允许再次记录（模拟清空队列并回拨冷却时间）
        cooldown_key = (ctx.session_id, "m-real-conflict", "scar_touched")
        service._memory_recall_emotion_cooldown[cooldown_key] = time.time() - 25000.0
        service._emotional_event_queue.clear()
        ctx.message_id = "msg-scar-after-cooldown"
        emitted_after = service._collect_and_queue_emotional_events(ctx, [genuine_scar])
        self.assertEqual(1, len(emitted_after))

    def test_scar_scene_gate_ignores_stale_positive_memories_but_gates_genuine_scars(self) -> None:
        service, _ = self._make_phase_service()
        ctx = SessionContext(session_id="qq:FriendMessage:u-gate", scope="private", user_id="u-gate")
        stale_happy = SearchResult(
            MemoryRecord(
                id="m-stale-happy",
                content="那天约好一起吃蛋糕，特别开心。",
                metadata={
                    "scar_weight": 0.70,
                    "relationship_phase": "closeness",
                    "sentiment": "positive",
                },
            ),
            score=0.9,
        )
        genuine_scar = SearchResult(
            MemoryRecord(
                id="m-genuine-scar",
                content="上次吵架很委屈，哭了很久。",
                metadata={
                    "scar_weight": 0.75,
                    "relationship_phase": "conflict",
                    "sentiment": "negative",
                },
            ),
            score=0.9,
        )
        gated = service._apply_scar_scene_gate(
            ctx,
            {"relationship": [stale_happy, genuine_scar]},
            companion_bot_energy=25.0,
            time_of_day="late_night",
        )
        items = gated["relationship"]
        self.assertNotIn("_scene_gated", items[0].memory.metadata)
        self.assertTrue(items[1].memory.metadata.get("_scene_gated"))
        self.assertEqual("tone_only", items[1].memory.metadata.get("mention_policy"))


class PersonWeightEvidenceAndScaleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)

    async def _seed_user_memories(self, user_id: str = "u-bond", bot_id: str = "bot-1") -> None:
        for idx in range(6):
            await self.store.insert_memory(
                MemoryRecord(
                    id=f"mem-{user_id}-{idx}",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id=user_id, name="示例好友"),
                    object=EntityRef(kind="bot", id=bot_id),
                    scope="private",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    owner_bot_id=bot_id,
                    platform="qq",
                    durability="durable",
                    importance=0.7,
                    content=f"第 {idx} 次日常聊天，互相分享近况。",
                    metadata={"emotional_weight": 0.55},
                )
            )

    async def test_memory_recall_scar_touched_events_do_not_penalize_person_weight(self) -> None:
        await self._seed_user_memories("u-recall-scar", "bot-1")
        baseline = await self.store.person_weight(
            user_id="u-recall-scar", platform="qq", bot_id="bot-1", max_age_seconds=0
        )

        # 模拟旧版每轮被动召回写进来的 50 条 scar_touched 记录
        for idx in range(50):
            await self.store.upsert_emotion_event(
                {
                    "event_id": f"emo-recall-scar-{idx}",
                    "producer_plugin": "memory_companion",
                    "origin_kind": "memory_recall",
                    "platform": "qq",
                    "bot_id": "bot-1",
                    "scope": "private",
                    "session_id": "qq:FriendMessage:u-recall-scar",
                    "actor_ref": {"kind": "user", "id": "u-recall-scar", "role": "speaker"},
                    "target_ref": {"kind": "bot", "id": "bot-1", "role": "listener"},
                    "event_type": "scar_touched",
                    "intensity": 65.0,
                    "valence_hint": -0.45,
                    "occurred_at": utc_now(),
                    "dedupe_key": f"recall-scar-{idx}",
                }
            )

        stats = self.store._person_weight_stats_sync("u-recall-scar", "qq", "bot-1")
        after = await self.store.person_weight(
            user_id="u-recall-scar", platform="qq", bot_id="bot-1", max_age_seconds=0
        )
        self.assertEqual(0, stats["conflict_count"])
        self.assertEqual(0, stats["evidence"]["negative_events"])
        self.assertEqual(0.0, stats["evidence"]["negative_weight"])
        self.assertEqual(baseline["weight"], after["weight"])

    async def test_intensity_0_to_100_scales_proportionally_instead_of_clamping(self) -> None:
        await self._seed_user_memories("u-low", "bot-1")
        await self._seed_user_memories("u-high", "bot-1")

        await self.store.upsert_emotion_event(
            {
                "event_id": "emo-hurt-low",
                "producer_plugin": "memory_companion",
                "origin_kind": "interaction",
                "platform": "qq",
                "bot_id": "bot-1",
                "scope": "private",
                "session_id": "qq:FriendMessage:u-low",
                "actor_ref": {"kind": "user", "id": "u-low", "role": "speaker"},
                "target_ref": {"kind": "bot", "id": "bot-1", "role": "listener"},
                "event_type": "hurt",
                "intensity": 20.0,
                "valence_hint": -0.6,
                "occurred_at": utc_now(),
                "dedupe_key": "hurt-low",
            }
        )
        await self.store.upsert_emotion_event(
            {
                "event_id": "emo-hurt-high",
                "producer_plugin": "memory_companion",
                "origin_kind": "interaction",
                "platform": "qq",
                "bot_id": "bot-1",
                "scope": "private",
                "session_id": "qq:FriendMessage:u-high",
                "actor_ref": {"kind": "user", "id": "u-high", "role": "speaker"},
                "target_ref": {"kind": "bot", "id": "bot-1", "role": "listener"},
                "event_type": "hurt",
                "intensity": 90.0,
                "valence_hint": -0.6,
                "occurred_at": utc_now(),
                "dedupe_key": "hurt-high",
            }
        )

        low_stats = self.store._person_weight_stats_sync("u-low", "qq", "bot-1")
        high_stats = self.store._person_weight_stats_sync("u-high", "qq", "bot-1")
        self.assertEqual(1, low_stats["evidence"]["negative_events"])
        self.assertEqual(1, high_stats["evidence"]["negative_events"])
        # 旧实现用 min(1.0, intensity) 会把 20.0 和 90.0 全截断为 1.0；
        # 修复后 90.0 的负面权重应严格高于 20.0。
        self.assertGreater(
            high_stats["evidence"]["negative_weight"],
            low_stats["evidence"]["negative_weight"],
        )
        self.assertLess(low_stats["evidence"]["negative_weight"], 0.65)
        self.assertGreater(high_stats["evidence"]["negative_weight"], 0.85)


if __name__ == "__main__":
    unittest.main()

"""Schema-First write path verification and adversarial regression tests."""
from __future__ import annotations

import unittest
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import (  # noqa: E402
    assertion_is_promotable,
    claim_is_personal_fact,
    normalize_assertion,
)
from astrbot_plugin_memory_companion.core.classifier import MemoryClassifier  # noqa: E402
from astrbot_plugin_memory_companion.core.importance import ImportanceEvaluator  # noqa: E402
from astrbot_plugin_memory_companion.core.memory_tier import (  # noqa: E402
    TIER_IMPORTANT,
    TIER_IMPRINT,
    TIER_NORMAL,
    classify_tier,
)
from astrbot_plugin_memory_companion.core.models import MemoryRecord, SessionContext  # noqa: E402
from astrbot_plugin_memory_companion.core.portrait import (  # noqa: E402
    cross_scene_whitelisted_fact,
    deterministic_memory_sensitivity,
    escalate_memory_sensitivity,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService  # noqa: E402
from astrbot_plugin_memory_companion.core.summarizer import (  # noqa: E402
    MemorySummarizer,
    normalize_weight_adjustment,
)
from astrbot_plugin_memory_companion.core.visibility import (  # noqa: E402
    can_change_person_weight,
    message_requests_weight_change,
    parse_structured_weight_adjustment,
)


class _Cfg:
    @staticmethod
    def bool(_k: str, default: bool = True) -> bool:
        return default


class SchemaFirstLexiconPurgeTests(unittest.TestCase):
    def test_importance_lexicon_json_is_genuinely_deleted(self) -> None:
        self.assertFalse((ROOT / "core" / "lexicon" / "importance_lexicon.json").exists())

    def test_importance_authoritative_llm_output_skips_keyword_reweighting(self) -> None:
        evaluator = ImportanceEvaluator()
        record = MemoryRecord(
            id="sf-imp-1",
            memory_type="conversation_summary",
            content="今天聊了 git 合并冲突和修 bug，还笑哭了说这家店特别好吃。",
            importance=0.42,
            metadata={
                "llm_structured_authoritative": True,
                "llm_importance": 0.42,
                "signals": {
                    "emotional_polarity": "positive",
                    "unresolved_hurt": False,
                    "relationship_phase": "neutral",
                    "dimensions": ["preference"],
                    "mention_hint": "direct",
                },
            },
        )
        evaluator.calibrate(record, source="conversation_summary")
        self.assertAlmostEqual(0.42, record.importance, places=3)
        self.assertEqual("llm_authoritative", record.metadata["importance_authority"])
        self.assertEqual("neutral", record.metadata["relationship_phase"])
        self.assertEqual(0.0, record.metadata["scar_weight"])
        self.assertEqual(0.0, record.metadata["importance_features"]["markers"])

    def test_summarizer_emits_and_normalizes_weight_adjustment_and_authoritative_flag(self) -> None:
        summarizer = MemorySummarizer()
        rows = [
            {
                "id": "ev-1",
                "scope": "private",
                "event_type": "user_message",
                "subject_id": "u1",
                "content": "我们没那么熟，以后别叫得这么亲了。",
                "occurred_at": "2026-07-15T10:00:00+08:00",
            }
        ]
        prompt = summarizer._build_prompt(rows, "私聊 小明")
        self.assertIn("weight_adjustment", prompt)

        normalized = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-15 上午小明明确表示希望保持普通距离，不要称呼太亲近。",
                "summary_refs": ["ev-1"],
                "weight_adjustment": {
                    "action": "demote",
                    "target": "u1",
                    "reason": "用户明确要求保持距离",
                },
                "importance": 0.78,
            },
            rows,
        )
        self.assertTrue(normalized["_llm_structured_authoritative"])
        self.assertTrue(normalized["_weight_adjustment_structured"])
        self.assertEqual("demote", normalized["weight_adjustment"]["action"])
        self.assertEqual({"action": "none", "target": "", "reason": ""}, normalize_weight_adjustment({"action": "bogus"}))

    def test_visibility_weight_guard_is_strictly_schema_first(self) -> None:
        self.assertFalse(message_requests_weight_change("我们没那么熟，别叫这么亲"))
        self.assertTrue(
            message_requests_weight_change(
                "我们没那么熟",
                weight_adjustment={"action": "demote", "target": "u1", "reason": "explicit"},
            )
        )
        self.assertEqual(
            {"action": "none", "target": "", "reason": ""},
            parse_structured_weight_adjustment({"action": "none", "target": "u1", "reason": "noise"}),
        )
        ctx_group = SessionContext(scope="group", user_id="u1", group_id="g1", message_text="把我当最重要的人")
        raise_group = can_change_person_weight(
            ctx_group,
            _Cfg(),
            action="set",
            target_weight=95,
            current_weight=20,
            weight_adjustment={"action": "boost", "target": "u1", "reason": "asked"},
        )
        self.assertFalse(raise_group.allowed)
        self.assertEqual("person_weight_raise_requires_private", raise_group.code)

    def test_classifier_importance_is_keyword_free(self) -> None:
        clf = MemoryClassifier()
        plain = clf._importance_for_text("今天天气真不错")
        keyword_loaded = clf._importance_for_text("记住别忘喜欢讨厌生日承诺发誓")
        self.assertEqual(plain, keyword_loaded)
        self.assertLessEqual(keyword_loaded, 0.45)

    def test_memory_tier_never_pins_without_authoritative_llm_tier_or_manual_tag(self) -> None:
        self.assertEqual(
            TIER_NORMAL,
            classify_tier("我家猫在床上舔毛把被子舔湿了，答应你以后天天抱我。", memory_type="conversation_summary"),
        )
        self.assertEqual(
            TIER_IMPORTANT,
            classify_tier("记住我的生日是五月一号", memory_type="explicit_memory"),
        )
        self.assertEqual(
            TIER_IMPRINT,
            classify_tier(
                "通宵陪我写完毕业论文并顺利答辩",
                memory_type="conversation_summary",
                metadata={"llm_memory_tier": "imprint", "summary_quality": "normal"},
                scope="private",
                confidence=0.85,
            ),
        )

    def test_assertions_and_portrait_keep_a_class_safety_without_topic_lexicons(self) -> None:
        # Domain nouns pass cleanly
        writer = normalize_assertion(
            {
                "subject": "u1",
                "predicate": "occupation",
                "value": "写游戏剧本和画人设",
                "polarity": "positive",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "refs": ["e1"],
            }
        )
        self.assertTrue(assertion_is_promotable(writer, ["我工作是写游戏剧本和画人设"]))

        # A-class structural RP & third-party framing still blocked
        self.assertFalse(claim_is_personal_fact("u1", "刺客代号十七", ["（角色扮演）我是刺客代号十七"])[0])
        self.assertFalse(claim_is_personal_fact("u1", "最讨厌香菜", ["他说他最讨厌香菜"])[0])

        # A-class portrait crisis & PII floor holds even against LLM downgrade
        self.assertEqual("restricted", escalate_memory_sensitivity("internal", "我有轻生念头", scope="private"))
        self.assertEqual("private", deterministic_memory_sensitivity("我的住址在某某路", scope="private"))
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢住在某某住址附近",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
            )
        )
        self.assertTrue(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢手工陶艺和露营",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
            )
        )

    def test_reaction_classifier_is_zero_lexicon_schema_only(self) -> None:
        self.assertEqual("", MemoryCompanionService._classify_memory_reaction("不是吧你居然还记得太感动了"))
        self.assertEqual("touched", MemoryCompanionService._classify_memory_reaction("", structured_reaction="touched"))


class PersonWeightClosureTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end verification of online person-weight write paths (tool + summary batch)."""

    def _make_service(self):
        import tempfile
        from pathlib import Path

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"embedding_enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(temp.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def _ctx(scope: str = "private", group_id: str = "") -> SessionContext:
        return SessionContext(
            session_id=f"qq:{'GroupMessage' if scope == 'group' else 'FriendMessage'}:{group_id or 'u1'}",
            scope=scope,
            platform="qq",
            group_id=group_id,
            user_id="u1",
            user_name="阿哲",
            bot_id="b1",
            message_id="m1",
            message_text="随便聊一句",
        )

    async def test_main_person_weight_tool_requires_explicit_flag_and_enforces_group_guards(self) -> None:
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from astrbot_plugin_memory_companion.main import MemoryCompanionPlugin

        service = self._make_service()
        await service.initialize_database()
        plugin = MemoryCompanionPlugin.__new__(MemoryCompanionPlugin)
        plugin.service = service

        # Private chat: unconfirmed tool call must fail closed (H6)
        priv_ctx = self._ctx("private")
        service.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=priv_ctx))
        blocked = json.loads(
            await plugin.memory_companion_person_weight_tool(priv_ctx, action="set", weight=75)
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual("person_weight_requires_user_request", blocked["code"])

        # Private chat: declarative user_explicitly_requested=True writes cleanly
        raised = json.loads(
            await plugin.memory_companion_person_weight_tool(
                priv_ctx, action="set", weight=75, user_explicitly_requested=True
            )
        )
        self.assertTrue(raised["ok"], raised)
        self.assertEqual(75, raised["weight"])

        # Group chat: raising and resetting remain strictly blocked even with flag=True
        grp_ctx = self._ctx("group", group_id="g1")
        service.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=grp_ctx))
        grp_raise = json.loads(
            await plugin.memory_companion_person_weight_tool(
                grp_ctx, action="set", weight=90, user_explicitly_requested=True
            )
        )
        self.assertFalse(grp_raise["ok"])
        self.assertEqual("person_weight_raise_requires_private", grp_raise["code"])

        grp_reset = json.loads(
            await plugin.memory_companion_person_weight_tool(
                grp_ctx, action="reset", user_explicitly_requested=True
            )
        )
        self.assertFalse(grp_reset["ok"])
        self.assertEqual("person_weight_reset_requires_private", grp_reset["code"])

        # Group chat: lowering with user_explicitly_requested=True succeeds
        grp_lower = json.loads(
            await plugin.memory_companion_person_weight_tool(
                grp_ctx, action="set", weight=25, user_explicitly_requested=True
            )
        )
        self.assertTrue(grp_lower["ok"], grp_lower)
        self.assertEqual(25, grp_lower["weight"])

        # Private chat: reset with user_explicitly_requested=True succeeds
        service.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=priv_ctx))
        priv_reset = json.loads(
            await plugin.memory_companion_person_weight_tool(
                priv_ctx, action="reset", user_explicitly_requested=True
            )
        )
        self.assertTrue(priv_reset["ok"], priv_reset)
        self.assertEqual(0, priv_reset["correction"])

    async def test_summary_weight_adjustment_consumer_applies_private_and_guards_group(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        priv_ctx = self._ctx("private")
        grp_ctx = self._ctx("group", group_id="g1")
        await service.store.set_person_weight(user_id="u1", weight=50, platform="qq", bot_id="b1")

        # Private boost (+8 -> 58) and idempotent batch guard
        res_boost = await service._apply_summary_weight_adjustment(
            priv_ctx,
            {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "用户明确表示关系更亲近"}},
            "batch-boost-1",
            [{"event_type": "user_message", "subject_id": "u1", "content": "关系更亲近"}],
        )
        self.assertTrue(res_boost["ok"], res_boost)
        self.assertTrue(res_boost["applied"])
        self.assertEqual(58, res_boost["weight"])
        dup = await service._apply_summary_weight_adjustment(
            priv_ctx,
            {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "重复回放"}},
            "batch-boost-1",
            [{"event_type": "user_message", "subject_id": "u1", "content": "重复回放"}],
        )
        self.assertFalse(dup["ok"])
        self.assertEqual("already_applied", dup["code"])

        grp_rows = [{"event_type": "user_message", "subject_id": "u1", "content": "群里说话"}]
        # Group boost & forget are strictly blocked by H6
        grp_boost = await service._apply_summary_weight_adjustment(
            grp_ctx,
            {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "群内起哄"}},
            "batch-grp-boost",
            grp_rows,
        )
        self.assertFalse(grp_boost["ok"])
        self.assertEqual("person_weight_raise_requires_private", grp_boost["code"])

        grp_forget = await service._apply_summary_weight_adjustment(
            grp_ctx,
            {"weight_adjustment": {"action": "forget", "target": "u1", "reason": "群内要求重置"}},
            "batch-grp-forget",
            grp_rows,
        )
        self.assertFalse(grp_forget["ok"])
        self.assertEqual("person_weight_reset_requires_private", grp_forget["code"])

        # Group demote (-15 -> 43) is allowed when speaking target is verified
        grp_demote = await service._apply_summary_weight_adjustment(
            grp_ctx,
            {"weight_adjustment": {"action": "demote", "target": "u1", "reason": "用户明确要求在群里保持距离"}},
            "batch-grp-demote",
            grp_rows,
        )
        self.assertTrue(grp_demote["ok"], grp_demote)
        self.assertEqual(43, grp_demote["weight"])

        # Private forget resets correction back to auto (0)
        priv_forget = await service._apply_summary_weight_adjustment(
            priv_ctx,
            {"weight_adjustment": {"action": "forget", "target": "u1", "reason": "用户要求按正常记忆自然相处"}},
            "batch-priv-forget",
            [{"event_type": "user_message", "subject_id": "u1", "content": "恢复自然相处"}],
        )
        self.assertTrue(priv_forget["ok"], priv_forget)
        self.assertEqual(0, priv_forget["correction"])


if __name__ == "__main__":
    unittest.main()

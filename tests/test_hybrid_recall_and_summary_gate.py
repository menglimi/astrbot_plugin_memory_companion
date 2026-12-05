"""Regression & feature tests for hybrid hot-path recall and summary-batch worthiness gate."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.injection import CORE_MEMORY_PREFIX_HEADER
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.recall_gate import (
    DEFAULT_RETRIEVAL_GATE_ENGINE,
    HybridSemanticGate,
    assess_summary_batch_worthiness,
    is_ambiguous_short_turn_for_recall_gate,
    normalize_retrieval_gate_engine,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.turn_signal import analyze_turn_signal


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _FakeReq:
    def __init__(self, *, system_prompt: str = "你是友好的聊天伙伴。", prompt: str = "") -> None:
        self.system_prompt = system_prompt
        self.prompt = prompt
        self.contexts: list[dict[str, str]] = []
        self.extra_user_content_parts: list[SimpleNamespace] = []
        self.func_tool = None


class _FakeEvent:
    def __init__(
        self,
        text: str,
        *,
        session_id: str = "qq:FriendMessage:u101",
        user_id: str = "u101",
        bot_id: str = "bot1",
        message_id: str = "m1",
    ) -> None:
        self.unified_msg_origin = session_id
        self.message_str = text
        self._user_id = user_id
        self._bot_id = bot_id
        self.message_obj = SimpleNamespace(message_id=message_id, message_str=text)

    def get_platform_name(self) -> str:
        return "qq"

    def get_group_id(self) -> str:
        return ""

    def get_sender_id(self) -> str:
        return self._user_id

    def get_sender_name(self) -> str:
        return "小禾"

    def get_self_id(self) -> str:
        return self._bot_id

    def get_message_str(self) -> str:
        return self.message_str


class _FakeSystemOneDecisionProvider:
    """Mock matching live AstrBot SystemOneDecisionProvider (noul boolean head)."""

    def __init__(self, response_prob: float | Exception, *, provider_id: str = "jev-local") -> None:
        self.response_prob = response_prob
        self.provider_config = {"id": provider_id, "type": "system_one_decision"}
        self.base_url = "http://127.0.0.1:8080/systemone"
        self.model = "jev-latest"
        self.calls: list[dict[str, object]] = []

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id=self.provider_config["id"], type="system_one_decision")

    async def ask(self, questions, state=None):
        self.calls.append({"questions": dict(questions), "state": state})
        if isinstance(self.response_prob, Exception):
            raise self.response_prob
        answers = {}
        for head, question in questions.items():
            # Verify float32-safe boolean question contract (never choice/score list).
            assert hasattr(question, "instructions")
            assert not isinstance(getattr(question, "criteria", None), list)
            answers[head] = SimpleNamespace(probability=self.response_prob)
        return answers


class _FakeOpenAIDecisionProvider:
    """Mock matching AstrBot OpenAIDecisionProvider that must NOT be called silently in auto_jev."""

    def __init__(self) -> None:
        self.provider_config = {"id": "openai-dec", "type": "openai_decision"}
        self.calls: list[object] = []

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id="openai-dec", type="openai_decision")

    async def ask(self, questions, state=None):
        self.calls.append((questions, state))
        raise AssertionError("auto_jev must never silently spend OpenAIDecisionProvider tokens")


class _FakeLightLLMProvider:
    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id="light-llm", type="openai_chat_completion")

    async def text_chat(self, **kwargs):
        self.calls.append(dict(kwargs))
        item = self._responses.pop(0) if self._responses else '{"needs_recall": true}'
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(completion_text=item)


class _FakeSummaryProvider:
    def __init__(self, payloads: list[dict]) -> None:
        self._payloads = list(payloads)
        self.calls: list[dict[str, object]] = []

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id="summary-llm", type="openai_chat_completion")

    async def text_chat(self, **kwargs):
        self.calls.append(dict(kwargs))
        payload = self._payloads.pop(0) if self._payloads else {
            "outcome": "memory",
            "summary": "测试总结内容足够长以通过校验。",
            "summary_refs": [],
            "key_facts": [],
            "importance": 0.6,
        }
        return SimpleNamespace(completion_text=json.dumps(payload, ensure_ascii=False))


class Tier1TurnSignalTests(unittest.TestCase):
    def test_broadened_phatic_and_media_only_turns_detected_at_zero_ms(self) -> None:
        phatic_cases = [
            ("早安呀", "reaction", "phatic_greeting"),
            ("晚安啦", "reaction", "phatic_greeting"),
            ("早上好呀", "reaction", "phatic_greeting"),
            ("拜拜啦", "reaction", "phatic_greeting"),
            ("哈哈哈笑死我了", "reaction", "phatic_laughter"),
            ("哈哈哈哈笑不活了", "reaction", "phatic_laughter"),
            ("23333", "reaction", "phatic_laughter"),
            ("xswl", "reaction", "phatic_laughter"),
            ("在干嘛呢", "reaction", "phatic_checkin"),
            ("你在吗", "reaction", "phatic_checkin"),
            ("忙啥呢", "reaction", "phatic_checkin"),
            ("好的收到啦", "reaction", "phatic_ack"),
            ("ok收到", "reaction", "phatic_ack"),
            ("明白啦", "reaction", "phatic_ack"),
            ("辛苦啦", "reaction", "phatic_ack"),
            ("[图片]", "empty", "media_only"),
            ("[动画表情]", "empty", "media_only"),
            ("[CQ:image,file=sample.png]", "empty", "media_only"),
            ("[CQ:face,id=178]", "empty", "media_only"),
            ("😂😂😂", "empty", "media_only"),
            ("[图片] 👍", "empty", "media_only"),
            ("   ", "empty", "empty_message"),
        ]
        for text, expected_kind, expected_reason in phatic_cases:
            with self.subTest(text=text):
                sig = analyze_turn_signal(text)
                self.assertTrue(sig.low_information, text)
                self.assertEqual(expected_kind, sig.kind, text)
                self.assertEqual(expected_reason, sig.reason, text)

    def test_substantive_entities_past_questions_preferences_and_schedules_never_skipped(self) -> None:
        substantive_cases = [
            "早安，明天记得提醒我开会",
            "哈哈，我最喜欢吃抹茶冰淇淋了",
            "好的，我周末要去上海出差",
            "在干嘛呢，还记得上次说的那本书吗",
            "[图片] 这是我昨天在京都拍的樱花",
            "我对花生过敏，点餐记得避开",
            "下周三下午三点有面试",
            "你好呀，拉面好吃吗",
            "还有呢？",
        ]
        for text in substantive_cases:
            with self.subTest(text=text):
                sig = analyze_turn_signal(text)
                self.assertFalse(sig.low_information, f"must not skip substantive turn: {text}")
                self.assertEqual("normal", sig.kind, text)

        self.assertEqual("correction", analyze_turn_signal("不对").kind)
        self.assertEqual("affection", analyze_turn_signal("摸摸头").kind)
        self.assertTrue(analyze_turn_signal("还有呢？").context_dependent)

    def test_ambiguous_short_turn_filter_bounds_and_safety_guards(self) -> None:
        self.assertTrue(
            is_ambiguous_short_turn_for_recall_gate("今天天气真热啊", analyze_turn_signal("今天天气真热啊"))
        )
        self.assertTrue(
            is_ambiguous_short_turn_for_recall_gate("手机电量又红了", analyze_turn_signal("手机电量又红了"))
        )
        # > 20 compact chars should bypass short-turn Tier 2 gate
        long_msg = "我今天下午去图书馆借了两本关于分布式系统一致性的书"
        self.assertFalse(is_ambiguous_short_turn_for_recall_gate(long_msg, analyze_turn_signal(long_msg)))
        # Explicit past/preference/entity cues must bypass Tier 2 gate
        for safe_msg in (
            "还记得那个吗",
            "我喜欢喝乌龙茶",
            "明天下午三点开会",
            "我家猫今天很乖",
            "老地方见吧",
        ):
            with self.subTest(safe_msg=safe_msg):
                self.assertFalse(
                    is_ambiguous_short_turn_for_recall_gate(safe_msg, analyze_turn_signal(safe_msg))
                )

    def test_assess_summary_batch_worthiness_detects_forward_from_parsed_metadata(self) -> None:
        # Forwarded rows whose content does not begin with "[合并转发聊天记录"
        # must still be recognized via parsed metadata (both JSON string and dict).
        batch_json_meta = [
            {"event_type": "user_message", "content": "哈哈", "metadata": "{}"},
            {
                "event_type": "user_message",
                "content": "看看这个",
                "metadata": '{"has_forward": true}',
            },
        ]
        res_json = assess_summary_batch_worthiness(batch_json_meta)
        self.assertEqual("worthy", res_json.tier)
        self.assertEqual("forwarded_chat_log", res_json.reason)
        self.assertTrue(res_json.has_fact_cue)

        batch_media_meta = [
            {"event_type": "user_message", "content": "嗯嗯"},
            {
                "event_type": "user_message",
                "content": "[图片]",
                "metadata": {"media": [{"kind": "forward"}]},
            },
        ]
        res_media = assess_summary_batch_worthiness(batch_media_meta)
        self.assertEqual("worthy", res_media.tier)
        self.assertEqual("forwarded_chat_log", res_media.reason)
        self.assertTrue(res_media.has_fact_cue)

        # Malformed or non-object metadata must never crash and pure chatter still skips.
        batch_bad_meta = [
            {"event_type": "user_message", "content": "早安", "metadata": "not-json"},
            {"event_type": "user_message", "content": "哈哈哈", "metadata": "[1, 2, 3]"},
        ]
        res_bad = assess_summary_batch_worthiness(batch_bad_meta)
        self.assertEqual("skip_chatter", res_bad.tier)
        self.assertFalse(res_bad.has_fact_cue)


class HybridRecallAndSummaryGateIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def make_service(
        self,
        *,
        context: object | None = None,
        config: dict | None = None,
    ) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        merged = {
            "retrieval": {
                "embedding_enabled": False,
                "mode": "basic",
                "retrieval_gate_engine": "auto_jev",
            },
            "memory_capture": {"enabled": False},
            "memory_summary": {
                "enabled": True,
                "min_events": 4,
                "trigger_event_count": 4,
                "max_retries": 2,
                "retry_delay_seconds": 0,
                "request_max_retries": 1,
            },
        }
        if config:
            for k, v in config.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k] = {**merged[k], **v}
                else:
                    merged[k] = v
        service = MemoryCompanionService(
            context=context,
            config=merged,
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        service._schedule_memory_embedding = lambda *args, **kwargs: None
        return service

    @staticmethod
    def _private_ctx(text: str = "") -> SessionContext:
        return SessionContext(
            session_id="qq:FriendMessage:u101",
            scope="private",
            platform="qq",
            user_id="u101",
            user_name="小禾",
            bot_id="bot1",
            message_text=text,
        )

    async def _seed_core_and_dynamic_memories(self, service: MemoryCompanionService) -> str:
        saved = await service.save_core_memory_block(
            {
                "scope": "private",
                "target_id": "u101",
                "bot_id": "bot1",
                "platform": "qq",
                "label": "交流风格",
                "content": "回复保持自然简洁，称呼对方为小禾",
                "kind": "preference",
                "priority": 90,
                "enabled": True,
            }
        )
        self.assertTrue(saved["ok"])
        dyn = MemoryRecord(
            id="mem-coffee-pref",
            memory_type="user_preference",
            scope="private",
            session_id="qq:FriendMessage:u101",
            platform="qq",
            owner_bot_id="bot1",
            subject=EntityRef(kind="user", id="u101", name="小禾", role="current_sender"),
            object=EntityRef.bot_self("bot1"),
            visibility="private_pair",
            sayability="direct",
            reality_level="real_user_fact",
            lifecycle="stable_memory",
            review_status="auto",
            content="小禾平时最喜欢手冲耶加雪菲咖啡。",
            tags=["咖啡", "耶加雪菲", "偏好"],
            confidence=0.95,
            importance=0.9,
            metadata={"owner_bot_id": "bot1", "persona_id": ""},
        )
        await service.store.insert_memory(dyn)
        return str(saved["id"])

    async def test_tier1_skip_long_memory_preserves_layer2_core_memory_prefix_sha256(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        core_id = await self._seed_core_and_dynamic_memories(service)

        # Turn 1: substantive recall turn warms Layer-2 <core_memory> prefix cache.
        req_recall = _FakeReq(prompt="你还记得我平时喜欢喝什么咖啡吗？")
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("你还记得我平时喜欢喝什么咖啡吗？", message_id="m1"), req_recall)
            self.assertEqual(1, search_spy.await_count)
        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_recall.system_prompt)
        self.assertIn("称呼对方为小禾", req_recall.system_prompt)
        baseline_hash = _sha256(req_recall.system_prompt)

        # Skipped reaction/empty/affection turns: ZERO search_context_slots calls,
        # ZERO core_memories_for_context re-scan (cache hit), BYTE-IDENTICAL system_prompt!
        with (
            patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy,
            patch.object(service, "core_memories_for_context", wraps=service.core_memories_for_context) as core_spy,
        ):
            for idx, phatic in enumerate(
                ("早安呀", "哈哈哈笑死我了", "在干嘛呢", "好的收到啦", "[图片]", "[CQ:face,id=178]", "摸摸头"),
                start=2,
            ):
                with self.subTest(phatic=phatic):
                    req_skip = _FakeReq(prompt=phatic)
                    await service.handle_llm_request(_FakeEvent(phatic, message_id=f"m{idx}"), req_skip)
                    self.assertEqual(
                        baseline_hash,
                        _sha256(req_skip.system_prompt),
                        f"Layer-2 <core_memory> prefix drifted on skipped turn: {phatic}",
                    )
                    self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_skip.system_prompt)
                    self.assertIn("称呼对方为小禾", req_skip.system_prompt)
            self.assertEqual(0, search_spy.await_count)
            self.assertEqual(0, core_spy.await_count)

        # Deleting core memory invalidates cache immediately even on a skipped turn.
        deleted = await service.delete_core_memory_block(core_id)
        self.assertTrue(deleted["ok"])
        req_after_delete = _FakeReq(prompt="早安呀")
        await service.handle_llm_request(_FakeEvent("早安呀", message_id="m-del"), req_after_delete)
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_after_delete.system_prompt)
        self.assertNotIn("称呼对方为小禾", req_after_delete.system_prompt)

    async def test_tier2_auto_jev_recall_gate_skip_allow_float32_and_prefix_stability(self) -> None:
        # 1) JEV rejects casual short turn (with float32-safe near-zero overshoot -0.0001) -> skips retrieval!
        jev_skip = _FakeSystemOneDecisionProvider(-0.0001)
        ctx_obj = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=jev_skip,
                decision_provider_insts=[jev_skip],
            )
        )
        service = self.make_service(context=ctx_obj, config={"retrieval": {"retrieval_gate_engine": "auto_jev"}})
        await service.initialize_database()
        await self._seed_core_and_dynamic_memories(service)

        req_warm = _FakeReq(prompt="你还记得我喜欢喝什么咖啡吗？")
        await service.handle_llm_request(_FakeEvent("你还记得我喜欢喝什么咖啡吗？", message_id="m0"), req_warm)
        baseline_hash = _sha256(req_warm.system_prompt)
        # Explicit recall question bypassed JEV completely.
        self.assertEqual(0, len(jev_skip.calls))

        req_casual = _FakeReq(prompt="今天天气真热啊")
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("今天天气真热啊", message_id="m1"), req_casual)
            self.assertEqual(0, search_spy.await_count)
        self.assertEqual(1, len(jev_skip.calls))
        self.assertEqual("skipped", service._last_retrieval_path_info.get("path"))
        self.assertEqual("semantic_gate:jev_skip_long_term_recall", service._last_retrieval_path_info.get("reason"))
        self.assertEqual(baseline_hash, _sha256(req_casual.system_prompt))

        # 2) JEV allows ambiguous short turn (with float32 overshoot 1.0002) -> executes retrieval!
        jev_allow = _FakeSystemOneDecisionProvider(1.0002)
        ctx_obj.provider_manager.curr_decision_provider_inst = jev_allow
        ctx_obj.provider_manager.decision_provider_insts = [jev_allow]
        req_need = _FakeReq(prompt="咖啡豆买哪款")
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("咖啡豆买哪款", message_id="m2"), req_need)
            self.assertEqual(1, search_spy.await_count)
        self.assertEqual(1, len(jev_allow.calls))
        self.assertEqual("jev", service._last_retrieval_path_info.get("gate_source"))
        self.assertEqual(1.0, service._last_retrieval_path_info.get("gate_probability"))

        # 3) Past time intents and summary-like today queries bypass Tier 2 JEV completely.
        jev_block = _FakeSystemOneDecisionProvider(0.01)
        ctx_obj.provider_manager.curr_decision_provider_inst = jev_block
        ctx_obj.provider_manager.decision_provider_insts = [jev_block]
        for query in ("昨天去哪了", "今天聊了什么"):
            with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
                await service.handle_llm_request(_FakeEvent(query, message_id="m-time"), _FakeReq(prompt=query))
                self.assertEqual(1, search_spy.await_count, query)
        self.assertEqual(0, len(jev_block.calls))

    async def test_tier2_auto_jev_fallback_never_spends_paid_llm_or_openai_decision(self) -> None:
        openai_dec = _FakeOpenAIDecisionProvider()
        paid_chat = _FakeLightLLMProvider(['{"needs_recall": false}'])
        ctx_obj = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=openai_dec,
                decision_provider_insts=[openai_dec],
            ),
            get_using_provider=lambda _sid=None: paid_chat,
        )
        service = self.make_service(context=ctx_obj, config={"retrieval": {"retrieval_gate_engine": "auto_jev"}})
        await service.initialize_database()

        req = _FakeReq(prompt="今天天气真热啊")
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("今天天气真热啊", message_id="m1"), req)
            self.assertEqual(1, search_spy.await_count)
        self.assertEqual(0, len(openai_dec.calls))
        self.assertEqual(0, len(paid_chat.calls))
        self.assertEqual("fallback", service._last_retrieval_path_info.get("gate_source"))

        # Also verify JEV exception gracefully falls back to Tier 1 without raising.
        jev_err = _FakeSystemOneDecisionProvider(RuntimeError("connection refused"))
        ctx_obj.provider_manager.curr_decision_provider_inst = jev_err
        ctx_obj.provider_manager.decision_provider_insts = [jev_err]
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("手机电量又红了", message_id="m2"), _FakeReq(prompt="手机电量又红了"))
            self.assertEqual(1, search_spy.await_count)
        self.assertEqual(0, len(paid_chat.calls))

    async def test_tier2_llm_mode_gates_hot_path_and_preserves_core_prefix(self) -> None:
        light_llm = _FakeLightLLMProvider(['{"needs_recall": false}', '{"needs_recall": true}'])
        ctx_obj = SimpleNamespace(get_using_provider=lambda _sid=None: light_llm)
        service = self.make_service(context=ctx_obj, config={"retrieval": {"retrieval_gate_engine": "llm"}})
        await service.initialize_database()
        await self._seed_core_and_dynamic_memories(service)

        req_warm = _FakeReq(prompt="你还记得我喜欢喝什么咖啡吗？")
        await service.handle_llm_request(_FakeEvent("你还记得我喜欢喝什么咖啡吗？", message_id="m0"), req_warm)
        baseline_hash = _sha256(req_warm.system_prompt)
        self.assertEqual(0, len(light_llm.calls))

        # 1st ambiguous short turn -> LLM returns false -> skip search_context_slots, keep Layer-2 prefix!
        req_skip = _FakeReq(prompt="外面好像下雨了")
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("外面好像下雨了", message_id="m1"), req_skip)
            self.assertEqual(0, search_spy.await_count)
        self.assertEqual(1, len(light_llm.calls))
        self.assertEqual("semantic_gate:llm_skip_long_term_recall", service._last_retrieval_path_info.get("reason"))
        self.assertEqual(baseline_hash, _sha256(req_skip.system_prompt))

        # 2nd ambiguous short turn -> LLM returns true -> proceed to search_context_slots!
        req_allow = _FakeReq(prompt="豆子快喝完了")
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("豆子快喝完了", message_id="m2"), req_allow)
            self.assertEqual(1, search_spy.await_count)
        self.assertEqual(2, len(light_llm.calls))

    async def test_tier2_rules_only_mode_never_invokes_jev_or_llm(self) -> None:
        jev = _FakeSystemOneDecisionProvider(0.05)
        light_llm = _FakeLightLLMProvider(['{"needs_recall": false}'])
        ctx_obj = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=jev,
                decision_provider_insts=[jev],
            ),
            get_using_provider=lambda _sid=None: light_llm,
        )
        service = self.make_service(context=ctx_obj, config={"retrieval": {"retrieval_gate_engine": "rules_only"}})
        await service.initialize_database()

        # Phatic turn is still skipped in 0ms by Tier 1.
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("早安呀", message_id="m1"), _FakeReq(prompt="早安呀"))
            self.assertEqual(0, search_spy.await_count)

        # Ambiguous short turn proceeds straight to retrieval with 0 JEV / 0 LLM gate calls.
        with patch.object(service, "search_context_slots", wraps=service.search_context_slots) as search_spy:
            await service.handle_llm_request(_FakeEvent("今天天气真热啊", message_id="m2"), _FakeReq(prompt="今天天气真热啊"))
            self.assertEqual(1, search_spy.await_count)
        self.assertEqual(0, len(jev.calls))
        self.assertEqual(0, len(light_llm.calls))

    async def _seed_timeline_rows(
        self,
        service: MemoryCompanionService,
        ctx: SessionContext,
        items: list[tuple[str, str]],
    ) -> list[str]:
        event_ids: list[str] = []
        for idx, (etype, text) in enumerate(items, start=1):
            is_bot = etype == "bot_response"
            eid = await service.store.add_timeline_event(
                event_type=etype,
                session_id=ctx.session_id,
                scope=ctx.scope,
                subject_id="self" if is_bot else ctx.user_id,
                object_id=ctx.user_id if is_bot else ctx.bot_id,
                content=text,
                metadata={"sender_name": "助手" if is_bot else ctx.user_name},
                occurred_at=f"2026-09-18T10:0{idx}:00+00:00",
            )
            event_ids.append(eid)
        return event_ids

    async def test_summary_pure_chatter_batch_auto_settles_no_memory_at_zero_llm_cost(self) -> None:
        jev = _FakeSystemOneDecisionProvider(0.95)
        ctx_obj = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=jev,
                decision_provider_insts=[jev],
            )
        )
        service = self.make_service(context=ctx_obj)
        await service.initialize_database()
        ctx = self._private_ctx()
        summary_provider = _FakeSummaryProvider([])

        async def attempts(*_a, **_kw):
            return [{"source": "primary", "provider_id": "summary-llm", "provider": summary_provider}]

        service._summary_provider_attempts = attempts

        event_ids = await self._seed_timeline_rows(
            service,
            ctx,
            [
                ("user_message", "早安呀"),
                ("bot_response", "早安呀，祝你今天心情愉快"),
                ("user_message", "哈哈哈笑死我了"),
                ("user_message", "[图片]"),
                ("user_message", "在干嘛呢"),
                ("user_message", "好的收到啦"),
            ],
        )

        # Verify _summary_window_ready annotates lexical pre-gate decision.
        window = await service.store.unsummarized_timeline_window(
            session_id=ctx.session_id, scope=ctx.scope, limit=40, exclude_assigned=True, bot_id=ctx.bot_id
        )
        self.assertTrue(service._summary_window_ready(window, force=False))
        self.assertEqual("skip_chatter", window["worthiness_gate"]["tier"])

        # Auto-settle as no_memory with ZERO Summarizer LLM calls and ZERO JEV calls.
        result = await service.maybe_summarize_session(ctx)
        self.assertEqual("", result)
        self.assertEqual(0, len(summary_provider.calls))
        self.assertEqual(0, len(jev.calls))

        batches = [dict(r) for r in service.store._conn.execute("SELECT * FROM summary_batches")]
        self.assertEqual(1, len(batches))
        self.assertEqual("no_memory", batches[0]["state"])
        self.assertTrue(batches[0]["last_error"].startswith("lexical_gate:"))
        self.assertEqual(1, (await service.store.summary_progress())["no_memory_batches"])
        # Raw timeline events are preserved intact.
        self.assertEqual(len(event_ids), len(await service.store.get_timeline_by_ids(event_ids)))

    async def test_summary_real_fact_batch_proceeds_to_summarizer(self) -> None:
        service = self.make_service(config={"retrieval": {"retrieval_gate_engine": "rules_only"}})
        await service.initialize_database()
        ctx = self._private_ctx()
        event_ids = await self._seed_timeline_rows(
            service,
            ctx,
            [
                ("user_message", "早安呀"),
                ("user_message", "我对花生严重过敏，以后聚餐一定不能碰坚果。"),
                ("bot_response", "记下来了，以后一定留意避开花生和坚果。"),
                ("user_message", "下周三下午三点还有一场技术面试。"),
            ],
        )
        summary_provider = _FakeSummaryProvider(
            [
                {
                    "outcome": "memory",
                    "summary": "小禾对花生过敏且下周三下午三点有技术面试。",
                    "summary_refs": [event_ids[1], event_ids[3]],
                    "key_facts": [],
                    "importance": 0.82,
                }
            ]
        )

        async def attempts(*_a, **_kw):
            return [{"source": "primary", "provider_id": "summary-llm", "provider": summary_provider}]

        service._summary_provider_attempts = attempts

        memory_id = await service.maybe_summarize_session(ctx)
        self.assertTrue(memory_id)
        self.assertEqual(1, len(summary_provider.calls))

    async def test_summary_borderline_batch_with_auto_jev_and_llm_modes(self) -> None:
        borderline_messages = [
            ("user_message", "早安呀"),
            ("user_message", "今天天气有点热"),
            ("bot_response", "确实挺闷的，记得多喝水。"),
            ("user_message", "刚忙完歇会儿"),
            ("user_message", "哈哈哈"),
            ("user_message", "好的收到啦"),
        ]
        assessment = assess_summary_batch_worthiness(
            [{"event_type": et, "content": txt, "subject_id": "self" if et == "bot_response" else "u101"} for et, txt in borderline_messages]
        )
        self.assertEqual("borderline", assessment.tier)

        # Case 1: auto_jev -> JEV says not worthy (0.18) -> settle no_memory, 0 Summarizer LLM calls!
        jev_reject = _FakeSystemOneDecisionProvider(0.18)
        ctx_obj = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=jev_reject,
                decision_provider_insts=[jev_reject],
            )
        )
        service1 = self.make_service(context=ctx_obj, config={"retrieval": {"retrieval_gate_engine": "auto_jev"}})
        await service1.initialize_database()
        ctx = self._private_ctx()
        await self._seed_timeline_rows(service1, ctx, borderline_messages)
        summary_provider1 = _FakeSummaryProvider([])

        async def attempts1(*_a, **_kw):
            return [{"source": "primary", "provider_id": "summary-llm", "provider": summary_provider1}]

        service1._summary_provider_attempts = attempts1
        self.assertEqual("", await service1.maybe_summarize_session(ctx))
        self.assertEqual(1, len(jev_reject.calls))
        self.assertEqual(0, len(summary_provider1.calls))
        batches1 = [dict(r) for r in service1.store._conn.execute("SELECT * FROM summary_batches")]
        self.assertEqual("no_memory", batches1[0]["state"])
        self.assertEqual("jev_gate:jev_batch_not_memory_worthy", batches1[0]["last_error"])

        # Case 2: llm mode -> light LLM says not worthy -> settle no_memory, 0 heavy Summarizer LLM calls!
        light_llm = _FakeLightLLMProvider(['{"worthy": false}'])
        service2 = self.make_service(
            context=SimpleNamespace(get_provider_by_id=lambda pid: light_llm if pid == "light-llm" else None),
            config={
                "retrieval": {
                    "retrieval_gate_engine": "llm",
                    "gate_llm_provider_id": "light-llm",
                }
            },
        )
        await service2.initialize_database()
        await self._seed_timeline_rows(service2, ctx, borderline_messages)
        summary_provider2 = _FakeSummaryProvider([])

        async def attempts2(*_a, **_kw):
            return [{"source": "primary", "provider_id": "summary-llm", "provider": summary_provider2}]

        service2._summary_provider_attempts = attempts2
        self.assertEqual("", await service2.maybe_summarize_session(ctx))
        self.assertEqual(1, len(light_llm.calls))
        self.assertEqual(0, len(summary_provider2.calls))
        batches2 = [dict(r) for r in service2.store._conn.execute("SELECT * FROM summary_batches")]
        self.assertEqual("no_memory", batches2[0]["state"])
        self.assertEqual("llm_gate:llm_batch_not_memory_worthy", batches2[0]["last_error"])

        # Case 3: auto_jev without JEV -> silent Tier 1 fallback -> proceeds to Summarizer LLM (0 paid gate calls).
        service3 = self.make_service(context=None, config={"retrieval": {"retrieval_gate_engine": "auto_jev"}})
        await service3.initialize_database()
        eids3 = await self._seed_timeline_rows(service3, ctx, borderline_messages)
        summary_provider3 = _FakeSummaryProvider(
            [
                {
                    "outcome": "memory",
                    "summary": "小禾提到今天天气很热且刚忙完休息。",
                    "summary_refs": [eids3[1], eids3[3]],
                    "key_facts": [],
                    "importance": 0.45,
                }
            ]
        )

        async def attempts3(*_a, **_kw):
            return [{"source": "primary", "provider_id": "summary-llm", "provider": summary_provider3}]

        service3._summary_provider_attempts = attempts3
        self.assertTrue(await service3.maybe_summarize_session(ctx))
        self.assertEqual(1, len(summary_provider3.calls))


class GateConfigSchemaAndPanelContractTests(unittest.TestCase):
    def test_config_schema_aliases_and_panel_ui_labels(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        field = schema["retrieval"]["items"]["retrieval_gate_engine"]
        self.assertEqual("记忆检索与摘要智能门控引擎", field["description"])
        self.assertEqual(["auto_jev", "llm", "rules_only"], field["options"])
        self.assertEqual("auto_jev", field["default"])

        # ConfigView alias & normalization checks
        self.assertEqual(DEFAULT_RETRIEVAL_GATE_ENGINE, normalize_retrieval_gate_engine("invalid"))
        self.assertEqual("llm", ConfigView({"retrieval": {"retrieval_gate_engine": "llm"}}).get("retrieval.retrieval_gate_engine"))
        self.assertEqual(
            "rules_only",
            ConfigView({"retrieval_advanced": {"retrieval_gate_engine": "rules_only"}}).get("retrieval.retrieval_gate_engine"),
        )

        # Panel UI labels and unified search aliases
        app_js = (ROOT / "pages" / "记忆面板" / "app.js").read_text(encoding="utf-8")
        search_js = (ROOT / "pages" / "记忆面板" / "search-engine.js").read_text(encoding="utf-8")
        self.assertIn('"retrieval.retrieval_gate_engine"', app_js)
        self.assertIn("自动优先 Laya JEV", app_js)
        self.assertIn("轻量 LLM 辅助", app_js)
        self.assertIn("仅本地规则", app_js)
        self.assertIn('"retrieval_gate_engine"', app_js)
        self.assertIn('"retrieval.retrieval_gate_engine"', search_js)
        self.assertIn("记忆检索与摘要智能门控引擎", search_js)
        self.assertNotIn("localStorage", search_js)

    def test_live_astrbot_system_one_decision_provider_noul_contract(self) -> None:
        import asyncio
        import httpx
        from astrbot.core.provider.sources.system_one_decision_source import SystemOneDecisionProvider

        seen_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            head = next(iter(body["questions"].keys()))
            return httpx.Response(200, json={"answers": {head: {"noul": 0.14}}})

        provider = SystemOneDecisionProvider(
            {"id": "jev-live", "type": "system_one_decision", "api_base": "http://127.0.0.1:8080", "model": "jev-latest"},
            {},
            transport=httpx.MockTransport(handler),
        )
        ctx_obj = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=provider,
                decision_provider_insts=[provider],
            )
        )

        async def _run() -> None:
            try:
                gate = HybridSemanticGate()
                d1 = await gate.judge_needs_long_term_recall(
                    engine="auto_jev",
                    context=ctx_obj,
                    message_text="外面好像要下雨了",
                )
                d2 = await gate.judge_summary_batch_worthy(
                    engine="auto_jev",
                    context=ctx_obj,
                    rows=[
                        {"event_type": "user_message", "content": "早安呀"},
                        {"event_type": "user_message", "content": "外面有点闷热"},
                    ],
                )
                self.assertFalse(d1.allow)
                self.assertEqual("jev", d1.source)
                self.assertAlmostEqual(0.14, d1.probability or 0.0, places=4)
                self.assertFalse(d2.allow)
                self.assertEqual("jev", d2.source)
            finally:
                await provider.terminate()

        asyncio.run(_run())
        self.assertEqual(2, len(seen_payloads))
        self.assertEqual("noul", seen_payloads[0]["questions"]["needs_long_term_recall"]["type"])
        self.assertEqual("noul", seen_payloads[1]["questions"]["batch_memory_worthy"]["type"])

    def test_page_api_context_and_retrieval_config_roundtrip_gate_engine(self) -> None:
        import asyncio
        import importlib
        import sys
        import types

        if "quart" not in sys.modules:
            _quart_stub = types.ModuleType("quart")
            _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
            _quart_stub.request = SimpleNamespace(args={}, method="GET")
            _quart_stub.send_file = AsyncMock()
            sys.modules["quart"] = _quart_stub

        page_api_mod = importlib.import_module("astrbot_plugin_memory_companion.page_api")
        raw_cfg: dict = {"retrieval": {"mode": "auto", "retrieval_gate_engine": "auto_jev"}, "retrieval_advanced": {}}
        service_stub = SimpleNamespace(config=ConfigView(raw_cfg), sleep_status=lambda: {})
        api = page_api_mod.PluginPageApi(SimpleNamespace(service=service_stub))
        api._rerank_provider_options = AsyncMock(return_value=[])
        api._embedding_provider_options = AsyncMock(return_value=[])
        api._provider_options = lambda: []

        def _write(updates: dict) -> None:
            for k, v in updates.items():
                raw_cfg[k] = v

        api._write_plugin_config = _write

        async def _run() -> None:
            with patch.object(page_api_mod, "jsonify", lambda payload=None, **kw: payload or kw):
                before = await api.context_config()
                self.assertTrue(before["success"])
                self.assertEqual("auto_jev", before["retrieval"]["retrieval_gate_engine"])

                api._json = AsyncMock(return_value={"mode": "auto", "retrieval_gate_engine": "llm"})
                updated = await api.retrieval_config_update()
                self.assertTrue(updated["success"])
                self.assertEqual("llm", updated["retrieval"]["retrieval_gate_engine"])
                self.assertEqual("llm", raw_cfg["retrieval"]["retrieval_gate_engine"])

                # Omitting retrieval_gate_engine preserves existing setting cleanly
                api._json = AsyncMock(return_value={"mode": "basic"})
                preserved = await api.retrieval_config_update()
                self.assertTrue(preserved["success"])
                self.assertEqual("llm", preserved["retrieval"]["retrieval_gate_engine"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()

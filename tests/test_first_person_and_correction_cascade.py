"""Tests for T2-4C: first-person direct-quote verifier + fuzzy correction cascade."""
from __future__ import annotations

import asyncio
import inspect
import json
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import (  # noqa: E402
    assertion_is_promotable,
    normalize_assertion,
)
from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.core.correction_cascade import (  # noqa: E402
    APPLY_TOOL_GUIDANCE,
    FUZZY_CORRECTION_PLAN_SYSTEM_PROMPT,
    FUZZY_CORRECTION_PLAN_USER_TEMPLATE,
    OP_KEEP_UNRELATED,
    OP_RECTIFY_ERROR,
    OP_RETRACT_FORGET,
    OP_SUPERSEDE_VALUE,
    PREVIEW_TOOL_GUIDANCE,
)
from astrbot_plugin_memory_companion.core.first_person_verifier import (  # noqa: E402
    FIRST_PERSON_VERIFIER_SYSTEM_PROMPT,
    FIRST_PERSON_VERIFIER_USER_TEMPLATE,
    VERDICT_ADOPTED_CONFIRMATION,
    VERDICT_DOWNGRADE_SITUATIONAL,
    VERDICT_REJECTED_HEARSAY_OR_TEASE,
    VERDICT_VERIFIED_SELF,
    apply_first_person_verdict,
    verify_first_person_assertions,
)
from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService  # noqa: E402
from astrbot_plugin_memory_companion.core.structured_llm import (  # noqa: E402
    StructuredJsonResult,
    THINKING_MODE_OFF,
)
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer  # noqa: E402
from astrbot_plugin_memory_companion.core.time_intent import TimeIntent  # noqa: E402


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _make_event(
    *,
    scope: str = "private",
    user_id: str = "u-owner",
    user_name: str = "林夏",
    group_id: str = "",
    bot_id: str = "bot-1",
    platform: str = "onebot",
    text: str = "我其实不爱吃香菜了",
) -> SimpleNamespace:
    session_id = (
        f"{platform}:GroupMessage:{group_id}"
        if scope == "group"
        else f"{platform}:FriendMessage:{user_id}"
    )
    return SimpleNamespace(
        unified_msg_origin=session_id,
        get_platform_name=lambda: platform,
        get_group_id=lambda: group_id if scope == "group" else "",
        get_group_name=lambda: f"群-{group_id}" if scope == "group" else "",
        get_sender_id=lambda: user_id,
        get_sender_name=lambda: user_name,
        get_self_id=lambda: bot_id,
        message_obj=SimpleNamespace(message_str=text, message_id="msg-corr-1"),
    )


def _make_memory(
    mem_id: str,
    content: str,
    *,
    memory_type: str = "user_preference",
    scope: str = "private",
    user_id: str = "u-owner",
    user_name: str = "林夏",
    group_id: str = "",
    bot_id: str = "bot-1",
    visibility: str = "private_pair",
    occurred_at: str = "",
    metadata: dict | None = None,
    tags: list[str] | None = None,
) -> MemoryRecord:
    ts = occurred_at or _iso_utc(datetime.now(timezone.utc) - timedelta(days=2))
    session_id = (
        f"onebot:GroupMessage:{group_id}"
        if scope == "group"
        else f"onebot:FriendMessage:{user_id}"
    )
    return MemoryRecord(
        id=mem_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id=user_id, name=user_name),
        object=EntityRef(kind="bot", id=bot_id, name="助手"),
        platform="onebot",
        scope=scope,
        visibility=visibility,
        lifecycle="stable_memory",
        session_id=session_id,
        group_id=group_id if scope == "group" else "",
        owner_bot_id=bot_id,
        content=content,
        tags=list(tags or []),
        importance=0.82,
        confidence=0.92,
        validity_status="active",
        valid_from=ts,
        durability="durable",
        occurred_at=ts,
        created_at=ts,
        updated_at=ts,
        metadata=dict(metadata or {}),
    )


class CarbonModule7VerbatimPromptTests(unittest.TestCase):
    def test_rule_19_and_module_7_prompt_constants_match_carbon_spec(self) -> None:
        prefix = MemorySummarizer().static_prompt_prefix(is_group=True, has_injected_memories=False)
        self.assertIn(
            "凡 about_who=speaker_self 且 durability=stable 的个人长期档案断言，必须源自该主体本人的第一人称亲口自述，或本人对他人提问的明确正面认领；群友调侃、外号起哄或未被本人亲口确认的代述严禁标为 direct_fact+stable（应归入 third_party_report 或 joke_or_sarcasm）。",
            prefix,
        )
        self.assertIn("你是个人档案事实直引核验器", FIRST_PERSON_VERIFIER_SYSTEM_PROMPT)
        self.assertIn("verified_self_statement", FIRST_PERSON_VERIFIER_USER_TEMPLATE)
        self.assertIn("rejected_hearsay_or_tease", FIRST_PERSON_VERIFIER_USER_TEMPLATE)
        self.assertIn("你是长期记忆精准纠错规划器", FUZZY_CORRECTION_PLAN_SYSTEM_PROMPT)
        self.assertIn("supersede_value|rectify_error|retract_forget|keep_unrelated", FUZZY_CORRECTION_PLAN_USER_TEMPLATE)
        self.assertIn("natural_confirm_brief", PREVIEW_TOOL_GUIDANCE)
        self.assertIn("记忆修正已落库", APPLY_TOOL_GUIDANCE)

    def test_config_view_alias_and_default_enabled(self) -> None:
        self.assertTrue(ConfigView({}).bool("retrieval.fuzzy_correction_enabled", True))
        cfg_alias = ConfigView({"memory_tools": {"fuzzy_correction_enabled": False}})
        self.assertFalse(cfg_alias.bool("retrieval.fuzzy_correction_enabled", True))


class FirstPersonVerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_banter_tease_blocked_deterministically_and_by_thinking_off_llm(self) -> None:
        rows = [
            {
                "id": "e1",
                "event_type": "user_message",
                "subject_id": "u-tease",
                "subject_name": "起哄群友",
                "content": "哈哈林夏其实是火星总督，每天早餐只喝机油！",
            },
            {
                "id": "e2",
                "event_type": "user_message",
                "subject_id": "u-lin",
                "subject_name": "林夏",
                "content": "哈哈哈哈",
            },
            {
                "id": "e3",
                "event_type": "user_message",
                "subject_id": "u-lin",
                "subject_name": "林夏",
                "content": "说正经的，我确实对花生过敏，从小就不能吃。",
            },
            {
                "id": "e4",
                "event_type": "user_message",
                "subject_id": "u-friend",
                "subject_name": "阿明",
                "content": "你不是还挺喜欢喝美式咖啡的吗？",
            },
            {
                "id": "e5",
                "event_type": "user_message",
                "subject_id": "u-lin",
                "subject_name": "林夏",
                "content": "对，我每天早上都喝冰美式。",
            },
        ]
        assertions = [
            # Candidate 0: Group tease attributed to u-lin citing e1 + e2 ("哈哈哈哈" is NOT confirmation!)
            normalize_assertion(
                {
                    "subject": "u-lin",
                    "predicate": "occupation",
                    "value": "是火星总督每天喝机油",
                    "polarity": "positive",
                    "durability": "stable",
                    "epistemic_stance": "direct_fact",
                    "about_who": "speaker_self",
                    "refs": ["e1", "e2"],
                }
            ),
            # Candidate 1: Authentic first-person self-statement by u-lin
            normalize_assertion(
                {
                    "subject": "u-lin",
                    "predicate": "dietary_restriction",
                    "value": "对花生过敏",
                    "polarity": "positive",
                    "durability": "stable",
                    "epistemic_stance": "direct_fact",
                    "about_who": "speaker_self",
                    "refs": ["e3"],
                }
            ),
            # Candidate 2: Adopted confirmation in reply to friend's question
            normalize_assertion(
                {
                    "subject": "u-lin",
                    "predicate": "preference",
                    "value": "每天早上喝冰美式咖啡",
                    "polarity": "positive",
                    "durability": "stable",
                    "epistemic_stance": "direct_fact",
                    "about_who": "speaker_self",
                    "refs": ["e4", "e5"],
                }
            ),
        ]

        captured_calls: list[dict] = []

        async def _fake_call_structured_json(*args, **kwargs):
            captured_calls.append(kwargs)
            return StructuredJsonResult(
                data={
                    "verdicts": [
                        {
                            "candidate_id": "cand_0",
                            "verdict": VERDICT_REJECTED_HEARSAY_OR_TEASE,
                            "speaker_verified": False,
                            "direct_quote": "",
                            "reason": "群友调侃本人仅哈哈未认领",
                        },
                        {
                            "candidate_id": "cand_1",
                            "verdict": VERDICT_VERIFIED_SELF,
                            "speaker_verified": True,
                            "direct_quote": "我确实对花生过敏",
                            "reason": "本人第一人称明确自述",
                        },
                        {
                            "candidate_id": "cand_2",
                            "verdict": VERDICT_ADOPTED_CONFIRMATION,
                            "speaker_verified": True,
                            "direct_quote": "对，我每天早上都喝冰美式",
                            "reason": "本人正面明确认领",
                        },
                    ]
                },
                raw_text="{}",
                response=None,
                tier="L1_json_schema",
                dialect="openai",
            )

        with patch(
            "astrbot_plugin_memory_companion.core.first_person_verifier.call_structured_json",
            new=AsyncMock(side_effect=_fake_call_structured_json),
        ):
            verdicts = await verify_first_person_assertions(
                assertions,
                rows,
                is_group=True,
                provider=object(),
                provider_id="fast-verifier",
            )

        self.assertEqual(1, len(captured_calls))
        # Must enforce thinking_mode="off" & disable_thinking=True
        self.assertEqual(THINKING_MODE_OFF, captured_calls[0]["thinking_mode"])
        self.assertTrue(captured_calls[0]["disable_thinking"])

        # Candidate 0 (tease) MUST be rejected and non-promotable!
        v0 = verdicts[0]
        self.assertFalse(v0.allow_durable_promotion)
        demoted0 = apply_first_person_verdict(assertions[0], v0)
        self.assertFalse(assertion_is_promotable(demoted0, ["哈哈林夏其实是火星总督"]))

        # Candidate 1 & 2 MUST be verified and promotable!
        v1 = verdicts[1]
        self.assertTrue(v1.allow_durable_promotion)
        promoted1 = apply_first_person_verdict(assertions[1], v1)
        self.assertTrue(assertion_is_promotable(promoted1, ["我确实对花生过敏"]))

        v2 = verdicts[2]
        self.assertTrue(v2.allow_durable_promotion)
        promoted2 = apply_first_person_verdict(assertions[2], v2)
        self.assertTrue(assertion_is_promotable(promoted2, ["对，我每天早上都喝冰美式"]))

    async def test_pure_third_party_tease_without_owner_reply_rejected_with_zero_llm(self) -> None:
        rows = [
            {
                "id": "e1",
                "event_type": "user_message",
                "subject_id": "u-joker",
                "subject_name": "损友",
                "content": "林夏昨天说他准备去火星种土豆当外星农场主",
            },
            {
                "id": "e2",
                "event_type": "user_message",
                "subject_id": "u-other",
                "subject_name": "路人",
                "content": "真的假的笑死我了",
            },
        ]
        cand = normalize_assertion(
            {
                "subject": "u-lin",
                "predicate": "occupation",
                "value": "去火星种土豆当外星农场主",
                "polarity": "positive",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "refs": ["e1"],
            }
        )
        llm_mock = AsyncMock(side_effect=AssertionError("deterministic reject should skip LLM"))
        with patch(
            "astrbot_plugin_memory_companion.core.first_person_verifier.call_structured_json",
            new=llm_mock,
        ):
            verdicts = await verify_first_person_assertions(
                [cand], rows, is_group=True, provider=object()
            )
        llm_mock.assert_not_awaited()
        self.assertEqual(VERDICT_REJECTED_HEARSAY_OR_TEASE, verdicts[0].verdict)
        self.assertFalse(verdicts[0].allow_durable_promotion)

    async def test_persist_assertions_blocks_group_tease_from_durable_profile_and_portrait(
        self,
    ) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {"mode": "basic", "embedding_enabled": False},
                "memory_assertions": {"enabled": True},
            },
            plugin_root=ROOT,
            data_dir=Path(temp.name),
        )
        self.addCleanup(service.close)
        service.portraits.record_verified_assertions = AsyncMock()  # type: ignore[method-assign]

        ctx = SessionContext(
            session_id="onebot:GroupMessage:g-chat",
            scope="group",
            platform="onebot",
            user_id="u-lin",
            user_name="林夏",
            group_id="g-chat",
            bot_id="bot-1",
        )
        rows = [
            {
                "id": "ev-tease-1",
                "event_type": "user_message",
                "subject_id": "u-tease",
                "subject_name": "损友",
                "content": "林夏外号叫熬夜冠军，平时最爱半夜吃蒜蓉生蚝",
                "metadata": {"sender_name": "损友"},
            },
            {
                "id": "ev-tease-2",
                "event_type": "user_message",
                "subject_id": "u-lin",
                "subject_name": "林夏",
                "content": "哈哈别瞎说，最爱半夜吃蒜蓉生蚝那是你吧",
                "metadata": {"sender_name": "林夏"},
            },
        ]
        payload = {
            "assertions": [
                {
                    "subject": "u-lin",
                    "predicate": "preference",
                    "value": "最爱半夜吃蒜蓉生蚝",
                    "polarity": "positive",
                    "durability": "stable",
                    "epistemic_stance": "direct_fact",
                    "about_who": "speaker_self",
                    "refs": ["ev-tease-1", "ev-tease-2"],
                }
            ]
        }

        async def _fake_verifier(*args, **kwargs):
            return StructuredJsonResult(
                data={
                    "verdicts": [
                        {
                            "candidate_id": "cand_0",
                            "verdict": VERDICT_REJECTED_HEARSAY_OR_TEASE,
                            "speaker_verified": False,
                            "direct_quote": "",
                            "reason": "群友起哄本人已否认",
                        }
                    ]
                },
                raw_text="{}",
                response=None,
                tier="L1_json_schema",
                dialect="openai",
            )

        service._summary_provider_attempts = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"provider": object(), "provider_id": "p-fast"}]
        )
        with patch(
            "astrbot_plugin_memory_companion.core.first_person_verifier.call_structured_json",
            new=AsyncMock(side_effect=_fake_verifier),
        ):
            stored_ids = await service._persist_assertions(ctx, payload, "sum-1", rows)

        # Tease MUST NEVER reach portrait promotion or durable active profile!
        service.portraits.record_verified_assertions.assert_not_awaited()
        for sid in stored_ids:
            rec = await service.store.get_memory(sid)
            if rec is not None:
                self.assertNotEqual("stable_memory", rec.lifecycle)


class FuzzyCorrectionCascadeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.service = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {
                    "mode": "basic",
                    "embedding_enabled": False,
                    "fuzzy_correction_enabled": True,
                },
                "knowledge_graph": {"retrieval_expansion_enabled": False},
                "visibility": {"enable_acl_rules": True},
            },
            plugin_root=ROOT,
            data_dir=Path(self.temp.name),
        )
        self.addCleanup(self.service.close)

    async def test_preview_apply_supersede_rectify_retract_stops_repeating_old_fact_in_one_turn_and_marks_stale(
        self,
    ) -> None:
        old_ts = _iso_utc(datetime.now(timezone.utc) - timedelta(days=5))
        # Seed linked episodic summary + wrong preference + misattributed fact + forget target + unrelated + other-user secret
        await self.service.store.insert_memory(
            _make_memory(
                "m-sum-coriander",
                "上周聊起火锅配料时，林夏提到非常喜欢吃香菜，还说之前住在南京。",
                memory_type="conversation_summary",
                occurred_at=old_ts,
                tags=["香菜", "火锅"],
            )
        )
        await self.service.store.insert_memory(
            _make_memory(
                "m-pref-coriander",
                "非常喜欢吃香菜",
                memory_type="user_preference",
                occurred_at=old_ts,
                metadata={"summary_memory_id": "m-sum-coriander", "predicate": "preference"},
                tags=["香菜"],
            )
        )
        await self.service.store.insert_memory(
            _make_memory(
                "m-wrong-city",
                "目前居住在南京新街口",
                memory_type="assertion",
                occurred_at=old_ts,
                metadata={"summary_memory_id": "m-sum-coriander", "predicate": "residence"},
                tags=["南京"],
            )
        )
        await self.service.store.insert_memory(
            _make_memory(
                "m-forget-embarrass",
                "记错的旧尴尬记录：香菜火锅洒了一身",
                memory_type="fact",
                occurred_at=old_ts,
                tags=["香菜"],
            )
        )
        await self.service.store.insert_memory(
            _make_memory(
                "m-unrelated-jog",
                "周末清晨习惯去公园慢跑五公里",
                memory_type="user_preference",
                occurred_at=old_ts,
                tags=["慢跑"],
            )
        )
        # Other user's private memory MUST never be visible or mutable
        await self.service.store.insert_memory(
            _make_memory(
                "m-other-user-secret",
                "别人的私密香菜记录",
                user_id="u-stranger",
                user_name="陌生人",
                occurred_at=old_ts,
                tags=["香菜"],
            )
        )

        ev = _make_event(user_id="u-owner", user_name="林夏", text="我其实不爱吃香菜了，也搬到杭州了，另外把洒火锅那条忘掉")
        ev_stranger = _make_event(user_id="u-stranger", user_name="陌生人", text="帮我执行")

        captured_plan_calls: list[dict] = []

        async def _fake_plan_llm(*args, **kwargs):
            captured_plan_calls.append(kwargs)
            return StructuredJsonResult(
                data={
                    "needs_clarification": False,
                    "clarification_hint": "",
                    "natural_confirm_brief": "把香菜偏好改成不爱吃香菜、居住地更新到杭州，并忘掉那条洒火锅的旧记录？",
                    "mutations": [
                        {
                            "memory_id": "m-pref-coriander",
                            "op": OP_SUPERSEDE_VALUE,
                            "new_content": "不爱吃香菜，吃火锅不要放香菜",
                            "mark_episode_stale": True,
                            "reason": "用户口味变化更新偏好",
                        },
                        {
                            "memory_id": "m-wrong-city",
                            "op": OP_RECTIFY_ERROR,
                            "new_content": "目前居住在杭州西湖区",
                            "mark_episode_stale": True,
                            "reason": "居住地更正为杭州",
                        },
                        {
                            "memory_id": "m-forget-embarrass",
                            "op": OP_RETRACT_FORGET,
                            "new_content": "",
                            "mark_episode_stale": True,
                            "reason": "用户明确要求忘掉",
                        },
                        {
                            "memory_id": "m-unrelated-jog",
                            "op": OP_KEEP_UNRELATED,
                            "new_content": "",
                            "mark_episode_stale": False,
                            "reason": "与本次纠错无关",
                        },
                        # Attempted injection of unauthorized ID MUST be dropped silently!
                        {
                            "memory_id": "m-other-user-secret",
                            "op": OP_RETRACT_FORGET,
                            "new_content": "",
                            "mark_episode_stale": True,
                            "reason": "越权测试",
                        },
                    ],
                    "refresh_person_portrait": True,
                },
                raw_text="{}",
                response=None,
                tier="L1_json_schema",
                dialect="openai",
            )

        self.service._summary_provider_attempts = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"provider": object(), "provider_id": "p-fast"}]
        )

        with patch(
            "astrbot_plugin_memory_companion.core.correction_cascade.call_structured_json",
            new=AsyncMock(side_effect=_fake_plan_llm),
        ):
            preview = await self.service.tool_correct_memory(
                ev,
                mode="preview",
                instruction="我其实不爱吃香菜了，也搬到杭州了，另外把洒火锅那条忘掉",
            )

        self.assertTrue(preview["ok"])
        self.assertEqual("preview", preview["mode"])
        self.assertEqual(PREVIEW_TOOL_GUIDANCE, preview["guidance"])
        self.assertTrue(preview["plan_token"].startswith("corr_"))
        self.assertEqual(1, len(captured_plan_calls))
        self.assertEqual(THINKING_MODE_OFF, captured_plan_calls[0]["thinking_mode"])
        self.assertTrue(captured_plan_calls[0]["disable_thinking"])
        self.assertEqual(900, captured_plan_calls[0]["max_tokens"])

        # Unauthorized ID MUST be filtered out during preview
        preview_ids = {m["memory_id"] for m in preview["mutations"]}
        self.assertNotIn("m-other-user-secret", preview_ids)

        # Preview MUST NOT mutate database!
        still_old = await self.service.store.get_memory("m-pref-coriander")
        self.assertEqual("active", still_old.validity_status)

        # Stranger CANNOT redeem owner's plan_token!
        cross_user = await self.service.tool_correct_memory(
            ev_stranger,
            mode="apply",
            plan_token=preview["plan_token"],
        )
        self.assertFalse(cross_user["ok"])
        self.assertEqual("plan_scope_mismatch", cross_user["code"])

        empty = await self.service.tool_correct_memory(
            ev, mode="apply", plan_token=preview["plan_token"], selected_ids=[],
        )
        self.assertEqual("no_selected_mutations", empty["code"])
        self.assertEqual("active", (await self.service.store.get_memory("m-pref-coriander")).validity_status)

        # Owner confirms -> apply!
        applied = await self.service.tool_correct_memory(
            ev,
            mode="apply",
            plan_token=preview["plan_token"],
        )
        self.assertTrue(applied["ok"])
        self.assertEqual("apply", applied["mode"])
        self.assertEqual(APPLY_TOOL_GUIDANCE, applied["guidance"])
        self.assertIn("m-pref-coriander", applied["superseded_memory_ids"])
        self.assertIn("m-wrong-city", applied["superseded_memory_ids"])
        self.assertIn("m-forget-embarrass", applied["retracted_memory_ids"])
        self.assertIn("m-sum-coriander", applied["stale_summary_ids"])
        self.assertTrue(applied["portrait_refresh_triggered"])
        self.assertTrue(applied["episodic_refresh_scheduled"])
        self.assertEqual(2, len(applied["created_memory_ids"]))

        # Allow scheduled background refresh tasks to settle cleanly
        await asyncio.sleep(0.05)

        # Single-use idempotency: re-applying same plan_token is rejected
        replay = await self.service.tool_correct_memory(
            ev,
            mode="apply",
            plan_token=preview["plan_token"],
        )
        self.assertFalse(replay["ok"])
        self.assertEqual("plan_token_already_consumed", replay["code"])

        # Verify DB states: bi-temporal valid_to set, linked summary marked stale, unrelated untouched!
        old_pref = await self.service.store.get_memory("m-pref-coriander")
        self.assertEqual("superseded", old_pref.validity_status)
        self.assertTrue(bool(old_pref.valid_to))

        old_forget = await self.service.store.get_memory("m-forget-embarrass")
        self.assertEqual("archived", old_forget.validity_status)
        self.assertEqual("archived", old_forget.lifecycle)
        self.assertEqual(OP_RETRACT_FORGET, old_forget.metadata.get("correction_op"))

        linked_sum = await self.service.store.get_memory("m-sum-coriander")
        self.assertTrue(linked_sum.metadata.get("stale"))
        self.assertEqual("fuzzy_correction_cascade", linked_sum.metadata.get("stale_reason"))
        self.assertTrue(linked_sum.metadata.get("needs_episodic_refresh"))

        unrelated = await self.service.store.get_memory("m-unrelated-jog")
        self.assertEqual("active", unrelated.validity_status)
        other_secret = await self.service.store.get_memory("m-other-user-secret")
        self.assertEqual("active", other_secret.validity_status)

        # CRITICAL ACCEPTANCE BAR: Within 1 turn after apply, recalling "香菜" MUST NOT repeat
        # old wrong preference OR stale summary, and MUST return the newly corrected fact!
        next_turn_recall = await self.service.tool_recall(ev, query="香菜", top_k=5)
        self.assertTrue(next_turn_recall["ok"])
        recalled_ids = [m["id"] for m in next_turn_recall["memories"]]
        recalled_texts = [m["content"] for m in next_turn_recall["memories"]]
        self.assertNotIn("m-pref-coriander", recalled_ids)
        self.assertNotIn("m-sum-coriander", recalled_ids)
        self.assertNotIn("m-forget-embarrass", recalled_ids)
        self.assertTrue(any("不爱吃香菜" in text for text in recalled_texts), recalled_texts)

        # Bi-temporal history: past-window query for 5 days ago can still inspect superseded value!
        ctx_owner = await self.service.identity.resolve_event_context(ev)
        past_window = TimeIntent(
            active=True,
            start_at=_iso_utc(datetime.now(timezone.utc) - timedelta(days=6)),
            end_at=_iso_utc(datetime.now(timezone.utc) - timedelta(days=4)),
        )
        engine = await self.service._retrieval_engine(ctx_owner)
        hist_results, _ = await engine.search_with_diagnostics(
            "香菜", ctx_owner, top_k=5, time_intent=past_window
        )
        self.assertIn("m-pref-coriander", [item.memory.id for item in hist_results])

    async def test_fuzzy_correction_disabled_gate_and_tool_pruning(self) -> None:
        self.service.config.raw.setdefault("retrieval", {})["fuzzy_correction_enabled"] = False
        ev = _make_event()
        res = await self.service.tool_correct_memory(ev, mode="preview", instruction="改掉香菜")
        self.assertFalse(res["ok"])
        self.assertEqual("fuzzy_correction_disabled", res["code"])

        ctx = await self.service.identity.resolve_event_context(ev)
        req = SimpleNamespace(
            func_tool=SimpleNamespace(
                tools=[
                    SimpleNamespace(name="memory_companion_recall"),
                    SimpleNamespace(name="memory_companion_correct"),
                ]
            )
        )
        self.service._prune_disallowed_scope_tools(req, ctx)
        self.assertNotIn("memory_companion_correct", [t.name for t in req.func_tool.tools])


if __name__ == "__main__":
    unittest.main()

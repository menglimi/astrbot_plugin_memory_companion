from __future__ import annotations

from contextlib import ExitStack
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import (
    ASSERTION_MEMORY_TYPE,
    assertion_is_promotable,
    assertion_is_short_term_visible,
    claim_is_personal_fact,
    normalize_assertion,
)
from astrbot_plugin_memory_companion.core.memory_lifecycle import evaluate_memory_lifecycle
from astrbot_plugin_memory_companion.core.memory_tier import (
    TIER_IMPORTANT,
    TIER_IMPRINT,
    TIER_NORMAL,
    apply_tier_to_record,
    classify_tier,
)
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.portrait import (
    cross_scene_whitelisted_fact,
    escalate_memory_sensitivity,
    escalate_portrait_sensitivity,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer


class _StaticProvider:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0
        self.last_prompt = ""

    async def text_chat(self, **kwargs):
        self.calls += 1
        self.last_prompt = str(kwargs.get("prompt") or "")
        return SimpleNamespace(
            completion_text=json.dumps(self.payload, ensure_ascii=False)
        )


def _base_config() -> dict:
    return {
        "startup": {"background_grace_seconds": 60},
        "memory_summary": {
            "min_events": 1,
            "trigger_event_count": 1,
            "max_events_per_summary": 20,
            "max_retries": 2,
            "retry_backoff_seconds": 0,
            "max_calls_per_session_hour": 60,
        },
        "memory_capture": {
            "enabled": True,
            "capture_user_messages": True,
            "extract_stable_facts": True,
            "proposal_mode": "hybrid",
            "hybrid_demote_regex_to_candidate": True,
        },
        "retrieval": {"embedding_enabled": False},
        "source_semantic": {"enabled": False},
    }


class P01EpistemicStanceTests(unittest.TestCase):
    def test_non_direct_fact_stances_refused_for_promotion_and_short_term(self) -> None:
        for stance in (
            "joke_or_sarcasm",
            "roleplay",
            "hypothetical",
            "third_party_report",
            "fleeting_mood",
        ):
            with self.subTest(stance=stance):
                assertion = normalize_assertion(
                    {
                        "subject": "u1",
                        "predicate": "occupation",
                        "value": "我是亿万富翁兼太空海盗",
                        "polarity": "positive",
                        "durability": "stable",
                        "epistemic_stance": stance,
                        "about_who": "speaker_self",
                        "refs": ["e1"],
                    }
                )
                self.assertEqual(stance, assertion["epistemic_stance"])
                self.assertFalse(
                    assertion_is_promotable(assertion, ["我是亿万富翁兼太空海盗"])
                )
                situational = {**assertion, "durability": "situational", "dimension": "habit"}
                self.assertFalse(
                    assertion_is_short_term_visible(situational, ["我是亿万富翁兼太空海盗"])
                )

    def test_direct_fact_allows_legitimate_domain_nouns_killed_by_legacy_markers(self) -> None:
        cases = [
            ("occupation", "工作是写游戏剧本的", "我工作是写游戏剧本的"),
            ("habit", "业余喜欢画原创人设图", "我业余喜欢画原创人设图"),
            ("habit", "习惯每天早上提前做好计划", "我习惯每天早上提前做好计划"),
        ]
        for pred, val, msg in cases:
            with self.subTest(val=val):
                # Without epistemic_stance, legacy substring markers reject these.
                legacy = normalize_assertion(
                    {
                        "subject": "u1",
                        "predicate": pred,
                        "value": val,
                        "polarity": "positive",
                        "durability": "stable",
                        "refs": ["e1"],
                    }
                )
                self.assertFalse(assertion_is_promotable(legacy, [msg]))
                # With LLM direct_fact, they pass while structural guards stay active.
                direct = normalize_assertion(
                    {
                        "subject": "u1",
                        "predicate": pred,
                        "value": val,
                        "polarity": "positive",
                        "durability": "stable",
                        "epistemic_stance": "direct_fact",
                        "about_who": "speaker_self",
                        "refs": ["e1"],
                    }
                )
                self.assertTrue(assertion_is_promotable(direct, [msg]))

    def test_hard_structural_guardrails_still_override_false_direct_fact(self) -> None:
        rp_assertion = normalize_assertion(
            {
                "subject": "u1",
                "predicate": "occupation",
                "value": "刺客代号十七",
                "polarity": "positive",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "refs": ["e1"],
            }
        )
        self.assertFalse(
            assertion_is_promotable(rp_assertion, ["（角色扮演）我是刺客代号十七"])
        )
        self.assertFalse(
            assertion_is_promotable(rp_assertion, ["RP: 我是刺客代号十七"])
        )
        self.assertFalse(
            assertion_is_promotable(
                rp_assertion, ["我是刺客代号十七"], has_forward=True
            )
        )
        reported = normalize_assertion(
            {
                "subject": "u1",
                "predicate": "dislike",
                "value": "最讨厌香菜",
                "polarity": "negative",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "refs": ["e1"],
            }
        )
        self.assertFalse(
            assertion_is_promotable(reported, ["他说他最讨厌香菜"])
        )
        third_party = normalize_assertion(
            {
                "subject": "u1",
                "predicate": "dietary_restriction",
                "value": "乳糖不耐受不能喝牛奶",
                "polarity": "negative",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "third_party",
                "refs": ["e1"],
            }
        )
        ok, reason = claim_is_personal_fact(
            "u1",
            third_party["value"],
            ["我室友乳糖不耐受不能喝牛奶"],
            epistemic_stance="direct_fact",
            about_who="third_party",
        )
        self.assertFalse(ok)
        self.assertEqual("third_party_about", reason)


class P03MemoryTierGuardrailTests(unittest.TestCase):
    def test_llm_normal_stops_pet_bath_false_imprint(self) -> None:
        text = "我家猫在床上舔毛，把被子都舔湿了。"
        # Legacy keyword fallback would falsely pin this.
        self.assertEqual(
            TIER_IMPRINT,
            classify_tier(text, memory_type="conversation_summary"),
        )
        # LLM piggyback tier=normal overrides noisy substring matching.
        self.assertEqual(
            TIER_NORMAL,
            classify_tier(
                text,
                memory_type="conversation_summary",
                metadata={"llm_memory_tier": "normal", "summary_quality": "normal"},
                scope="private",
                confidence=0.8,
            ),
        )

    def test_llm_imprint_promotes_genuine_milestone_with_guardrails(self) -> None:
        milestone = "昨晚通宵陪我改完毕业论文，今天终于顺利通过答辩。"
        self.assertEqual(
            TIER_NORMAL,
            classify_tier(milestone, memory_type="conversation_summary"),
        )
        # Private high-confidence normal summary -> imprint/pinned.
        record = MemoryRecord(
            memory_type="conversation_summary",
            scope="private",
            content=milestone,
            confidence=0.82,
            metadata={
                "llm_memory_tier": "imprint",
                "summary_quality": "normal",
                "evidence_gate_passed": True,
            },
        )
        tier = apply_tier_to_record(record)
        self.assertEqual(TIER_IMPRINT, tier)
        self.assertEqual("pinned", record.durability)

        # Group summary capped at important even when LLM says imprint.
        group_record = MemoryRecord(
            memory_type="conversation_summary",
            scope="group",
            content=milestone,
            confidence=0.9,
            metadata={
                "llm_memory_tier": "imprint",
                "summary_quality": "normal",
                "evidence_gate_passed": True,
            },
        )
        self.assertEqual(TIER_IMPORTANT, apply_tier_to_record(group_record))
        self.assertEqual("durable", group_record.durability)

        # Low confidence or degraded candidate cannot auto-imprint.
        low_conf = MemoryRecord(
            memory_type="conversation_summary",
            scope="private",
            content=milestone,
            confidence=0.5,
            metadata={
                "llm_memory_tier": "imprint",
                "summary_quality": "normal",
                "evidence_gate_passed": True,
            },
        )
        self.assertEqual(TIER_IMPORTANT, apply_tier_to_record(low_conf))

        degraded = MemoryRecord(
            memory_type="conversation_summary",
            scope="private",
            content=milestone,
            confidence=0.8,
            durability="short",
            metadata={
                "llm_memory_tier": "imprint",
                "summary_quality": "evidence_candidate",
                "evidence_gate_passed": False,
            },
        )
        self.assertEqual(TIER_NORMAL, apply_tier_to_record(degraded))
        self.assertEqual("short", degraded.durability)

    def test_failed_and_degraded_candidates_never_elevated_by_llm_tier(self) -> None:
        from astrbot_plugin_memory_companion.core.memory_tier import is_protected_from_retention

        cases = [
            # T1: group + evidence_gate_passed=False + llm_memory_tier="imprint"
            ("group", "imprint", {"evidence_gate_passed": False, "summary_quality": "low"}),
            # T2: private/group + evidence_gate_passed=False + llm_memory_tier="important"
            ("private", "important", {"evidence_gate_passed": False, "summary_quality": "low"}),
            ("group", "important", {"evidence_gate_passed": False, "summary_quality": "low"}),
            # T3 & T4: degraded_summary candidate + llm_memory_tier="imprint"|"important"
            ("private", "imprint", {"degraded_summary": True}),
            ("group", "important", {"degraded_summary": True}),
        ]
        for scope, llm_tier, extra_meta in cases:
            with self.subTest(scope=scope, llm_tier=llm_tier, extra_meta=extra_meta):
                rec = MemoryRecord(
                    memory_type="conversation_summary",
                    scope=scope,
                    content="校验失败的降级候选摘要。",
                    confidence=0.9,
                    durability="short",
                    review_status="pending",
                    lifecycle="short_term_candidate",
                    metadata={"llm_memory_tier": llm_tier, **extra_meta},
                )
                self.assertEqual(TIER_NORMAL, apply_tier_to_record(rec))
                self.assertEqual("short", rec.durability)
                self.assertFalse(
                    is_protected_from_retention(
                        durability=rec.durability,
                        tags=rec.tags,
                        metadata=rec.metadata,
                    )
                )

    def test_manual_and_protected_tags_never_downgraded_by_llm_tier(self) -> None:
        protected = MemoryRecord(
            memory_type="conversation_summary",
            scope="private",
            content="普通的一句话。",
            tags=["manual"],
            metadata={"llm_memory_tier": "normal"},
        )
        self.assertEqual(TIER_IMPRINT, apply_tier_to_record(protected))
        self.assertEqual("pinned", protected.durability)

        manual_meta = MemoryRecord(
            memory_type="conversation_summary",
            scope="private",
            content="普通的一句话。",
            metadata={
                "memory_tier": "imprint",
                "memory_tier_manual": True,
                "llm_memory_tier": "normal",
            },
        )
        self.assertEqual(TIER_IMPRINT, apply_tier_to_record(manual_meta))


class P05SensitivityEscalationTests(unittest.TestCase):
    def test_monotonic_memory_and_portrait_escalation(self) -> None:
        # LLM upgrades clinical/financial disclosures missed by keyword list.
        self.assertEqual(
            "private",
            escalate_memory_sensitivity("private", "最近在做心理咨询，房贷压力大", scope="private"),
        )
        self.assertEqual(
            "restricted",
            escalate_memory_sensitivity("restricted", "这件事别再提了", scope="private"),
        )
        # LLM CANNOT downgrade hard redlines or deterministic sensitive tokens.
        self.assertEqual(
            "restricted",
            escalate_memory_sensitivity("internal", "他说有轻生念头", scope="private"),
        )
        self.assertEqual(
            "private",
            escalate_memory_sensitivity("internal", "我的病史记录在这里", scope="private"),
        )
        self.assertEqual(
            "high",
            escalate_portrait_sensitivity("low", "过敏病史"),
        )
        self.assertEqual(
            "high",
            escalate_portrait_sensitivity("high", "月薪两万五背房贷"),
        )

    def test_cross_scene_safe_respects_sensitivity_and_hard_guards(self) -> None:
        # Benign hobby blocked by legacy 24-word list now allowed when LLM confirms safe.
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢养猫和烘焙",
                sensitivity="low",
                source_scope="private",
            )
        )
        self.assertTrue(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢养猫和烘焙",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
            )
        )
        # LLM False tightens even allowlisted preference.
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢烤肉",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=False,
            )
        )
        # Hard private-domain tokens still denied even if LLM claims safe.
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢高月薪的工作",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
            )
        )
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary="喜欢养猫",
                sensitivity="high",
                source_scope="private",
                llm_cross_scene_safe=True,
            )
        )


class P0EndToEndPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_hybrid_demotes_regex_writes_while_remember_stays_instant(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None
            service._schedule_source_semantic_maintenance = lambda *args: None
            service._schedule_session_summary = lambda *args, **kwargs: None

            for idx, text in enumerate(("我是一个大冤种", "明天一定早睡")):
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u100",
                    scope="private",
                    platform="qq",
                    user_id="u100",
                    user_name="小陈",
                    bot_id="b1",
                    message_id=f"m-{idx}",
                    message_text=text,
                )
                await service._capture_async(ctx, None, None, None)

            rows = service.store._conn.execute(
                "SELECT memory_type, lifecycle, review_status, durability, content, metadata "
                "FROM memories WHERE subject_id='u100'"
            ).fetchall()
            self.assertGreaterEqual(len(rows), 2)
            for row in rows:
                self.assertNotEqual("stable_memory", row["lifecycle"])
                self.assertEqual("pending", row["review_status"])
                self.assertEqual("short", row["durability"])
                meta = json.loads(row["metadata"])
                self.assertTrue(meta.get("hybrid_regex_demoted"))

            # Explicit remember tool remains immediate stable_memory.
            from types import SimpleNamespace
            from unittest.mock import AsyncMock

            ctx_remember = SessionContext(
                session_id="qq:FriendMessage:u100",
                scope="private",
                platform="qq",
                user_id="u100",
                user_name="小陈",
                bot_id="b1",
                message_id="m-rem",
                message_text="请记住我每周三晚上打羽毛球",
            )
            service.identity = SimpleNamespace(
                resolve_event_context=AsyncMock(return_value=ctx_remember)
            )
            rem = await service.tool_remember(
                ctx_remember,
                "小陈每周三晚上打羽毛球",
                note_type="memory",
            )
            self.assertTrue(rem["ok"], rem)
            stored_rem = await service.store.get_memory(rem["memory_id"])
            self.assertIsNotNone(stored_rem)
            self.assertEqual("stable_memory", stored_rem.lifecycle)
            self.assertEqual("auto", stored_rem.review_status)

    async def test_group_assertion_sender_name_bugfix_and_participant_ids_and_kg_subject_ids(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            group_ctx = SessionContext(
                session_id="qq:GroupMessage:g200",
                scope="group",
                platform="qq",
                user_id="u202",
                user_name="小林",
                group_id="g200",
                group_name="测试群",
                bot_id="b1",
                subject_person_id="person_u202",
                identity_assurance="verified",
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=group_ctx.session_id,
                scope="group",
                subject_id="u201",
                object_id="g200",
                content="我花生过敏，一点花生都不能吃",
                metadata={"sender_name": "阿哲"},
                occurred_at="2026-10-03T20:01:00+08:00",
            )
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=group_ctx.session_id,
                scope="group",
                subject_id="u202",
                object_id="g200",
                content="哈哈我其实是个大冤种，顺便说下我明天去爬山",
                metadata={"sender_name": "小林"},
                occurred_at="2026-10-03T20:02:00+08:00",
            )
            provider = _StaticProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-10-03 晚上在群里，阿哲提到自己花生过敏不能吃花生，小林开玩笑并提到2026-10-04去爬山。",
                    "canonical_summary": "阿哲说明花生过敏；小林计划次日爬山。",
                    "summary_refs": [e1, e2],
                    "topics": ["饮食", "出游"],
                    "participants": ["阿哲", "小林"],
                    "key_facts": [
                        {
                            "fact": "阿哲花生过敏，一点花生都不能吃",
                            "subject_ids": ["u201", "hallucinated_id"],
                            "refs": [e1],
                            "evidence": [{"ref": e1, "quote": "花生过敏，一点花生都不能吃"}],
                        }
                    ],
                    "assertions": [
                        # Uses nickname "阿哲" (previously silently dropped because timeline has no subject_name column!)
                        {
                            "subject": "阿哲",
                            "predicate": "dietary_restriction",
                            "value": "花生过敏，不能吃花生",
                            "polarity": "negative",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "sensitivity": "low",
                            "refs": [e1],
                        },
                        # Joke must NOT become stable assertion!
                        {
                            "subject": "u202",
                            "predicate": "occupation",
                            "value": "是个大冤种",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "joke_or_sarcasm",
                            "about_who": "speaker_self",
                            "refs": [e2],
                        },
                    ],
                    "associations": [],
                    "routine_check_notes": [],
                    "bot_self_facts": [],
                    "self_experience": "",
                    "sentiment": "neutral",
                    "emotional_polarity": "neutral",
                    "unresolved_hurt": False,
                    "memory_tier": "imprint",  # Must be capped <= important in group!
                    "tier_reason": "测试群聊封顶",
                    "sensitivity": "internal",
                    "importance": 0.65,
                }
            )

            async def _attempts(*_args, **_kwargs):
                return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

            service._summary_provider_attempts = _attempts
            summary_id = await service.maybe_summarize_session(group_ctx)
            self.assertTrue(summary_id)

            summary_mem = await service.store.get_memory(summary_id)
            self.assertIsNotNone(summary_mem)
            # Group summary cannot auto-imprint.
            self.assertEqual("durable", summary_mem.durability)
            self.assertEqual(TIER_IMPORTANT, summary_mem.metadata.get("memory_tier"))
            # Deterministic participant_user_ids populates stable group speaker attribution.
            self.assertEqual(["u201", "u202"], summary_mem.metadata.get("participant_user_ids"))

            # Verify nickname-resolved assertion for u201 landed as stable_memory, while joke stayed candidate!
            # Also verify triggering speaker u202's subject_person_id did NOT leak onto u201's assertion row!
            assertion_rows = service.store._conn.execute(
                "SELECT subject_id, content, lifecycle, review_status, subject_person_id, identity_assurance "
                "FROM memories WHERE memory_type=?",
                (ASSERTION_MEMORY_TYPE,),
            ).fetchall()
            by_subject = {row["subject_id"]: row for row in assertion_rows}
            self.assertIn("u201", by_subject)
            self.assertEqual("stable_memory", by_subject["u201"]["lifecycle"])
            self.assertEqual("auto", by_subject["u201"]["review_status"])
            self.assertIn("花生过敏", by_subject["u201"]["content"])
            self.assertEqual("", by_subject["u201"]["subject_person_id"])
            self.assertEqual("", by_subject["u201"]["identity_assurance"])
            if "u202" in by_subject:
                self.assertNotEqual("stable_memory", by_subject["u202"]["lifecycle"])
                self.assertEqual("pending", by_subject["u202"]["review_status"])

            # Verify key_facts[].subject_ids dropped hallucinated_id and created exact KG person edge.
            traced = summary_mem.metadata.get("key_facts_with_refs") or []
            self.assertEqual(["u201"], traced[0].get("subject_ids"))
            kg_edges = service.store._conn.execute(
                "SELECT n.label, e.relation_type FROM knowledge_edges e "
                "JOIN knowledge_nodes n ON n.id = e.source_node_id "
                "WHERE e.relation_type = 'mentioned_fact'"
            ).fetchall()
            self.assertTrue(any(row["label"] == "u201" for row in kg_edges))

    async def test_private_summary_restricted_sensitivity_and_portrait_assertion_sync(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            priv_ctx = SessionContext(
                session_id="qq:FriendMessage:u301",
                scope="private",
                platform="qq",
                user_id="u301",
                user_name="小周",
                bot_id="b1",
            )
            await service.store.upsert_identity(
                platform="qq",
                entity=EntityRef(kind="user", id="u301", name="小周"),
                aliases=[],
                profile={"relation_label": "朋友", "relation_address": "小周", "relation_source": "user"},
                confidence=0.9,
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u301",
                object_id="b1",
                content="我业余很喜欢养猫和手工烘焙",
                metadata={"sender_name": "小周"},
                occurred_at="2026-10-03T21:00:00+08:00",
            )
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u301",
                object_id="b1",
                content="其实我最近在做心理咨询，这件事千万别再主动提",
                metadata={"sender_name": "小周"},
                occurred_at="2026-10-03T21:01:00+08:00",
            )
            provider = _StaticProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-10-03 晚上小周分享了喜欢养猫和手工烘焙的爱好，并私下提到最近在做心理咨询且希望保密不要主动提起。",
                    "canonical_summary": "小周喜欢养猫和手工烘焙，近期在进行心理咨询且要求保密。",
                    "summary_refs": [e1, e2],
                    "topics": ["爱好", "近况"],
                    "key_facts": [],
                    "assertions": [
                        {
                            "subject": "u301",
                            "predicate": "preference",
                            "value": "喜欢养猫和手工烘焙",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "sensitivity": "low",
                            "cross_scene_safe": True,
                            "refs": [e1],
                        },
                        {
                            "subject": "u301",
                            "predicate": "health",
                            "value": "近期在进行心理咨询",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "sensitivity": "high",
                            "cross_scene_safe": False,
                            "refs": [e2],
                        },
                    ],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "neutral",
                    "emotional_polarity": "neutral",
                    "unresolved_hurt": False,
                    "memory_tier": "important",
                    "tier_reason": "",
                    "sensitivity": "restricted",
                    "importance": 0.75,
                }
            )

            async def _attempts(*_args, **_kwargs):
                return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

            service._summary_provider_attempts = _attempts
            summary_id = await service.maybe_summarize_session(priv_ctx)
            self.assertTrue(summary_id)

            summary_mem = await service.store.get_memory(summary_id)
            self.assertEqual("restricted", summary_mem.sensitivity)
            lifecycle = evaluate_memory_lifecycle(summary_mem, priv_ctx)
            self.assertFalse(lifecycle.eligible)
            self.assertEqual("sensitivity=restricted", lifecycle.reason)

            # Verified assertions synced into portrait_facts with proper sensitivity & usable_scope!
            pf_rows = service.store._conn.execute(
                "SELECT dimension, claim_summary, sensitivity, usable_scope, producer_kind "
                "FROM portrait_facts"
            ).fetchall()
            by_dim = {row["dimension"]: row for row in pf_rows}
            self.assertIn("preference", by_dim)
            self.assertEqual("low", by_dim["preference"]["sensitivity"])
            self.assertEqual("self_low_global", by_dim["preference"]["usable_scope"])
            self.assertEqual("summary_assertion", by_dim["preference"]["producer_kind"])
            self.assertIn("health", by_dim)
            self.assertEqual("high", by_dim["health"]["sensitivity"])
            self.assertEqual("source_only", by_dim["health"]["usable_scope"])

    async def test_degraded_evidence_candidate_store_path_never_pins(self) -> None:
        from astrbot_plugin_memory_companion.core.memory_tier import is_protected_from_retention

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            priv_ctx = SessionContext(
                session_id="qq:FriendMessage:u302",
                scope="private",
                platform="qq",
                user_id="u302",
                user_name="小吴",
                bot_id="b1",
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u302",
                object_id="b1",
                content="今天稍微聊了点日常。",
                metadata={"sender_name": "小吴"},
            )
            rows = [{"id": e1, "event_type": "user_message", "subject_id": "u302", "content": "今天稍微聊了点日常。"}]
            batch_id = await service.store.create_summary_batch(priv_ctx.session_id, "private", rows)
            cand_id = await service._store_summary_evidence_candidate(
                priv_ctx,
                batch_id,
                rows,
                {"summary": "校验失败的降级候选摘要正文。", "memory_tier": "imprint", "sensitivity": "internal"},
                "validation_failed",
            )
            cand_mem = await service.store.get_memory(cand_id)
            self.assertIsNotNone(cand_mem)
            self.assertEqual(TIER_NORMAL, cand_mem.metadata.get("memory_tier"))
            self.assertEqual("short", cand_mem.durability)
            self.assertIs(False, cand_mem.metadata.get("evidence_gate_passed"))
            self.assertEqual("degraded", cand_mem.metadata.get("summary_quality"))
            self.assertFalse(
                is_protected_from_retention(
                    durability=cand_mem.durability,
                    tags=cand_mem.tags,
                    metadata=cand_mem.metadata,
                )
            )


if __name__ == "__main__":
    unittest.main()

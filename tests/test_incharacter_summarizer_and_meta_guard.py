"""Regression tests for diegetic in-character summarizer, top-level
summary epistemic stance, independent zero-lexicon narrative-frame gate, and
Health Clinic Probe 6 (Semantic Prototype Delta).
"""

from __future__ import annotations

import ast
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.health_clinic import (
    HEALTH_CLINIC_PROBES,
    META_OOC_PROTOTYPE_ANCHORS,
    META_OOC_PROTOTYPE_METADATA_KEY,
    PROBE_EMPTY_TEXT_FTS_DRIFT,
    PROBE_META_NARRATIVE_POLLUTION,
    _apply_meta_narrative_pollution_sync,
    apply_health_clinic_fix,
    prepare_meta_narrative_probe_vectors,
    preview_health_clinic_fix,
    run_health_clinic_scan,
    warm_meta_ooc_prototype,
)
from astrbot_plugin_memory_companion.core.models import (
    SessionContext,
    json_dumps,
    json_loads,
    utc_now,
)
from astrbot_plugin_memory_companion.core.prompt_overrides import (
    DEFAULT_SUMMARY_SYSTEM_PROMPT,
    DEFAULT_SUMMARY_USER_GUIDANCE,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    _pack_embedding_vector,
)
from astrbot_plugin_memory_companion.core.structured_schemas import (
    get_summarizer_schema,
    normalize_schema_for_gemini,
    to_anthropic_tool_definition,
    validate_openai_strict_schema,
)
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from astrbot_plugin_memory_companion.core.write_gates import (
    MemoryWriteGates,
    NARRATIVE_FRAME_CHOICES,
)


def _sample_rows() -> list[dict[str, str]]:
    return [
        {
            "id": "evt_1",
            "scope": "private",
            "event_type": "user_message",
            "subject_id": "u_lin",
            "subject_name": "阿林",
            "occurred_at": "2026-04-12T20:10:00+08:00",
            "content": "今晚下着小雨，我给你煮了一碗桂花酒酿圆子，趁热吃呀。",
            "metadata": "{}",
        },
        {
            "id": "evt_2",
            "scope": "private",
            "event_type": "bot_response",
            "subject_id": "self",
            "subject_name": "小汐",
            "occurred_at": "2026-04-12T20:11:00+08:00",
            "content": "好香呀！我先把伞收好，这就过来坐下陪你一起喝。",
            "metadata": "{}",
        },
    ]


class _FakeFastDecisionProvider:
    """Mimics AstrBot's fast local SystemOneDecisionProvider / Laya JEV facade."""

    provider_id = "laya_jev_local"

    def __init__(self, responses: list[dict] | None = None, *, raise_exc: Exception | None = None):
        self.responses = list(responses or [])
        self.raise_exc = raise_exc
        self.calls: list[tuple[dict, dict]] = []

    async def ask(self, questions: dict, state: dict) -> dict:
        self.calls.append((questions, state))
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.responses:
            return self.responses.pop(0)
        return {"summary_narrative_frame": {"choice": "diegetic", "confidence": 0.92}}


class OpenAIDecisionProvider:
    """Test double whose class name matches AstrBot's paid OpenAIDecisionProvider."""

    provider_id = "paid_openai_decision"

    def __init__(self) -> None:
        self.called = False

    async def ask(self, questions: dict, state: dict) -> dict:
        self.called = True
        return {"summary_narrative_frame": {"choice": "meta_ooc", "confidence": 0.99}}


class _SequencedSummaryProvider:
    """Returns canned JSON payloads sequentially across summary + repair rounds."""

    def __init__(self, payloads: list[dict]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict] = []

    async def text_chat(self, prompt: str = "", system_prompt: str = "", **kwargs):
        self.calls.append({"prompt": prompt, "system_prompt": system_prompt, "kwargs": kwargs})
        body = self.payloads.pop(0) if self.payloads else {}
        return SimpleNamespace(completion_text=json_dumps(body))


class DiegeticPromptAndSchemaTests(unittest.TestCase):
    def test_prompts_establish_in_character_framing_without_white_bear_triggers(self) -> None:
        self.assertIn("第一人称", DEFAULT_SUMMARY_SYSTEM_PROMPT)
        self.assertIn("生活回忆", DEFAULT_SUMMARY_SYSTEM_PROMPT)
        self.assertIn("亲历者第一人称", DEFAULT_SUMMARY_USER_GUIDANCE)
        for text in (DEFAULT_SUMMARY_SYSTEM_PROMPT, DEFAULT_SUMMARY_USER_GUIDANCE):
            self.assertNotIn("角色扮演", text)
            self.assertNotIn("第四面墙", text)
            self.assertNotIn("元叙事", text)
            self.assertNotIn("局外", text)
            self.assertNotIn("旁观者", text)
            self.assertNotIn("共同世界", text)

        summarizer = MemorySummarizer()
        for is_group in (False, True):
            prefix = summarizer.static_prompt_prefix(
                is_group=is_group,
                has_injected_memories=False,
            )
            self.assertNotIn("角色扮演", prefix)
            self.assertNotIn("第四面墙", prefix)
            self.assertNotIn("元叙事", prefix)
            self.assertNotIn("元评论", prefix)
            self.assertNotIn("局外", prefix)
            self.assertNotIn("旁观者", prefix)
            self.assertNotIn("共同世界", prefix)
            self.assertIn("summary_epistemic_stance", prefix)
            # Enum key "roleplay" stays intact for backward schema compatibility,
            # reframed explicitly as temporary playful skit / quoting lines.
            self.assertIn("roleplay（双方明确临时起意演小剧场", prefix)
            self.assertIn("亲历者第一人称", prefix)

    def test_summarizer_schema_exposes_top_level_summary_epistemic_stance(self) -> None:
        for is_group in (False, True):
            for has_fb in (False, True):
                for include_wa in (False, True):
                    schema = get_summarizer_schema(
                        is_group,
                        has_fb,
                        include_weight_adjustment=include_wa,
                    )
                    self.assertIn("summary_epistemic_stance", schema["properties"])
                    self.assertIn("summary_epistemic_stance", schema["required"])
                    self.assertEqual(
                        [
                            "direct_fact",
                            "joke_or_sarcasm",
                            "roleplay",
                            "hypothetical",
                            "third_party_report",
                            "fleeting_mood",
                        ],
                        schema["properties"]["summary_epistemic_stance"]["enum"],
                    )
                    self.assertEqual([], validate_openai_strict_schema(schema))
                    gemini = normalize_schema_for_gemini(schema)
                    self.assertIn("summary_epistemic_stance", gemini["properties"])
                    anthropic = to_anthropic_tool_definition("emit_json", schema)
                    self.assertIn(
                        "summary_epistemic_stance",
                        anthropic["input_schema"]["properties"],
                    )

    def test_top_level_summary_epistemic_stance_preserved_when_assertions_empty(self) -> None:
        summarizer = MemorySummarizer()
        rows = _sample_rows()

        # Explicit top-level stance works even when assertions == [].
        normalized_rp = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-04-12 晚上，阿林给我煮了桂花酒酿圆子，我们聊着小剧场台词。",
                "summary_epistemic_stance": "roleplay",
                "summary_refs": ["evt_1", "evt_2"],
                "assertions": [],
            },
            rows,
        )
        self.assertEqual([], normalized_rp["assertions"])
        self.assertEqual("roleplay", normalized_rp["summary_epistemic_stance"])
        self.assertTrue(normalized_rp["_summary_epistemic_stance_explicit"])

        # Legacy payload omitting summary_epistemic_stance defaults safely to direct_fact.
        normalized_default = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-04-12 晚上，阿林给我煮了一碗桂花酒酿圆子，我收好伞陪阿林一起喝。",
                "summary_refs": ["evt_1", "evt_2"],
                "assertions": [],
            },
            rows,
        )
        self.assertEqual("direct_fact", normalized_default["summary_epistemic_stance"])
        self.assertFalse(normalized_default["_summary_epistemic_stance_explicit"])

        # no_memory keeps empty summary_epistemic_stance when omitted.
        normalized_nomem = summarizer._normalize_payload(
            {
                "outcome": "no_memory",
                "no_memory_reason": "简短寒暄无新增信息",
                "summary_refs": ["evt_1", "evt_2"],
                "assertions": [],
            },
            rows,
        )
        self.assertEqual("", normalized_nomem["summary_epistemic_stance"])


class NarrativeFrameWriteGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_judge_summary_narrative_frame_choices_and_fail_open(self) -> None:
        gates = MemoryWriteGates()
        self.assertEqual(("diegetic", "meta_ooc", "user_discussed_meta"), NARRATIVE_FRAME_CHOICES)

        # 1. meta_ooc triggers repair.
        fast = _FakeFastDecisionProvider(
            [
                {"summary_narrative_frame": {"choice": "meta_ooc", "confidence": 0.91}},
                {"summary_narrative_frame": {"choice": "diegetic", "confidence": 0.95}},
                {"summary_narrative_frame": {"choice": "user_discussed_meta", "confidence": 0.89}},
                {"summary_narrative_frame": {"choice": "meta_ooc", "confidence": 0.42}},
            ]
        )
        ctx = SimpleNamespace(decision=fast)

        d_ooc = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="双方在虚构场景里按设定演绎了煮圆子互动。",
            transcript_excerpt="阿林: 今晚给你煮了桂花酒酿圆子\n小汐: 好香呀我马上过来",
        )
        self.assertEqual("meta_ooc", d_ooc.frame)
        self.assertTrue(d_ooc.needs_repair)
        self.assertEqual("jev", d_ooc.source)

        # 2. diegetic passes cleanly.
        d_ok = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="2026-04-12 晚上，阿林给我煮了桂花酒酿圆子，我收好伞陪阿林一起喝。",
            transcript_excerpt="阿林: 今晚给你煮了桂花酒酿圆子\n小汐: 好香呀我马上过来",
        )
        self.assertEqual("diegetic", d_ok.frame)
        self.assertFalse(d_ok.needs_repair)
        self.assertEqual("jev", d_ok.source)

        # 3. user_discussed_meta does not false-positive.
        d_user_meta = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="阿林主动聊起自己写交互剧本时如何设计叙事世界观。",
            transcript_excerpt="阿林: 我最近在写一个互动故事的设定文档，纠结世界观怎么收口",
        )
        self.assertEqual("user_discussed_meta", d_user_meta.frame)
        self.assertFalse(d_user_meta.needs_repair)
        self.assertEqual("jev", d_user_meta.source)

        # 4. Low confidence fails open.
        d_low = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="某段模糊摘要",
            transcript_excerpt="阿林: 晚安",
        )
        self.assertFalse(d_low.needs_repair)
        self.assertEqual("fallback", d_low.source)
        self.assertEqual("below_confidence_threshold", d_low.reason)

        # 5. rules_only never invokes decision provider.
        prev_calls = len(fast.calls)
        d_rules = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="rules_only",
            summary="任何摘要",
            transcript_excerpt="阿林: 你好",
        )
        self.assertFalse(d_rules.needs_repair)
        self.assertEqual("rules_only", d_rules.source)
        self.assertEqual(prev_calls, len(fast.calls))

        # 6. Without Laya (rules_only or unavailable), explicit self-reported
        # out_of_character_meta safely triggers repair/downgrade closed loop,
        # while roleplay / direct_fact never false-positive.
        d_self_meta = await gates.judge_summary_narrative_frame(
            context=SimpleNamespace(decision=None),
            engine="rules_only",
            summary="双方按设定进行了煮圆子对话。",
            transcript_excerpt="阿林: 今晚给你煮了桂花酒酿圆子",
            summary_epistemic_stance="out_of_character_meta",
        )
        self.assertEqual("meta_ooc", d_self_meta.frame)
        self.assertTrue(d_self_meta.needs_repair)
        self.assertEqual("self_stance", d_self_meta.source)

        d_roleplay_no_laya = await gates.judge_summary_narrative_frame(
            context=SimpleNamespace(decision=None),
            engine="auto_jev",
            summary="2026-04-12 晚上阿林和我笑着对了一段小剧场台词。",
            transcript_excerpt="阿林: 来对一段台词吧",
            summary_epistemic_stance="roleplay",
        )
        self.assertEqual("diegetic", d_roleplay_no_laya.frame)
        self.assertFalse(d_roleplay_no_laya.needs_repair)

    async def test_never_calls_paid_openai_decision_provider(self) -> None:
        gates = MemoryWriteGates()
        paid = OpenAIDecisionProvider()
        ctx = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=paid,
                decision_provider_insts=[paid],
            )
        )
        decision = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="某段摘要",
            transcript_excerpt="阿林: 今晚一起吃饭",
        )
        self.assertFalse(paid.called)
        self.assertFalse(decision.needs_repair)
        self.assertEqual("fallback", decision.source)
        self.assertEqual("decision_provider_unavailable", decision.reason)


class SummaryPipelineNarrativeGuardIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.config = {
            "startup": {"background_grace_seconds": 60},
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 1,
                "max_events_per_summary": 20,
                "max_retries": 3,
                "retry_backoff_seconds": 0,
                "max_calls_per_session_hour": 30,
                "request_max_retries": 1,
                "enable_style_repair": False,
            },
            "memory_capture": {
                "write_gate_engine": "auto_jev",
            },
            "retrieval": {
                "embedding_enabled": False,
            },
        }
        self.ctx_obj = SimpleNamespace(decision=None)
        self.service = MemoryCompanionService(
            context=self.ctx_obj,
            config=self.config,
            data_dir=self.data_dir,
            plugin_root=ROOT,
        )
        self.addCleanup(self.service.close)
        self.service._schedule_memory_embedding = lambda *args: None

    async def _seed_session_and_batch(
        self,
        session_id: str,
        *,
        user_content: str = "今晚下着小雨，我给你煮了一碗桂花酒酿圆子，趁热吃呀。",
    ) -> tuple[SessionContext, list[str]]:
        ctx = SessionContext(
            session_id=session_id,
            platform="onebot_qq",
            scope="private",
            user_id="u_lin",
            user_name="阿林",
            bot_id="bot_1",
            persona_id="xiaoxi",
        )
        id1 = await self.service.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope=ctx.scope,
            subject_id=ctx.user_id,
            object_id="self",
            content=user_content,
            occurred_at="2026-04-12T20:10:00+08:00",
            metadata={
                "platform": ctx.platform,
                "owner_bot_id": ctx.bot_id,
                "persona_id": ctx.persona_id,
                "sender_name": ctx.user_name,
            },
        )
        id2 = await self.service.store.add_timeline_event(
            event_type="bot_response",
            session_id=ctx.session_id,
            scope=ctx.scope,
            subject_id="self",
            object_id=ctx.user_id,
            content="好香呀！我先把伞收好，这就过来坐下陪你一起喝。",
            occurred_at="2026-04-12T20:11:00+08:00",
            metadata={
                "platform": ctx.platform,
                "owner_bot_id": ctx.bot_id,
                "persona_id": ctx.persona_id,
                "sender_name": "小汐",
            },
        )
        return ctx, [id1, id2]

    async def test_meta_ooc_summary_with_empty_assertions_repairs_to_diegetic_memory(self) -> None:
        ctx, ids = await self._seed_session_and_batch("onebot_qq:FriendMessage:narrative_repair")

        provider = _SequencedSummaryProvider(
            [
                {
                    "outcome": "memory",
                    "summary": "2026-04-12 晚上，在虚构陪伴设定下，阿林与我进行了一段煮桂花酒酿圆子的情景互动。",
                    "summary_epistemic_stance": "roleplay",
                    "canonical_summary": "2026-04-12 晚上阿林煮桂花酒酿圆子互动。",
                    "summary_refs": ids,
                    "topics": ["饮食"],
                    "key_facts": [],
                    "assertions": [],
                    "importance": 0.72,
                },
                {
                    "outcome": "memory",
                    "summary": "2026-04-12 晚上外头下着小雨，阿林给我煮了一碗桂花酒酿圆子，我收好伞坐下陪阿林一起趁热喝。",
                    "summary_epistemic_stance": "direct_fact",
                    "canonical_summary": "2026-04-12 晚上雨天，阿林煮了桂花酒酿圆子一起吃。",
                    "summary_refs": ids,
                    "topics": ["饮食", "雨夜"],
                    "key_facts": [],
                    "assertions": [],
                    "importance": 0.72,
                },
            ]
        )
        fast_gate = _FakeFastDecisionProvider(
            [
                {"summary_narrative_frame": {"choice": "meta_ooc", "confidence": 0.93}},
                {"summary_narrative_frame": {"choice": "diegetic", "confidence": 0.96}},
            ]
        )
        self.ctx_obj.decision = fast_gate

        async def _fake_attempts(_ctx):
            return [{"provider": provider, "provider_id": "test_llm", "source": "configured"}]

        with patch.object(self.service, "_summary_provider_attempts", side_effect=_fake_attempts):
            memory_id = await self.service.maybe_summarize_session(ctx, force=True)

        self.assertTrue(memory_id)
        self.assertEqual(2, len(provider.calls))
        self.assertEqual(2, len(fast_gate.calls))
        self.assertIn("亲身经历这段对话的陪伴者第一人称", provider.calls[1]["prompt"])
        self.assertNotIn("第四面墙", provider.calls[1]["prompt"])
        self.assertNotIn("元叙事", provider.calls[1]["prompt"])
        self.assertNotIn("局外", provider.calls[1]["prompt"])

        saved = await self.service.store.get_memory(memory_id)
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual("stable_memory", saved.lifecycle)
        self.assertEqual("auto", saved.review_status)
        self.assertIn("阿林给我煮了一碗桂花酒酿圆子", saved.content)
        meta = saved.metadata if isinstance(saved.metadata, dict) else json_loads(saved.metadata, {})
        self.assertEqual("direct_fact", meta.get("summary_epistemic_stance"))
        self.assertEqual("diegetic", meta.get("narrative_frame"))

    async def test_stubborn_meta_ooc_summary_downgrades_to_candidate_never_stable(self) -> None:
        ctx, ids = await self._seed_session_and_batch("onebot_qq:FriendMessage:narrative_stubborn")

        ooc_payload = {
            "outcome": "memory",
            "summary": "2026-04-12 晚上，按照设定框架展开了阿林煮桂花酒酿圆子的虚构互动。",
            "summary_epistemic_stance": "roleplay",
            "canonical_summary": "2026-04-12 晚上阿林煮桂花酒酿圆子。",
            "summary_refs": ids,
            "topics": ["饮食"],
            "key_facts": [],
            "assertions": [],
            "importance": 0.70,
        }
        provider = _SequencedSummaryProvider([dict(ooc_payload), dict(ooc_payload)])
        fast_gate = _FakeFastDecisionProvider(
            [
                {"summary_narrative_frame": {"choice": "meta_ooc", "confidence": 0.94}},
                {"summary_narrative_frame": {"choice": "meta_ooc", "confidence": 0.91}},
            ]
        )
        self.ctx_obj.decision = fast_gate

        async def _fake_attempts(_ctx):
            return [{"provider": provider, "provider_id": "test_llm", "source": "configured"}]

        with patch.object(self.service, "_summary_provider_attempts", side_effect=_fake_attempts):
            memory_id = await self.service.maybe_summarize_session(ctx, force=True)

        self.assertTrue(memory_id)
        self.assertEqual(2, len(provider.calls))
        saved = await self.service.store.get_memory(memory_id)
        self.assertIsNotNone(saved)
        assert saved is not None
        # Unrepairable OOC draft must never pollute stable_memory.
        self.assertEqual("short_term_candidate", saved.lifecycle)
        self.assertEqual("pending", saved.review_status)
        meta = saved.metadata if isinstance(saved.metadata, dict) else json_loads(saved.metadata, {})
        self.assertEqual("roleplay", meta.get("summary_epistemic_stance"))
        self.assertEqual("meta_ooc", meta.get("narrative_frame"))

    async def test_user_discussed_meta_passes_in_single_call_without_repair(self) -> None:
        ctx, ids = await self._seed_session_and_batch(
            "onebot_qq:FriendMessage:narrative_user_meta",
            user_content="今晚下着小雨，我给你煮了一碗桂花酒酿圆子，顺带刚整理完我写的故事世界观设定。",
        )

        provider = _SequencedSummaryProvider(
            [
                {
                    "outcome": "memory",
                    "summary": "2026-04-12 晚上外头下着小雨，阿林给我煮了一碗桂花酒酿圆子，顺带提到刚整理完自己写的故事世界观设定，我收好伞坐下陪阿林一起喝。",
                    "summary_epistemic_stance": "direct_fact",
                    "canonical_summary": "2026-04-12 晚上阿林煮了桂花酒酿圆子并聊起整理完故事世界观设定。",
                    "summary_refs": ids,
                    "topics": ["饮食", "创作"],
                    "key_facts": [],
                    "assertions": [],
                    "importance": 0.70,
                }
            ]
        )
        fast_gate = _FakeFastDecisionProvider(
            [{"summary_narrative_frame": {"choice": "user_discussed_meta", "confidence": 0.90}}]
        )
        self.ctx_obj.decision = fast_gate

        async def _fake_attempts(_ctx):
            return [{"provider": provider, "provider_id": "test_llm", "source": "configured"}]

        with patch.object(self.service, "_summary_provider_attempts", side_effect=_fake_attempts):
            memory_id = await self.service.maybe_summarize_session(ctx, force=True)

        self.assertTrue(memory_id)
        self.assertEqual(1, len(provider.calls))
        saved = await self.service.store.get_memory(memory_id)
        assert saved is not None
        self.assertEqual("stable_memory", saved.lifecycle)
        meta = saved.metadata if isinstance(saved.metadata, dict) else json_loads(saved.metadata, {})
        self.assertEqual("user_discussed_meta", meta.get("narrative_frame"))

    async def test_no_laya_self_reported_out_of_character_meta_repairs_or_downgrades(self) -> None:
        # Laya completely disabled / unconfigured: decision=None & rules_only
        self.ctx_obj.decision = None
        self.service.config = ConfigView(
            {
                **self.config,
                "memory_capture": {"write_gate_engine": "rules_only"},
            }
        )

        # Case A: Round 1 self-reports out_of_character_meta -> repairs in Round 2 to direct_fact
        ctx_a, ids_a = await self._seed_session_and_batch(
            "onebot_qq:FriendMessage:no_laya_self_meta_repair"
        )
        provider_a = _SequencedSummaryProvider(
            [
                {
                    "outcome": "memory",
                    "summary": "2026-04-12 晚上，阿林与陪伴角色进行了煮桂花酒酿圆子的设定对话。",
                    "summary_epistemic_stance": "out_of_character_meta",
                    "canonical_summary": "2026-04-12 晚上阿林煮桂花酒酿圆子互动。",
                    "summary_refs": ids_a,
                    "topics": ["饮食"],
                    "key_facts": [],
                    "assertions": [],
                    "importance": 0.72,
                },
                {
                    "outcome": "memory",
                    "summary": "2026-04-12 晚上外头下着小雨，阿林给我煮了一碗桂花酒酿圆子，我收好伞坐下陪阿林一起趁热喝。",
                    "summary_epistemic_stance": "direct_fact",
                    "canonical_summary": "2026-04-12 晚上雨天，阿林煮了桂花酒酿圆子一起吃。",
                    "summary_refs": ids_a,
                    "topics": ["饮食", "雨夜"],
                    "key_facts": [],
                    "assertions": [],
                    "importance": 0.72,
                },
            ]
        )

        async def _attempts_a(_ctx):
            return [{"provider": provider_a, "provider_id": "test_llm", "source": "configured"}]

        with patch.object(self.service, "_summary_provider_attempts", side_effect=_attempts_a):
            mem_a = await self.service.maybe_summarize_session(ctx_a, force=True)

        self.assertTrue(mem_a)
        self.assertEqual(2, len(provider_a.calls))
        saved_a = await self.service.store.get_memory(mem_a)
        assert saved_a is not None
        self.assertEqual("stable_memory", saved_a.lifecycle)
        meta_a = saved_a.metadata if isinstance(saved_a.metadata, dict) else json_loads(saved_a.metadata, {})
        self.assertEqual("direct_fact", meta_a.get("summary_epistemic_stance"))

        # Case B: Stubborn out_of_character_meta without Laya safely downgrades to candidate
        ctx_b, ids_b = await self._seed_session_and_batch(
            "onebot_qq:FriendMessage:no_laya_self_meta_downgrade"
        )
        stubborn = {
            "outcome": "memory",
            "summary": "2026-04-12 晚上，阿林按虚构框架进行了煮桂花酒酿圆子的对话演绎。",
            "summary_epistemic_stance": "out_of_character_meta",
            "canonical_summary": "2026-04-12 晚上阿林煮桂花酒酿圆子。",
            "summary_refs": ids_b,
            "topics": ["饮食"],
            "key_facts": [],
            "assertions": [],
            "importance": 0.70,
        }
        provider_b = _SequencedSummaryProvider([dict(stubborn), dict(stubborn)])

        async def _attempts_b(_ctx):
            return [{"provider": provider_b, "provider_id": "test_llm", "source": "configured"}]

        with patch.object(self.service, "_summary_provider_attempts", side_effect=_attempts_b):
            mem_b = await self.service.maybe_summarize_session(ctx_b, force=True)

        self.assertTrue(mem_b)
        self.assertEqual(2, len(provider_b.calls))
        saved_b = await self.service.store.get_memory(mem_b)
        assert saved_b is not None
        self.assertEqual("short_term_candidate", saved_b.lifecycle)
        self.assertEqual("pending", saved_b.review_status)
        meta_b = saved_b.metadata if isinstance(saved_b.metadata, dict) else json_loads(saved_b.metadata, {})
        self.assertEqual("out_of_character_meta", meta_b.get("summary_epistemic_stance"))
        self.assertEqual("meta_ooc", meta_b.get("narrative_frame"))
        self.assertEqual("self_stance", meta_b.get("narrative_frame_guard", {}).get("source"))


class HealthClinicMetaNarrativeProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.db_path = self.data_dir / "memory_companion.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _service_stub(self) -> SimpleNamespace:
        store = self.store

        async def _create_backup(*, trigger: str = "manual", note: str = "", pinned: bool = False):
            created = store.create_managed_backup_sync(
                trigger=trigger,
                note=note,
                pinned=pinned,
                auto_prune=True,
            )
            created.pop("path", None)
            return created

        return SimpleNamespace(
            store=store,
            config=ConfigView({}),
            data_dir=self.data_dir,
            create_backup=_create_backup,
        )

    def _insert_summary_with_vector(
        self,
        memory_id: str,
        *,
        content: str,
        evidence: str,
        vector: list[float],
        provider_id: str = "local_bge",
    ) -> None:
        now = utc_now()
        with self.store._lock:
            conn = self.store._conn
            conn.execute(
                """
                INSERT INTO memories(
                    id, memory_type, subject_kind, subject_id, subject_name,
                    object_kind, object_id, object_name, scope, session_id,
                    platform, group_id, visibility, sayability, reality_level,
                    lifecycle, content, evidence, confidence, importance,
                    review_status, tags, metadata, created_at, updated_at,
                    owner_bot_id, validity_status
                ) VALUES (
                    ?, 'conversation_summary', 'user', 'u_lin', '阿林',
                    'bot', 'self', '小汐', 'private', 'onebot_qq:FriendMessage:u_lin',
                    'onebot_qq', '', 'private_pair', 'direct', 'llm_summary',
                    'stable_memory', ?, ?, 0.72, 0.70,
                    'auto', '["summary"]', '{}', ?, ?,
                    'bot_1', 'active'
                )
                """,
                (memory_id, content, evidence, now, now),
            )
            mrow = conn.execute(
                "SELECT rowid AS _fts_rowid, * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            conn.execute(
                "INSERT INTO memory_fts(rowid, search_text) VALUES (?, ?)",
                (int(mrow["_fts_rowid"]), self.store._memory_fts_text(mrow)),
            )
            conn.execute(
                """
                INSERT INTO memory_embeddings(
                    memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    provider_id,
                    f"hash_{memory_id}",
                    len(vector),
                    _pack_embedding_vector(vector),
                    now,
                    now,
                ),
            )
            conn.commit()

    async def test_semantic_prototype_delta_detects_pollution_without_false_positive_and_heals_idempotently(
        self,
    ) -> None:
        self.assertIn(PROBE_META_NARRATIVE_POLLUTION, HEALTH_CLINIC_PROBES)
        # Pure synthetic vector space:
        #   axis 0 = diegetic daily life
        #   axis 1 = out-of-character meta framing
        #   axis 2 = unrelated neutral topic
        # Note: text mapping is purely a synthetic test embedder simulating a
        # local dense vector model (no keyword scanning in production code!).
        anchor_map: dict[str, list[float]] = {
            **{text: [0.05, 0.99, 0.05, 0.0] for text in META_OOC_PROTOTYPE_ANCHORS},
            "ev_normal_rain": [0.98, 0.05, 0.10, 0.0],
            "ev_user_meta_topic": [0.10, 0.96, 0.15, 0.0],
            "ev_normal_dinner": [0.97, 0.04, 0.12, 0.0],
        }

        async def _fake_embedder(text: str) -> list[float]:
            if text in anchor_map:
                return anchor_map[text]
            # Diegetic anchors fall on axis 0
            return [0.98, 0.05, 0.05, 0.0]

        # 1. Polluted summary: high sim(summary, ooc) vs low sim(evidence, ooc) -> high delta!
        self._insert_summary_with_vector(
            "m_polluted",
            content="记录了一段偏离戏内视角的局外抽象摘要",
            evidence="ev_normal_rain",
            vector=[0.08, 0.98, 0.08, 0.0],
        )
        # 2. User legitimately discussed meta topic: BOTH summary and evidence are near axis 1 -> low delta -> NOT flagged!
        self._insert_summary_with_vector(
            "m_user_meta_legit",
            content="用户主动探讨了叙事世界观机制",
            evidence="ev_user_meta_topic",
            vector=[0.10, 0.97, 0.14, 0.0],
        )
        # 3. Normal daily companion summary: both near axis 0 -> NOT flagged!
        self._insert_summary_with_vector(
            "m_normal_life",
            content="阿林晚上煮了桂花酒酿圆子一起吃",
            evidence="ev_normal_dinner",
            vector=[0.98, 0.04, 0.10, 0.0],
        )

        # Warm prototype + candidate evidence vectors.
        proto = await warm_meta_ooc_prototype(
            self.store,
            embed_fn=_fake_embedder,
            provider_id="local_bge",
        )
        self.assertIsNotNone(proto)
        stored_meta = self.store._conn.execute(
            "SELECT value FROM schema_metadata WHERE key = ?",
            (META_OOC_PROTOTYPE_METADATA_KEY,),
        ).fetchone()
        self.assertIsNotNone(stored_meta)

        prep = await prepare_meta_narrative_probe_vectors(
            self.store,
            embed_fn=_fake_embedder,
            provider_id="local_bge",
        )
        self.assertTrue(prep["prototype_ready"])
        self.assertEqual(2, prep["evidence_embedded"])  # Only high-sim candidates (m_polluted, m_user_meta_legit)

        scan = await run_health_clinic_scan(self.store)
        probe_map = {p["probe_id"]: p for p in scan["probes"]}
        p6 = probe_map[PROBE_META_NARRATIVE_POLLUTION]
        self.assertFalse(p6["healthy"])
        self.assertEqual(1, p6["affected_count"])
        self.assertEqual(["m_polluted"], [item["memory_id"] for item in p6["sample_items"]])
        self.assertGreater(p6["sample_items"][0]["delta"], 0.5)

        # Dry-run preview must not mutate any rows.
        preview = await preview_health_clinic_fix(self.store, PROBE_META_NARRATIVE_POLLUTION)
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(1, preview["affected_count"])
        self.assertEqual("m_polluted", preview["affected_items"][0]["memory_id"])
        row_before = self.store._conn.execute(
            "SELECT lifecycle, validity_status FROM memories WHERE id = 'm_polluted'"
        ).fetchone()
        self.assertEqual("stable_memory", row_before["lifecycle"])

        # Apply repair with fail-closed cold backup.
        service = self._service_stub()
        repaired = await apply_health_clinic_fix(
            self.store, service, PROBE_META_NARRATIVE_POLLUTION
        )
        self.assertTrue(repaired["ok"])
        self.assertEqual(1, repaired["affected"])
        self.assertFalse(repaired["already_healthy"])
        self.assertIsNotNone(repaired["backup"])
        self.assertEqual(1, repaired["details"]["archived_count"])
        self.assertEqual(1, repaired["details"]["fts_removed"])

        # Polluted row is archived (content preserved losslessly), legit rows untouched.
        row_after = self.store._conn.execute(
            "SELECT lifecycle, validity_status, content, evidence, metadata FROM memories WHERE id = 'm_polluted'"
        ).fetchone()
        self.assertEqual("archived", row_after["lifecycle"])
        self.assertEqual("archived", row_after["validity_status"])
        self.assertIn("偏离戏内视角", row_after["content"])
        self.assertEqual("ev_normal_rain", row_after["evidence"])
        meta_after = json_loads(row_after["metadata"], {})
        self.assertEqual(
            PROBE_META_NARRATIVE_POLLUTION,
            meta_after.get("health_clinic_archived_reason"),
        )

        legit_row = self.store._conn.execute(
            "SELECT lifecycle FROM memories WHERE id = 'm_user_meta_legit'"
        ).fetchone()
        self.assertEqual("stable_memory", legit_row["lifecycle"])

        # Post-repair scan is healthy for all probes except Probe 7 on this minimal fixture (including Probe 3 FTS parity!).
        post_scan = repaired["scan"]
        self.assertEqual(len(HEALTH_CLINIC_PROBES) - 1, post_scan["healthy_count"])
        post_map = {p["probe_id"]: p for p in post_scan["probes"]}
        self.assertTrue(post_map[PROBE_EMPTY_TEXT_FTS_DRIFT]["healthy"])
        self.assertTrue(post_map[PROBE_META_NARRATIVE_POLLUTION]["healthy"])

        # Strictly idempotent on repeat.
        repaired_again = await apply_health_clinic_fix(
            self.store, service, PROBE_META_NARRATIVE_POLLUTION
        )
        self.assertTrue(repaired_again["ok"])
        self.assertTrue(repaired_again["already_healthy"])
        self.assertEqual(0, repaired_again["affected"])
        self.assertIsNone(repaired_again["backup"])

    async def test_rewrite_callback_updates_content_and_keeps_fts_aligned(self) -> None:
        async def _fake_embedder(text: str) -> list[float]:
            if text in META_OOC_PROTOTYPE_ANCHORS:
                return [0.05, 0.99, 0.05, 0.0]
            return [0.98, 0.05, 0.05, 0.0]

        self._insert_summary_with_vector(
            "m_rewrite_me",
            content="原局外元叙事摘要",
            evidence="ev_daily",
            vector=[0.05, 0.99, 0.05, 0.0],
        )
        await prepare_meta_narrative_probe_vectors(
            self.store,
            embed_fn=_fake_embedder,
            provider_id="local_bge",
        )
        outcome = _apply_meta_narrative_pollution_sync(
            self.store,
            rewrite_fn=lambda _row, _item: "2026-04-12 晚上，阿林和我一起喝了热桂花酒酿圆子。",
        )
        self.assertEqual(1, outcome["affected"])
        self.assertEqual(1, outcome["details"]["rewritten_count"])
        row = self.store._conn.execute(
            "SELECT lifecycle, content, metadata FROM memories WHERE id = 'm_rewrite_me'"
        ).fetchone()
        self.assertEqual("stable_memory", row["lifecycle"])
        self.assertIn("热桂花酒酿圆子", row["content"])
        meta = json_loads(row["metadata"], {})
        self.assertEqual("rewritten", meta["health_clinic_meta_ooc_audit"]["action"])


class ZeroLexiconArchitectureGuardTests(unittest.TestCase):
    def test_no_hardcoded_cjk_keyword_lexicons_added_in_guard_modules(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        checked_files = (
            repo_root / "core" / "write_gates.py",
            repo_root / "core" / "health_clinic.py",
            repo_root / "core" / "prompt_overrides.py",
        )
        for file_path in checked_files:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                    cjk_items = [
                        elt.value
                        for elt in node.elts
                        if isinstance(elt, ast.Constant)
                        and isinstance(elt.value, str)
                        and any("\u4e00" <= ch <= "\u9fff" for ch in elt.value)
                    ]
                    self.assertLess(
                        len(cjk_items),
                        5,
                        f"{file_path.name}:{getattr(node, 'lineno', 0)} contains >=5 CJK string container: {cjk_items[:5]}",
                    )


if __name__ == "__main__":
    unittest.main()

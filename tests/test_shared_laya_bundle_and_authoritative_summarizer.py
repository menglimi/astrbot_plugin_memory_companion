"""Regression & unit tests for shared laya_turn_bundle consumption and authoritative LLM summarization.

Covers three core guarantees:
  1. Shared ``laya_turn_bundle`` / ``turn_intent_bundle`` honors ``memory_recall_need``
     directly across turn signal, recall gate, bridge, companion linkage, and injection,
     skipping duplicate recall-gate model calls and preventing bag-of-words mis-scoring
     on third-party quotes (``"同事说他好累好难过"``) and teasing/sarcasm (``"才没有想你"``).
  2. Authoritative Summarizer structured JSON (``weight_adjustment`` enum, ``memory_tier``,
     ``importance``, ``signals``) strictly supersedes ``importance_lexicon.json``,
     ``INTIMATE_MARKERS``, and brittle regex weight-correction parsing while preserving
     hard H6/manual/group safety guardrails.
  3. Hot-path regex profile/fact extraction (``profile_quality.py`` & ``service.py``) is
     gated behind ``rules_only`` / offline fallback when the LLM summarizer is enabled
     and healthy, ensuring ironic/negated utterances (``"喜欢香菜才怪"``,
     ``"我喜欢香菜才怪"``, ``"我不是大学生"``) never pollute profile memories while
     keeping ``rules_only`` / offline fallback working cleanly.
"""

from __future__ import annotations

from contextlib import ExitStack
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

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.companion_linkage import (
    CompanionMemoryLinkage,
    REGISTRY_ATTRIBUTE,
)
from astrbot_plugin_memory_companion.core.importance import ImportanceEvaluator
from astrbot_plugin_memory_companion.core.laya_turn_bundle import (
    SharedTurnIntentBundle,
    evaluate_recall_gate_with_bundle,
    evaluate_shared_recall_bundle,
    extract_laya_turn_bundle,
    normalize_laya_turn_bundle,
)
from astrbot_plugin_memory_companion.core.memory_tier import (
    TIER_IMPORTANT,
    TIER_IMPRINT,
    TIER_NORMAL,
    apply_tier_to_record,
    classify_tier,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.profile_quality import (
    extract_profile_candidates,
    extract_profile_candidates_gated,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.summarizer import (
    MemorySummarizer,
    WEIGHT_ADJUSTMENT_ACTIONS,
    WEIGHT_ADJUSTMENT_SCHEMA,
    normalize_weight_adjustment,
)
from astrbot_plugin_memory_companion.core.time_intent import parse_time_intent
from astrbot_plugin_memory_companion.core.turn_signal import analyze_turn_signal
from astrbot_plugin_memory_companion.core.visibility import (
    can_change_person_weight,
    message_requests_weight_change,
    parse_structured_weight_adjustment,
)


class _StaticSummaryProvider:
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


class _HealthySummaryContext:
    """Minimal AstrBot context exposing one healthy live summary provider."""

    def __init__(self, provider: object, provider_id: str = "summary-live"):
        self._provider = provider
        self._provider_id = provider_id

    def get_provider_by_id(self, provider_id: str):
        if provider_id == self._provider_id:
            return self._provider
        return None

    def get_using_provider(self, umo: str = ""):
        return self._provider


def _base_config(**overrides) -> dict:
    cfg = {
        "startup": {"background_grace_seconds": 60},
        "memory_summary": {
            "enabled": True,
            "provider_id": "summary-live",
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
        "retrieval": {"embedding_enabled": False, "mode": "basic"},
        "source_semantic": {"enabled": False},
        "memory_injection": {"enable_injection_logs": False},
    }
    for section, values in overrides.items():
        if isinstance(values, dict) and isinstance(cfg.get(section), dict):
            cfg[section].update(values)
        else:
            cfg[section] = values
    return cfg


class _FakeEventWithExtras:
    def __init__(self, *, extras: dict | None = None, **attrs):
        self._extras = dict(extras or {})
        for k, v in attrs.items():
            setattr(self, k, v)

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)


class SharedLayaBundleRecallTests(unittest.IsolatedAsyncioTestCase):
    def test_turn_signal_bundle_prevents_third_party_quote_and_sarcasm_mis_scoring(self) -> None:
        # Standalone bag-of-words mis-scores 3rd-party quote as vulnerable + high intimacy
        standalone_quote = analyze_turn_signal("同事说他好累好难过")
        self.assertEqual("vulnerable", standalone_quote.emotional_tone)
        self.assertGreater(standalone_quote.intimacy_level, 0.2)
        self.assertEqual("rules", standalone_quote.signal_source)

        # Shared Laya bundle overrides emotional tone & intimacy authoritatively
        bundle_quote = analyze_turn_signal(
            "同事说他好累好难过",
            laya_turn_bundle={
                "memory_recall_need": "none",
                "turn_tone": "neutral",
                "turn_posture": "casual",
                "source": "laya_bundle",
            },
        )
        self.assertEqual("neutral", bundle_quote.emotional_tone)
        self.assertEqual(0.0, bundle_quote.intimacy_level)
        self.assertEqual("casual", bundle_quote.turn_posture)
        self.assertEqual("none", bundle_quote.memory_recall_need)
        self.assertTrue(bundle_quote.low_information)
        self.assertEqual("laya_bundle", bundle_quote.signal_source)

        # Sarcastic/tsundere teasing ("才没有想你" / "才没有好想你") stays playful without
        # triggering false recall skip or bag-of-words intimacy/distress distortion
        standalone_tease = analyze_turn_signal("才没有好想你")
        self.assertGreater(standalone_tease.intimacy_level, 0.0)

        bundle_tease = analyze_turn_signal(
            "才没有想你",
            turn_intent_bundle=SimpleNamespace(
                memory_recall_need="light",
                turn_tone="playful",
                turn_posture="playful",
                source="laya_bundle",
            ),
        )
        self.assertEqual("playful", bundle_tease.emotional_tone)
        self.assertEqual("playful", bundle_tease.turn_posture)
        self.assertEqual("light", bundle_tease.memory_recall_need)
        self.assertFalse(bundle_tease.low_information)
        self.assertEqual("laya_bundle", bundle_tease.signal_source)

        # Non-authoritative fallback bundle is ignored so standalone rules stay intact
        fallback_sig = analyze_turn_signal(
            "同事说他好累好难过",
            laya_turn_bundle={
                "memory_recall_need": "none",
                "turn_tone": "neutral",
                "source": "fallback",
            },
        )
        self.assertEqual("rules", fallback_sig.signal_source)
        self.assertEqual("vulnerable", fallback_sig.emotional_tone)

    async def test_shared_bundle_skips_duplicate_recall_gate_model_call(self) -> None:
        duplicate_gate = AsyncMock(return_value=SimpleNamespace(allow=True, source="jev", reason="jev_allow"))

        # 1) Valid laya_turn_bundle -> 0 duplicate gate calls!
        res_none = await evaluate_recall_gate_with_bundle(
            laya_turn_bundle={"memory_recall_need": "none", "turn_tone": "neutral", "turn_posture": "casual"},
            fallback_gate=duplicate_gate,
        )
        self.assertTrue(res_none.handled)
        self.assertFalse(res_none.allow)
        self.assertTrue(res_none.skip_model_call)
        self.assertEqual("none", res_none.recall_need)
        self.assertEqual(0, duplicate_gate.await_count)

        res_deep = await evaluate_recall_gate_with_bundle(
            turn_intent_bundle={"memory_recall_need": "deep", "turn_tone": "warm", "turn_posture": "serious"},
            fallback_gate=duplicate_gate,
        )
        self.assertTrue(res_deep.handled)
        self.assertTrue(res_deep.allow)
        self.assertTrue(res_deep.skip_model_call)
        self.assertEqual("deep", res_deep.recall_need)
        self.assertEqual(0, duplicate_gate.await_count)

        # 2) Absent bundle (standalone mode) -> delegates cleanly to standalone gate
        res_standalone = await evaluate_recall_gate_with_bundle(
            laya_turn_bundle=None,
            fallback_gate=duplicate_gate,
        )
        self.assertTrue(res_standalone.handled)
        self.assertTrue(res_standalone.allow)
        self.assertFalse(res_standalone.skip_model_call)
        self.assertEqual("jev", res_standalone.source)
        self.assertEqual(1, duplicate_gate.await_count)

    def test_extract_laya_turn_bundle_hits_companion_v2_foreground_extra_keys(self) -> None:
        raw_bundle = {
            "memory_recall_need": "none",
            "turn_tone": "playful",
            "turn_posture": "casual",
            "source": "laya_bundle",
        }
        # Direct foreground extra key from companion host router
        ev_direct = _FakeEventWithExtras(
            extras={"_companion_v2_laya_turn_bundle": raw_bundle}
        )
        extracted_direct = extract_laya_turn_bundle(ev_direct)
        self.assertIsNotNone(extracted_direct)
        assert extracted_direct is not None
        self.assertEqual("none", extracted_direct.memory_recall_need)
        self.assertEqual("playful", extracted_direct.turn_tone)

        # Nested core reply context extra key: {"prepared": {"laya_turn_bundle": bundle}}
        ev_nested = _FakeEventWithExtras(
            extras={
                "_companion_v2_core_reply_context": {
                    "prepared": {"laya_turn_bundle": raw_bundle}
                }
            }
        )
        extracted_nested = extract_laya_turn_bundle(ev_nested)
        self.assertIsNotNone(extracted_nested)
        assert extracted_nested is not None
        self.assertEqual("none", extracted_nested.memory_recall_need)
        self.assertEqual("casual", extracted_nested.turn_posture)

    async def test_evaluate_turn_recall_gate_delegates_hot_path_and_handles_kwonly_gate(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=SimpleNamespace(marker="ctx-obj"),
                config=_base_config(),
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            ctx = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                bot_id="bot-1",
                message_text="今天天气怎么样",
            )
            req = SimpleNamespace(contexts=[], system_prompt="", prompt="今天天气怎么样")

            # 1) Keyword-only HybridSemanticGate signature must NOT raise TypeError.
            captured_kwargs: dict = {}

            class _KwOnlyHybridGate:
                async def judge_needs_long_term_recall(
                    self,
                    *,
                    engine: str,
                    context,
                    message_text: str,
                    recent_turns=(),
                    llm_provider_resolver=None,
                    usage_recorder=None,
                ):
                    captured_kwargs.update(
                        {
                            "engine": engine,
                            "context": context,
                            "message_text": message_text,
                            "recent_turns": recent_turns,
                        }
                    )
                    return SimpleNamespace(allow=False, source="jev", reason="kwonly_skip")

            service.recall_gate = _KwOnlyHybridGate()
            res_kw = await service._evaluate_turn_recall_gate(ctx, req=req)
            self.assertTrue(res_kw.handled)
            self.assertFalse(res_kw.allow)
            self.assertEqual("jev", res_kw.source)
            self.assertEqual("kwonly_skip", res_kw.reason)
            self.assertEqual("今天天气怎么样", captured_kwargs["message_text"])
            self.assertEqual("ctx-obj", getattr(captured_kwargs["context"], "marker", ""))

            # 2) When _evaluate_hot_path_recall_gate is present, delegate cleanly to it.
            hot_path_calls: list[tuple] = []

            async def _fake_hot_path(c, *, req=None):
                hot_path_calls.append((c, req))
                return SimpleNamespace(allow=True, source="jev", reason="hot_path_allow")

            service._evaluate_hot_path_recall_gate = _fake_hot_path
            res_hp = await service._evaluate_turn_recall_gate(ctx, req=req)
            self.assertTrue(res_hp.handled)
            self.assertTrue(res_hp.allow)
            self.assertEqual("hot_path_allow", res_hp.reason)
            self.assertEqual(1, len(hot_path_calls))

    async def test_service_inject_and_bridge_recall_honor_bundle_without_duplicate_gate_call(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            # Seed one real memory + one core memory so we verify skip vs deep recall
            await service.store.insert_memory(
                MemoryRecord(
                    id="mem-coffee",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id="u1", name="小木"),
                    object=EntityRef(kind="bot", id="bot-1"),
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    owner_bot_id="bot-1",
                    content="小木上周推荐过一家手冲咖啡馆，说最喜欢耶加雪菲。",
                    importance=0.75,
                )
            )

            # Attach spy standalone recall_gate to verify 0 duplicate invocations
            spy_gate = SimpleNamespace(
                judge_needs_long_term_recall=AsyncMock(
                    return_value=SimpleNamespace(allow=True, source="jev", reason="jev_allow")
                )
            )
            service.recall_gate = spy_gate
            search_spy = AsyncMock(wraps=service.search_context_slots)
            service.search_context_slots = search_spy

            ctx = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                user_name="小木",
                bot_id="bot-1",
                message_text="同事说他好累好难过",
            )
            event_none = _FakeEventWithExtras(
                extras={
                    "laya_turn_bundle": {
                        "memory_recall_need": "none",
                        "turn_tone": "neutral",
                        "turn_posture": "casual",
                    }
                }
            )
            req = SimpleNamespace(contexts=[], system_prompt="", prompt="同事说他好累好难过")
            await service.inject_memories(ctx, req, event=event_none)
            # memory_recall_need="none" skipped both search_context_slots and duplicate recall_gate
            self.assertEqual(0, search_spy.await_count)
            self.assertEqual(0, spy_gate.judge_needs_long_term_recall.await_count)

            # Deep recall bundle on a message with bare "心情"/"穿" -> does NOT drop memories
            # and still makes 0 calls to duplicate recall_gate
            ctx_deep = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                user_name="小木",
                bot_id="bot-1",
                message_text="我今天心情不错，还记得那家手冲咖啡馆吗",
            )
            event_deep = _FakeEventWithExtras(
                laya_turn_bundle={
                    "memory_recall_need": "deep",
                    "turn_tone": "warm",
                    "turn_posture": "casual",
                }
            )
            req_deep = SimpleNamespace(contexts=[], system_prompt="", prompt=ctx_deep.message_text)
            await service.inject_memories(ctx_deep, req_deep, event=event_deep)
            self.assertEqual(1, search_spy.await_count)
            self.assertEqual(0, spy_gate.judge_needs_long_term_recall.await_count)

            # Verify current_state_memory_slots filter does not drop memories under deep bundle
            fake_slot = {"summary": [SearchResult(memory=MemoryRecord(id="m1", content="上周推荐过耶加雪菲咖啡馆"), score=0.9)]}
            kept_deep, reasons_deep = service._filter_current_state_memory_slots(
                SessionContext(message_text="今天心情和衣服怎么选"),
                fake_slot,
                laya_turn_bundle={"memory_recall_need": "deep", "turn_tone": "neutral"},
            )
            self.assertEqual(1, len(kept_deep["summary"]))
            self.assertEqual([], reasons_deep)

            # Bridge recall(...) honors memory_recall_need="none" without searching store
            search_spy.reset_mock()
            service.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=ctx))
            bridge = MemoryCompanionBridge(service)
            preview = bridge.evaluate_recall_bundle(
                laya_turn_bundle={"memory_recall_need": "none", "turn_tone": "neutral"}
            )
            self.assertTrue(preview["handled"])
            self.assertFalse(preview["allow"])
            self.assertTrue(preview["skip_model_call"])

            recalled_none = await bridge.recall(
                event=event_none,
                query="咖啡馆",
                laya_turn_bundle={"memory_recall_need": "none", "turn_tone": "neutral"},
            )
            self.assertTrue(recalled_none["ok"])
            self.assertTrue(recalled_none.get("skipped"))
            self.assertEqual([], recalled_none["memories"])
            self.assertEqual("laya_bundle", recalled_none.get("recall_source"))
            self.assertEqual(0, search_spy.await_count)

            # Bridge recall(...) without bundle runs standalone search normally
            recalled_standalone = await bridge.recall(
                event=_FakeEventWithExtras(),
                query="咖啡馆",
            )
            self.assertTrue(recalled_standalone["ok"])
            self.assertEqual(1, search_spy.await_count)

            # Standalone inject_memories without bundle still consults attached recall_gate
            await service.inject_memories(ctx_deep, SimpleNamespace(contexts=[], system_prompt="", prompt=ctx_deep.message_text), event=_FakeEventWithExtras())
            self.assertEqual(1, spy_gate.judge_needs_long_term_recall.await_count)

    async def test_companion_linkage_read_honors_shared_bundle(self) -> None:
        plugin = SimpleNamespace(
            context=SimpleNamespace(**{REGISTRY_ATTRIBUTE: None}),
            service=SimpleNamespace(config=SimpleNamespace(bool=lambda _k, d=True: d)),
        )
        linkage = CompanionMemoryLinkage(plugin)
        linkage._authorized_records = AsyncMock(return_value={"records": [], "provenance": {}})

        # When prepare_external_memory passes laya_turn_bundle with memory_recall_need="none",
        # _read short-circuits before touching store/authorization.
        skipped = await linkage._read(
            {
                "query": "同事说他好累好难过",
                "limit": 8,
                "max_chars": 2400,
                "laya_turn_bundle": {
                    "memory_recall_need": "none",
                    "turn_tone": "neutral",
                    "turn_posture": "casual",
                },
            }
        )
        self.assertEqual([], skipped["items"])
        self.assertEqual("none", skipped["recall_need"])
        self.assertEqual("laya_bundle", skipped["source"])
        self.assertEqual(0, linkage._authorized_records.await_count)

        # Light recall scales limit conservatively and still executes authorized read
        light = await linkage._read(
            {
                "query": "才没有想你",
                "limit": 8,
                "max_chars": 2400,
                "context": {
                    "turn_intent_bundle": {
                        "memory_recall_need": "light",
                        "turn_tone": "playful",
                        "turn_posture": "playful",
                    }
                },
            }
        )
        self.assertEqual("light", light["recall_need"])
        self.assertEqual(1, linkage._authorized_records.await_count)
        called_limit = linkage._authorized_records.await_args.kwargs["limit"]
        self.assertLess(called_limit, 8)


class AuthoritativeSummarizerTests(unittest.IsolatedAsyncioTestCase):
    def test_weight_adjustment_schema_is_strict_and_prompt_contract_present(self) -> None:
        self.assertEqual("object", WEIGHT_ADJUSTMENT_SCHEMA["type"])
        self.assertFalse(WEIGHT_ADJUSTMENT_SCHEMA["additionalProperties"])
        self.assertEqual(["action", "target", "reason"], WEIGHT_ADJUSTMENT_SCHEMA["required"])
        self.assertEqual(
            list(WEIGHT_ADJUSTMENT_ACTIONS),
            WEIGHT_ADJUSTMENT_SCHEMA["properties"]["action"]["enum"],
        )

        summarizer = MemorySummarizer()
        rows = [
            {
                "id": "ev-1",
                "scope": "private",
                "event_type": "user_message",
                "subject_id": "u1",
                "content": "我们其实没那么熟，以后按普通朋友相处吧。",
                "occurred_at": "2026-07-01T20:00:00+08:00",
                "metadata": json.dumps({"sender_name": "小木"}),
            }
        ]
        prompt = summarizer._build_prompt(rows, "私聊 小木")
        self.assertIn("weight_adjustment", prompt)
        self.assertIn("boost|demote|forget|none", prompt)

        # Valid weight_adjustment parses cleanly; invalid action normalizes to none
        normalized = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-01 晚上小木明确表示双方没那么熟，希望按普通朋友相处。",
                "summary_refs": ["ev-1"],
                "sentiment": "neutral",
                "memory_tier": "important",
                "importance": 0.65,
                "weight_adjustment": {
                    "action": "demote",
                    "target": "u1",
                    "reason": "用户明确表示按普通朋友相处",
                },
            },
            rows,
        )
        self.assertEqual([], normalized["_validation_errors"])
        self.assertEqual(
            {"action": "demote", "target": "u1", "reason": "用户明确表示按普通朋友相处"},
            normalized["weight_adjustment"],
        )
        self.assertTrue(normalized["_weight_adjustment_structured"])
        self.assertTrue(normalized["_llm_structured_authoritative"])
        self.assertTrue(normalized["_llm_importance_explicit"])

        # Backward compatibility: omitting weight_adjustment defaults to none with 0 errors
        legacy_norm = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-01 晚上小木聊了普通朋友相处边界。",
                "summary_refs": ["ev-1"],
                "importance": 0.5,
            },
            rows,
        )
        self.assertEqual([], legacy_norm["_validation_errors"])
        self.assertEqual({"action": "none", "target": "", "reason": ""}, legacy_norm["weight_adjustment"])
        self.assertEqual({"action": "none", "target": "", "reason": ""}, normalize_weight_adjustment({"action": "invalid", "target": "u1"}))

    def test_visibility_weight_adjustment_authoritative_over_regex(self) -> None:
        # Brittle regex fires on 3rd-party quote / banter containing "没那么熟" or "忘了我"
        quote_text = "我同事跟我吐槽说他跟他前老板其实没那么熟，让我忘了我刚才那句玩笑。"
        self.assertTrue(message_requests_weight_change(quote_text))

        # Authoritative LLM weight_adjustment={"action": "none"} overrides regex false positive!
        self.assertFalse(
            message_requests_weight_change(
                quote_text,
                weight_adjustment={"action": "none", "target": "", "reason": ""},
            )
        )
        ctx_private = SessionContext(scope="private", user_id="u1", message_text=quote_text)
        denied = can_change_person_weight(
            ctx_private,
            action="set",
            target_weight=15,
            current_weight=60,
            weight_adjustment={"action": "none", "target": "", "reason": ""},
        )
        self.assertFalse(denied.allowed)
        self.assertEqual("person_weight_requires_user_request", denied.code)

        # Structured LLM "demote" authorizes lowering even without regex keywords
        ctx_subtle = SessionContext(scope="private", user_id="u1", message_text="以后咱们保持点距离吧。")
        self.assertFalse(message_requests_weight_change(ctx_subtle.message_text))
        allowed_demote = can_change_person_weight(
            ctx_subtle,
            action="set",
            target_weight=25,
            current_weight=60,
            weight_adjustment={"action": "demote", "target": "u1", "reason": "用户明确要求保持距离"},
        )
        self.assertTrue(allowed_demote.allowed)

        # H6 hard guardrail: group chat NEVER permits boost even if LLM emitted action="boost"
        ctx_group = SessionContext(scope="group", group_id="g1", user_id="u1", message_text="以后多关照我")
        denied_group_boost = can_change_person_weight(
            ctx_group,
            action="set",
            target_weight=80,
            current_weight=40,
            weight_adjustment={"action": "boost", "target": "u1", "reason": "请求拉近"},
        )
        self.assertFalse(denied_group_boost.allowed)
        self.assertEqual("person_weight_raise_requires_private", denied_group_boost.code)

        # rules_only=True falls back to offline regex cleanly
        allowed_rules = can_change_person_weight(
            ctx_private,
            action="set",
            target_weight=15,
            current_weight=60,
            weight_adjustment={"action": "none", "target": "", "reason": ""},
            rules_only=True,
        )
        self.assertTrue(allowed_rules.allowed)
        self.assertIsNone(parse_structured_weight_adjustment(None))

    def test_authoritative_memory_tier_and_importance_override_lexicons(self) -> None:
        # Movie discussion full of INTIMATE_MARKERS, COMMITMENT_MARKERS, MILESTONE_MARKERS,
        # and high-weight importance_lexicon.json terms!
        noisy_movie_summary = (
            "聊到一部狗血爱情片，男女主第一次告白、上床、亲你、答应你永远在一起、吵架又和好，"
            "台词里一直说我保证最重要最信任，我们都觉得剧情太浮夸。"
        )
        # 1) Standalone/legacy lexicon path falsely elevates to imprint and inflates importance
        self.assertEqual(
            TIER_IMPRINT,
            classify_tier(noisy_movie_summary, memory_type="conversation_summary"),
        )
        evaluator = ImportanceEvaluator()
        legacy_rec = MemoryRecord(
            id="m-legacy",
            memory_type="conversation_summary",
            scope="private",
            content=noisy_movie_summary,
            importance=0.22,
            confidence=0.82,
            metadata={},
        )
        evaluator.calibrate(legacy_rec, source="conversation_summary")
        self.assertGreater(legacy_rec.importance, 0.45)
        self.assertEqual("lexicon_fallback", legacy_rec.metadata["importance_authority"])

        # 2) Authoritative LLM structured output strictly overrides INTIMATE_MARKERS & importance_lexicon!
        llm_rec = MemoryRecord(
            id="m-llm-auth",
            memory_type="conversation_summary",
            scope="private",
            reality_level="llm_summary",
            lifecycle="stable_memory",
            durability="durable",  # non-manual default must NOT override explicit llm_memory_tier
            content=noisy_movie_summary,
            importance=0.22,
            confidence=0.85,
            metadata={
                "llm_structured_authoritative": True,
                "llm_memory_tier": "normal",
                "llm_importance": 0.22,
                "summary_quality": "normal",
                "evidence_gate_passed": True,
                "signals": {
                    "emotional_polarity": "neutral",
                    "unresolved_hurt": False,
                    "relationship_phase": "neutral",
                    "dimensions": [],
                    "mention_hint": "soft_echo",
                },
            },
        )
        tier = apply_tier_to_record(llm_rec)
        self.assertEqual(TIER_NORMAL, tier)
        self.assertEqual("normal", llm_rec.durability)
        self.assertEqual("llm_authoritative", llm_rec.metadata["memory_tier_source"])

        evaluator.calibrate(llm_rec, source="conversation_summary")
        self.assertEqual(0.22, llm_rec.importance)
        self.assertEqual("llm_authoritative", llm_rec.metadata["importance_authority"])
        self.assertEqual(0.0, llm_rec.metadata["importance_features"]["markers"])
        self.assertEqual(0.0, llm_rec.metadata["scar_weight"])
        self.assertEqual("neutral", llm_rec.metadata["relationship_phase"])

    async def test_e2e_summarizer_applies_weight_adjustment_and_authoritative_importance(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            provider = _StaticSummaryProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-07-01 晚上小木聊起电影里主角第一次告白和上床的狗血桥段，并明确表示希望保持普通朋友距离。",
                    "canonical_summary": "2026-07-01 晚上小木吐槽狗血电影并表示按普通朋友相处。",
                    "summary_refs": [],  # populated below once event id is known
                    "sentiment": "neutral",
                    "signals": {
                        "emotional_polarity": "neutral",
                        "unresolved_hurt": False,
                        "relationship_phase": "neutral",
                        "dimensions": [],
                        "mention_hint": "soft_echo",
                    },
                    "memory_tier": "normal",
                    "tier_reason": "",
                    "sensitivity": "internal",
                    "open_loops": [],
                    "resolved_open_loop_ids": [],
                    "weight_adjustment": {
                        "action": "demote",
                        "target": "u1",
                        "reason": "用户明确表示希望按普通朋友相处",
                    },
                    "importance": 0.28,
                }
            )
            ctx_host = _HealthySummaryContext(provider)
            service = MemoryCompanionService(
                context=ctx_host, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            # Seed prior memories & high weight for u1
            for i in range(5):
                await service.store.insert_memory(
                    MemoryRecord(
                        id=f"seed-{i}",
                        memory_type="conversation_summary",
                        subject=EntityRef(kind="user", id="u1", name="小木"),
                        object=EntityRef(kind="bot", id="bot-1"),
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        owner_bot_id="bot-1",
                        content=f"之前聊过的第 {i} 次日常。",
                    )
                )
            await service.store.set_person_weight(
                user_id="u1", weight=65, platform="qq", bot_id="bot-1"
            )
            before_weight = (
                await service.store.person_weight(user_id="u1", platform="qq", bot_id="bot-1")
            )["weight"]
            self.assertEqual(65, before_weight)

            ev_id = await service.store.add_timeline_event(
                event_type="user_message",
                session_id="qq:FriendMessage:u1",
                scope="private",
                subject_id="u1",
                object_id="bot-1",
                content="电影里主角第一次告白和上床太狗血了，另外以后咱俩保持普通朋友距离吧。",
                occurred_at="2026-07-01T20:00:00+08:00",
                metadata={"sender_name": "小木", "owner_bot_id": "bot-1"},
            )
            provider.payload["summary_refs"] = [ev_id]

            ctx = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                user_name="小木",
                bot_id="bot-1",
            )
            mem_id = await service.maybe_summarize_session(ctx, force=True)
            self.assertTrue(mem_id)
            stored = await service.store.get_memory(mem_id)
            self.assertIsNotNone(stored)
            self.assertEqual([], stored.metadata.get("quality_warnings"))
            self.assertTrue(stored.metadata.get("evidence_gate_passed"))
            # Authoritative tier & importance (NOT inflated by "第一次/告白/上床"!)
            self.assertEqual(TIER_NORMAL, stored.metadata.get("memory_tier"))
            self.assertEqual("llm_authoritative", stored.metadata.get("memory_tier_source"))
            self.assertNotIn(stored.durability, ("pinned", "durable"))
            self.assertEqual(0.28, stored.importance)
            self.assertEqual("llm_authoritative", stored.metadata.get("importance_authority"))
            self.assertEqual("demote", stored.metadata.get("weight_adjustment", {}).get("action"))

            # Person weight was lowered cleanly via structured weight_adjustment
            after_weight = (
                await service.store.person_weight(
                    user_id="u1", platform="qq", bot_id="bot-1", max_age_seconds=0
                )
            )["weight"]
            self.assertEqual(50, after_weight)

            # Verify structured "boost", "forget", and "none" plus group-boost safety guardrail
            boost_res = await service._apply_summary_weight_adjustment(
                ctx,
                {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "用户希望拉近关系"}},
                "batch-boost",
                [],
                evidence_gate_passed=True,
            )
            self.assertTrue(boost_res["applied"])
            self.assertEqual(58, boost_res["after"])

            forget_res = await service._apply_summary_weight_adjustment(
                ctx,
                {"weight_adjustment": {"action": "forget", "target": "u1", "reason": "用户要求忘掉自己"}},
                "batch-forget",
                [],
                evidence_gate_passed=True,
            )
            self.assertTrue(forget_res["applied"])
            self.assertEqual(10, forget_res["after"])

            none_res = await service._apply_summary_weight_adjustment(
                ctx,
                {"weight_adjustment": {"action": "none", "target": "", "reason": ""}},
                "batch-none",
                [],
                evidence_gate_passed=True,
            )
            self.assertFalse(none_res["applied"])

            group_ctx = SessionContext(
                session_id="qq:GroupMessage:g1",
                scope="group",
                group_id="g1",
                platform="qq",
                user_id="u1",
                user_name="小木",
                bot_id="bot-1",
            )
            group_boost_res = await service._apply_summary_weight_adjustment(
                group_ctx,
                {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "群里请求抬升"}},
                "batch-group-boost",
                [{"event_type": "user_message", "subject_id": "u1", "content": "群里请求抬升"}],
                evidence_gate_passed=True,
            )
            self.assertFalse(group_boost_res["applied"])
            self.assertEqual("person_weight_raise_requires_private", group_boost_res["code"])

            # Group scope target resolution guardrails: never silently adjust ctx.user_id
            # when target is ambiguous ("speaker") in multi-speaker batches or non-participant.
            await service.store.set_person_weight(
                user_id="u1", weight=60, platform="qq", bot_id="bot-1"
            )
            await service.store.set_person_weight(
                user_id="u2", weight=60, platform="qq", bot_id="bot-1"
            )
            multi_rows = [
                {"event_type": "user_message", "subject_id": "u1", "content": "随便聊聊"},
                {"event_type": "user_message", "subject_id": "u2", "content": "以后当普通朋友吧"},
            ]
            ambiguous_res = await service._apply_summary_weight_adjustment(
                group_ctx,
                {"weight_adjustment": {"action": "demote", "target": "speaker", "reason": "请求疏远"}},
                "batch-group-ambiguous",
                multi_rows,
                evidence_gate_passed=True,
            )
            self.assertFalse(ambiguous_res["applied"])
            self.assertEqual("user_required", ambiguous_res["code"])

            outsider_res = await service._apply_summary_weight_adjustment(
                group_ctx,
                {"weight_adjustment": {"action": "demote", "target": "u999", "reason": "非参与者"}},
                "batch-group-outsider",
                multi_rows,
                evidence_gate_passed=True,
            )
            self.assertFalse(outsider_res["applied"])
            self.assertEqual("user_required", outsider_res["code"])

            # Neither u1 nor u2 should have been touched by ambiguous/outsider targets.
            self.assertEqual(
                60,
                (await service.store.person_weight(user_id="u1", platform="qq", bot_id="bot-1", max_age_seconds=0))["weight"],
            )
            self.assertEqual(
                60,
                (await service.store.person_weight(user_id="u2", platform="qq", bot_id="bot-1", max_age_seconds=0))["weight"],
            )

            # Explicit participant target adjusts u2 (NOT ctx.user_id=u1).
            exact_res = await service._apply_summary_weight_adjustment(
                group_ctx,
                {"weight_adjustment": {"action": "demote", "target": "u2", "reason": "u2明确请求疏远"}},
                "batch-group-exact",
                multi_rows,
                evidence_gate_passed=True,
            )
            self.assertTrue(exact_res["applied"])
            self.assertEqual(45, exact_res["after"])
            self.assertEqual(
                60,
                (await service.store.person_weight(user_id="u1", platform="qq", bot_id="bot-1", max_age_seconds=0))["weight"],
            )

            # Single-speaker group batch with target="speaker" resolves to that sole speaker (u2), NOT ctx.user_id (u1).
            single_speaker_rows = [
                {"event_type": "user_message", "subject_id": "u2", "content": "真的别太熟了"},
            ]
            sole_res = await service._apply_summary_weight_adjustment(
                group_ctx,
                {"weight_adjustment": {"action": "demote", "target": "speaker", "reason": "唯一发言者要求疏远"}},
                "batch-group-sole",
                single_speaker_rows,
                evidence_gate_passed=True,
            )
            self.assertTrue(sole_res["applied"])
            self.assertEqual(30, sole_res["after"])
            self.assertEqual(
                60,
                (await service.store.person_weight(user_id="u1", platform="qq", bot_id="bot-1", max_age_seconds=0))["weight"],
            )


class RegexProfileGatingTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_quality_gating_and_irony_negation_guard(self) -> None:
        # Active LLM summarizer skips regex profile extraction completely
        self.assertEqual(
            [],
            extract_profile_candidates_gated(
                "我喜欢烤肉。我是大学生。",
                llm_summarizer_active=True,
                rules_only=False,
            ),
        )
        # rules_only / offline fallback still extracts legitimate direct statements cleanly
        fallback = extract_profile_candidates_gated(
            "我喜欢烤肉。我是大学生。",
            llm_summarizer_active=True,
            rules_only=True,
        )
        self.assertEqual(
            [("preference", "烤肉"), ("education", "大学生")],
            [(c["profile_dimension"], c["profile_value"]) for c in fallback],
        )

        # Ironic & negated statements NEVER produce profile candidates even in rules_only
        for noisy in ("喜欢香菜才怪", "我喜欢香菜才怪", "我喜欢香菜才怪呢", "我不是大学生", "我才不是大学生"):
            with self.subTest(noisy=noisy):
                self.assertEqual([], extract_profile_candidates(noisy, rules_only=True))

    async def test_capture_skips_regex_profiles_when_llm_summarizer_healthy_and_keeps_rules_only_fallback(self) -> None:
        # 1) Healthy LLM summarizer active -> hot-path regex profile extraction bypassed!
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            provider = _StaticSummaryProvider({"outcome": "no_memory", "summary_refs": [], "no_memory_reason": "joke"})
            service = MemoryCompanionService(
                context=_HealthySummaryContext(provider),
                config=_base_config(),
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None
            service._schedule_source_semantic_maintenance = lambda *args: None
            service._schedule_session_summary = lambda *args, **kwargs: None
            portrait_spy = AsyncMock(return_value={"ok": True, "facts": 0})
            service.portraits.capture_user_message = portrait_spy

            for idx, text in enumerate(("喜欢香菜才怪", "我喜欢香菜才怪", "我不是大学生", "我喜欢烤肉", "我是大学生")):
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u200",
                    scope="private",
                    platform="qq",
                    user_id="u200",
                    user_name="小陈",
                    bot_id="b1",
                    message_id=f"m-llm-{idx}",
                    message_text=text,
                )
                await service._capture_async(ctx, None, None, None)

            rows = service.store._conn.execute(
                "SELECT memory_type, content FROM memories WHERE subject_id='u200'"
            ).fetchall()
            self.assertEqual([], rows)
            self.assertEqual(0, portrait_spy.await_count)

        # 2) rules_only fallback mode -> legitimate facts extract cleanly while irony/negation stay clean!
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            provider = _StaticSummaryProvider({})
            service = MemoryCompanionService(
                context=_HealthySummaryContext(provider),
                config=_base_config(memory_capture={"proposal_mode": "rules_only"}),
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None
            service._schedule_source_semantic_maintenance = lambda *args: None
            service._schedule_session_summary = lambda *args, **kwargs: None

            for idx, text in enumerate(("喜欢香菜才怪", "我喜欢香菜才怪", "我不是大学生", "我喜欢烤肉", "我是大学生")):
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u201",
                    scope="private",
                    platform="qq",
                    user_id="u201",
                    user_name="小陈",
                    bot_id="b1",
                    message_id=f"m-rules-{idx}",
                    message_text=text,
                )
                await service._capture_async(ctx, None, None, None)

            rows = service.store._conn.execute(
                "SELECT memory_type, content, metadata FROM memories WHERE subject_id='u201'"
            ).fetchall()
            values = [json.loads(r["metadata"]).get("profile_value") for r in rows]
            self.assertIn("烤肉", values)
            self.assertIn("大学生", values)
            for v in values:
                self.assertNotIn("香菜", str(v or ""))


if __name__ == "__main__":
    unittest.main()

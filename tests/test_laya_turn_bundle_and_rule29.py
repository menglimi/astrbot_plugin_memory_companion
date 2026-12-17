"""Comprehensive integration & contract tests for #192-lite (unified Laya turn bundle + Rule 29).

Verifies zero regression against #196 (3 emotion hints, cached summarizer health
check, rules_only bundle rejection) and #197 (HybridRecallGate .needs_recall,
recall_gate.mode="off" bypass, explicit recall bypass, no SessionContext->text
bug), plus Summarizer Rule 29 ``weight_adjustment`` authority and group
target-person guardrails.
"""

from __future__ import annotations

import ast
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.importance import ImportanceEvaluator
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.laya_turn_bundle import (
    SharedTurnIntentBundle,
    evaluate_recall_gate_with_bundle,
    evaluate_shared_recall_bundle,
    extract_laya_turn_bundle,
    invoke_hybrid_recall_gate_safely,
    map_bundle_tone_and_intimacy,
    normalize_laya_turn_bundle,
)
from astrbot_plugin_memory_companion.core.memory_tier import (
    TIER_IMPORTANT,
    TIER_NORMAL,
    apply_tier_to_record,
    classify_tier,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.recall_gate import (
    HybridRecallGate,
    RecallGateDecision,
    validate_authoritative_laya_bundle,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.summarizer import (
    MemorySummarizer,
    WEIGHT_ADJUSTMENT_ACTIONS,
    normalize_weight_adjustment,
)
from astrbot_plugin_memory_companion.core.turn_signal import analyze_turn_signal
from astrbot_plugin_memory_companion.core.visibility import (
    can_change_person_weight,
    message_requests_weight_change,
    parse_structured_weight_adjustment,
)


class _FakeEvent:
    def __init__(self, *, extras: dict | None = None, **attrs):
        self._extras = dict(extras or {})
        for k, v in attrs.items():
            setattr(self, k, v)

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)


class UnifiedLayaBundleContractTests(unittest.IsolatedAsyncioTestCase):
    def test_rejects_rules_only_and_non_authoritative_sources_consistently(self) -> None:
        for bad_source in ("rules_only", "fallback", "heuristic", "degraded", "invalid", "none"):
            raw = {
                "source": bad_source,
                "memory_recall_need": "none",
                "turn_tone": "distant",
                "turn_posture": "casual",
            }
            with self.subTest(source=bad_source):
                self.assertIsNone(normalize_laya_turn_bundle(raw))
                self.assertFalse(validate_authoritative_laya_bundle(raw))
                sig = analyze_turn_signal("我今天好累", laya_turn_bundle=raw)
                self.assertEqual("rules", sig.signal_source)

        # is_laya_bundle=False or authoritative=False rejected even with source="laya_bundle"
        self.assertIsNone(
            normalize_laya_turn_bundle({"source": "laya_bundle", "is_laya_bundle": False, "memory_recall_need": "none"})
        )
        self.assertIsNone(
            normalize_laya_turn_bundle({"source": "laya_bundle", "authoritative": False, "memory_recall_need": "none"})
        )

        # Missing memory_recall_need in evaluated_heads drops recall decision cleanly
        partial = normalize_laya_turn_bundle(
            {
                "source": "laya_bundle",
                "memory_recall_need": "none",
                "turn_tone": "stressed",
                "evaluated_heads": ["turn_tone"],
            }
        )
        self.assertIsNotNone(partial)
        self.assertEqual("", partial.memory_recall_need)
        self.assertFalse(partial.has_recall_decision)
        self.assertEqual("stressed", partial.turn_tone)

    def test_preserves_196_stressed_upset_distant_tones_and_atmosphere_hints(self) -> None:
        expected_snippets = {
            "stressed": "压力较大或偏疲惫",
            "upset": "委屈、难过或烦躁",
            "distant": "语气偏冷淡或保持距离",
        }
        for tone, expected_hint in expected_snippets.items():
            with self.subTest(tone=tone):
                bundle = normalize_laya_turn_bundle(
                    {"source": "laya_bundle", "turn_tone": tone, "turn_posture": "casual"}
                )
                self.assertIsNotNone(bundle)
                mapped_tone, _intimacy = map_bundle_tone_and_intimacy(bundle)
                self.assertEqual(tone, mapped_tone, f"Must NOT flatten {tone!r}")

                sig = analyze_turn_signal("今天事情好多", laya_turn_bundle=bundle)
                self.assertEqual(tone, sig.emotional_tone)
                self.assertEqual("laya_bundle", sig.signal_source)

                hint = InjectionComposer._atmosphere_hint(sig.emotional_tone, sig.intimacy_level)
                self.assertIn(expected_hint, hint)

    def test_turn_signal_does_not_fold_recall_need_none_into_low_information(self) -> None:
        sig = analyze_turn_signal(
            "还记得我上次说的话吗？",
            laya_turn_bundle={
                "source": "laya_bundle",
                "memory_recall_need": "none",
                "turn_tone": "neutral",
                "turn_posture": "casual",
            },
        )
        self.assertEqual("none", sig.memory_recall_need)
        self.assertFalse(sig.low_information, "turn_signal must NEVER fold recall_need=='none' into low_information=True")

    async def test_197_compat_mode_off_explicit_recall_bypass_needs_recall_and_no_ctx_as_text(self) -> None:
        none_bundle = {
            "source": "laya_bundle",
            "memory_recall_need": "none",
            "turn_tone": "neutral",
            "turn_posture": "casual",
        }

        # 1) recall_gate.mode="off" strictly overrides memory_recall_need="none"
        cfg_off = ConfigView({"recall_gate": {"mode": "off"}})
        ev_off = evaluate_shared_recall_bundle(
            laya_turn_bundle=none_bundle,
            text="哈哈",
            config=cfg_off,
        )
        self.assertTrue(ev_off.handled)
        self.assertTrue(ev_off.allow)
        self.assertEqual("recall_gate_off", ev_off.reason)

        gate_off = HybridRecallGate(cfg_off)
        dec_off = await gate_off.evaluate(
            "哈哈",
            event=_FakeEvent(extras={"_companion_v2_laya_turn_bundle": none_bundle}),
        )
        self.assertTrue(dec_off.needs_recall)
        self.assertEqual("recall_gate_off", dec_off.reason)

        # 2) Explicit structural date/ID recall reference overrides memory_recall_need="none"
        cfg_auto = ConfigView({"recall_gate": {"mode": "auto"}})
        ev_explicit = evaluate_shared_recall_bundle(
            laya_turn_bundle=none_bundle,
            text="2026-11-18 那天聊的内容？",
            config=cfg_auto,
        )
        self.assertTrue(ev_explicit.handled)
        self.assertTrue(ev_explicit.allow)
        self.assertEqual("explicit_recall_overrides_bundle", ev_explicit.reason)

        gate_auto = HybridRecallGate(cfg_auto)
        dec_explicit = await gate_auto.evaluate(
            "2026-11-18 那天聊的内容？",
            event=_FakeEvent(extras={"_companion_v2_laya_turn_bundle": none_bundle}),
        )
        self.assertTrue(dec_explicit.needs_recall)

        # 3) evaluate_recall_gate_with_bundle natively consumes #197 RecallGateDecision.needs_recall
        res_skip = await evaluate_recall_gate_with_bundle(
            fallback_gate=lambda: RecallGateDecision(
                needs_recall=False, recall_depth="none", source="local_rules", reason="phatic_short_turn"
            )
        )
        self.assertTrue(res_skip.handled)
        self.assertFalse(res_skip.allow)
        self.assertFalse(res_skip.needs_recall)
        self.assertEqual("none", res_skip.recall_depth)

        res_deep = await evaluate_recall_gate_with_bundle(
            fallback_gate=lambda: RecallGateDecision(
                needs_recall=True, recall_depth="deep", source="laya_bundle", reason="laya_bundle_deep"
            )
        )
        self.assertTrue(res_deep.handled)
        self.assertTrue(res_deep.allow)
        self.assertEqual("deep", res_deep.recall_depth)
        self.assertAlmostEqual(1.25, res_deep.top_k_multiplier)

        # 4) invoke_hybrid_recall_gate_safely rejects SessionContext passed as text
        ctx_obj = SessionContext(session_id="qq:FriendMessage:u1", scope="private", user_id="u1", message_text="嗯嗯")
        with self.assertRaises(TypeError):
            await invoke_hybrid_recall_gate_safely(gate_auto, text=ctx_obj)  # type: ignore[arg-type]

        dec_safe = await invoke_hybrid_recall_gate_safely(gate_auto, text="嗯嗯")
        self.assertFalse(dec_safe.needs_recall)

    def test_service_has_single_llm_summarizer_health_method_no_duplicate(self) -> None:
        paths = [ROOT / "core" / "service.py", *sorted((ROOT / "core" / "runtime").glob("*.py"))]
        defs: list[tuple[str, int]] = []
        bad_defs: list[tuple[str, int]] = []
        for path in paths:
            if not path.exists():
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name == "_llm_summarizer_active_and_healthy":
                        defs.append((path.name, node.lineno))
                    elif node.name == "_evaluate_turn_recall_gate":
                        bad_defs.append((path.name, node.lineno))
        self.assertEqual(1, len(defs), f"Expected exactly 1 _llm_summarizer_active_and_healthy, found {defs}")
        # Also confirm #192's conflicting _evaluate_turn_recall_gate does NOT exist
        self.assertEqual([], bad_defs)


class Rule29WeightAdjustmentAndAuthorityTests(unittest.IsolatedAsyncioTestCase):
    def test_summarizer_rule29_prompt_and_payload_normalization(self) -> None:
        summarizer = MemorySummarizer()
        rules = summarizer._piggyback_p0_closure_prompt_rules()
        fields = summarizer._piggyback_p0_closure_schema_fields()
        self.assertIn("29. weight_adjustment", rules)
        self.assertIn('"weight_adjustment"', fields)
        self.assertEqual(("boost", "demote", "forget", "none"), WEIGHT_ADJUSTMENT_ACTIONS)

        rows = [
            {
                "id": "ev-1",
                "scope": "private",
                "subject_id": "u1",
                "event_type": "user_message",
                "occurred_at": "2026-12-06T12:00:00+00:00",
                "content": "我们没那么熟，以后按普通朋友相处吧。",
                "metadata": {"sender_name": "林溪"},
            }
        ]
        normalized = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "林溪明确表示双方没那么熟，希望按普通朋友相处。",
                "summary_refs": ["ev-1"],
                "importance": 0.72,
                "memory_tier": "important",
                "weight_adjustment": {
                    "action": "demote",
                    "target": "u1",
                    "reason": "用户明确要求按普通朋友相处",
                },
            },
            rows,
        )
        self.assertEqual("demote", normalized["weight_adjustment"]["action"])
        self.assertEqual("u1", normalized["weight_adjustment"]["target"])
        self.assertTrue(normalized["_weight_adjustment_structured"])
        self.assertTrue(normalized["_llm_structured_authoritative"])
        self.assertTrue(normalized["_llm_importance_explicit"])

        # Invalid action falls back safely to none
        self.assertEqual(
            {"action": "none", "target": "", "reason": ""},
            normalize_weight_adjustment({"action": "delete_all", "target": "u1"}),
        )

    def test_visibility_weight_adjustment_authority_prevents_quote_false_positives(self) -> None:
        # Schema-first (zero Chinese weight lexicon): third-party quotes never false-positive
        # without an authoritative structured weight_adjustment verdict.
        quote_text = "同事说他俩没那么熟，以后按普通朋友相处"
        self.assertFalse(message_requests_weight_change(quote_text))
        self.assertFalse(
            message_requests_weight_change(quote_text, weight_adjustment={"action": "none"})
        )
        self.assertFalse(
            message_requests_weight_change(
                quote_text, weight_adjustment={"action": "none"}, rules_only=True
            )
        )
        self.assertTrue(
            message_requests_weight_change(
                "", weight_adjustment={"action": "demote", "target": "u1", "reason": "明确要求疏远"}
            )
        )
        self.assertIsNone(parse_structured_weight_adjustment({"action": "bogus"}))

        # H6 group safety: group NEVER allows boost even with structured weight_adjustment
        grp_ctx = SessionContext(
            session_id="qq:GroupMessage:g1", scope="group", group_id="g1", user_id="u1", platform="qq"
        )
        dec_grp_boost = can_change_person_weight(
            grp_ctx,
            ConfigView({"persona_memory": {"weight_enabled": True}}),
            action="set",
            target_weight=60,
            current_weight=40,
            weight_adjustment={"action": "boost", "target": "u1", "reason": "聊得开心"},
        )
        self.assertFalse(dec_grp_boost.allowed)

        # Group DOES allow lowering when speaker explicitly asked via Rule 29 demote
        dec_grp_demote = can_change_person_weight(
            grp_ctx,
            ConfigView({"persona_memory": {"weight_enabled": True}}),
            action="set",
            target_weight=25,
            current_weight=40,
            weight_adjustment={"action": "demote", "target": "u1", "reason": "按普通朋友相处"},
        )
        self.assertTrue(dec_grp_demote.allowed)

    async def test_service_apply_summary_weight_adjustment_private_and_group_target_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = MemoryCompanionService(
                context=None,
                config={"persona_memory": {"weight_enabled": True}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            try:
                # 1) Private chat: boost and demote work cleanly
                priv_ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    user_id="u1",
                    bot_id="bot-1",
                    platform="qq",
                )
                await service.store.set_person_weight(user_id="u1", weight=50, platform="qq", bot_id="bot-1")
                res_boost = await service._apply_summary_weight_adjustment(
                    priv_ctx,
                    {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "关系拉近"}},
                    "batch-1",
                    [{"event_type": "user_message", "subject_id": "u1", "content": "以后叫我小溪吧"}],
                    evidence_gate_passed=True,
                )
                self.assertTrue(res_boost["applied"])
                self.assertEqual(58, res_boost["after"])

                res_demote = await service._apply_summary_weight_adjustment(
                    priv_ctx,
                    {"weight_adjustment": {"action": "demote", "target": "u1", "reason": "按普通朋友相处"}},
                    "batch-2",
                    [{"event_type": "user_message", "subject_id": "u1", "content": "按普通朋友相处吧"}],
                    evidence_gate_passed=True,
                )
                self.assertTrue(res_demote["applied"])
                self.assertEqual(43, res_demote["after"])

                # 2) Group chat target-person guard:
                grp_ctx = SessionContext(
                    session_id="qq:GroupMessage:g1",
                    scope="group",
                    group_id="g1",
                    user_id="u1",
                    bot_id="bot-1",
                    platform="qq",
                )
                await service.store.set_person_weight(user_id="u1", weight=50, platform="qq", bot_id="bot-1")
                await service.store.set_person_weight(user_id="u2", weight=50, platform="qq", bot_id="bot-1")
                multi_rows = [
                    {"event_type": "user_message", "subject_id": "u1", "content": "我们没那么熟"},
                    {"event_type": "user_message", "subject_id": "u2", "content": "哈哈真的吗"},
                ]

                # 2a) Group boost is rejected
                res_g_boost = await service._apply_summary_weight_adjustment(
                    grp_ctx,
                    {"weight_adjustment": {"action": "boost", "target": "u1", "reason": "拉近"}},
                    "batch-g1",
                    multi_rows,
                )
                self.assertFalse(res_g_boost["applied"])

                # 2b) Ambiguous target ("speaker" / "") in multi-speaker group is REJECTED
                res_g_ambig = await service._apply_summary_weight_adjustment(
                    grp_ctx,
                    {"weight_adjustment": {"action": "demote", "target": "speaker", "reason": "没那么熟"}},
                    "batch-g2",
                    multi_rows,
                )
                self.assertFalse(res_g_ambig["applied"])
                self.assertEqual("group_target_ambiguous_or_not_speaker", res_g_ambig["code"])

                # 2c) Non-participant third-party target ("u999") in group is REJECTED
                res_g_third = await service._apply_summary_weight_adjustment(
                    grp_ctx,
                    {"weight_adjustment": {"action": "demote", "target": "u999", "reason": "第三方"}},
                    "batch-g3",
                    multi_rows,
                )
                self.assertFalse(res_g_third["applied"])
                self.assertEqual("group_target_ambiguous_or_not_speaker", res_g_third["code"])

                # 2d) Verified speaking target ("u1") demote IS applied ONLY to u1, leaving u2 untouched
                res_g_ok = await service._apply_summary_weight_adjustment(
                    grp_ctx,
                    {"weight_adjustment": {"action": "demote", "target": "u1", "reason": "本人要求疏远"}},
                    "batch-g4",
                    multi_rows,
                )
                self.assertTrue(res_g_ok["applied"])
                self.assertEqual("u1", res_g_ok["target"])
                self.assertEqual(35, res_g_ok["after"])
                w_u2 = await service.store.person_weight(user_id="u2", platform="qq", bot_id="bot-1")
                self.assertEqual(50, int(w_u2["weight"]))
            finally:
                service.close()

    def test_authoritative_importance_and_memory_tier_preserve_guardrails(self) -> None:
        evaluator = ImportanceEvaluator()
        rec = MemoryRecord(
            id="m-auth-1",
            memory_type="conversation_summary",
            content="只是随口说了句明天可能会下雨。",
            importance=0.31,
            reality_level="llm_summary",
            metadata={
                "llm_structured_authoritative": True,
                "llm_importance": 0.31,
                "llm_memory_tier": "normal",
                "evidence_gate_passed": True,
            },
        )
        evaluator.calibrate(rec, source="conversation_summary")
        self.assertAlmostEqual(0.31, rec.importance, places=3)
        self.assertEqual("llm_authoritative", rec.metadata["importance_authority"])

        tier = apply_tier_to_record(rec)
        self.assertEqual(TIER_NORMAL, tier)
        self.assertEqual("llm_authoritative", rec.metadata["memory_tier_source"])

        # Group imprint still capped at important
        grp_tier = classify_tier(
            content="重要群事件",
            scope="group",
            confidence=0.95,
            metadata={"llm_structured_authoritative": True, "llm_memory_tier": "imprint"},
        )
        self.assertEqual(TIER_IMPORTANT, grp_tier)


if __name__ == "__main__":
    unittest.main()

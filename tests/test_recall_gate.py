"""Comprehensive tests for HybridRecallGate, LayaDecisionPort bus, and service wiring."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import numbers
from pathlib import Path
import sys
import tempfile
import time
import types
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.recall_gate import (
    CORE_REPLY_CONTEXT_EXTRA,
    DEFAULT_RECALL_GATE_MODE,
    DEFAULT_RECALL_GATE_TIMEOUT_SECONDS,
    LAYA_DECISION_PORT_ATTR,
    MAX_RECALL_GATE_TIMEOUT_SECONDS,
    MIN_RECALL_GATE_TIMEOUT_SECONDS,
    TURN_INTENT_BUNDLE_EXTRA,
    HybridRecallGate,
    extract_turn_intent_recall_need,
    is_obvious_phatic_turn,
    is_paid_decision_provider,
    resolve_astrbot_decision_target,
    resolve_recall_gate_mode,
    resolve_recall_gate_timeout,
    validate_authoritative_laya_bundle,
)


def _ensure_astrbot_stub_for_bare_python() -> None:
    """Provide minimal astrbot.api logger stub only when running under bare Python."""
    if "astrbot" in sys.modules:
        return
    try:
        import astrbot  # noqa: F401
        return
    except ImportError:
        pass
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.logger = logging.getLogger("astrbot.test_stub")
    astrbot_mod.api = api_mod
    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod


class _EventWithExtras:
    def __init__(self, extras: dict | None = None) -> None:
        self._extras = dict(extras or {})

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)


@dataclass(frozen=True)
class _FakeTurnIntentBundle:
    memory_recall_need: str = "light"
    source: str = "laya_bundle"
    evaluated_heads: tuple[str, ...] = ("turn_posture", "turn_tone", "memory_recall_need")

    @property
    def is_laya_bundle(self) -> bool:
        return self.source == "laya_bundle"

    def has_head(self, head: str) -> bool:
        return self.is_laya_bundle and head in self.evaluated_heads


class _StrictBooleanQuestion:
    """Mirrors stock AstrBot <= v4.29.4 DecisionBooleanQuestion(instructions) with NO criteria kwarg."""

    def __init__(self, instructions: str) -> None:
        self.instructions = instructions


class _FakeFloat32Scalar(numbers.Real):
    """Lightweight numbers.Real stand-in mimicking numpy.float32 without requiring numpy."""

    def __init__(self, value: float) -> None:
        self._v = float(value)

    def __float__(self) -> float:
        return self._v

    def __trunc__(self) -> int:
        return int(self._v)

    def __floor__(self) -> int:
        import math

        return math.floor(self._v)

    def __ceil__(self) -> int:
        import math

        return math.ceil(self._v)

    def __round__(self, ndigits=None):
        return round(self._v, ndigits)

    def __floordiv__(self, other):
        return self._v // float(other)

    def __rfloordiv__(self, other):
        return float(other) // self._v

    def __mod__(self, other):
        return self._v % float(other)

    def __rmod__(self, other):
        return float(other) % self._v

    def __lt__(self, other):
        return self._v < float(other)

    def __le__(self, other):
        return self._v <= float(other)

    def __eq__(self, other):
        return self._v == float(other)

    def __add__(self, other):
        return self._v + float(other)

    def __radd__(self, other):
        return float(other) + self._v

    def __neg__(self):
        return -self._v

    def __pos__(self):
        return +self._v

    def __mul__(self, other):
        return self._v * float(other)

    def __rmul__(self, other):
        return float(other) * self._v

    def __truediv__(self, other):
        return self._v / float(other)

    def __rtruediv__(self, other):
        return float(other) / self._v

    def __pow__(self, exponent):
        return self._v ** float(exponent)

    def __rpow__(self, base):
        return float(base) ** self._v

    def __abs__(self):
        return abs(self._v)


class RecallGateSchemaAndConfigTests(unittest.TestCase):
    def test_schema_exposes_configurable_recall_gate_keys_and_bounds(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("recall_gate", schema)
        items = schema["recall_gate"]["items"]

        mode_entry = items["mode"]
        self.assertEqual("string", mode_entry["type"])
        self.assertEqual("短寒暄智能跳检模式", mode_entry["description"])
        self.assertEqual("auto", mode_entry["default"])
        self.assertEqual(["auto", "laya_only", "rules_only", "off"], mode_entry["options"])
        self.assertIn("陪伴插件的意图理解", mode_entry["hint"])
        self.assertNotIn("TurnIntentBundle", mode_entry["hint"])
        self.assertIn("语义召回门控模式", mode_entry.get("search_aliases", []))

        timeout_entry = items["timeout_seconds"]
        self.assertEqual("float", timeout_entry["type"])
        self.assertEqual("语义召回门控超时（秒）", timeout_entry["description"])
        self.assertAlmostEqual(1.2, timeout_entry["default"])
        self.assertAlmostEqual(0.3, timeout_entry["min"])
        self.assertAlmostEqual(5.0, timeout_entry["max"])

    def test_config_resolvers_respect_defaults_custom_values_and_clamping(self) -> None:
        self.assertEqual(DEFAULT_RECALL_GATE_MODE, resolve_recall_gate_mode(ConfigView({})))
        self.assertAlmostEqual(
            DEFAULT_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({})),
        )
        self.assertEqual("laya_only", resolve_recall_gate_mode(ConfigView({"recall_gate": {"mode": "laya_only"}})))
        self.assertEqual("rules_only", resolve_recall_gate_mode(ConfigView({"recall_gate": {"mode": "RULES_ONLY"}})))
        self.assertEqual("off", resolve_recall_gate_mode(ConfigView({"recall_gate": {"mode": "off"}})))
        self.assertEqual("auto", resolve_recall_gate_mode(ConfigView({"recall_gate": {"mode": "invalid"}})))

        self.assertAlmostEqual(2.5, resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": 2.5}})))
        self.assertAlmostEqual(
            MIN_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": 0.05}})),
        )
        self.assertAlmostEqual(
            MAX_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": 12.0}})),
        )
        self.assertAlmostEqual(
            DEFAULT_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": "bad"}})),
        )
        self.assertAlmostEqual(
            DEFAULT_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": -1.0}})),
        )
        # bool must be rejected (in Python isinstance(True, int) is True -> float(True) == 1.0).
        self.assertAlmostEqual(
            DEFAULT_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": True}})),
        )
        self.assertAlmostEqual(
            DEFAULT_RECALL_GATE_TIMEOUT_SECONDS,
            resolve_recall_gate_timeout(ConfigView({"recall_gate": {"timeout_seconds": False}})),
        )


class HybridRecallGateTests(unittest.IsolatedAsyncioTestCase):
    # (a) TurnIntentBundle none / light / deep zero-HTTP reuse
    async def test_turn_intent_bundle_zero_http_reuse_none_light_deep(self) -> None:
        port = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=AsyncMock(side_effect=AssertionError("port should not be called when bundle is present")),
        )
        decision_service = SimpleNamespace(
            ask=AsyncMock(side_effect=AssertionError("astrbot decision should not be called when bundle is present")),
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port}, decision=decision_service)
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx)

        for need, expected_recall in (("none", False), ("light", True), ("deep", True)):
            with self.subTest(memory_recall_need=need):
                event = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need=need)})
                verdict = await gate.evaluate("好的呢", event=event)
                self.assertEqual(expected_recall, verdict.needs_recall)
                self.assertEqual(need, verdict.recall_depth)
                self.assertEqual("turn_intent_bundle", verdict.source)
                self.assertEqual(f"bundle_memory_recall_{need}", verdict.reason)

        port.ask_boolean.assert_not_awaited()
        decision_service.ask.assert_not_awaited()

    async def test_turn_intent_bundle_from_core_reply_context_and_fallback_ignored(self) -> None:
        nested_event = _EventWithExtras(
            {
                CORE_REPLY_CONTEXT_EXTRA: {
                    "prepared": {
                        "laya_turn_bundle": {
                            "source": "laya_bundle",
                            "evaluated_heads": ["turn_tone", "memory_recall_need"],
                            "memory_recall_need": "none",
                        }
                    }
                }
            }
        )
        self.assertEqual("none", extract_turn_intent_recall_need(nested_event))
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}))
        verdict = await gate.evaluate("今天天气不错", event=nested_event)
        self.assertFalse(verdict.needs_recall)
        self.assertEqual("turn_intent_bundle", verdict.source)

        # Fallback bundle must NOT be trusted as a Laya verdict
        fallback_event = _EventWithExtras(
            {TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="none", source="fallback")}
        )
        self.assertIsNone(extract_turn_intent_recall_need(fallback_event))
        verdict2 = await gate.evaluate("明天喝什么咖啡", event=fallback_event)
        self.assertTrue(verdict2.needs_recall)
        self.assertEqual("local_rules", verdict2.source)

    async def test_explicit_recall_cue_overrides_bundle_none(self) -> None:
        event = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="none")})
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}))
        verdict = await gate.evaluate("2026-11-18 那天聊的事", event=event)
        self.assertTrue(verdict.needs_recall)
        self.assertEqual("explicit_recall_bypass", verdict.source)

    # (b) Shared LayaDecisionPort bus delegation & circuit-open fail-open
    async def test_shared_laya_decision_port_delegation_and_custom_timeout(self) -> None:
        recorded_calls: list[dict] = []

        async def fake_ask_boolean(
            question_name: str,
            instructions: str,
            state: str,
            *,
            logical_source: str = "external_plugin",
            timeout_seconds: float | None = None,
            true_criteria: str = "",
            false_criteria: str = "",
        ) -> dict:
            recorded_calls.append(
                {
                    "question_name": question_name,
                    "instructions": instructions,
                    "state": state,
                    "logical_source": logical_source,
                    "timeout_seconds": timeout_seconds,
                    "true_criteria": true_criteria,
                    "false_criteria": false_criteria,
                }
            )
            payload = json.loads(state)
            needs = "咖啡" in payload["current_message"]
            return {
                "status": "ok",
                "answer": needs,
                "confidence": 0.94,
                "mode": "remote",
                "elapsed_ms": 18,
            }

        port = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed", "cooldown_remaining_seconds": 0.0, "consecutive_failures": 0},
            ask_boolean=fake_ask_boolean,
        )
        astrbot_decision = SimpleNamespace(
            ask=AsyncMock(side_effect=AssertionError("AstrBot provider must not be called when Laya port succeeds"))
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port}, decision=astrbot_decision)
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 2.4}}),
            context=ctx,
        )

        v_skip = await gate.evaluate("晚安啦", scope="private")
        self.assertFalse(v_skip.needs_recall)
        self.assertEqual("laya_decision_port", v_skip.source)
        self.assertEqual("none", v_skip.recall_depth)
        self.assertEqual("remote", v_skip.backend_mode)
        self.assertAlmostEqual(2.4, v_skip.timeout_seconds)

        v_need = await gate.evaluate("我常喝什么咖啡", scope="private")
        self.assertTrue(v_need.needs_recall)
        self.assertEqual("laya_decision_port", v_need.source)
        self.assertEqual("light", v_need.recall_depth)

        self.assertEqual(2, len(recorded_calls))
        self.assertEqual("needs_long_term_recall", recorded_calls[0]["question_name"])
        self.assertEqual("memory_companion.recall_gate", recorded_calls[0]["logical_source"])
        # Inner port timeout is strictly shorter (timeout - 0.15s) than outer watchdog (timeout + 0.05s)
        # so the shared port observes TimeoutError and reliably increments its circuit breaker.
        self.assertAlmostEqual(2.25, recorded_calls[0]["timeout_seconds"])
        self.assertTrue(recorded_calls[0]["true_criteria"])
        self.assertTrue(recorded_calls[0]["false_criteria"])
        astrbot_decision.ask.assert_not_awaited()

    async def test_shared_laya_decision_port_circuit_open_fails_open(self) -> None:
        # Case 1: breaker_state() reports open:
        # - substantive turn fails open (needs_recall=True) without calling ask_boolean
        # - pure phatic turn in mode="auto" drops to 0ms local phatic skip (needs_recall=False)
        # - pure phatic turn in mode="laya_only" still fails open (needs_recall=True)
        ask_mock = AsyncMock(side_effect=AssertionError("ask_boolean must not be called while breaker is open"))
        port_open = SimpleNamespace(
            is_ready=lambda: False,
            breaker_state=lambda: {"state": "open", "cooldown_remaining_seconds": 14.5, "consecutive_failures": 3},
            ask_boolean=ask_mock,
        )
        ctx_open = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port_open})
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx_open)

        verdict_sub = await gate.evaluate("今天有点累")
        self.assertTrue(verdict_sub.needs_recall)
        self.assertEqual("laya_decision_port_fallback", verdict_sub.source)
        self.assertEqual("laya_circuit_open", verdict_sub.fallback_reason)

        verdict_phatic = await gate.evaluate("嗯嗯")
        self.assertFalse(verdict_phatic.needs_recall)
        self.assertEqual("local_rules", verdict_phatic.source)
        self.assertEqual("laya_circuit_open_local_phatic", verdict_phatic.fallback_reason)

        verdict_laya_only = await gate.evaluate("嗯嗯", mode_override="laya_only")
        self.assertTrue(verdict_laya_only.needs_recall)
        self.assertEqual("laya_decision_port_fallback", verdict_laya_only.source)
        self.assertEqual("laya_circuit_open", verdict_laya_only.fallback_reason)
        ask_mock.assert_not_awaited()

        # Case 2: ask_boolean itself returns skipped/laya_circuit_open
        port_race = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=AsyncMock(return_value={"status": "skipped", "answer": None, "reason": "laya_circuit_open"}),
        )
        ctx_race = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port_race})
        verdict_race_sub = await gate.evaluate("周末安排", context=ctx_race)
        self.assertTrue(verdict_race_sub.needs_recall)
        self.assertEqual("laya_decision_port_fallback", verdict_race_sub.source)
        self.assertEqual("laya_circuit_open", verdict_race_sub.fallback_reason)

        verdict_race_phatic = await gate.evaluate("哈哈哈", context=ctx_race)
        self.assertFalse(verdict_race_phatic.needs_recall)
        self.assertEqual("local_rules", verdict_race_phatic.source)
        self.assertEqual("laya_circuit_open_local_phatic", verdict_race_phatic.fallback_reason)

    async def test_shared_laya_port_disabled_cascades_to_astrbot_or_local_rules(self) -> None:
        port_disabled = SimpleNamespace(
            is_ready=lambda: False,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=AsyncMock(side_effect=AssertionError("disabled port should not be called")),
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port_disabled})
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx)
        verdict = await gate.evaluate("嗯嗯")
        self.assertFalse(verdict.needs_recall)
        self.assertEqual("local_rules", verdict.source)

        # All PC-emitted skipped capability/availability reason codes must cascade cleanly to Tier 3 / Tier 4.
        for skip_reason in (
            "laya_unavailable",
            "laya_custom_questions_unsupported",
            "laya_client_unsupported",
            "laya_initializing",
            "laya_gpu_unavailable",
        ):
            with self.subTest(skip_reason=skip_reason):
                port_skip = SimpleNamespace(
                    is_ready=lambda: True,
                    breaker_state=lambda: {"state": "closed"},
                    ask_boolean=AsyncMock(return_value={"status": "skipped", "answer": None, "reason": skip_reason}),
                )
                ctx_skip = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port_skip})
                v = await gate.evaluate("哈哈", context=ctx_skip)
                self.assertFalse(v.needs_recall)
                self.assertEqual("local_rules", v.source)
                self.assertEqual("phatic_short_turn", v.reason)

    # (c) AstrBot DecisionBooleanQuestion instructions-folded criteria (zero TypeError) & float32 compat
    async def test_astrbot_decision_boolean_folds_criteria_into_instructions_no_typeerror(self) -> None:
        captured: dict = {}

        async def fake_ask(questions, state):
            captured["questions"] = questions
            captured["state"] = state
            return {"needs_long_term_recall": SimpleNamespace(probability=_FakeFloat32Scalar(0.14))}

        provider = SimpleNamespace(id="sys1", provider_config={"type": "system_one_decision"})
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])
        ctx = SimpleNamespace(provider_manager=pm, decision=SimpleNamespace(ask=fake_ask))
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx)

        with patch(
            "astrbot_plugin_memory_companion.core.recall_gate._resolve_decision_boolean_question_cls",
            return_value=_StrictBooleanQuestion,
        ):
            verdict = await gate.evaluate("好的呀")

        self.assertFalse(verdict.needs_recall)
        self.assertEqual("astrbot_decision_provider", verdict.source)
        self.assertEqual("none", verdict.recall_depth)
        self.assertIn("needs_long_term_recall", captured["questions"])
        q = captured["questions"]["needs_long_term_recall"]
        self.assertIsInstance(q, _StrictBooleanQuestion)
        self.assertIn("需要检索", q.instructions)
        self.assertIn("无需检索", q.instructions)
        self.assertEqual("好的呀", captured["state"]["current_message"])

    async def test_astrbot_float32_compat_recovers_strict_1e9_rejection(self) -> None:
        # 1. Float32 noul slightly above 1.0 (1.0000001) rejected by stock AstrBot <= v4.29.4
        err_bool_hi = RuntimeError(
            'System One endpoint returned an invalid boolean answer for needs_long_term_recall: {"noul": 1.0000001}'
        )
        # 2. Float32 noul slightly below 0.0 (-1e-7) rejected by stock AstrBot <= v4.29.4
        err_bool_lo = RuntimeError(
            'System One endpoint returned an invalid boolean answer for needs_long_term_recall: {"noul": -1e-7}'
        )
        # 3. Float32 softmax choice probability sum = 0.99999995 (fails rel_tol=1e-9, passes 1e-3)
        err_choice_sum = RuntimeError(
            "System One endpoint returned an invalid choice answer for needs_long_term_recall: "
            '{"choice": "false", "confidence": 0.92, "probabilities": {"true": 0.08000001, "false": 0.91999994}}'
        )
        # 4. Genuinely corrupt out-of-range value (1.5) MUST fail open!
        err_corrupt = RuntimeError(
            'System One endpoint returned an invalid boolean answer for needs_long_term_recall: {"noul": 1.5}'
        )

        provider = SimpleNamespace(id="sys1", provider_config={"type": "system_one_decision"})
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])

        for exc, msg, expected_recall, expected_source in (
            (err_bool_hi, "嗯嗯", True, "astrbot_decision_provider"),
            (err_bool_lo, "嗯嗯", False, "astrbot_decision_provider"),
            (err_choice_sum, "嗯嗯", False, "astrbot_decision_provider"),
            (err_corrupt, "周末去哪", True, "astrbot_decision_fallback"),
        ):
            with self.subTest(error=str(exc)[:60]):
                ctx = SimpleNamespace(
                    provider_manager=pm,
                    decision=SimpleNamespace(ask=AsyncMock(side_effect=exc)),
                )
                gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx)
                verdict = await gate.evaluate(msg)
                self.assertEqual(expected_recall, verdict.needs_recall)
                self.assertEqual(expected_source, verdict.source)

    async def test_astrbot_float32_truncated_error_retries_system_one_tolerantly(self) -> None:
        truncated_err = RuntimeError(
            'System One endpoint returned an invalid boolean answer for needs_long_term_recall: {"noul": 0.04...'
        )
        posted: list[dict] = []

        class _FakeResp:
            content = b'{"answers":{"needs_long_term_recall":{"noul":-0.0000001}}}'

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {"answers": {"needs_long_term_recall": {"noul": -1e-7}}}

        async def fake_post(url, *, json=None, timeout=None):
            posted.append({"url": url, "json": json, "timeout": timeout})
            return _FakeResp()

        provider = SimpleNamespace(
            id="sys1",
            base_url="http://127.0.0.1:8080/v1/systemone",
            model="laya-test",
            provider_config={"type": "system_one_decision", "api_base": "http://127.0.0.1:8080/v1"},
            client=SimpleNamespace(post=fake_post, is_closed=False),
        )
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])
        ctx = SimpleNamespace(
            provider_manager=pm,
            decision=SimpleNamespace(ask=AsyncMock(side_effect=truncated_err)),
        )
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 1.6}}),
            context=ctx,
        )
        verdict = await gate.evaluate("晚安")
        self.assertFalse(verdict.needs_recall)
        self.assertEqual("astrbot_decision_provider", verdict.source)
        self.assertEqual("astrbot_float32_compat", verdict.backend_mode)
        self.assertEqual(1, len(posted))
        self.assertTrue(posted[0]["url"].endswith("/systemone"))
        self.assertLessEqual(posted[0]["timeout"], 1.6)

    # (d) Configurable modes: off / rules_only / laya_only / auto
    async def test_modes_off_rules_only_and_laya_only(self) -> None:
        port = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=AsyncMock(return_value={"status": "ok", "answer": False, "confidence": 0.9}),
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})

        # off: disabled, always recalls, zero calls
        gate_off = HybridRecallGate(ConfigView({"recall_gate": {"mode": "off"}}), context=ctx)
        v_off = await gate_off.evaluate("嗯嗯")
        self.assertTrue(v_off.needs_recall)
        self.assertEqual("disabled", v_off.source)
        port.ask_boolean.assert_not_awaited()

        # rules_only: ignores port & bundle, runs 0ms structural rules
        bundle_event = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="deep")})
        gate_rules = HybridRecallGate(ConfigView({"recall_gate": {"mode": "rules_only"}}), context=ctx)
        v_rules_skip = await gate_rules.evaluate("哈哈哈", event=bundle_event)
        self.assertFalse(v_rules_skip.needs_recall)
        self.assertEqual("local_rules", v_rules_skip.source)
        v_rules_keep = await gate_rules.evaluate("明天去哪吃火锅")
        self.assertTrue(v_rules_keep.needs_recall)
        self.assertEqual("local_rules", v_rules_keep.source)
        port.ask_boolean.assert_not_awaited()

        # laya_only without port or AstrBot decision provider: fails open, NEVER uses local rules
        gate_laya_only = HybridRecallGate(ConfigView({"recall_gate": {"mode": "laya_only"}}), context=None)
        v_laya = await gate_laya_only.evaluate("嗯嗯")
        self.assertTrue(v_laya.needs_recall)
        self.assertEqual("laya_only_fallback", v_laya.source)
        self.assertEqual("decision_backend_unavailable", v_laya.fallback_reason)

    # (e) Standalone mode without private_companion
    async def test_standalone_mode_without_private_companion_zero_warnings(self) -> None:
        # Ensure no companion_v2 port module is registered
        bare_pm = SimpleNamespace(curr_decision_provider_inst=None, decision_provider_insts=[])
        bare_ctx = SimpleNamespace(
            provider_manager=bare_pm,
            decision=SimpleNamespace(ask=AsyncMock(side_effect=AssertionError("must not call unconfigured provider"))),
        )
        gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=bare_ctx)

        for phatic in ("嗯嗯", "哈哈哈", "666", "ok", "hhh", "拜拜", "哦哦", "..."):
            with self.subTest(phatic=phatic):
                self.assertTrue(is_obvious_phatic_turn(phatic))
                verdict = await gate.evaluate(phatic)
                self.assertFalse(verdict.needs_recall)
                self.assertEqual("local_rules", verdict.source)
                self.assertAlmostEqual(1.2, verdict.timeout_seconds)

        for substantive in ("今天好累", "明天几点出发？", "你喜欢什么歌", "帮我记一下牛奶", "晚安对了明天叫我"):
            with self.subTest(substantive=substantive):
                verdict = await gate.evaluate(substantive)
                self.assertTrue(verdict.needs_recall)

        # Long message (> 20 chars) bypasses gate in 0ms
        long_verdict = await gate.evaluate("今天下午和朋友去公园散步顺便喝了一杯拿铁心情特别好")
        self.assertTrue(long_verdict.needs_recall)
        self.assertEqual("length_bypass", long_verdict.source)
        bare_ctx.decision.ask.assert_not_awaited()

    # (f) Fail-open safety on timeout & unexpected exceptions
    async def test_fail_open_on_port_timeout_and_exception(self) -> None:
        async def slow_port(*_args, **_kwargs):
            await asyncio.sleep(2.0)
            return {"status": "ok", "answer": False}

        ctx_slow = SimpleNamespace(
            **{
                LAYA_DECISION_PORT_ATTR: SimpleNamespace(
                    is_ready=lambda: True,
                    breaker_state=lambda: {"state": "closed"},
                    ask_boolean=slow_port,
                )
            }
        )
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.3}}),
            context=ctx_slow,
        )
        # Substantive message strictly fails open on port timeout.
        v_timeout = await gate.evaluate("今天有点累")
        self.assertTrue(v_timeout.needs_recall)
        self.assertEqual("laya_decision_port_fallback", v_timeout.source)
        self.assertEqual("laya_port_timeout", v_timeout.fallback_reason)
        self.assertAlmostEqual(0.3, v_timeout.timeout_seconds)

        # Obvious pure phatic falls back to 0ms local rule in auto mode on timeout.
        v_timeout_phatic = await gate.evaluate("嗯嗯")
        self.assertFalse(v_timeout_phatic.needs_recall)
        self.assertEqual("local_rules", v_timeout_phatic.source)
        self.assertEqual("laya_port_timeout_local_phatic", v_timeout_phatic.fallback_reason)

        ctx_boom = SimpleNamespace(
            **{
                LAYA_DECISION_PORT_ATTR: SimpleNamespace(
                    is_ready=lambda: True,
                    breaker_state=lambda: {"state": "closed"},
                    ask_boolean=AsyncMock(side_effect=RuntimeError("connection reset")),
                )
            }
        )
        v_err = await gate.evaluate("今天有点累", context=ctx_boom)
        self.assertTrue(v_err.needs_recall)
        self.assertEqual("laya_decision_port_fallback", v_err.source)
        self.assertEqual("laya_port_error:RuntimeError", v_err.fallback_reason)

    async def test_fail_open_on_astrbot_timeout_and_exception(self) -> None:
        async def slow_ask(_questions, _state):
            await asyncio.sleep(2.0)
            return {}

        provider = SimpleNamespace(id="sys1", provider_config={"type": "system_one_decision"})
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])

        ctx_slow = SimpleNamespace(provider_manager=pm, decision=SimpleNamespace(ask=slow_ask))
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.3}}),
            context=ctx_slow,
        )
        v_timeout = await gate.evaluate("周末去哪玩")
        self.assertTrue(v_timeout.needs_recall)
        self.assertEqual("astrbot_decision_fallback", v_timeout.source)
        self.assertEqual("astrbot_decision_timeout", v_timeout.fallback_reason)

        v_timeout_phatic = await gate.evaluate("哈哈哈")
        self.assertFalse(v_timeout_phatic.needs_recall)
        self.assertEqual("local_rules", v_timeout_phatic.source)
        self.assertEqual("astrbot_decision_timeout_local_phatic", v_timeout_phatic.fallback_reason)

        ctx_err = SimpleNamespace(
            provider_manager=pm,
            decision=SimpleNamespace(ask=AsyncMock(side_effect=ValueError("bad gateway"))),
        )
        v_err = await gate.evaluate("周末去哪玩", context=ctx_err)
        self.assertTrue(v_err.needs_recall)
        self.assertEqual("astrbot_decision_fallback", v_err.source)
        self.assertEqual("astrbot_decision_error:ValueError", v_err.fallback_reason)

    async def test_timeout_gap_allows_shared_breaker_counting_and_excludes_hook_budget(self) -> None:
        from astrbot_plugin_memory_companion.core.latency import (
            _ACTIVE_MEMORY_HOOK_BUDGET,
            await_with_memory_hook_budget,
        )

        # 1. Inner timeout (timeout - 0.15s) fires inside PC port BEFORE outer watchdog (timeout + 0.05s),
        #    so the shared port catches TimeoutError (NOT CancelledError) and reliably trips its breaker!
        class _SharedPortWithBreaker:
            def __init__(self) -> None:
                self.failures = 0
                self.cancelled_count = 0
                self.calls = 0

            def breaker_state(self) -> dict[str, object]:
                return {"state": "open" if self.failures >= 3 else "closed", "consecutive_failures": self.failures}

            def is_ready(self) -> bool:
                return self.failures < 3

            async def ask_boolean(self, _q: str, _i: str, _s: str, *, timeout_seconds: float = 1.0, **_kw):
                self.calls += 1
                try:
                    await asyncio.wait_for(asyncio.sleep(5.0), timeout=timeout_seconds)
                except asyncio.TimeoutError:
                    self.failures += 1
                    return {"status": "failed", "answer": None, "reason": "laya_timeout"}
                except asyncio.CancelledError:
                    self.cancelled_count += 1
                    raise

        shared_port = _SharedPortWithBreaker()
        ctx_breaker = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: shared_port})
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.35}}),
            context=ctx_breaker,
        )
        for _ in range(3):
            v = await gate.evaluate("今天忙啥呢")
            self.assertTrue(v.needs_recall)
        self.assertEqual(0, shared_port.cancelled_count)
        self.assertEqual(3, shared_port.failures)

        # 4th call sees open breaker in < 10ms without calling ask_boolean again!
        t0 = time.perf_counter()
        v_open_phatic = await gate.evaluate("哈哈")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0)
        self.assertEqual(3, shared_port.calls)
        self.assertFalse(v_open_phatic.needs_recall)
        self.assertEqual("laya_circuit_open_local_phatic", v_open_phatic.fallback_reason)

        # 2. Tier 2 & Tier 3 remote waits are wrapped in exclude_model_call_wait(),
        #    so a 0.25s remote decision call does NOT exhaust a 0.15s local hook budget!
        async def _slow_ok_port(*_args, **_kwargs):
            await asyncio.sleep(0.22)
            return {"status": "ok", "answer": True, "confidence": 0.9}

        ctx_slow_port = SimpleNamespace(
            **{
                LAYA_DECISION_PORT_ATTR: SimpleNamespace(
                    is_ready=lambda: True,
                    breaker_state=lambda: {"state": "closed"},
                    ask_boolean=_slow_ok_port,
                )
            }
        )
        gate_budget = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.8}}),
            context=ctx_slow_port,
        )

        async def _run_tier2_under_tight_budget():
            verdict = await gate_budget.evaluate("今天怎么样")
            await asyncio.sleep(0.04)  # simulated local retrieval work
            active = _ACTIVE_MEMORY_HOOK_BUDGET.get()
            assert active is not None
            return verdict, active.excluded_elapsed, active.remaining

        v2, excluded2, remaining2 = await await_with_memory_hook_budget(
            _run_tier2_under_tight_budget(),
            timeout_seconds=0.14,
        )
        self.assertTrue(v2.needs_recall)
        self.assertGreaterEqual(excluded2, 0.18)
        self.assertGreater(remaining2, 0.02)

        async def _slow_ok_astrbot(_questions, _state):
            await asyncio.sleep(0.22)
            return {"needs_long_term_recall": SimpleNamespace(probability=0.9)}

        provider = SimpleNamespace(id="sys1", provider_config={"type": "system_one_decision"})
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])
        ctx_slow_ab = SimpleNamespace(provider_manager=pm, decision=SimpleNamespace(ask=_slow_ok_astrbot))
        gate_ab = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.8}}),
            context=ctx_slow_ab,
        )

        async def _run_tier3_under_tight_budget():
            verdict = await gate_ab.evaluate("今天怎么样")
            await asyncio.sleep(0.04)
            active = _ACTIVE_MEMORY_HOOK_BUDGET.get()
            assert active is not None
            return verdict, active.excluded_elapsed, active.remaining

        with patch(
            "astrbot_plugin_memory_companion.core.recall_gate._resolve_decision_boolean_question_cls",
            return_value=_StrictBooleanQuestion,
        ):
            v3, excluded3, remaining3 = await await_with_memory_hook_budget(
                _run_tier3_under_tight_budget(),
                timeout_seconds=0.14,
            )
        self.assertTrue(v3.needs_recall)
        self.assertGreaterEqual(excluded3, 0.18)
        self.assertGreater(remaining3, 0.02)


class ServiceRecallGateIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _make_service(self, *, context=None, recall_gate_cfg: dict | None = None):
        _ensure_astrbot_stub_for_bare_python()
        from astrbot_plugin_memory_companion.core.service import MemoryCompanionService

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=context,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
            config={
                "memory_injection": {"max_chars": 3000, "enable_injection_logs": False},
                "retrieval": {"mode": "basic", "embedding_enabled": False},
                "conversation_memory_advanced": {
                    "low_information_guard_enabled": False,
                    "suppress_memory_on_low_information": False,
                    "topic_shift_guard_enabled": False,
                },
                "recall_gate": recall_gate_cfg or {"mode": "auto", "timeout_seconds": 1.2},
            },
        )
        service._p5_gate = AsyncMock(return_value={"ok": True})
        self.addCleanup(service.close)
        return service

    @staticmethod
    def _ctx(message_text: str):
        _ensure_astrbot_stub_for_bare_python()
        from astrbot_plugin_memory_companion.core.models import SessionContext

        return SessionContext(
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:user-rg",
            user_id="user-rg",
            bot_id="bot-rg",
            persona_id="persona-rg",
            message_id="msg-rg",
            message_text=message_text,
        )

    @staticmethod
    def _req(prompt: str = "当前请求", contexts: list | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            prompt=prompt,
            contexts=list(contexts or []),
            extra_user_content_parts=[],
        )

    async def test_service_standalone_skips_heavy_recall_on_phatic_and_records_trace(self) -> None:
        service = self._make_service(context=None)
        service.search_context_slots = AsyncMock(wraps=service.search_context_slots)

        await service.inject_memories(self._ctx("哈哈哈"), self._req(), event=None)

        service.search_context_slots.assert_not_awaited()
        self.assertEqual("skipped", service._last_retrieval_path_info["path"])
        self.assertEqual("recall_gate:phatic_short_turn", service._last_retrieval_path_info["reason"])
        trace = service._last_recall_gate_trace
        self.assertFalse(trace["needs_recall"])
        self.assertEqual("local_rules", trace["source"])
        self.assertEqual(trace, service._last_retrieval_path_info["recall_gate"])

    async def test_service_reuses_turn_intent_bundle_and_respects_deep_and_none(self) -> None:
        port = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=AsyncMock(side_effect=AssertionError("zero extra HTTP when bundle present")),
        )
        service = self._make_service(context=SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port}))
        service.search_context_slots = AsyncMock(return_value=([], [], {}))

        # none -> skips search_context_slots
        ev_none = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="none")})
        await service.inject_memories(self._ctx("今天好热"), self._req(), event=ev_none)
        service.search_context_slots.assert_not_awaited()
        self.assertEqual("turn_intent_bundle", service._last_recall_gate_trace["source"])
        self.assertEqual("none", service._last_recall_gate_trace["recall_depth"])

        # deep -> runs search_context_slots and records recall_depth=deep
        ev_deep = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="deep")})
        await service.inject_memories(self._ctx("今天好热"), self._req(), event=ev_deep)
        service.search_context_slots.assert_awaited_once()
        self.assertEqual("deep", service._last_recall_gate_trace["recall_depth"])
        self.assertEqual("deep", service._last_retrieval_path_info["recall_gate"]["recall_depth"])
        port.ask_boolean.assert_not_awaited()

    async def test_service_bypasses_gate_when_off_or_explicit_recall_signal(self) -> None:
        # mode=off always runs search_context_slots even on "晚安啦"
        service_off = self._make_service(context=None, recall_gate_cfg={"mode": "off"})
        service_off.search_context_slots = AsyncMock(return_value=([], [], {}))
        await service_off.inject_memories(self._ctx("晚安啦"), self._req(), event=None)
        service_off.search_context_slots.assert_awaited_once()
        self.assertEqual("disabled", service_off._last_recall_gate_trace["source"])

        # explicit recall cue runs search_context_slots without calling external port
        port = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=AsyncMock(side_effect=AssertionError("explicit recall must bypass port")),
        )
        service_auto = self._make_service(context=SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port}))
        service_auto.search_context_slots = AsyncMock(return_value=([], [], {}))
        await service_auto.inject_memories(self._ctx("2026-11-18 那天聊过什么"), self._req(), event=None)
        service_auto.search_context_slots.assert_awaited_once()
        self.assertEqual("explicit_recall_bypass", service_auto._last_recall_gate_trace["source"])
        port.ask_boolean.assert_not_awaited()

        # tool-result tail from memory_companion_* also bypasses gate
        req_with_tool = self._req(
            contexts=[{"role": "tool", "name": "memory_companion_recall", "content": "{}"}]
        )
        await service_auto.inject_memories(self._ctx("好的"), req_with_tool, event=None)
        self.assertEqual(2, service_auto.search_context_slots.await_count)
        self.assertEqual("explicit_recall_bypass", service_auto._last_recall_gate_trace["source"])

    async def test_service_shared_port_circuit_open_fails_open_into_search(self) -> None:
        port_open = SimpleNamespace(
            is_ready=lambda: False,
            breaker_state=lambda: {"state": "open", "cooldown_remaining_seconds": 25.0},
            ask_boolean=AsyncMock(side_effect=AssertionError("must not call open circuit")),
        )
        service = self._make_service(context=SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port_open}))
        service.search_context_slots = AsyncMock(return_value=([], [], {}))

        # Substantive message fails open into search_context_slots.
        await service.inject_memories(self._ctx("今天有点累"), self._req(), event=None)
        service.search_context_slots.assert_awaited_once()
        self.assertEqual("laya_circuit_open", service._last_recall_gate_trace["fallback_reason"])
        self.assertTrue(service._last_recall_gate_trace["needs_recall"])

        # Pure phatic in auto mode drops to 0ms structural skip when breaker is open.
        await service.inject_memories(self._ctx("嗯嗯"), self._req(), event=None)
        self.assertEqual(1, service.search_context_slots.await_count)
        self.assertEqual("laya_circuit_open_local_phatic", service._last_recall_gate_trace["fallback_reason"])
        self.assertFalse(service._last_recall_gate_trace["needs_recall"])

    async def test_service_empty_message_text_falls_back_to_non_empty_retrieval_query(self) -> None:
        service = self._make_service(context=None)
        service.search_context_slots = AsyncMock(return_value=([], [], {}))

        # Pure image / quote / forward turn: ctx.message_text is "" while req.prompt supplies retrieval_query.
        ctx_empty = self._ctx("")
        req_with_quote = self._req(prompt="昨天讨论的旅行清单")
        await service.inject_memories(ctx_empty, req_with_quote, event=None)
        service.search_context_slots.assert_awaited_once()
        self.assertTrue(service._last_recall_gate_trace["needs_recall"])
        self.assertNotEqual("empty_message", service._last_recall_gate_trace["reason"])

        # Even a short non-explicit retrieval_query (e.g. forwarded caption) must not be dropped as empty_message.
        ctx_empty2 = self._ctx("")
        req_caption = self._req(prompt="旅行清单")
        await service.inject_memories(ctx_empty2, req_caption, event=None)
        self.assertEqual(2, service.search_context_slots.await_count)
        self.assertTrue(service._last_recall_gate_trace["needs_recall"])
        self.assertNotEqual("empty_message", service._last_recall_gate_trace["reason"])

    async def test_service_concurrent_sessions_isolate_recall_gate_trace_and_injection_logs(self) -> None:
        _ensure_astrbot_stub_for_bare_python()
        from astrbot_plugin_memory_companion.core.models import SessionContext

        service = self._make_service(context=None)
        service.config.raw["memory_injection"]["enable_injection_logs"] = True
        logged_rows: list[dict] = []

        async def _capture_log(**kwargs):
            logged_rows.append(dict(kwargs))

        service.store.add_injection_log = _capture_log  # type: ignore[method-assign]

        gate_started_b = asyncio.Event()
        release_b = asyncio.Event()

        async def _slow_search(*args, **kwargs):
            gate_started_b.set()
            await asyncio.wait_for(release_b.wait(), timeout=2.0)
            return [], [], {}

        service.search_context_slots = _slow_search  # type: ignore[method-assign]

        ctx_a = SessionContext(
            scope="group",
            platform="qq",
            session_id="qq:GroupMessage:sess-A",
            user_id="user-A",
            group_id="sess-A",
            bot_id="bot-rg",
            persona_id="persona-rg",
            message_id="msg-A",
            message_text="哈哈哈",
        )
        ctx_b = SessionContext(
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:sess-B",
            user_id="user-B",
            bot_id="bot-rg",
            persona_id="persona-rg",
            message_id="msg-B",
            message_text="今天好热",
        )
        ev_b = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="deep")})

        async def _run_b():
            await service.inject_memories(ctx_b, self._req("今天好热"), event=ev_b)
            return dict(service._last_recall_gate_trace), dict(service._last_retrieval_path_info or {})

        async def _run_a():
            await asyncio.wait_for(gate_started_b.wait(), timeout=2.0)
            await service.inject_memories(ctx_a, self._req("哈哈哈"), event=None)
            trace_a = dict(service._last_recall_gate_trace)
            info_a = dict(service._last_retrieval_path_info or {})
            release_b.set()
            return trace_a, info_a

        (trace_a, info_a), (trace_b, info_b) = await asyncio.gather(_run_a(), _run_b())
        await service.flush_hook_persistence()

        # Coroutine-local traces never clobber each other!
        self.assertFalse(trace_a["needs_recall"])
        self.assertEqual("local_rules", trace_a["source"])
        self.assertEqual("local_rules", info_a["recall_gate"]["source"])
        self.assertTrue(trace_b["needs_recall"])
        self.assertEqual("turn_intent_bundle", trace_b["source"])
        self.assertEqual("deep", trace_b["recall_depth"])
        self.assertEqual("deep", info_b["recall_gate"]["recall_depth"])

        # Persisted injection_logs carry exact per-session recall_gate traces with 0 cross-talk.
        by_session = {row["session_id"]: row["retrieval_info"]["recall_gate"] for row in logged_rows}
        self.assertEqual("local_rules", by_session["qq:GroupMessage:sess-A"]["source"])
        self.assertFalse(by_session["qq:GroupMessage:sess-A"]["needs_recall"])
        self.assertEqual("turn_intent_bundle", by_session["qq:FriendMessage:sess-B"]["source"])
        self.assertEqual("deep", by_session["qq:FriendMessage:sess-B"]["recall_depth"])

    async def test_service_wires_recall_depth_light_normal_deep_to_retrieval_budget(self) -> None:
        service = self._make_service(context=None)
        captured: list[tuple[int, str, bool]] = []
        orig_engine_fn = service._retrieval_engine

        async def _wrapped_engine(ctx, *, admin_read_all: bool = False):
            eng = await orig_engine_fn(ctx, admin_read_all=admin_read_all)

            async def _fake_search_by_slots(query, c, *, slot_limits, total_limit=6, **kw):
                captured.append((total_limit, str(kw.get("time_intent") or ""), bool(eng.knowledge_graph_enabled)))
                return [], [], {}

            eng.search_by_slots = _fake_search_by_slots  # type: ignore[method-assign]
            return eng

        service._retrieval_engine = _wrapped_engine  # type: ignore[method-assign]

        ev_light = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="light")})
        ev_deep = _EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: _FakeTurnIntentBundle(memory_recall_need="deep")})
        await service.inject_memories(self._ctx("聊聊音乐"), self._req("聊聊音乐"), event=ev_light)
        await service.inject_memories(self._ctx("聊聊音乐"), self._req("聊聊音乐"), event=ev_deep)

        self.assertEqual(2, len(captured))
        light_top_k, _, light_graph = captured[0]
        deep_top_k, _, deep_graph = captured[1]
        self.assertLess(light_top_k, 8)
        self.assertFalse(light_graph)
        self.assertGreater(deep_top_k, 8)
        self.assertLessEqual(deep_top_k, 20)
        self.assertTrue(deep_graph)

    async def test_paid_openai_decision_provider_strictly_blocked_in_auto_and_laya_only(self) -> None:
        # P1-12: paid OpenAIDecisionProvider must never be invoked silently on short turns.
        class OpenAIDecisionProvider:
            id = "paid-openai"
            provider_config = {"type": "openai_decision"}

            async def ask(self, _q, _s):
                raise AssertionError("Paid OpenAIDecisionProvider must never be called")

        paid_by_cls = OpenAIDecisionProvider()
        paid_by_cfg = SimpleNamespace(
            id="paid-cfg",
            provider_config={"type": "openai_decision"},
            ask=AsyncMock(side_effect=AssertionError("Paid openai_decision must never be called")),
        )
        self.assertTrue(is_paid_decision_provider(paid_by_cls))
        self.assertTrue(is_paid_decision_provider(paid_by_cfg))

        for paid_inst in (paid_by_cls, paid_by_cfg):
            decision_ask = AsyncMock(side_effect=AssertionError("context.decision must not run paid provider"))
            pm = SimpleNamespace(curr_decision_provider_inst=paid_inst, decision_provider_insts=[paid_inst])
            ctx = SimpleNamespace(provider_manager=pm, decision=SimpleNamespace(ask=decision_ask))
            self.assertEqual((None, None), resolve_astrbot_decision_target(ctx))

            gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx)
            v_phatic = await gate.evaluate("哈哈")
            self.assertFalse(v_phatic.needs_recall)
            self.assertEqual("local_rules", v_phatic.source)
            v_sub = await gate.evaluate("周末吃啥")
            self.assertTrue(v_sub.needs_recall)
            self.assertEqual("local_rules", v_sub.source)
            self.assertEqual(0, decision_ask.await_count)

            v_laya_only = await gate.evaluate("哈哈", mode_override="laya_only")
            self.assertTrue(v_laya_only.needs_recall)
            self.assertEqual("laya_only_fallback", v_laya_only.source)
            self.assertEqual(0, decision_ask.await_count)

        # If a non-paid SystemOne provider is also registered alongside a paid current provider,
        # invoke the non-paid provider directly rather than routing through context.decision.
        sys1_ask = AsyncMock(return_value={"needs_long_term_recall": SimpleNamespace(probability=0.08)})
        sys1_inst = SimpleNamespace(
            id="sys1-fast",
            provider_config={"type": "system_one_decision"},
            ask=sys1_ask,
        )
        decision_ask_mixed = AsyncMock(side_effect=AssertionError("context.decision must not be called"))
        pm_mixed = SimpleNamespace(
            curr_decision_provider_inst=paid_by_cls,
            decision_provider_insts=[paid_by_cls, sys1_inst],
        )
        ctx_mixed = SimpleNamespace(provider_manager=pm_mixed, decision=SimpleNamespace(ask=decision_ask_mixed))
        gate_mixed = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx_mixed)
        v_mixed = await gate_mixed.evaluate("好的呀")
        self.assertFalse(v_mixed.needs_recall)
        self.assertEqual("astrbot_decision_provider", v_mixed.source)
        self.assertEqual(1, sys1_ask.await_count)
        self.assertEqual(0, decision_ask_mixed.await_count)

        # Edge case 1: curr_decision_provider_inst is None and curr_decision_provider_id == ""
        # while insts = [paid_openai, sys1_inst] -> must STILL invoke sys1_inst directly
        # (never return context.decision which would route to insts[0] paid_openai).
        pm_unset_curr = SimpleNamespace(
            curr_decision_provider_inst=None,
            curr_decision_provider_id="",
            decision_provider_insts=[paid_by_cls, sys1_inst],
        )
        decision_unset = SimpleNamespace(
            ask=AsyncMock(side_effect=AssertionError("context.decision must not be invoked when insts[0] is paid"))
        )
        ctx_unset = SimpleNamespace(provider_manager=pm_unset_curr, decision=decision_unset)
        caller_unset, inst_unset = resolve_astrbot_decision_target(ctx_unset)
        self.assertIs(sys1_inst, caller_unset)
        self.assertIs(sys1_inst, inst_unset)

        # Edge case 2: context.provider_manager is None, but context.decision.provider_manager holds paid provider.
        pm_nested_paid = SimpleNamespace(
            curr_decision_provider_inst=paid_by_cfg,
            decision_provider_insts=[paid_by_cfg],
        )
        decision_nested = SimpleNamespace(
            provider_manager=pm_nested_paid,
            ask=AsyncMock(side_effect=AssertionError("nested paid provider must be blocked")),
        )
        ctx_nested = SimpleNamespace(provider_manager=None, decision=decision_nested)
        self.assertEqual((None, None), resolve_astrbot_decision_target(ctx_nested))
        gate_nested = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}), context=ctx_nested)
        v_nested = await gate_nested.evaluate("哈哈")
        self.assertFalse(v_nested.needs_recall)
        self.assertEqual("local_rules", v_nested.source)
        self.assertEqual(0, decision_nested.ask.await_count)

    async def test_priority3_astrbot_circuit_breaker_trips_and_recovers(self) -> None:
        # P1-12: Priority 3 lightweight circuit breaker prevents repeated 1.2s timeouts on dead backend.
        calls = 0
        fail_mode = True

        async def flaky_ask(_q, _s):
            nonlocal calls
            calls += 1
            if fail_mode:
                await asyncio.sleep(2.0)
            return {"needs_long_term_recall": SimpleNamespace(probability=0.12)}

        provider = SimpleNamespace(id="sys1-flaky", provider_config={"type": "system_one_decision"})
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])
        ctx = SimpleNamespace(provider_manager=pm, decision=SimpleNamespace(ask=flaky_ask))
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.3}}),
            context=ctx,
            astrbot_breaker_threshold=2,
            astrbot_breaker_cooldown_seconds=0.15,
        )

        # 2 consecutive timeouts trip the breaker.
        for _ in range(2):
            v = await gate.evaluate("今天忙啥")
            self.assertTrue(v.needs_recall)
            self.assertEqual("astrbot_decision_timeout", v.fallback_reason)
        self.assertEqual(2, calls)
        self.assertEqual("open", gate.astrbot_breaker_state("sys1-flaky")["state"])

        # 3rd call while breaker is open returns immediately (< 50ms) with ZERO remote calls.
        t0 = time.perf_counter()
        v_open = await gate.evaluate("今天忙啥")
        elapsed_open = time.perf_counter() - t0
        self.assertTrue(v_open.needs_recall)
        self.assertEqual("astrbot_circuit_open", v_open.fallback_reason)
        self.assertEqual(2, calls)
        self.assertLess(elapsed_open, 0.08)

        # Structural phatic message while open uses 0ms local rules.
        v_open_phatic = await gate.evaluate("哈哈哈")
        self.assertFalse(v_open_phatic.needs_recall)
        self.assertEqual("local_rules", v_open_phatic.source)
        self.assertEqual("astrbot_circuit_open_local_phatic", v_open_phatic.fallback_reason)
        self.assertEqual(2, calls)

        # After cooldown expires, half-open probe succeeds and closes the breaker.
        await asyncio.sleep(0.18)
        fail_mode = False
        v_recovered = await gate.evaluate("好滴")
        self.assertFalse(v_recovered.needs_recall)
        self.assertEqual("astrbot_decision_provider", v_recovered.source)
        self.assertEqual(3, calls)
        self.assertEqual("closed", gate.astrbot_breaker_state("sys1-flaky")["state"])

    async def test_cascade_tier2_to_tier3_propagates_remaining_timeout_budget(self) -> None:
        # P1-12: Tier 2 elapsed time must be deducted before invoking Tier 3 so timeouts do not multiply.
        # Pre-warm question class lookup outside timed window so cold astrbot imports never skew latency.
        from astrbot_plugin_memory_companion.core import recall_gate as rg_mod

        rg_mod._resolve_decision_boolean_question_cls()

        clock = [100.0]

        async def slow_skip_port(_q, _i, _s, **_kw):
            # Deterministically simulate Tier 2 spending 0.35s of a 0.50s budget before skipping.
            clock[0] += 0.35
            return {"status": "skipped", "answer": None, "reason": "laya_unavailable"}

        tier3_calls = 0
        captured_tier3_timeouts: list[float] = []
        orig_wait_for = asyncio.wait_for

        async def _spy_wait_for(aw, timeout=None):
            if timeout is not None:
                captured_tier3_timeouts.append(float(timeout))
            return await orig_wait_for(aw, timeout=timeout)

        async def slow_tier3(_q, _s):
            nonlocal tier3_calls
            tier3_calls += 1
            await asyncio.sleep(2.0)
            return {}

        port = SimpleNamespace(
            is_ready=lambda: True,
            breaker_state=lambda: {"state": "closed"},
            ask_boolean=slow_skip_port,
        )
        provider = SimpleNamespace(id="sys1-cascade", provider_config={"type": "system_one_decision"})
        pm = SimpleNamespace(curr_decision_provider_inst=provider, decision_provider_insts=[provider])
        ctx = SimpleNamespace(
            **{LAYA_DECISION_PORT_ATTR: port},
            provider_manager=pm,
            decision=SimpleNamespace(ask=slow_tier3),
        )
        gate = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.5}}),
            context=ctx,
        )
        t0 = time.perf_counter()
        with (
            patch("astrbot_plugin_memory_companion.core.recall_gate.time.perf_counter", side_effect=lambda: clock[0]),
            patch("astrbot_plugin_memory_companion.core.recall_gate.asyncio.wait_for", side_effect=_spy_wait_for),
        ):
            v = await gate.evaluate("周末安排")
        elapsed = time.perf_counter() - t0
        self.assertTrue(v.needs_recall)
        self.assertEqual("astrbot_decision_fallback", v.source)
        self.assertEqual("astrbot_decision_timeout", v.fallback_reason)
        self.assertEqual(1, tier3_calls)
        # First wait_for is Tier 2 outer_timeout (0.55s); second is Tier 3 deducted remaining budget (~0.15s).
        self.assertGreaterEqual(len(captured_tier3_timeouts), 2)
        self.assertAlmostEqual(0.15, captured_tier3_timeouts[-1], places=2)
        self.assertLess(elapsed, 0.45)

        # If Tier 2 exhausts the full budget (remaining < 0.05s), Tier 3 is skipped with budget_exhausted
        # without racing Windows timer jitter against outer_timeout.
        clock2 = [200.0]

        async def exhausting_skip_port(_q, _i, _s, **_kw):
            clock2[0] += 0.38
            return {"status": "skipped", "answer": None, "reason": "laya_unavailable"}

        tier3_never = AsyncMock(side_effect=AssertionError("Tier 3 must not run when budget is exhausted"))
        ctx_exhausted = SimpleNamespace(
            **{
                LAYA_DECISION_PORT_ATTR: SimpleNamespace(
                    is_ready=lambda: True,
                    breaker_state=lambda: {"state": "closed"},
                    ask_boolean=exhausting_skip_port,
                )
            },
            provider_manager=pm,
            decision=SimpleNamespace(ask=tier3_never),
        )
        gate_tight = HybridRecallGate(
            ConfigView({"recall_gate": {"mode": "auto", "timeout_seconds": 0.4}}),
            context=ctx_exhausted,
        )
        with patch("astrbot_plugin_memory_companion.core.recall_gate.time.perf_counter", side_effect=lambda: clock2[0]):
            v_exhausted = await gate_tight.evaluate("周末安排")
        self.assertTrue(v_exhausted.needs_recall)
        self.assertEqual("recall_gate_budget_exhausted", v_exhausted.fallback_reason)
        self.assertEqual(0, tier3_never.await_count)

    async def test_rules_only_and_non_authoritative_bundles_strictly_rejected(self) -> None:
        # P0-3/P1-13: reject source="rules_only" for both dict and object bundles (even if is_laya_bundle=True).
        for bad_source in ("rules_only", "fallback", "heuristic", "degraded"):
            with self.subTest(source=bad_source):
                dict_bundle = {"source": bad_source, "memory_recall_need": "none"}
                obj_bundle = SimpleNamespace(
                    is_laya_bundle=True,
                    source=bad_source,
                    memory_recall_need="none",
                )
                self.assertFalse(validate_authoritative_laya_bundle(dict_bundle))
                self.assertFalse(validate_authoritative_laya_bundle(obj_bundle))
                self.assertIsNone(
                    extract_turn_intent_recall_need(_EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: dict_bundle}))
                )
                self.assertIsNone(
                    extract_turn_intent_recall_need(_EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: obj_bundle}))
                )

                gate = HybridRecallGate(ConfigView({"recall_gate": {"mode": "auto"}}))
                v = await gate.evaluate(
                    "今天想聊聊设计",
                    event=_EventWithExtras({TURN_INTENT_BUNDLE_EXTRA: obj_bundle}),
                )
                self.assertTrue(v.needs_recall)
                self.assertEqual("local_rules", v.source)

        self.assertTrue(validate_authoritative_laya_bundle({"source": "laya_bundle"}))
        self.assertTrue(
            validate_authoritative_laya_bundle(SimpleNamespace(is_laya_bundle=True, source="laya_bundle"))
        )


if __name__ == "__main__":
    unittest.main()

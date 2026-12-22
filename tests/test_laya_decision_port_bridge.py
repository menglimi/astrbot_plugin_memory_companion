"""Tests for cross-plugin LayaDecisionPort wiring in recall_gate, write_gates, and read-only status snapshot."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.recall_gate import (
    LAYA_DECISION_PORT_ATTR,
    TURN_INTENT_BUNDLE_EXTRA,
    build_laya_gate_status_snapshot,
    classify_temporal_recall_scope_via_laya,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.write_gates import (
    DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS,
    DEFAULT_ONLINE_WRITE_GATE_TIMEOUT_SECONDS,
    DEFAULT_WRITE_GATE_TIMEOUT_SECONDS,
    SUMMARY_NARRATIVE_FRAME_MAX_STATE_CHARS,
    WRITE_GATE_LANE,
    WRITE_GATE_LOGICAL_SOURCE,
    MemoryWriteGates,
    compact_narrative_frame_state,
    normalize_write_gate_async_timeout_seconds,
    resolve_write_gate_async_timeout_seconds,
)


class _StrictRealLayaDecisionPort:
    """Faithful minimal double exposing ONLY the real LayaDecisionPort public surface.

    Intentionally omits nonexistent legacy methods (``classify_choice``,
    ``decide_choice``, ``ask_choice``) so tests fail if MC probes them first.
    """

    def __init__(
        self,
        handler=None,
        *,
        ready: bool = True,
        breaker_open: bool = False,
        mode: str = "remote",
    ) -> None:
        self._handler = handler
        self._ready = ready
        self._breaker_open = breaker_open
        self._mode = mode
        self.calls: list[dict] = []

    def is_ready(self) -> bool:
        return self._ready and not self._breaker_open

    def breaker_state(self) -> dict:
        return {
            "state": "open" if self._breaker_open else "closed",
            "cooldown_remaining_seconds": 30.0 if self._breaker_open else 0.0,
            "consecutive_failures": 3 if self._breaker_open else 0,
            "last_error_code": "laya_timeout" if self._breaker_open else "",
        }

    def status(self) -> dict:
        return {
            "enabled": self._ready,
            "mode": self._mode,
            "endpoint_configured": self._ready,
            "breaker": self.breaker_state(),
        }

    async def classify_questions(
        self,
        state: str,
        questions: dict,
        *,
        logical_source: str = "external_plugin",
        timeout_seconds: float | None = None,
        images=None,
    ) -> dict:
        self.calls.append(
            {
                "state": state,
                "questions": questions,
                "logical_source": logical_source,
                "timeout_seconds": timeout_seconds,
                "images": images,
            }
        )
        if self._breaker_open:
            return {"status": "skipped", "reason": "laya_circuit_open"}
        if callable(self._handler):
            res = self._handler(state, questions, logical_source, timeout_seconds)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return {"status": "skipped", "reason": "laya_unavailable"}

    async def ask_boolean(
        self,
        question_name: str,
        instructions: str,
        state: str,
        *,
        logical_source: str = "external_plugin",
        timeout_seconds: float | None = None,
        true_criteria: str = "",
        false_criteria: str = "",
    ) -> dict:
        return {"status": "ok", "answer": True, "confidence": 0.9, "mode": self._mode, "elapsed_ms": 5}


class _PaidOpenAIDecisionStub:
    provider_config = {"id": "paid-openai-decision", "type": "openai_decision"}

    async def ask(self, questions, state):  # pragma: no cover - must never run
        raise AssertionError("Paid OpenAIDecisionProvider must never be invoked")


class _SystemOneDecisionStub:
    provider_config = {"id": "astrbot-sys1", "type": "system_one_decision"}

    def __init__(self, answers):
        self._answers = answers
        self.calls = 0

    async def ask(self, questions, state):
        self.calls += 1
        return self._answers(questions, state) if callable(self._answers) else self._answers


class TemporalRecallLayaDecisionPortTests(unittest.IsolatedAsyncioTestCase):
    async def test_temporal_recall_invokes_real_classify_questions_contract(self) -> None:
        def _handler(state, questions, logical_source, timeout_seconds):
            self.assertIn("temporal_recall_scope", questions)
            spec = questions["temporal_recall_scope"]
            self.assertEqual("choice", spec["type"])
            self.assertIn("yesterday", spec["criteria"])
            self.assertEqual("memory_companion.temporal_recall_scope", logical_source)
            self.assertIsNotNone(timeout_seconds)
            self.assertIn("昨天", state)
            return {
                "status": "ok",
                "answers": {
                    "temporal_recall_scope": {
                        "choice": "yesterday",
                        "answer_confidence": 0.93,
                    }
                },
                "summary": {"temporal_recall_scope": "yesterday"},
                "mode": "remote",
                "elapsed_ms": 18,
            }

        port = _StrictRealLayaDecisionPort(_handler)
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        now = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)

        scope, source = await classify_temporal_recall_scope_via_laya(
            "我昨天跟你说过要去哪里？",
            context=ctx,
            now=now,
            timeout_seconds=1.2,
        )

        self.assertEqual("yesterday", scope)
        self.assertEqual("laya_standalone", source)
        self.assertEqual(1, len(port.calls))

    async def test_temporal_recall_respects_minimal_port_signature(self) -> None:
        class _MinimalClassifyPort:
            def __init__(self) -> None:
                self.seen = 0

            async def classify_questions(self, state: str, questions: dict) -> dict:
                self.seen += 1
                return {"status": "ok", "answers": {"temporal_recall_scope": {"choice": "today_morning"}}}

        port = _MinimalClassifyPort()
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        scope, source = await classify_temporal_recall_scope_via_laya(
            "今天早上的事你还记得吗",
            context=ctx,
        )
        self.assertEqual("today_morning", scope)
        self.assertEqual("laya_standalone", source)
        self.assertEqual(1, port.seen)

    async def test_temporal_recall_open_breaker_short_circuits_without_call(self) -> None:
        port = _StrictRealLayaDecisionPort(
            lambda *_a: (_ for _ in ()).throw(AssertionError("breaker open must not invoke port")),
            breaker_open=True,
        )
        sys1 = _SystemOneDecisionStub({"choice": "yesterday"})
        ctx = SimpleNamespace(
            **{LAYA_DECISION_PORT_ATTR: port},
            provider_manager=SimpleNamespace(curr_decision_provider_inst=sys1, decision_provider_insts=[sys1]),
        )

        scope, source = await classify_temporal_recall_scope_via_laya("昨天的事", context=ctx)
        self.assertIsNone(scope)
        self.assertEqual("", source)
        self.assertEqual(0, len(port.calls))
        self.assertEqual(0, sys1.calls)

    async def test_temporal_recall_unready_port_cascades_to_non_paid_astrbot_only(self) -> None:
        port = _StrictRealLayaDecisionPort(ready=False)
        sys1 = _SystemOneDecisionStub({"choice": "recent_days"})
        ctx = SimpleNamespace(
            **{LAYA_DECISION_PORT_ATTR: port},
            provider_manager=SimpleNamespace(curr_decision_provider_inst=sys1, decision_provider_insts=[sys1]),
        )
        scope, source = await classify_temporal_recall_scope_via_laya("这几天聊过啥", context=ctx)
        self.assertEqual("recent_days", scope)
        self.assertEqual("laya_standalone", source)
        self.assertEqual(0, len(port.calls))
        self.assertEqual(1, sys1.calls)

        paid_ctx = SimpleNamespace(
            **{LAYA_DECISION_PORT_ATTR: port},
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=_PaidOpenAIDecisionStub(),
                decision_provider_insts=[_PaidOpenAIDecisionStub()],
            ),
        )
        scope_paid, source_paid = await classify_temporal_recall_scope_via_laya("这几天聊过啥", context=paid_ctx)
        self.assertIsNone(scope_paid)
        self.assertEqual("", source_paid)

    async def test_temporal_recall_bundle_takes_priority_and_timeout_degrades_gracefully(self) -> None:
        port = _StrictRealLayaDecisionPort(
            lambda *_a: (_ for _ in ()).throw(AssertionError("bundle hit must not call port"))
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        event = SimpleNamespace(
            extra={
                TURN_INTENT_BUNDLE_EXTRA: {
                    "source": "laya_bundle",
                    "temporal_recall_scope": "today_afternoon",
                }
            }
        )
        scope, source = await classify_temporal_recall_scope_via_laya("下午那个事", event=event, context=ctx)
        self.assertEqual("today_afternoon", scope)
        self.assertEqual("laya_bundle", source)

        async def _slow_handler(*_a):
            await asyncio.sleep(1.5)
            return {"status": "ok", "answers": {"temporal_recall_scope": {"choice": "yesterday"}}}

        slow_port = _StrictRealLayaDecisionPort(_slow_handler)
        slow_ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: slow_port})
        scope_to, source_to = await classify_temporal_recall_scope_via_laya(
            "昨天发生了啥",
            context=slow_ctx,
            timeout_seconds=0.2,
        )
        self.assertIsNone(scope_to)
        self.assertEqual("", source_to)


class WriteGatesLayaDecisionPortTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_four_write_gates_route_through_real_laya_decision_port(self) -> None:
        def _handler(state_json, questions, logical_source, timeout_seconds):
            self.assertEqual(WRITE_GATE_LOGICAL_SOURCE, logical_source)
            self.assertIsInstance(json.loads(state_json), dict)
            self.assertIsNotNone(timeout_seconds)
            if "write_salience" in questions:
                spec = questions["write_salience"]
                self.assertEqual("score", spec["type"])
                self.assertEqual(2, len(spec["criteria"]))
                parsed = json.loads(state_json)
                score = 0.12 if "哈哈哈" in parsed["content"] else 0.89
                return {
                    "status": "ok",
                    "answers": {"write_salience": {"type": "score", "score": score}},
                    "mode": "remote",
                    "elapsed_ms": 14,
                }
            if "memory_reaction" in questions:
                spec = questions["memory_reaction"]
                self.assertEqual("choice", spec["type"])
                self.assertIn("touched", spec["criteria"])
                return {
                    "status": "ok",
                    "answers": {
                        "memory_reaction": {
                            "choice": "touched",
                            "answer_confidence": 0.91,
                        }
                    },
                    "mode": "local",
                    "elapsed_ms": 9,
                }
            if "scar_scene_policy" in questions:
                return {
                    "status": "ok",
                    "answers": {
                        "scar_scene_policy": {
                            "choice": "avoid_unless_asked",
                            "answer_confidence": 0.88,
                        }
                    },
                    "mode": "jev",
                    "elapsed_ms": 11,
                }
            if "summary_narrative_frame" in questions:
                return {
                    "status": "ok",
                    "answers": {
                        "summary_narrative_frame": {
                            "choice": "meta_ooc",
                            "answer_confidence": 0.94,
                        }
                    },
                    "mode": "workers_ai",
                    "elapsed_ms": 16,
                }
            raise AssertionError(f"unexpected questions: {questions}")

        port = _StrictRealLayaDecisionPort(_handler)
        # Context has NO AstrBot decision provider (even has paid OpenAI that must be ignored).
        ctx = SimpleNamespace(
            **{LAYA_DECISION_PORT_ATTR: port},
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=_PaidOpenAIDecisionStub(),
                decision_provider_insts=[_PaidOpenAIDecisionStub()],
            ),
        )
        gates = MemoryWriteGates()

        self.assertTrue(await gates.has_fast_decision_provider(ctx))

        sal_low = await gates.judge_write_salience(
            context=ctx,
            engine="auto_jev",
            content="哈哈哈笑死",
            memory_type="fact",
        )
        self.assertFalse(sal_low.allow)
        self.assertEqual("jev", sal_low.source)
        self.assertEqual("low_write_salience", sal_low.reason)
        self.assertEqual("laya_decision_port:remote", sal_low.provider_id)

        sal_high = await gates.judge_write_salience(
            context=ctx,
            engine="auto_jev",
            content="我对芒果严重过敏，以后别给我推荐芒果甜品",
            memory_type="preference",
        )
        self.assertTrue(sal_high.allow)
        self.assertEqual("jev", sal_high.source)
        self.assertGreater(sal_high.score or 0.0, 0.8)

        rx = await gates.classify_memory_reaction(
            context=ctx,
            engine="auto_jev",
            text="不是吧你居然还记得我爱喝乌龙茶",
            local_reaction="",
            recalled_snippets=["喜欢喝无糖乌龙茶"],
        )
        self.assertEqual("touched", rx.reaction)
        self.assertEqual("jev", rx.source)
        self.assertAlmostEqual(0.91, rx.confidence or 0.0, places=3)
        self.assertEqual("laya_decision_port:local", rx.provider_id)

        scar = await gates.judge_scar_scene_sensitivity(
            context=ctx,
            engine="auto_jev",
            memory_content="去年那场告别让他难过了很久",
            user_message="今天阳光真好，一起去吃冰淇淋吧",
            scar_weight=0.85,
            current_policy="soft_echo",
        )
        self.assertEqual("avoid_unless_asked", scar.policy)
        self.assertTrue(scar.tightened)
        self.assertEqual("jev", scar.source)
        self.assertEqual("laya_decision_port:jev", scar.provider_id)

        frame = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="用户与 AI 角色进行了日常扮演互动，符合系统设定。",
            transcript_excerpt="用户：今天下班好累啊\n助手：辛苦啦，先喝口热水歇会儿。",
        )
        self.assertEqual("meta_ooc", frame.frame)
        self.assertTrue(frame.needs_repair)
        self.assertEqual("jev", frame.source)
        self.assertEqual("laya_decision_port:workers_ai", frame.provider_id)

        self.assertEqual(5, len(port.calls))

    async def test_answer_confidence_threshold_enforced_without_probabilities(self) -> None:
        port = _StrictRealLayaDecisionPort(
            lambda *_a: {
                "status": "ok",
                "answers": {"memory_reaction": {"choice": "awkward", "answer_confidence": 0.41}},
                "mode": "remote",
            }
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        gates = MemoryWriteGates()

        rx = await gates.classify_memory_reaction(
            context=ctx,
            engine="auto_jev",
            text="嗯行吧",
            local_reaction="accepted",
            min_confidence=0.62,
        )
        self.assertEqual("accepted", rx.reaction)
        self.assertEqual("fallback", rx.source)
        self.assertEqual("below_confidence_threshold", rx.reason)
        self.assertAlmostEqual(0.41, rx.confidence or 0.0, places=3)

    async def test_rules_only_and_port_fallback_and_cascade(self) -> None:
        port_fail_if_called = _StrictRealLayaDecisionPort(
            lambda *_a: (_ for _ in ()).throw(AssertionError("rules_only must never call port"))
        )
        ctx_rules = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port_fail_if_called})
        gates = MemoryWriteGates()

        sal = await gates.judge_write_salience(context=ctx_rules, engine="rules_only", content="今天开心")
        self.assertEqual("rules_only", sal.source)
        rx = await gates.classify_memory_reaction(context=ctx_rules, engine="rules_only", text="嗯", local_reaction="accepted")
        self.assertEqual("rules_only", rx.source)
        scar = await gates.judge_scar_scene_sensitivity(
            context=ctx_rules, engine="rules_only", memory_content="伤疤", user_message="嗨", scar_weight=0.8
        )
        self.assertEqual("rules_only", scar.source)
        frame = await gates.judge_summary_narrative_frame(
            context=ctx_rules, engine="rules_only", summary="聊了天气", transcript_excerpt="用户：天气不错"
        )
        self.assertEqual("rules_only", frame.source)

        # Open breaker on port -> short-circuit fail-open without invoking port.
        open_port = _StrictRealLayaDecisionPort(breaker_open=True)
        ctx_open = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: open_port})
        self.assertFalse(await gates.has_fast_decision_provider(ctx_open))
        sal_open = await gates.judge_write_salience(context=ctx_open, engine="auto_jev", content="明天去海边")
        self.assertTrue(sal_open.allow)
        self.assertEqual("fallback", sal_open.source)
        self.assertEqual("laya_circuit_open", sal_open.reason)
        self.assertEqual(0, len(open_port.calls))

        # Disabled/skipped port -> cascade cleanly to AstrBot SystemOne provider.
        skipped_port = _StrictRealLayaDecisionPort(
            lambda *_a: {"status": "skipped", "reason": "laya_disabled", "mode": "remote"}
        )
        sys1 = _SystemOneDecisionStub({"write_salience": {"score": 0.15}})
        ctx_cascade = SimpleNamespace(
            **{LAYA_DECISION_PORT_ATTR: skipped_port},
            provider_manager=SimpleNamespace(curr_decision_provider_inst=sys1, decision_provider_insts=[sys1]),
        )
        sal_cascade = await gates.judge_write_salience(context=ctx_cascade, engine="auto_jev", content="水一句")
        self.assertFalse(sal_cascade.allow)
        self.assertEqual("jev", sal_cascade.source)
        self.assertEqual("astrbot-sys1", sal_cascade.provider_id)
        self.assertEqual(1, len(skipped_port.calls))
        self.assertEqual(1, sys1.calls)

        # Failed port -> graceful fail-open & trips local breaker after threshold.
        fail_gates = MemoryWriteGates(failure_threshold=2, cooldown_seconds=60.0)
        err_port = _StrictRealLayaDecisionPort(
            lambda *_a: {"status": "failed", "reason": "laya_inference_timeout", "mode": "remote"}
        )
        ctx_err = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: err_port})
        r1 = await fail_gates.judge_write_salience(context=ctx_err, engine="auto_jev", content="测试1")
        r2 = await fail_gates.judge_write_salience(context=ctx_err, engine="auto_jev", content="测试2")
        r3 = await fail_gates.judge_write_salience(context=ctx_err, engine="auto_jev", content="测试3")
        self.assertTrue(r1.allow and r2.allow and r3.allow)
        self.assertEqual("laya_inference_timeout", r1.reason)
        self.assertEqual("decision_circuit_open", r3.reason)
        self.assertEqual(2, len(err_port.calls))

    async def test_service_p5_gate_uses_laya_decision_port_end_to_end(self) -> None:
        from astrbot_plugin_memory_companion.core import provenance as prov

        port = _StrictRealLayaDecisionPort(
            lambda *_a: {
                "status": "ok",
                "answers": {"write_salience": {"type": "score", "score": 0.92}},
                "mode": "remote",
            }
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        with tempfile.TemporaryDirectory() as tmpdir:
            service = MemoryCompanionService(
                context=ctx,
                config=ConfigView(
                    {
                        "memory_capture": {"write_gate_engine": "auto_jev"},
                        "private_companion_bridge": {"enable_p5_b1_bridge_gate": True},
                    }
                ),
                plugin_root=ROOT,
                data_dir=Path(tmpdir),
                defer_database_initialization=True,
                plugin_version="2.6.16",
            )
            try:
                valid_snapshot = {
                    "schema_version": prov.ATTESTATION_SCHEMA_VERSION,
                    "issuer": prov.COMPANION_ATTESTATION_ISSUER,
                    "contract_name": prov.PROVENANCE_CONTRACT_NAME,
                    "contract_version": prov.PROVENANCE_CONTRACT_VERSION,
                    "contract_fingerprint": prov.contract_fingerprint(),
                    "p3_contract_name": prov.P3_CONTRACT_NAME,
                    "p3_contract_version": prov.P3_CONTRACT_VERSION,
                    "p3_contract_fingerprint": prov.P3_CONTRACT_FINGERPRINT,
                    "sink": "bridge_serialization",
                    "disposition": "allow",
                    "source_kind": "current_user_intent",
                    "source_trust": "T1",
                    "firewall_status": "allowed",
                    "provenance_state": "observed",
                    "source_event_ref_hash": "a" * 64,
                    "authority_attestation_ref_hash": "b" * 64,
                    "request_hash": "c" * 64,
                    "session_hash": "d" * 64,
                    "issuer_epoch": "e" * 64,
                }
                res = await service._p5_gate(
                    sink="bridge_serialization",
                    attestation="att-laya-1",
                    consumer=lambda _att, _sink: valid_snapshot,
                    content="我每周三晚上都要去上钢琴课",
                    memory_type="habit",
                    subject_id="u1",
                    scope="private",
                )
                self.assertTrue(res["ok"])
                self.assertIn("salience", res)
                self.assertEqual("jev", res["salience"]["source"])
                self.assertTrue(res["salience"]["allow"])
                self.assertEqual("laya_decision_port:remote", res["salience"]["provider_id"])
            finally:
                service.store.close()


class LayaGateStatusSnapshotTests(unittest.TestCase):
    def test_snapshot_defaults_and_custom_config_without_secrets(self) -> None:
        default_snap = build_laya_gate_status_snapshot(ConfigView({}))
        self.assertEqual("auto", default_snap["recall_gate_mode"])
        self.assertAlmostEqual(1.2, default_snap["recall_gate_timeout_seconds"], places=3)
        self.assertEqual("auto_jev", default_snap["write_gate_engine"])
        self.assertFalse(default_snap["enable_p5_b1_recall_gate"])
        self.assertTrue(default_snap["summary_worthiness_gate_enabled"])
        self.assertFalse(default_snap["laya_port_attached"])
        self.assertFalse(default_snap["laya_port_ready"])
        self.assertFalse(default_snap["write_gate_circuit_open"])
        for forbidden in ("api_key", "token", "secret"):
            self.assertNotIn(forbidden, default_snap)

        port = _StrictRealLayaDecisionPort(ready=True, mode="remote")
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        gates = MemoryWriteGates(failure_threshold=1, cooldown_seconds=60.0)
        gates._record_failure()
        cfg = ConfigView(
            {
                "recall_gate": {"mode": "laya_only", "timeout_seconds": 2.5},
                "memory_capture": {"write_gate_engine": "rules_only"},
                "private_companion_bridge": {"enable_p5_b1_recall_gate": True},
                "memory_summary": {"worthiness_gate_enabled": False},
            }
        )
        snap = build_laya_gate_status_snapshot(cfg, context=ctx, write_gates=gates)
        self.assertEqual("laya_only", snap["recall_gate_mode"])
        self.assertAlmostEqual(2.5, snap["recall_gate_timeout_seconds"], places=3)
        self.assertEqual("rules_only", snap["write_gate_engine"])
        self.assertTrue(snap["enable_p5_b1_recall_gate"])
        self.assertFalse(snap["summary_worthiness_gate_enabled"])
        self.assertTrue(snap["laya_port_attached"])
        self.assertTrue(snap["laya_port_ready"])
        self.assertTrue(snap["write_gate_circuit_open"])

    def test_snapshot_exposed_on_service_and_bridge_and_never_raises(self) -> None:
        class _BrokenPort:
            def is_ready(self) -> bool:
                raise RuntimeError("boom")

            def breaker_state(self) -> dict:
                raise RuntimeError("boom")

        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: _BrokenPort()})
        with tempfile.TemporaryDirectory() as tmpdir:
            service = MemoryCompanionService(
                context=ctx,
                config=ConfigView(
                    {
                        "recall_gate": {"mode": "rules_only", "timeout_seconds": 99.0},
                        "memory_capture": {"write_gate_engine": "auto_jev"},
                        "private_companion_bridge": {"enable_p5_b1_recall_gate": True},
                    }
                ),
                plugin_root=ROOT,
                data_dir=Path(tmpdir),
                defer_database_initialization=True,
                plugin_version="2.6.16",
            )
            try:
                bridge = MemoryCompanionBridge(service)
                svc_snap = service.laya_gate_status_snapshot()
                bridge_snap = bridge.laya_gate_status_snapshot()
                self.assertEqual(svc_snap, bridge_snap)
                self.assertEqual("rules_only", svc_snap["recall_gate_mode"])
                self.assertAlmostEqual(5.0, svc_snap["recall_gate_timeout_seconds"], places=3)
                self.assertEqual("auto_jev", svc_snap["write_gate_engine"])
                self.assertAlmostEqual(4.5, svc_snap["write_gate_async_timeout_seconds"], places=3)
                self.assertTrue(svc_snap["enable_p5_b1_recall_gate"])
                self.assertTrue(svc_snap["laya_port_attached"])
                self.assertFalse(svc_snap["laya_port_ready"])
            finally:
                service.store.close()


class WriteGateTimeoutSlimmingAndLaneCompatTests(unittest.IsolatedAsyncioTestCase):
    async def test_online_default_1_5s_and_async_summary_default_4_5s_timeouts(self) -> None:
        self.assertAlmostEqual(1.5, DEFAULT_ONLINE_WRITE_GATE_TIMEOUT_SECONDS, places=3)
        self.assertAlmostEqual(1.5, DEFAULT_WRITE_GATE_TIMEOUT_SECONDS, places=3)
        self.assertAlmostEqual(4.5, DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS, places=3)

        port = _StrictRealLayaDecisionPort(
            lambda _state, questions, _src, _to: {
                "status": "ok",
                "answers": {
                    "write_salience": {"type": "score", "score": 0.85},
                    "memory_reaction": {"choice": "accepted", "answer_confidence": 0.9},
                    "scar_scene_policy": {"choice": "allow", "answer_confidence": 0.9},
                    "summary_narrative_frame": {"choice": "diegetic", "answer_confidence": 0.92},
                },
                "mode": "astrbot",
            }
        )
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        gates = MemoryWriteGates()

        await gates.judge_write_salience(context=ctx, engine="auto_jev", content="每周三晚八点练琴")
        await gates.classify_memory_reaction(context=ctx, engine="auto_jev", text="对的你还记得")
        await gates.judge_scar_scene_sensitivity(
            context=ctx, engine="auto_jev", memory_content="伤心往事", user_message="天气很好", scar_weight=0.7
        )
        await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary="今晚一起散步聊了新专辑。",
            transcript_excerpt="阿林: 今晚散步真舒服\n小汐: 是呀风很轻",
        )

        by_head = {next(iter(call["questions"])): call["timeout_seconds"] for call in port.calls}
        self.assertAlmostEqual(1.45, by_head["write_salience"], places=3)
        self.assertAlmostEqual(1.45, by_head["memory_reaction"], places=3)
        self.assertAlmostEqual(1.45, by_head["scar_scene_policy"], places=3)
        self.assertAlmostEqual(4.45, by_head["summary_narrative_frame"], places=3)

    def test_async_timeout_config_resolution_and_alias_clamping(self) -> None:
        self.assertAlmostEqual(4.5, resolve_write_gate_async_timeout_seconds(ConfigView({})), places=3)
        self.assertAlmostEqual(
            6.5,
            resolve_write_gate_async_timeout_seconds(
                ConfigView({"memory_capture": {"write_gate_async_timeout_seconds": 6.5}})
            ),
            places=3,
        )
        # Legacy capture.* alias resolves seamlessly via ConfigView & plain mapping.
        self.assertAlmostEqual(
            7.0,
            resolve_write_gate_async_timeout_seconds(
                ConfigView({"capture": {"write_gate_async_timeout_seconds": 7.0}})
            ),
            places=3,
        )
        self.assertAlmostEqual(
            5.5,
            resolve_write_gate_async_timeout_seconds(
                {"capture": {"write_gate_async_timeout_seconds": 5.5}}
            ),
            places=3,
        )
        self.assertAlmostEqual(1.0, normalize_write_gate_async_timeout_seconds(0.2), places=3)
        self.assertAlmostEqual(15.0, normalize_write_gate_async_timeout_seconds(99.0), places=3)
        self.assertAlmostEqual(4.5, normalize_write_gate_async_timeout_seconds(True), places=3)
        self.assertAlmostEqual(4.5, normalize_write_gate_async_timeout_seconds("bad"), places=3)

    async def test_summary_narrative_frame_payload_slimming_2940_chars_to_le_1100(self) -> None:
        # Build a realistic 2,940+ char bloated payload with opening/closing anchors & redundant canonical summary.
        turns = [
            "阿林: 开场锚点——我们刚聊完今天雨夜散步去买桂花酒酿圆子的事，路上雨特别大。",
            "小汐: 我把伞撑过去一点，免得你肩膀淋湿啦。",
            *[
                f"阿林: 中间第{i}句日常寒暄与沿途见闻记录，包含很多琐碎的街景细节和笑声片段。"
                for i in range(1, 40)
            ],
            "阿林: 收尾锚点——对了，顺便问一句你最近写故事的世界观设定文档收尾了吗？",
            "小汐: 写完大半啦，回头整理好了拿给你看。",
        ]
        long_transcript = "\n".join(turns)
        long_summary = (
            "首段核心叙事：2026-12-16 晚间雨夜，阿林与我一起撑伞散步买了桂花酒酿圆子。"
            + "我们一路聊着沿途店铺与最近的生活琐事，" * 45
            + "尾段核心叙事：临近结束时阿林关心了我写故事的进度。"
        )
        redundant_canonical = long_summary[:600]
        self.assertGreaterEqual(len(long_transcript) + len(long_summary) + len(redundant_canonical), 2940)

        captured: list[dict] = []

        def _handler(state_json, _questions, _src, timeout_seconds):
            captured.append({"state_json": state_json, "timeout_seconds": timeout_seconds})
            return {
                "status": "ok",
                "answers": {"summary_narrative_frame": {"choice": "diegetic", "answer_confidence": 0.94}},
                "mode": "astrbot",
            }

        port = _StrictRealLayaDecisionPort(_handler)
        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: port})
        gates = MemoryWriteGates()

        verdict = await gates.judge_summary_narrative_frame(
            context=ctx,
            engine="auto_jev",
            summary=long_summary,
            transcript_excerpt=long_transcript,
            canonical_summary=redundant_canonical,
            summary_epistemic_stance="direct_fact",
        )
        self.assertEqual("diegetic", verdict.frame)
        self.assertEqual(1, len(captured))
        sent_json = captured[0]["state_json"]
        self.assertLessEqual(len(sent_json), SUMMARY_NARRATIVE_FRAME_MAX_STATE_CHARS)
        self.assertGreaterEqual(captured[0]["timeout_seconds"], 4.0)

        parsed = json.loads(sent_json)
        self.assertIn("开场锚点", parsed["transcript_excerpt"])
        self.assertIn("收尾锚点", parsed["transcript_excerpt"])
        self.assertIn("首段核心叙事", parsed["summary"])
        self.assertIn("尾段核心叙事", parsed["summary"])
        self.assertNotIn("canonical_summary", parsed)
        self.assertEqual("direct_fact", parsed["summary_epistemic_stance"])

        # Distinct canonical_summary is preserved while still respecting the <=1,100-char ceiling.
        distinct_state = compact_narrative_frame_state(
            transcript_excerpt=long_transcript + '\n"quoted"\\"line\\"\n' * 10,
            summary=long_summary,
            canonical_summary="完全独立视角的元叙事点评：双方在虚构设定中按剧本互动。",
            summary_epistemic_stance="direct_fact",
        )
        distinct_json = json.dumps(distinct_state, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(distinct_json), SUMMARY_NARRATIVE_FRAME_MAX_STATE_CHARS)
        self.assertIn("canonical_summary", distinct_state)
        self.assertIn("元叙事点评", distinct_state["canonical_summary"])

    async def test_lane_and_mutate_breaker_compat_across_old_and_new_ports(self) -> None:
        from astrbot_plugin_memory_companion.core.recall_gate import (
            HybridRecallGate,
            LAYA_LANE_FOREGROUND_REALTIME,
        )
        from astrbot_plugin_memory_companion.core.summary_worthiness_gate import (
            SummaryWorthinessGate,
        )

        # 1) New three-lane port: lane-scoped breaker/readiness + explicit lane kwarg.
        class _ThreeLaneLayaPort:
            def __init__(self) -> None:
                self.calls: list[dict] = []
                self.open_lanes: set[str] = set()

            def is_ready(self, *, lane: str | None = None) -> bool:
                return (lane or "foreground_realtime") not in self.open_lanes

            def breaker_state(self, *, lane: str | None = None) -> dict:
                is_open = (lane or "foreground_realtime") in self.open_lanes
                return {"state": "open" if is_open else "closed"}

            async def classify_questions(
                self,
                state: str,
                questions: dict,
                *,
                logical_source: str = "external_plugin",
                timeout_seconds: float | None = None,
                lane: str | None = None,
                mutate_breaker: bool = True,
            ) -> dict:
                self.calls.append(
                    {
                        "method": "classify_questions",
                        "logical_source": logical_source,
                        "timeout_seconds": timeout_seconds,
                        "lane": lane,
                        "mutate_breaker": mutate_breaker,
                    }
                )
                head = next(iter(questions))
                if head == "temporal_recall_scope":
                    return {"status": "ok", "answers": {head: {"choice": "yesterday", "answer_confidence": 0.91}}}
                return {"status": "ok", "answers": {head: {"choice": "diegetic", "answer_confidence": 0.93}}}

            async def ask_boolean(
                self,
                question_name: str,
                instructions: str,
                state: str,
                *,
                logical_source: str = "external_plugin",
                timeout_seconds: float | None = None,
                true_criteria: str = "",
                false_criteria: str = "",
                lane: str | None = None,
                mutate_breaker: bool = True,
            ) -> dict:
                self.calls.append(
                    {
                        "method": "ask_boolean",
                        "logical_source": logical_source,
                        "timeout_seconds": timeout_seconds,
                        "lane": lane,
                        "mutate_breaker": mutate_breaker,
                    }
                )
                return {"status": "ok", "answer": True, "confidence": 0.92, "mode": "astrbot"}

        new_port = _ThreeLaneLayaPort()
        new_ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: new_port})
        gates = MemoryWriteGates()

        frame = await gates.judge_summary_narrative_frame(
            context=new_ctx,
            engine="auto_jev",
            summary="一起吃火锅",
            transcript_excerpt="用户: 今晚吃火锅吧\n助手: 好呀",
        )
        self.assertEqual("diegetic", frame.frame)
        self.assertEqual(WRITE_GATE_LANE, new_port.calls[-1]["lane"])
        self.assertTrue(new_port.calls[-1]["mutate_breaker"])

        worthiness = SummaryWorthinessGate()
        w_res = await worthiness.judge_summary_batch_worthy(
            context=new_ctx,
            rows=[
                {"event_type": "user_message", "content": "明天去面试"},
                {"event_type": "bot_response", "content": "加油呀"},
            ],
            mode="laya_only",
        )
        self.assertTrue(w_res.allow)
        self.assertEqual(WRITE_GATE_LANE, new_port.calls[-1]["lane"])

        # Opening background_memory_write breaker must NOT block foreground recall_gate or temporal recall.
        new_port.open_lanes.add(WRITE_GATE_LANE)
        blocked_write = await gates.judge_summary_narrative_frame(
            context=new_ctx,
            engine="auto_jev",
            summary="一起吃火锅",
            transcript_excerpt="用户: 今晚吃火锅吧",
        )
        self.assertEqual("laya_circuit_open", blocked_write.reason)

        recall_gate = HybridRecallGate(config={"recall_gate": {"mode": "laya_only"}}, context=new_ctx)
        r_res = await recall_gate.evaluate("上次那家店", context=new_ctx)
        self.assertTrue(r_res.needs_recall)
        self.assertEqual("laya_decision_port", r_res.source)
        self.assertEqual(LAYA_LANE_FOREGROUND_REALTIME, new_port.calls[-1]["lane"])

        scope, src = await classify_temporal_recall_scope_via_laya("昨天聊过啥", context=new_ctx)
        self.assertEqual("yesterday", scope)
        self.assertEqual("laya_standalone", src)
        self.assertEqual(LAYA_LANE_FOREGROUND_REALTIME, new_port.calls[-1]["lane"])

        # 2) Single-breaker intermediate port (exposes mutate_breaker without lane):
        # background write gates automatically pass mutate_breaker=False to protect foreground.
        class _MutateBreakerOnlyPort:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            def is_ready(self) -> bool:
                return True

            def breaker_state(self) -> dict:
                return {"state": "closed"}

            async def classify_questions(
                self,
                state: str,
                questions: dict,
                *,
                logical_source: str = "external_plugin",
                timeout_seconds: float | None = None,
                mutate_breaker: bool = True,
            ) -> dict:
                self.calls.append({"logical_source": logical_source, "mutate_breaker": mutate_breaker})
                return {"status": "ok", "answers": {"summary_narrative_frame": {"choice": "diegetic", "answer_confidence": 0.95}}}

        mid_port = _MutateBreakerOnlyPort()
        mid_ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: mid_port})
        mid_res = await gates.judge_summary_narrative_frame(
            context=mid_ctx,
            engine="auto_jev",
            summary="今晚散步",
            transcript_excerpt="用户: 去散步吧",
        )
        self.assertEqual("diegetic", mid_res.frame)
        self.assertFalse(mid_port.calls[0]["mutate_breaker"])


if __name__ == "__main__":
    unittest.main()

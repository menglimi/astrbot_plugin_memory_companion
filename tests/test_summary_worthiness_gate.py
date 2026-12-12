"""Tests for the decoupled summary-batch worthiness pre-screening gate (#190-lite).

Verifies:
  1. Tier 1 lexical whitelist: pure phatic/media chatter short-circuits cleanly,
     while 3-char life events ("我阳了", "买房了", "确诊了", "改名了") and memory
     corrections ("你记错了") are NEVER false-dropped as ``skip_chatter``.
  2. ``proactive_message`` is recognized as Bot in both assessment & transcript.
  3. Tier 2 reuses #197's shared ``LayaDecisionPort`` and standalone AstrBot
     DecisionProvider without passing unsupported ``criteria=`` (<= v4.29.4),
     blocks paid ``OpenAIDecisionProvider``, recovers float32 drift, and enforces
     circuit breaker + fail-open guarantees.
  4. Lease ownership protection (P0-6): pre-screen settlement acquires a lease
     and passes ``lease_token`` to ``finish_summary_batch(..., no_memory=True)``,
     preventing a slow/stale pre-screener from clobbering another worker.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.recall_gate import (
    LAYA_DECISION_PORT_ATTR,
    HybridRecallGate,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from astrbot_plugin_memory_companion.core.summary_worthiness_gate import (
    SummaryWorthinessGate,
    _format_compact_transcript,
    assess_summary_batch_worthiness,
)


def _row(
    idx: int,
    content: str,
    *,
    event_type: str = "user_message",
    subject_id: str = "u1",
    metadata: dict | None = None,
) -> dict:
    return {
        "id": f"ev-{idx}",
        "event_type": event_type,
        "subject_id": subject_id,
        "content": content,
        "occurred_at": f"2026-12-06T12:0{idx}:00+00:00",
        "scope": "private",
        "metadata": metadata or {},
    }


class LexicalSummaryWorthinessTests(unittest.TestCase):
    def test_pure_phatic_and_media_chatter_skips_cleanly(self) -> None:
        chatter_rows = [
            _row(1, "嗯嗯"),
            _row(2, "哈哈", event_type="bot_response", subject_id="self"),
            _row(3, "[图片] [表情]"),
            _row(4, "哈哈哈哈"),
        ]
        res = assess_summary_batch_worthiness(chatter_rows)
        self.assertEqual("skip_chatter", res.tier)
        self.assertEqual(0, res.substantive_user_rows)

        # Natural Chinese greetings without Laya bundle are borderline (delegated to Tier 2 Laya, never hardcoded wordlist)
        greeting_rows = [
            _row(1, "晚安呀"),
            _row(2, "晚安，好梦哦", event_type="bot_response", subject_id="self"),
        ]
        self.assertEqual("borderline", assess_summary_batch_worthiness(greeting_rows).tier)

    def test_three_char_life_events_are_never_killed_by_skip_chatter(self) -> None:
        for phrase in ("我阳了", "买房了", "确诊了", "改名了", "领证了"):
            with self.subTest(phrase=phrase):
                rows = [
                    _row(1, phrase),
                    _row(2, "真的吗注意身体呀", event_type="bot_response", subject_id="self"),
                ]
                res = assess_summary_batch_worthiness(rows)
                self.assertNotEqual(
                    "skip_chatter",
                    res.tier,
                    f"3-char event {phrase!r} must NEVER be dropped as skip_chatter",
                )
                self.assertIn(res.tier, {"borderline", "worthy"})

    def test_memory_correction_short_turn_is_never_skip_chatter(self) -> None:
        rows = [
            _row(1, "你记错了"),
            _row(2, "抱歉我记混了", event_type="bot_response", subject_id="self"),
        ]
        res = assess_summary_batch_worthiness(rows)
        self.assertNotEqual("skip_chatter", res.tier)

    def test_proactive_message_recognized_as_bot_in_assessment_and_transcript(self) -> None:
        rows = [
            _row(1, "早安呀，今天也要元气满满", event_type="proactive_message", subject_id="bot-1"),
            _row(2, "嗯嗯", event_type="user_message", subject_id="u1"),
            _row(3, "哈哈", event_type="user_message", subject_id="u1"),
        ]
        res = assess_summary_batch_worthiness(rows)
        self.assertEqual(2, res.user_rows)
        self.assertEqual("skip_chatter", res.tier)

        transcript = _format_compact_transcript(rows)
        self.assertIn("Bot: 早安呀，今天也要元气满满", transcript)
        self.assertNotIn("User: 早安呀，今天也要元气满满", transcript)

    def test_substantive_cues_and_forwards_are_worthy(self) -> None:
        rows = [
            _row(1, "我2026-12-18要去北京出差，顺便见老同学。"),
            _row(2, "好的路上注意安全", event_type="bot_response", subject_id="self"),
        ]
        res = assess_summary_batch_worthiness(rows)
        self.assertEqual("worthy", res.tier)
        self.assertTrue(res.has_fact_cue)


class SemanticSummaryWorthinessGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuses_shared_laya_decision_port_with_feature_detected_kwargs(self) -> None:
        gate = SummaryWorthinessGate()
        seen_calls: list[tuple[str, str, str, dict]] = []

        class _MinimalPort:
            """Accepts ONLY (question_name, instructions, state_text, timeout_seconds) — no criteria kwargs."""

            def is_ready(self) -> bool:
                return True

            def breaker_state(self) -> dict:
                return {"state": "closed"}

            async def ask_boolean(
                self,
                question_name: str,
                instructions: str,
                state_text: str,
                *,
                timeout_seconds: float = 1.0,
            ) -> dict:
                seen_calls.append((question_name, instructions, state_text, {"timeout": timeout_seconds}))
                return {"status": "ok", "answer": False, "confidence": 0.91, "mode": "shared_laya"}

        ctx = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: _MinimalPort()})
        rows = [
            _row(1, "今天有点无聊"),
            _row(2, "那你想做点什么呀", event_type="bot_response", subject_id="self"),
        ]
        decision = await gate.judge_summary_batch_worthy(
            context=ctx,
            rows=rows,
            session_label="私聊:林溪",
            config=ConfigView({"recall_gate": {"mode": "auto"}}),
        )
        self.assertFalse(decision.allow)
        self.assertEqual("laya_decision_port", decision.source)
        self.assertEqual("shared_laya", decision.backend_mode)
        self.assertEqual(1, len(seen_calls))
        self.assertEqual("batch_memory_worthy", seen_calls[0][0])

    async def test_astrbot_v4294_compat_never_passes_criteria_kwarg_and_recovers_float32_drift(self) -> None:
        gate = SummaryWorthinessGate()
        constructed_kwargs: list[dict] = []

        class _StrictV4294BooleanQuestion:
            """Simulates AstrBot <= v4.29.4 DecisionBooleanQuestion (no criteria parameter!)."""

            def __init__(self, instructions: str) -> None:
                constructed_kwargs.append({"instructions": instructions})
                self.instructions = instructions

        class _SystemOneFloat32DriftProvider:
            provider_config = {"id": "laya-v4294", "type": "system_one_decision"}

            async def ask(self, questions, state):
                q = questions["batch_memory_worthy"]
                assert isinstance(q, _StrictV4294BooleanQuestion)
                raise RuntimeError(
                    'System One endpoint returned an invalid boolean answer for batch_memory_worthy: '
                    '{"noul": 1.0000002}'
                )

        provider = _SystemOneFloat32DriftProvider()
        ctx = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=provider,
                decision_provider_insts=[provider],
            )
        )
        rows = [_row(1, "我阳了"), _row(2, "快休息", event_type="bot_response", subject_id="self")]
        with patch(
            "astrbot_plugin_memory_companion.core.summary_worthiness_gate._resolve_decision_boolean_question_cls",
            return_value=_StrictV4294BooleanQuestion,
        ):
            decision = await gate.judge_summary_batch_worthy(
                context=ctx,
                rows=rows,
                config=ConfigView({"recall_gate": {"mode": "auto"}}),
            )
        self.assertTrue(decision.allow)
        self.assertEqual("astrbot_decision_provider", decision.source)
        self.assertIn("float32_compat", decision.reason)
        self.assertEqual(1, len(constructed_kwargs))

    async def test_paid_openai_decision_is_strictly_blocked_and_fails_open(self) -> None:
        gate = SummaryWorthinessGate()

        class _PaidOpenAIDecision:
            provider_config = {"id": "oai-paid", "type": "openai_decision", "model": "gpt-4o-mini"}

            def __init__(self) -> None:
                self.called = False

            async def ask(self, questions, state):
                self.called = True
                raise AssertionError("Paid OpenAIDecisionProvider must NEVER be called")

        paid = _PaidOpenAIDecision()
        ctx = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=paid,
                decision_provider_insts=[paid],
            )
        )
        rows = [_row(1, "今天逛街了"), _row(2, "买了什么", event_type="bot_response", subject_id="self")]
        decision = await gate.judge_summary_batch_worthy(
            context=ctx,
            rows=rows,
            config=ConfigView({"recall_gate": {"mode": "auto"}}),
        )
        self.assertTrue(decision.allow)
        self.assertEqual("fallback", decision.source)
        self.assertFalse(paid.called)

    async def test_circuit_breaker_opens_after_repeated_failures_and_respects_rules_only(self) -> None:
        gate = SummaryWorthinessGate(astrbot_breaker_threshold=2, astrbot_breaker_cooldown_seconds=60.0)

        class _FlakySystemOne:
            provider_config = {"id": "laya-flaky", "type": "system_one_decision"}

            def __init__(self) -> None:
                self.calls = 0

            async def ask(self, questions, state):
                self.calls += 1
                raise RuntimeError("backend unreachable")

        flaky = _FlakySystemOne()
        ctx = SimpleNamespace(
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=flaky,
                decision_provider_insts=[flaky],
            )
        )
        rows = [_row(1, "今天还行"), _row(2, "挺好的", event_type="bot_response", subject_id="self")]
        for _ in range(2):
            d = await gate.judge_summary_batch_worthy(context=ctx, rows=rows)
            self.assertTrue(d.allow)
        # 3rd call must be short-circuited by open breaker without calling flaky.ask again
        d_open = await gate.judge_summary_batch_worthy(context=ctx, rows=rows)
        self.assertTrue(d_open.allow)
        self.assertEqual("astrbot_circuit_open", d_open.reason)
        self.assertEqual(2, flaky.calls)

        # rules_only mode fails open without touching provider
        d_rules = await gate.judge_summary_batch_worthy(
            context=ctx,
            rows=rows,
            config=ConfigView({"recall_gate": {"mode": "rules_only"}}),
        )
        self.assertTrue(d_rules.allow)
        self.assertEqual("rules_only", d_rules.source)


class SummaryWorthinessLeaseAndServiceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _make_service(self, tmp: str) -> tuple[MemoryCompanionService, MemoryStore]:
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={
                "memory_summary": {
                    "enabled": True,
                    "worthiness_gate_enabled": True,
                    "trigger_messages": 2,
                    "max_calls_per_session_hour": 24,
                    "provider_timeout_seconds": 60,
                },
                "recall_gate": {"mode": "auto"},
            },
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        return service, service.store

    async def _seed_batch(
        self,
        store: MemoryStore,
        session_id: str,
        messages: list[tuple[str, str, str]],
    ) -> str:
        rows: list[dict] = []
        for idx, (event_type, subject_id, content) in enumerate(messages, start=1):
            occurred_at = f"2026-12-06T12:0{idx}:00+00:00"
            ev_id = await store.add_timeline_event(
                event_type=event_type,
                session_id=session_id,
                scope="private",
                subject_id=subject_id,
                object_id="bot-1",
                content=content,
                occurred_at=occurred_at,
                metadata={"owner_bot_id": "bot-1"},
            )
            rows.append(
                {
                    "id": ev_id,
                    "event_type": event_type,
                    "subject_id": subject_id,
                    "content": content,
                    "occurred_at": occurred_at,
                }
            )
        return await store.create_summary_batch(session_id, "private", rows)

    async def test_pure_chatter_batch_settles_no_memory_with_lease_and_zero_llm_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, store = await self._make_service(tmp)
            try:
                sid = "qq:FriendMessage:chatter1"
                batch_id = await self._seed_batch(
                    store,
                    sid,
                    [
                        ("user_message", "u1", "哈哈哈哈"),
                        ("bot_response", "self", "哈哈"),
                        ("user_message", "u1", "嗯嗯"),
                    ],
                )
                llm_called = False

                async def _never_called(_self, _ctx):
                    nonlocal llm_called
                    llm_called = True
                    return []

                service._summary_provider_attempts = MethodType(_never_called, service)
                finish_tokens: list[str] = []
                orig_finish = store.finish_summary_batch

                async def _spy_finish(*args, **kwargs):
                    finish_tokens.append(str(kwargs.get("lease_token") or ""))
                    return await orig_finish(*args, **kwargs)

                store.finish_summary_batch = _spy_finish  # type: ignore[method-assign]
                ctx = SessionContext(
                    session_id=sid, scope="private", user_id="u1", bot_id="bot-1", platform="qq"
                )
                await service.maybe_summarize_session(ctx, force=False, recovery_batch_id=batch_id)

                self.assertFalse(llm_called)
                self.assertEqual(1, len(finish_tokens))
                self.assertTrue(bool(finish_tokens[0]), "finish_summary_batch MUST receive non-empty lease_token")
                batch = await store.get_summary_batch(batch_id)
                self.assertEqual("no_memory", batch["state"])
                self.assertIn("lexical_gate:", batch["last_error"])
            finally:
                service.close()

    async def test_p0_6_stale_prescreen_cannot_clobber_batch_after_lease_ownership_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, store = await self._make_service(tmp)
            try:
                sid = "qq:FriendMessage:race1"
                batch_id = await self._seed_batch(
                    store,
                    sid,
                    [
                        ("user_message", "u1", "我阳了"),
                        ("bot_response", "self", "快好好休息"),
                    ],
                )
                other_worker_token = "worker-b-active-lease-token"

                class _SlowLayaPort:
                    def is_ready(self) -> bool:
                        return True

                    async def ask_boolean(self, question_name, instructions, state_text, **kwargs):
                        # Simulate worker A's pre-screen lease expiring and worker B taking over!
                        with store._lock, store._transaction_sync():
                            store._conn.execute(
                                "UPDATE summary_batches SET lease_token=?, lease_expires_at=? WHERE id=?",
                                (other_worker_token, "2099-01-01T00:00:00+00:00", batch_id),
                            )
                        return {"status": "ok", "answer": False, "confidence": 0.9}

                service.context = SimpleNamespace(**{LAYA_DECISION_PORT_ATTR: _SlowLayaPort()})
                service._summary_provider_attempts = MethodType(
                    lambda _s, _ctx: asyncio.sleep(0, result=[]), service
                )
                ctx = SessionContext(
                    session_id=sid, scope="private", user_id="u1", bot_id="bot-1", platform="qq"
                )
                await service.maybe_summarize_session(ctx, force=False, recovery_batch_id=batch_id)

                # Worker A MUST have aborted on lease mismatch — batch remains owned by worker B!
                batch = await store.get_summary_batch(batch_id)
                self.assertNotEqual("no_memory", batch["state"])
                self.assertEqual(other_worker_token, batch["lease_token"])
            finally:
                service.close()

    async def test_three_char_event_fails_open_to_summarizer_when_no_decision_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, store = await self._make_service(tmp)
            try:
                sid = "qq:FriendMessage:life3"
                batch_id = await self._seed_batch(
                    store,
                    sid,
                    [
                        ("user_message", "u1", "买房了"),
                        ("bot_response", "self", "恭喜呀"),
                    ],
                )
                reached_summarizer = False

                async def _spy_attempts(_self, _ctx):
                    nonlocal reached_summarizer
                    reached_summarizer = True
                    return []

                service._summary_provider_attempts = MethodType(_spy_attempts, service)
                ctx = SessionContext(
                    session_id=sid, scope="private", user_id="u1", bot_id="bot-1", platform="qq"
                )
                await service.maybe_summarize_session(ctx, force=False, recovery_batch_id=batch_id)

                self.assertTrue(reached_summarizer, "3-char life event must reach Summarizer LLM")
                batch = await store.get_summary_batch(batch_id)
                self.assertEqual("pending", batch["state"])
                # Pre-screen lease must also be released when no summary provider was available
                self.assertEqual("", batch["lease_token"])
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()

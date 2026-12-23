"""Regression tests for auto-derived summary run_total_budget_seconds when set to 0."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from .package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

import astrbot_plugin_memory_companion.core.service as service_mod
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService


class _ServiceTimeProxy:
    """Proxy stdlib time module for core.service only, without altering asyncio's monotonic clock."""

    def __init__(self, clock: list[float]) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock[0]

    def __getattr__(self, name: str):
        return getattr(time, name)


class _ClockAdvancingProvider:
    def __init__(self, responses: list[object], clock: list[float], step_seconds: float) -> None:
        self._responses = list(responses)
        self._clock = clock
        self._step = float(step_seconds)
        self.calls: list[dict[str, object]] = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        self._clock[0] += self._step
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(
            completion_text=json.dumps(item, ensure_ascii=False),
            raw_completion=None,
        )


class SummaryBudgetZeroCapTests(unittest.IsolatedAsyncioTestCase):
    def _build_service(
        self,
        tmp: str,
        *,
        provider_timeout_seconds: int,
        run_total_budget_seconds: float,
    ) -> MemoryCompanionService:
        svc = MemoryCompanionService(
            context=None,
            config={
                "enabled": True,
                "retrieval": {"embedding_enabled": False},
                "memory_summary": {
                    "enabled": True,
                    "min_events": 1,
                    "trigger_event_count": 1,
                    "max_events_per_summary": 8,
                    "max_retries": 3,
                    "retry_backoff_seconds": 60,
                    "transient_retry_cooldown_minutes": 10,
                    "max_calls_per_session_hour": 30,
                    "request_max_retries": 1,
                    "worthiness_gate_enabled": False,
                    "provider_timeout_seconds": provider_timeout_seconds,
                    "run_total_budget_seconds": run_total_budget_seconds,
                    "failure_circuit_threshold": 0,
                    "max_transient_retries": 5,
                },
            },
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        svc._schedule_memory_embedding = lambda *args: None
        svc.auto_distill_core_memory = AsyncMock(return_value={})
        return svc

    @staticmethod
    def _ctx(suffix: int) -> SessionContext:
        return SessionContext(
            session_id=f"onebot_qq:GroupMessage:{300000 + suffix}",
            scope="group",
            platform="onebot_qq",
            group_id=str(300000 + suffix),
            bot_id="bot-main",
            persona_id="default-persona",
        )

    async def _seed_event(self, svc: MemoryCompanionService, ctx: SessionContext, text: str) -> str:
        return await svc.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope=ctx.scope,
            subject_id="u100",
            object_id=ctx.group_id,
            content=text,
            metadata={
                "platform": ctx.platform,
                "owner_bot_id": ctx.bot_id,
                "persona_id": ctx.persona_id,
                "group_id": ctx.group_id,
                "sender_name": "小陈",
            },
            occurred_at="2026-12-20T01:00:00+00:00",
        )

    async def test_zero_budget_honors_300s_provider_timeout_instead_of_120s_cap(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            svc = self._build_service(tmp, provider_timeout_seconds=300, run_total_budget_seconds=0.0)
            cleanup.callback(svc.close)
            ctx = self._ctx(1)
            ev_id = await self._seed_event(svc, ctx, "今天约好了下周三一起去美术馆看展。")

            clock = [1000.0]
            # Primary takes 150s and fails; fallback succeeds. Previously the 120s cap aborted attempt 2.
            primary = _ClockAdvancingProvider([TimeoutError("primary slow timeout")], clock, step_seconds=150.0)
            fallback = _ClockAdvancingProvider(
                [
                    {
                        "outcome": "memory",
                        "summary": "约好下周三一起去美术馆看展。",
                        "summary_refs": [ev_id],
                        "key_facts": [],
                        "importance": 0.6,
                    }
                ],
                clock,
                step_seconds=10.0,
            )

            async def _attempts(*_args, **_kwargs):
                return [
                    {"source": "primary", "provider_id": "slow-llm", "provider": primary},
                    {"source": "fallback", "provider_id": "backup-llm", "provider": fallback},
                ]

            svc._summary_provider_attempts = _attempts
            with patch.object(service_mod, "time", _ServiceTimeProxy(clock)):
                memory_id = await svc.maybe_summarize_session(ctx)

            self.assertTrue(memory_id, "fallback attempt at 150s must not be truncated by old 120s cap")
            self.assertEqual(1, len(primary.calls))
            self.assertEqual(1, len(fallback.calls))

    async def test_zero_budget_retains_600s_safety_ceiling_when_provider_timeout_is_large(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            svc = self._build_service(tmp, provider_timeout_seconds=900, run_total_budget_seconds=0.0)
            cleanup.callback(svc.close)
            ctx = self._ctx(2)
            ev_id = await self._seed_event(svc, ctx, "周末去海边拍照，顺便买些手冲咖啡豆。")

            clock = [2000.0]
            primary = _ClockAdvancingProvider([TimeoutError("very slow timeout")], clock, step_seconds=610.0)
            fallback = _ClockAdvancingProvider(
                [
                    {
                        "outcome": "memory",
                        "summary": "周末去海边拍照并买手冲咖啡豆。",
                        "summary_refs": [ev_id],
                        "key_facts": [],
                        "importance": 0.6,
                    }
                ],
                clock,
                step_seconds=5.0,
            )

            async def _attempts(*_args, **_kwargs):
                return [
                    {"source": "primary", "provider_id": "slow-llm", "provider": primary},
                    {"source": "fallback", "provider_id": "backup-llm", "provider": fallback},
                ]

            svc._summary_provider_attempts = _attempts
            with patch.object(service_mod, "time", _ServiceTimeProxy(clock)):
                memory_id = await svc.maybe_summarize_session(ctx)

            self.assertEqual("", memory_id)
            self.assertEqual(1, len(primary.calls))
            self.assertEqual(0, len(fallback.calls))

            # At 550s (< 600s ceiling), fallback STILL runs for provider_timeout_seconds=900.
            ctx3 = self._ctx(3)
            ev3 = await self._seed_event(svc, ctx3, "周五晚上约好去吃寿喜烧。")
            clock3 = [3000.0]
            primary3 = _ClockAdvancingProvider([TimeoutError("slow primary")], clock3, step_seconds=550.0)
            fallback3 = _ClockAdvancingProvider(
                [
                    {
                        "outcome": "memory",
                        "summary": "周五晚上约好去吃寿喜烧。",
                        "summary_refs": [ev3],
                        "key_facts": [],
                        "importance": 0.6,
                    }
                ],
                clock3,
                step_seconds=5.0,
            )

            async def _attempts3(*_args, **_kwargs):
                return [
                    {"source": "primary", "provider_id": "slow-llm", "provider": primary3},
                    {"source": "fallback", "provider_id": "backup-llm", "provider": fallback3},
                ]

            svc._summary_provider_attempts = _attempts3
            with patch.object(service_mod, "time", _ServiceTimeProxy(clock3)):
                memory_id3 = await svc.maybe_summarize_session(ctx3)

            self.assertTrue(memory_id3)
            self.assertEqual(1, len(primary3.calls))
            self.assertEqual(1, len(fallback3.calls))

    def test_schema_hint_matches_600s_auto_derivation_cap(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        hint = schema["memory_summary"]["items"]["run_total_budget_seconds"]["hint"]
        self.assertIn("min(600, max(30, 总结模型超时秒数))", hint)
        self.assertIn("并非无限", hint)


if __name__ == "__main__":
    unittest.main()

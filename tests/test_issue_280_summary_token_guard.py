"""Issue #280 阶段性总结 Token 异常消耗防护与熔断回归测试。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from .package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import (
    MAX_ASSERTION_VALUE_CHARS,
    MAX_ASSERTIONS_PER_BATCH,
)
from astrbot_plugin_memory_companion.core.local_time import local_tz
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.retrieval import SummaryProviderCircuitBreaker
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from .test_summary_batch_recovery import Provider


class _HttpStatusError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str = "",
        body: dict | None = None,
    ) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code:
            self.code = code
        if body is not None:
            self.body = body


class Issue280SchemaAndSummarizerTests(unittest.TestCase):
    def test_safe_schema_defaults_and_sentinel_hints(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        items = schema["memory_summary"]["items"]

        self.assertEqual(10, items["auto_drain_interval_minutes"]["default"])
        self.assertGreaterEqual(items["auto_drain_interval_minutes"]["max"], 60)
        self.assertEqual(5, items["auto_drain_sessions_per_round"]["default"])
        self.assertEqual(10, items["quarantine_auto_retry_limit"]["default"])
        self.assertEqual(3, items["max_retries"]["default"])

        # Sentinel backward compatibility + explicit auto-derivation hints
        self.assertEqual(0, items["max_total_attempts_per_run"]["default"])
        self.assertEqual(0.0, items["run_total_budget_seconds"]["default"])
        self.assertIn("并非无限", items["max_total_attempts_per_run"]["hint"])
        self.assertIn("并非无限", items["run_total_budget_seconds"]["hint"])

        # New protective controls exist with safe defaults
        self.assertEqual(5, items["failure_circuit_threshold"]["default"])
        self.assertEqual(12, items["max_transient_retries"]["default"])
        self.assertEqual(2, items["quarantine_max_auto_requeues"]["default"])
        self.assertEqual(0, items["daily_max_calls"]["default"])
        self.assertEqual(0, items["daily_max_tokens"]["default"])

    def test_provider_response_limit_does_not_double_count_key_fact_evidence_budget(self) -> None:
        summarizer = MemorySummarizer(max_summary_chars=600)
        scalar_budget = 600 * 3
        list_budget = (6 * 80) + (8 * 160) + (8 * 180) + (10 * 80)
        key_fact_evidence_budget = 8 * 6 * (220 + 32)
        assertion_budget = MAX_ASSERTIONS_PER_BATCH * (80 + MAX_ASSERTION_VALUE_CHARS + 240 + 240)
        open_loop_budget = (6 * 220) + (8 * 180)
        association_budget = summarizer.MAX_ASSOCIATIONS * (
            sum(summarizer.ASSOCIATION_FIELD_LIMITS.values()) + 32
        )
        bot_fact_budget = 4 * (160 + 220 + 24 + 32)
        topic_segment_budget = 3 * (600 + 420 + 160 + 16 * 24)
        structural_overhead = 1536

        single_counted = (
            scalar_budget
            + list_budget
            + key_fact_evidence_budget
            + association_budget
            + bot_fact_budget
            + assertion_budget
            + open_loop_budget
            + topic_segment_budget
            + structural_overhead
        )
        # Unclamped ceiling proves key_fact_evidence_budget is counted once, not twice.
        summarizer.MAX_PROVIDER_RESPONSE_CHARS = 200_000
        expected_unclamped = max(600 * 2, max(4096, single_counted * 2))
        buggy_double_unclamped = max(
            600 * 2,
            max(4096, (single_counted + key_fact_evidence_budget) * 2),
        )
        actual = summarizer._provider_response_limit()
        self.assertEqual(expected_unclamped, actual)
        self.assertEqual(buggy_double_unclamped - actual, key_fact_evidence_budget * 2)

        # Default cap still stays bounded by MAX_PROVIDER_RESPONSE_CHARS.
        default_summarizer = MemorySummarizer(max_summary_chars=600)
        self.assertLessEqual(
            default_summarizer._provider_response_limit(),
            MemorySummarizer.MAX_PROVIDER_RESPONSE_CHARS,
        )

    def test_summary_circuit_breaker_exponential_backoff_and_half_open_probe(self) -> None:
        breaker = SummaryProviderCircuitBreaker(
            failure_threshold=5,
            cooldown_seconds=300.0,
            max_cooldown_seconds=1800.0,
            backoff_factor=3.0,
        )
        t = 1000.0
        for i in range(4):
            info = breaker.record_transient_failure("p1", error="503", now=t + i)
            self.assertFalse(info["opened"])
            self.assertFalse(breaker.is_open("p1", now=t + i))

        # 5th failure trips 300s cooldown
        trip1 = breaker.record_transient_failure("p1", error="503", now=t + 10.0)
        self.assertTrue(trip1["opened"])
        self.assertEqual(300, trip1["remaining_seconds"])
        self.assertEqual((False, False), breaker.allow_request("p1", now=t + 100.0))

        # After 300s -> single half-open probe allowed; second concurrent caller blocked
        self.assertEqual((True, True), breaker.allow_request("p1", now=t + 311.0))
        self.assertEqual((False, False), breaker.allow_request("p1", now=t + 312.0))

        # Failed probe escalates to 900s
        trip2 = breaker.record_transient_failure("p1", is_probe=True, error="503", now=t + 313.0)
        self.assertEqual(900, trip2["remaining_seconds"])

        # Next failed probe escalates to 1800s cap
        self.assertEqual((True, True), breaker.allow_request("p1", now=t + 1214.0))
        trip3 = breaker.record_transient_failure("p1", is_probe=True, error="503", now=t + 1215.0)
        self.assertEqual(1800, trip3["remaining_seconds"])

        # Further failed probe remains capped at 1800s
        self.assertEqual((True, True), breaker.allow_request("p1", now=t + 3016.0))
        trip4 = breaker.record_transient_failure("p1", is_probe=True, error="503", now=t + 3017.0)
        self.assertEqual(1800, trip4["remaining_seconds"])

        # Probe success closes circuit completely
        self.assertEqual((True, True), breaker.allow_request("p1", now=t + 4818.0))
        breaker.record_success("p1")
        self.assertFalse(breaker.is_open("p1", now=t + 4819.0))
        self.assertEqual("closed", breaker.status_snapshot(now=t + 4819.0)["state"])

    def test_quota_and_billing_classification_is_structural_and_decoupled_from_transient(self) -> None:
        quota_exceptions = [
            _HttpStatusError("Payment Required", status_code=402),
            _HttpStatusError("rate limited", status_code=429, code="insufficient_quota"),
            _HttpStatusError(
                "request rejected",
                status_code=400,
                body={"error": {"code": "billing_hard_limit_reached"}},
            ),
            RuntimeError("HTTP 402 Payment Required"),
            RuntimeError("Error code: 429 - You exceeded your current quota"),
        ]
        for exc in quota_exceptions:
            with self.subTest(exc=str(exc)):
                self.assertTrue(MemoryCompanionService._summary_exception_is_quota_or_billing(exc))
                self.assertFalse(MemoryCompanionService._summary_exception_is_transient(exc))

        transient_exceptions = [
            _HttpStatusError("Too Many Requests", status_code=429),
            _HttpStatusError("Service Unavailable", status_code=503),
            TimeoutError("ReadTimeout"),
            ConnectionError("Connection reset by peer"),
        ]
        for exc in transient_exceptions:
            with self.subTest(transient=str(exc)):
                self.assertFalse(MemoryCompanionService._summary_exception_is_quota_or_billing(exc))
                self.assertTrue(MemoryCompanionService._summary_exception_is_transient(exc))


class Issue280SummaryGuardIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {
            "startup": {"background_grace_seconds": 60},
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
                "failure_circuit_threshold": 5,
                "max_transient_retries": 12,
                "quarantine_max_auto_requeues": 2,
                "daily_max_calls": 0,
                "daily_max_tokens": 0,
            },
        }
        self.service = MemoryCompanionService(
            context=None,
            config=self.config,
            plugin_root=ROOT,
            data_dir=Path(self.temp.name),
        )
        self.addCleanup(self.service.close)
        self.service._schedule_memory_embedding = lambda *args: None
        self.service.auto_distill_core_memory = AsyncMock(return_value={})

    def _ctx(self, idx: int = 1) -> SessionContext:
        return SessionContext(
            session_id=f"onebot_qq:GroupMessage:{200000 + idx}",
            scope="group",
            platform="onebot_qq",
            group_id=str(200000 + idx),
            bot_id="bot-main",
            persona_id="default-persona",
        )

    async def _seed_event(self, ctx: SessionContext, content: str = "今天讨论了周末去公园散步的安排。") -> str:
        return await self.service.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope=ctx.scope,
            subject_id="u100",
            object_id=ctx.group_id,
            content=content,
            metadata={
                "platform": ctx.platform,
                "owner_bot_id": ctx.bot_id,
                "persona_id": ctx.persona_id,
                "group_id": ctx.group_id,
                "sender_name": "测试群友",
            },
            occurred_at="2026-12-20T01:00:00+00:00",
        )

    def _payload(self, event_id: str) -> dict:
        return {
            "outcome": "memory",
            "summary": "群里讨论了周末去公园散步的安排。",
            "summary_refs": [event_id],
            "key_facts": [],
            "importance": 0.5,
        }

    def _make_due(self, batch_id: str) -> None:
        with self.service.store._lock, self.service.store._transaction_sync():
            self.service.store._conn.execute(
                "UPDATE summary_batches SET next_retry_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", batch_id),
            )

    def _expire_breaker(self) -> None:
        breaker = self.service._configured_summary_circuit_breaker()
        with breaker._lock:
            for state in breaker._states.values():
                if state.open_until > 0.0:
                    state.open_until = 1.0

    async def test_cross_session_circuit_breaker_stops_thundering_herd_and_exposes_status(self) -> None:
        provider = Provider([_HttpStatusError("503 Service Unavailable", status_code=503)] * 12)

        async def attempts(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "shared-llm", "provider": provider}]

        self.service._summary_provider_attempts = attempts

        # 5 distinct sessions hit 5 consecutive transient 503s -> trips global circuit
        for i in range(1, 6):
            ctx = self._ctx(i)
            await self._seed_event(ctx, f"会话 {i} 聊了明天去买咖啡的计划。")
            self.assertEqual("", await self.service.maybe_summarize_session(ctx))
        self.assertEqual(5, len(provider.calls))

        # Next 5 sessions must be blocked immediately without calling provider
        for i in range(6, 11):
            ctx = self._ctx(i)
            await self._seed_event(ctx, f"会话 {i} 聊了晚饭想吃乌冬面。")
            self.assertEqual("", await self.service.maybe_summarize_session(ctx))
        self.assertEqual(5, len(provider.calls))

        status = await self.service.summary_recovery_status()
        self.assertEqual("circuit_open", status["state"])
        self.assertEqual("circuit_open", status["dispatcher_state"])
        self.assertEqual("circuit_open", status["circuit_breaker"]["state"])
        self.assertTrue(status["circuit_breaker"]["open"])
        self.assertGreater(status["waits"]["circuit_open"], 0)

        diag = self.service.token_usage_summary()["diagnostics"]
        self.assertEqual("circuit_open", diag["summary_circuit_breaker"]["state"])
        self.assertIn("high_error_rate_advisory", diag)

    async def test_http_402_trips_long_cooldown_never_refunds_and_manual_force_recovers(self) -> None:
        ctx1 = self._ctx(1)
        ctx2 = self._ctx(2)
        ev1 = await self._seed_event(ctx1, "第一条聊了周末爬山。")
        await self._seed_event(ctx2, "第二条聊了周日看电影。")
        provider = Provider(
            [
                _HttpStatusError("402 Payment Required", status_code=402),
                self._payload(ev1),
            ]
        )

        async def attempts(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "billing-llm", "provider": provider}]

        self.service._summary_provider_attempts = attempts

        with patch("astrbot_plugin_memory_companion.core.service.logger.warning") as warn_log:
            self.assertEqual("", await self.service.maybe_summarize_session(ctx1))
            self.assertTrue(any("402" in str(call.args[0]) for call in warn_log.call_args_list))

        # Immediately tripped >= 3600s cooldown, and automatic_calls was NOT refunded
        breaker = self.service._configured_summary_circuit_breaker()
        self.assertTrue(breaker.is_open("billing-llm"))
        self.assertGreaterEqual(breaker.remaining_seconds("billing-llm"), 3590.0)
        batch1 = self.service.store._conn.execute(
            "SELECT * FROM summary_batches WHERE session_id=?", (ctx1.session_id,)
        ).fetchone()
        self.assertEqual(1, batch1["automatic_calls"])
        self.assertEqual("quota_exhausted", batch1["retry_reason"])

        # Second session is immediately short-circuited (0 extra calls)
        self.assertEqual("", await self.service.maybe_summarize_session(ctx2))
        self.assertEqual(1, len(provider.calls))

        status = await self.service.summary_recovery_status()
        self.assertEqual("circuit_open", status["state"])
        self.assertIn("quota_billing", status["circuit_breaker"]["reasons"])
        diag = self.service.token_usage_summary()["diagnostics"]
        self.assertEqual("summary_quota_circuit_open", diag["high_error_rate_advisory"]["code"])

        # Manual /summary (force=True) bypasses circuit and heals it upon success
        memory_id = await self.service.maybe_summarize_session(ctx1, force=True)
        self.assertTrue(memory_id)
        self.assertFalse(breaker.is_open("billing-llm"))
        self.assertEqual("closed", breaker.status_snapshot()["state"])

    async def test_transient_failures_hit_finite_cap_quarantine_and_stay_frozen(self) -> None:
        self.config["memory_summary"]["max_transient_retries"] = 3
        self.config["memory_summary"]["failure_circuit_threshold"] = 0
        ctx = self._ctx(1)
        await self._seed_event(ctx, "测试瞬时重试寿命硬上限的对话内容。")
        provider = Provider([_HttpStatusError("503 Service Unavailable", status_code=503)] * 5)

        async def attempts(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "flaky-llm", "provider": provider}]

        self.service._summary_provider_attempts = attempts

        # Rounds 1 & 2: transient backoff + refunded automatic_calls
        for expected_count in (1, 2):
            self.assertEqual("", await self.service.maybe_summarize_session(ctx))
            batch = dict(self.service.store._conn.execute("SELECT * FROM summary_batches").fetchone())
            self.assertEqual("retry_pending", batch["state"])
            self.assertEqual(0, batch["automatic_calls"])
            self.assertEqual(f"transient:{expected_count}", batch["retry_reason"])
            self._make_due(batch["id"])

        # Round 3 hits max_transient_retries=3 -> stop refunding & quarantine with transient_exhausted
        self.assertEqual("", await self.service.maybe_summarize_session(ctx))
        batch = dict(self.service.store._conn.execute("SELECT * FROM summary_batches").fetchone())
        self.assertEqual("quarantined", batch["state"])
        self.assertEqual("transient_exhausted", batch["retry_reason"])
        self.assertEqual(1, batch["automatic_calls"])

        # Also add a quota_exhausted quarantined batch and a legacy 503 quarantined batch
        ctx_quota = self._ctx(2)
        ev_quota = await self._seed_event(ctx_quota, "额度耗尽被隔离的对话。")
        rows_quota = list((await self.service.store.get_timeline_by_ids([ev_quota])).values())
        b_quota = await self.service.store.create_summary_batch(ctx_quota.session_id, ctx_quota.scope, rows_quota)
        await self.service.store.defer_summary_batch(
            b_quota,
            "HTTP 402 Payment Required",
            quarantine=True,
            delay=0,
            retry_reason="quota_exhausted",
        )

        ctx_legacy = self._ctx(3)
        ev_legacy = await self._seed_event(ctx_legacy, "旧版因 503 误隔离的对话。")
        rows_legacy = list((await self.service.store.get_timeline_by_ids([ev_legacy])).values())
        b_legacy = await self.service.store.create_summary_batch(ctx_legacy.session_id, ctx_legacy.scope, rows_legacy)
        await self.service.store.defer_summary_batch(
            b_legacy, "HTTP 503 Service Unavailable", quarantine=True, delay=0
        )

        recovered = await self.service.recover_transient_quarantined_batches()
        self.assertEqual(1, recovered["released"])
        self.assertEqual([b_legacy], recovered["batch_ids"])
        self.assertEqual("quarantined", (await self.service.store.get_summary_batch(batch["id"]))["state"])
        self.assertEqual("quarantined", (await self.service.store.get_summary_batch(b_quota))["state"])
        self.assertEqual("retry_pending", (await self.service.store.get_summary_batch(b_legacy))["state"])

    async def test_reap_stale_quarantined_batches_caps_auto_requeue_rounds_without_starvation(self) -> None:
        ctx = self._ctx(1)
        ev1 = await self._seed_event(ctx, "毒丸批次 1 的对话。")
        ev2 = await self._seed_event(ctx, "正常待重排批次 2 的对话。")
        rows1 = list((await self.service.store.get_timeline_by_ids([ev1])).values())
        rows2 = list((await self.service.store.get_timeline_by_ids([ev2])).values())
        poison = await self.service.store.create_summary_batch(ctx.session_id, ctx.scope, rows1)
        fresh_stale = await self.service.store.create_summary_batch(ctx.session_id, ctx.scope, rows2)

        old_at = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")

        def re_quarantine_and_age(batch_id: str, ts: str) -> None:
            with self.service.store._lock, self.service.store._transaction_sync():
                self.service.store._conn.execute(
                    "UPDATE summary_batches SET state='quarantined', updated_at=? WHERE id=?",
                    (ts, batch_id),
                )

        # Round 1 & Round 2 succeed for poison batch
        for expected_round in (1, 2):
            re_quarantine_and_age(poison, old_at)
            res = await self.service.store.reap_stale_quarantined_batches(
                older_than_days=7, limit=1, max_auto_requeues=2
            )
            self.assertEqual(1, res["released"])
            row = await self.service.store.get_summary_batch(poison)
            self.assertEqual("retry_pending", row["state"])
            self.assertEqual(expected_round, json.loads(row["metadata"])["auto_requeue_count"])

        # Round 3: poison batch is capped (count=2 >= 2), must stay quarantined AND not starve fresh_stale!
        re_quarantine_and_age(poison, old_at)
        newer_old_at = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
        re_quarantine_and_age(fresh_stale, newer_old_at)

        res3 = await self.service.store.reap_stale_quarantined_batches(
            older_than_days=7, limit=1, max_auto_requeues=2
        )
        self.assertEqual(1, res3["released"])
        self.assertEqual(1, res3["skipped_max_requeues"])
        self.assertEqual("quarantined", (await self.service.store.get_summary_batch(poison))["state"])
        self.assertEqual("retry_pending", (await self.service.store.get_summary_batch(fresh_stale))["state"])

        # Manual release resets auto_requeue_count and succeeds
        manual = await self.service.store.release_summary_batch(poison, mode="retry")
        self.assertTrue(manual["ok"])
        poison_after = await self.service.store.get_summary_batch(poison)
        self.assertEqual("retry_pending", poison_after["state"])
        self.assertNotIn("auto_requeue_count", json.loads(poison_after["metadata"]))

    async def test_daily_max_calls_and_tokens_pause_auto_but_allow_manual_force(self) -> None:
        ctx = self._ctx(1)
        ev1 = await self._seed_event(ctx, "群里讨论了周末去公园散步的安排，准备上午出发。")
        provider = Provider([self._payload(ev1)])

        async def attempts(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "budget-llm", "provider": provider}]

        self.service._summary_provider_attempts = attempts

        # Pre-seed today's usage at daily_max_calls = 2
        self.config["memory_summary"]["daily_max_calls"] = 2
        for _ in range(2):
            self.service._record_token_usage(
                task="memory_summary",
                provider_id="budget-llm",
                prompt="hello",
                completion="world",
                resp=SimpleNamespace(usage={"total_tokens": 500}),
            )

        # Auto run must pause without invoking provider
        self.assertEqual("", await self.service.maybe_summarize_session(ctx))
        self.assertEqual(0, len(provider.calls))
        status = await self.service.summary_recovery_status()
        self.assertEqual("daily_budget_reached", status["state"])
        self.assertTrue(status["daily_budget"]["exceeded"])
        self.assertEqual("daily_calls_exceeded", status["daily_budget"]["reason"])
        self.assertEqual(1, status["unbatched"]["waits"]["daily_budget"])

        # Manual force=True bypasses daily_max_calls
        mem_id = await self.service.maybe_summarize_session(ctx, force=True)
        self.assertTrue(mem_id)
        self.assertEqual(1, len(provider.calls))

        # Now test daily_max_tokens
        self.config["memory_summary"]["daily_max_calls"] = 0
        self.config["memory_summary"]["daily_max_tokens"] = 1000
        ev2 = await self._seed_event(ctx, "周末去公园散步的安排又补充了带野餐垫。")
        provider.responses.append(self._payload(ev2))
        self.assertEqual("", await self.service.maybe_summarize_session(ctx))
        self.assertEqual(1, len(provider.calls))
        status_tok = await self.service.summary_recovery_status()
        self.assertEqual("daily_tokens_exceeded", status_tok["daily_budget"]["reason"])

        # Manual force=True also bypasses daily_max_tokens
        mem_id_2 = await self.service.maybe_summarize_session(ctx, force=True)
        self.assertTrue(mem_id_2)
        self.assertEqual(2, len(provider.calls))

    async def test_high_error_rate_advisory_and_tightened_auto_attempt_ceiling(self) -> None:
        today = datetime.now(local_tz()).strftime("%Y-%m-%d")
        self.service._token_usage = {
            "by_day_task": {
                today: {
                    "memory_summary": {"calls": 10, "errors": 3, "total_tokens": 20000},
                    "memory_summary_repair": {"calls": 2, "errors": 1, "total_tokens": 5000},
                }
            },
            "by_task": {
                "memory_summary": {"calls": 10, "errors": 3, "total_tokens": 20000},
                "memory_summary_repair": {"calls": 2, "errors": 1, "total_tokens": 5000},
            },
        }
        diag = self.service.token_usage_summary()["diagnostics"]
        advisory = diag.get("high_error_rate_advisory")
        self.assertIsNotNone(advisory)
        self.assertEqual("high_summary_error_rate", advisory["code"])
        self.assertEqual(12, advisory["calls"])
        self.assertEqual(4, advisory["errors"])
        self.assertGreaterEqual(advisory["error_rate"], 0.3)

        status = await self.service.summary_recovery_status()
        self.assertIn("high_error_rate_advisory", status["diagnostics"])
        self.assertIn("summary_circuit_breaker", status["diagnostics"])

        # Verify tightened auto-derived max_total_attempts ceiling (<= 6 even when max_retries=20)
        self.config["memory_summary"]["max_retries"] = 20
        self.config["memory_summary"]["max_total_attempts_per_run"] = 0
        self.config["memory_summary"]["failure_circuit_threshold"] = 0
        ctx = self._ctx(9)
        await self._seed_event(ctx, "测试单轮自动推导总尝试次数上限不超过 6。")
        call_count = 0

        class _FailProvider:
            async def text_chat(self, **_kwargs):
                nonlocal call_count
                call_count += 1
                raise _HttpStatusError("503 Service Unavailable", status_code=503)

        async def many_attempts(*_args, **_kwargs):
            return [
                {"source": "fallback", "provider_id": f"p{i}", "provider": _FailProvider()}
                for i in range(10)
            ]

        self.service._summary_provider_attempts = many_attempts
        self.assertEqual("", await self.service.maybe_summarize_session(ctx))
        self.assertEqual(6, call_count)


if __name__ == "__main__":
    unittest.main()

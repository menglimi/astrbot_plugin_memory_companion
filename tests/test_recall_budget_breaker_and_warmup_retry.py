"""Regression tests for recall latency budget decoupling, rerank timeout breaker, and warmup retry."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


bootstrap_package()

from astrbot_plugin_memory_companion.core import latency as latency_module
from astrbot_plugin_memory_companion.core import vector_search
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.performance_tuning import (
    detect_host_hardware,
    resolve_performance_plan,
)
from astrbot_plugin_memory_companion.core.retrieval import RerankCircuitBreaker, RetrievalEngine
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _make_record(mem_id: str, content: str) -> MemoryRecord:
    return MemoryRecord(
        id=mem_id,
        memory_type="fact",
        subject=EntityRef(kind="user", id="u1", name="用户甲"),
        object=EntityRef(kind="bot", id="b1", name="助手"),
        scope="group",
        session_id="qq:GroupMessage:g1",
        group_id="g1",
        platform="qq",
        visibility="group_public",
        lifecycle="stable_memory",
        content=content,
    )


class RecallBudgetBreakerAndWarmupRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = MemoryStore(self.tmp_dir / "memory.db")
        self.store.initialize()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.store.close)
        self.ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            group_id="g1",
            user_id="u1",
            bot_id="b1",
            platform="qq",
            persona_id="p1",
        )
        for idx, text in enumerate(
            (
                "浅烘埃塞手冲咖啡带有茉莉花和柑橘香气。",
                "手冲咖啡店周末经常需要提前排队。",
                "用户平时偏爱清淡花果香的手冲豆子。",
            )
        ):
            rec = _make_record(f"mem_{idx}", text)
            await self.store.insert_memory(rec)
            await self.store.upsert_memory_embedding(
                memory_id=rec.id,
                provider_id="emb-slow",
                text_hash=memory_embedding_text_hash(rec, max_chars=1200),
                vector=[1.0 - idx * 0.1, 0.2 + idx * 0.1],
            )

    async def asyncTearDown(self) -> None:
        return None

    def test_tier_recall_latency_budgets_and_legacy_1800_auto_upgrade(self) -> None:
        self.assertEqual(
            {"eco": 3500, "balanced": 5500, "turbo": 8000, "compat": 6500},
            latency_module.TIER_RECALL_LATENCY_BUDGET_MS,
        )
        self.assertEqual(5500, latency_module.DEFAULT_RECALL_LATENCY_BUDGET_MS)

        hw_high = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        plan_legacy = resolve_performance_plan(
            {
                "performance": {"profile": "auto"},
                "retrieval_advanced": {"recall_latency_budget_ms": 1800},
            },
            hardware=hw_high,
        )
        self.assertEqual("turbo", plan_legacy.effective_tier)
        self.assertEqual(8000, plan_legacy.recall_latency_budget_ms)
        self.assertEqual({}, plan_legacy.overrides)

    async def test_remote_query_embedding_rtt_is_excluded_from_rerank_budget(self) -> None:
        embed_calls = 0
        rerank_calls = 0

        class SlowRemoteEmbedder:
            async def get_embedding(self, text: str) -> list[float]:
                nonlocal embed_calls
                embed_calls += 1
                await asyncio.sleep(0.28)
                return [1.0, 0.2]

        class ModerateReranker:
            async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
                nonlocal rerank_calls
                rerank_calls += 1
                await asyncio.sleep(0.18)
                return {
                    "results": [
                        {"index": idx, "relevance_score": 0.95 - idx * 0.05}
                        for idx in range(len(documents))
                    ]
                }

        # Combined wall time (~460ms) exceeds latency_budget_ms=350ms, yet local + rerank
        # (~200ms) fits comfortably once remote query-embedding RTT (~280ms) is decoupled.
        engine = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            retrieval_mode="rerank",
            embedding_enabled=True,
            embedding_provider=SlowRemoteEmbedder(),
            embedding_provider_id="emb-slow",
            embedding_timeout_ms=1000,
            rerank_provider=ModerateReranker(),
            rerank_provider_id="rr-main",
            rerank_timeout_ms=1000,
            latency_budget_ms=350,
            query_vector_cache_ttl_seconds=0.0,
        )
        rows = await engine.search("手冲咖啡", self.ctx, top_k=3)
        self.assertTrue(rows)
        self.assertEqual(1, embed_calls)
        self.assertEqual(1, rerank_calls)
        self.assertTrue(engine.last_path_info.get("rerank_applied"))
        self.assertEqual("rerank", engine.last_path_info.get("path"))

    async def test_rerank_timeout_trips_circuit_breaker_fast_and_recovers_after_cooldown(self) -> None:
        calls = 0
        should_hang = True

        class FlakyReranker:
            async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
                nonlocal calls
                calls += 1
                if should_hang:
                    await asyncio.sleep(2.0)
                return {
                    "results": [
                        {"index": idx, "relevance_score": 0.9 - idx * 0.05}
                        for idx in range(len(documents))
                    ]
                }

        provider = FlakyReranker()
        breaker = RerankCircuitBreaker(failure_threshold=2, cooldown_seconds=0.15)

        def make_engine(*, budget_ms: int = 5500, timeout_ms: int = 80) -> RetrievalEngine:
            return RetrievalEngine(
                self.store,
                VisibilityPolicy(),
                retrieval_mode="rerank",
                embedding_enabled=False,
                rerank_provider=provider,
                rerank_provider_id="rr-timeout",
                rerank_timeout_ms=timeout_ms,
                rerank_circuit_breaker=breaker,
                latency_budget_ms=budget_ms,
            )

        # Two consecutive upstream rerank timeouts trip the breaker.
        for _ in range(2):
            eng = make_engine()
            rows = await eng.search("手冲咖啡", self.ctx, top_k=3)
            self.assertTrue(rows)
            self.assertFalse(eng.last_path_info.get("rerank_applied"))
            self.assertEqual("fallback_basic", eng.last_path_info.get("path"))
            self.assertIn("TimeoutError", str(eng.last_path_info.get("reason", "")))
        self.assertEqual(2, calls)
        self.assertTrue(breaker.is_open("rr-timeout", provider_obj_id=id(provider)))

        # Third turn fails fast in <50ms without calling the provider.
        t0 = time.perf_counter()
        eng3 = make_engine()
        rows3 = await eng3.search("手冲咖啡", self.ctx, top_k=3)
        self.assertTrue(rows3)
        self.assertLess(time.perf_counter() - t0, 0.08)
        self.assertEqual(2, calls)
        self.assertEqual("rerank_circuit_open", eng3.last_path_info.get("reason"))

        # After cooldown expires, one half-open probe succeeds and closes the circuit.
        should_hang = False
        await asyncio.sleep(0.18)
        eng4 = make_engine()
        rows4 = await eng4.search("手冲咖啡", self.ctx, top_k=3)
        self.assertTrue(rows4)
        self.assertEqual(3, calls)
        self.assertTrue(eng4.last_path_info.get("rerank_applied"))
        self.assertFalse(breaker.is_open("rr-timeout", provider_obj_id=id(provider)))

    async def test_rerank_stalled_under_recall_deadline_trips_breaker_while_tiny_budget_does_not(self) -> None:
        class HangingReranker:
            async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
                await asyncio.sleep(5.0)
                return {"results": []}

        provider = HangingReranker()

        # 1) Tiny remaining recall budget (<0.5s) must NOT falsely trip the rerank breaker.
        tiny_breaker = RerankCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
        tiny_eng = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            retrieval_mode="rerank",
            embedding_enabled=False,
            rerank_provider=provider,
            rerank_provider_id="rr-tiny",
            rerank_timeout_ms=2000,
            rerank_circuit_breaker=tiny_breaker,
            latency_budget_ms=120,
        )
        await tiny_eng.search("手冲咖啡", self.ctx, top_k=3)
        self.assertEqual("latency_budget_spent", tiny_eng.last_path_info.get("reason"))
        self.assertFalse(tiny_breaker.is_open("rr-tiny", provider_obj_id=id(provider)))

        # 2) Substantial upstream stall under recall deadline (>= max(0.5s, 0.75 * timeout))
        #    genuinely indicates a stalled reranker and trips the circuit breaker.
        stall_breaker = RerankCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
        stall_eng = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            retrieval_mode="rerank",
            embedding_enabled=False,
            rerank_provider=provider,
            rerank_provider_id="rr-stall",
            rerank_timeout_ms=700,
            rerank_circuit_breaker=stall_breaker,
            latency_budget_ms=600,
        )
        await stall_eng.search("手冲咖啡", self.ctx, top_k=3)
        self.assertEqual("latency_budget_spent", stall_eng.last_path_info.get("reason"))
        self.assertTrue(stall_breaker.is_open("rr-stall", provider_obj_id=id(provider)))

    async def test_rerank_timeout_zero_budget_expiry_does_not_trip_breaker_or_auth_observer(self) -> None:
        class SlowReranker:
            async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
                await asyncio.sleep(5.0)
                return {"results": []}

        provider = SlowReranker()
        breaker = RerankCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
        auth_errors: list[object] = []

        engine = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            retrieval_mode="rerank",
            embedding_enabled=False,
            rerank_provider=provider,
            rerank_provider_id="rr-zero-timeout",
            rerank_timeout_ms=2000,
            rerank_circuit_breaker=breaker,
            latency_budget_ms=2000,
        )
        # Explicitly disable per-call rerank timeout so only the 2000ms recall budget bounds rerank
        # (exceeding the legacy 1.5s stall heuristic to prove rerank_timeout_ms == 0 never trips breaker).
        engine.rerank_timeout_ms = 0
        self.assertEqual(0, engine.rerank_timeout_ms)
        orig_notify = engine._notify_auth

        def _spy_notify(kind, provider_id, prov, *, error=None, reload_check_only=False):
            if error is not None:
                auth_errors.append(error)
            return orig_notify(kind, provider_id, prov, error=error, reload_check_only=reload_check_only)

        engine._notify_auth = _spy_notify  # type: ignore[method-assign]
        t0 = time.monotonic()
        await engine.search("手冲咖啡", self.ctx, top_k=3)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 1.8)
        self.assertEqual("latency_budget_spent", engine.last_path_info.get("reason"))
        self.assertFalse(breaker.is_open("rr-zero-timeout", provider_obj_id=id(provider)))
        self.assertEqual([], auth_errors)

    async def test_hook_model_call_cap_zero_abort_never_fabricates_wait_or_trips_breaker(self) -> None:
        from astrbot_plugin_memory_companion.core.latency import await_with_memory_hook_budget

        class SpyReranker:
            def __init__(self) -> None:
                self.calls = 0

            async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
                self.calls += 1
                await asyncio.sleep(5.0)
                return {"results": []}

        # Cover both budget-bound (remaining=5.5s < rerank_timeout=6.0s) and
        # timeout-bound (remaining=2.0s == rerank_timeout=2.0s) when hook model-call cap is 0s.
        for rerank_timeout_ms in (6000, 2000):
            with self.subTest(rerank_timeout_ms=rerank_timeout_ms):
                provider = SpyReranker()
                breaker = RerankCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
                auth_errors: list[object] = []
                engine = RetrievalEngine(
                    self.store,
                    VisibilityPolicy(),
                    retrieval_mode="rerank",
                    embedding_enabled=False,
                    rerank_provider=provider,
                    rerank_provider_id=f"rr-hook-cap-{rerank_timeout_ms}",
                    rerank_timeout_ms=rerank_timeout_ms,
                    rerank_circuit_breaker=breaker,
                    latency_budget_ms=5500,
                )
                orig_notify = engine._notify_auth

                def _spy_notify(kind, provider_id, prov, *, error=None, reload_check_only=False):
                    if error is not None:
                        auth_errors.append(error)
                    return orig_notify(kind, provider_id, prov, error=error, reload_check_only=reload_check_only)

                engine._notify_auth = _spy_notify  # type: ignore[method-assign]
                t0 = time.monotonic()
                rows = await await_with_memory_hook_budget(
                    engine.search("手冲咖啡", self.ctx, top_k=3),
                    timeout_seconds=10.0,
                    max_model_call_wait_seconds=0.0,
                )
                elapsed = time.monotonic() - t0
                self.assertTrue(rows)
                self.assertLess(elapsed, 0.5)
                self.assertEqual(0, provider.calls)
                self.assertEqual("latency_budget_spent", engine.last_path_info.get("reason"))
                self.assertFalse(
                    breaker.is_open(f"rr-hook-cap-{rerank_timeout_ms}", provider_obj_id=id(provider))
                )
                self.assertEqual([], auth_errors)

    async def test_recall_latency_budget_contextvar_resets_and_isolates_concurrent_tasks(self) -> None:
        from astrbot_plugin_memory_companion.core.retrieval import _RECALL_STARTED

        class FastReranker:
            async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
                await asyncio.sleep(0.05)
                return {
                    "results": [
                        {"index": idx, "relevance_score": 0.9 - idx * 0.05}
                        for idx in range(len(documents))
                    ]
                }

        class VariableEmbedder:
            def __init__(self) -> None:
                self.calls = 0

            async def get_embedding(self, text: str) -> list[float]:
                self.calls += 1
                await asyncio.sleep(0.22 if "慢" in text else 0.01)
                return [1.0, 0.2]

        engine = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            retrieval_mode="rerank",
            embedding_enabled=True,
            embedding_provider=VariableEmbedder(),
            embedding_provider_id="emb-slow",
            embedding_timeout_ms=1000,
            rerank_provider=FastReranker(),
            rerank_provider_id="rr-concurrent",
            rerank_timeout_ms=1000,
            latency_budget_ms=250,
            query_vector_cache_ttl_seconds=0.0,
        )
        self.assertIsNone(_RECALL_STARTED.get())
        self.assertFalse(hasattr(engine, "_latency_started_at"))
        self.assertFalse(hasattr(engine, "_latency_excluded_seconds"))

        r_slow, r_fast = await asyncio.gather(
            engine.search("慢手冲咖啡", self.ctx, top_k=3),
            engine.search("快手冲咖啡", self.ctx, top_k=3),
        )
        self.assertTrue(r_slow and r_fast)
        # ContextVar MUST be reset cleanly after both recalls finish!
        self.assertIsNone(_RECALL_STARTED.get())
        self.assertFalse(engine.latency_budget_spent())

    async def test_vector_snapshot_warmup_retries_once_on_snapshot_changed(self) -> None:
        orig_search = vector_search.search_embeddings_sync
        seen_revisions: list[str] = []
        attempts = 0
        done_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        def flaky_once(store, **kwargs):
            nonlocal attempts
            attempts += 1
            seen_revisions.append(str(kwargs.get("expected_revision", "")))
            if attempts == 1:
                raise vector_search.VectorSnapshotChanged("embedding_selected_record_changed")
            result = orig_search(store, **kwargs)
            loop.call_soon_threadsafe(done_event.set)
            return result

        debug_logs: list[str] = []
        stale_rev = "stale-rev-000"
        fresh_rev = await self.store.memory_revision()

        with (
            patch.object(vector_search, "search_embeddings_sync", side_effect=flaky_once),
            patch(
                "astrbot_plugin_memory_companion.core.store.logger.debug",
                side_effect=lambda msg, *args: debug_logs.append(msg % args if args else str(msg)),
            ),
        ):
            scheduled = self.store.schedule_vector_snapshot_warmup(
                warmup_key=("emb-slow", 2, False, 1200, ("auth",)),
                provider_id="emb-slow",
                query=[1.0, 0.2],
                expected_revision=stale_rev,
                authorization_key=("auth",),
                eligible=lambda _m: True,
                include_pending=False,
                top_k=3,
                threshold=0.0,
                batch_size=100,
                max_text_chars=1200,
                selection_time=time.time(),
            )
            self.assertTrue(scheduled)
            await asyncio.wait_for(done_event.wait(), timeout=5.0)
            await asyncio.sleep(0.05)

        self.assertEqual(2, attempts)
        self.assertEqual([stale_rev, fresh_rev], seen_revisions)
        self.assertFalse(
            any("vector snapshot warmup failed" in line for line in debug_logs),
            f"Warmup should succeed on retry without failure log, got: {debug_logs}",
        )


if __name__ == "__main__":
    unittest.main()

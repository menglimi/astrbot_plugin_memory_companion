# -*- coding: utf-8 -*-
"""CI red-line guards: reusable asyncio event-loop slow-callback probe & off-loop barriers.

Provides ``EventLoopSlowCallbackProbe`` (wall-clock heartbeat lag detector) and
``OffLoopBarrier`` (deterministic barrier proof that an async operation stays off the
event loop without depending on host OS timer jitter), and verifies that core async
retrieval, vector scoring, database health/stats/bucket/summary status queries, and
embedding transcode never stall the main event loop.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import random
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import vector_search
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
    utc_now,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


@dataclass(frozen=True, slots=True)
class SlowCallbackReport:
    tick_count: int
    max_lag_ms: float
    threshold_ms: float
    slow_lags_ms: tuple[float, ...]

    @property
    def ok(self) -> bool:
        return not self.slow_lags_ms


class EventLoopSlowCallbackProbe:
    """Reusable async context manager measuring event-loop scheduling lag via a concurrent heartbeat.

    While the monitored block runs, a lightweight coroutine sleeps in ``tick_interval``
    increments and measures how far past the scheduled wakeup time each tick arrived.
    Any synchronous CPU/IO call running directly on the event-loop thread freezes the
    heartbeat and produces a lag spike proportional to the blocking duration.
    """

    def __init__(self, *, threshold_ms: float = 200.0, tick_interval: float = 0.01) -> None:
        self.threshold_ms = max(5.0, float(threshold_ms))
        self.tick_interval = max(0.002, float(tick_interval))
        self._lags_ms: list[float] = []
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.report: SlowCallbackReport | None = None

    async def _heartbeat(self) -> None:
        interval = self.tick_interval
        while self._running:
            scheduled = time.perf_counter() + interval
            await asyncio.sleep(interval)
            lag_ms = max(0.0, (time.perf_counter() - scheduled) * 1000.0)
            self._lags_ms.append(lag_ms)

    async def __aenter__(self) -> "EventLoopSlowCallbackProbe":
        self._lags_ms = []
        self._running = True
        self._task = asyncio.create_task(self._heartbeat())
        # Yield once so the heartbeat arms its first timer before work starts.
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        slow = tuple(round(lag, 2) for lag in self._lags_ms if lag >= self.threshold_ms)
        self.report = SlowCallbackReport(
            tick_count=len(self._lags_ms),
            max_lag_ms=round(max(self._lags_ms, default=0.0), 2),
            threshold_ms=self.threshold_ms,
            slow_lags_ms=slow,
        )

    def assert_healthy(self, label: str = "", *, min_ticks: int = 1) -> SlowCallbackReport:
        assert self.report is not None, "Probe must exit its async with-block before assert_healthy()"
        prefix = f"[{label}] " if label else ""
        if self.report.tick_count < min_ticks:
            raise AssertionError(
                f"{prefix}event-loop heartbeat recorded only {self.report.tick_count} ticks "
                f"(expected >= {min_ticks}); loop may have been starved."
            )
        if not self.report.ok:
            raise AssertionError(
                f"{prefix}slow event-loop callback detected: max_lag={self.report.max_lag_ms}ms "
                f"(threshold={self.report.threshold_ms}ms, spikes={self.report.slow_lags_ms})"
            )
        return self.report


class OffLoopBarrier:
    """Deterministic barrier proving sync work runs off-loop while the event loop keeps ticking.

    Worker threads call ``arrive_and_wait()`` which signals arrival and blocks until the
    event loop observes ``expected`` concurrent arrivals, completes ``ticks_while_blocked``
    event-loop turns, and releases the barrier. If any operation mistakenly runs on the
    event-loop thread, the loop freezes until ``timeout`` expires and ``released_by_loop``
    stays ``False``, failing deterministically with zero OS timer-jitter flakiness.
    """

    def __init__(self, expected: int = 1, *, timeout: float = 2.0) -> None:
        self.expected = max(1, int(expected))
        self.timeout = max(0.2, float(timeout))
        self._lock = threading.Lock()
        self._arrived = 0
        self.threads: list[int] = []
        self._all_arrived = threading.Event()
        self._release = threading.Event()
        self.released_by_loop = False
        self.loop_ticks_observed = 0

    def arrive_and_wait(self) -> None:
        tid = threading.get_ident()
        with self._lock:
            self.threads.append(tid)
            self._arrived += 1
            if self._arrived >= self.expected:
                self._all_arrived.set()
        self._release.wait(timeout=self.timeout)

    async def drive_from_loop(self, *, ticks_while_blocked: int = 3) -> None:
        deadline = time.monotonic() + self.timeout
        while not self._all_arrived.is_set():
            if time.monotonic() >= deadline:
                self._release.set()
                return
            await asyncio.sleep(0.005)
        for _ in range(max(1, int(ticks_while_blocked))):
            await asyncio.sleep(0.005)
            self.loop_ticks_observed += 1
        self.released_by_loop = True
        self._release.set()

    def assert_off_loop(self, loop_thread_id: int, label: str = "") -> None:
        prefix = f"[{label}] " if label else ""
        if len(self.threads) < self.expected:
            raise AssertionError(
                f"{prefix}expected {self.expected} sync arrivals, observed {len(self.threads)}"
            )
        if any(tid == loop_thread_id for tid in self.threads):
            raise AssertionError(
                f"{prefix}sync callback executed directly on event-loop thread {loop_thread_id}!"
            )
        if not self.released_by_loop or self.loop_ticks_observed < 1:
            raise AssertionError(
                f"{prefix}event loop failed to tick while sync operation was in flight "
                f"(released={self.released_by_loop}, ticks={self.loop_ticks_observed})"
            )


def _make_record(mid: str, idx: int) -> MemoryRecord:
    return MemoryRecord(
        id=mid,
        memory_type="fact",
        scope="group",
        platform="qq",
        session_id="qq:GroupMessage:g1",
        group_id="g1",
        owner_bot_id="b1",
        subject=EntityRef(kind="user", id=f"u{idx % 10}", name=f"User{idx % 10}"),
        object=EntityRef(kind="group", id="g1", name="群"),
        content=f"事件循环非阻塞守护测试记忆 {idx} 咖啡与旅行安排",
        visibility="group_public",
        lifecycle="stable_memory",
        metadata={"owner_bot_id": "b1", "persona_id": "p1"},
    ).ensure_defaults()


class EventLoopSlowCallbackGuardTests(unittest.IsolatedAsyncioTestCase):
    _tmp: tempfile.TemporaryDirectory[str]
    store: MemoryStore
    ctx: SessionContext
    dim: int
    query: list[float]

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.store = MemoryStore(Path(cls._tmp.name) / "event_loop_guards.db")
        try:
            cls.store.initialize()
            cls.store.vector_storage_precision = "float16"
            cls.ctx = SessionContext(
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g1",
                bot_id="b1",
                persona_id="p1",
                session_id="qq:GroupMessage:g1",
            )
            rng = random.Random(20261208)
            cls.dim = 128
            cls.query = [rng.gauss(0.0, 1.0) for _ in range(cls.dim)]
            now = utc_now()
            with cls.store._lock, cls.store._conn:
                for i in range(120):
                    rec = _make_record(f"loop-mem-{i:03d}", i)
                    cls.store._insert_memory_sync(rec, _commit=False)
                    vec = [rng.gauss(0.0, 1.0) for _ in range(cls.dim)]
                    precision = "float32" if i < 20 else "float16"
                    cls.store._conn.execute(
                        """INSERT INTO memory_embeddings(
                               memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                           ) VALUES (?, 'test', ?, ?, ?, ?, ?)""",
                        (
                            rec.id,
                            memory_embedding_text_hash(rec, max_chars=1200),
                            cls.dim,
                            _pack_embedding_vector(vec, precision=precision),
                            now,
                            now,
                        ),
                    )
                for i in range(60):
                    cls.store._conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, metadata, occurred_at, created_at, summarized_at
                           ) VALUES (?, 'user_message', 'qq:GroupMessage:g1', 'group', 'u1', 'g1', ?, '{}', ?, ?, '')""",
                        (f"loop-tl-{i:03d}", f"时间线对话 {i}", now, now),
                    )
        except Exception:
            cls.store.close()
            cls._tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.store.close()
        finally:
            cls._tmp.cleanup()

    async def test_probe_catches_real_synchronous_event_loop_block(self) -> None:
        """Self-test: a deliberate sync sleep on the event loop must trip the probe."""
        probe = EventLoopSlowCallbackProbe(threshold_ms=70.0, tick_interval=0.01)
        async with probe:
            await asyncio.sleep(0.015)
            time.sleep(0.14)
            await asyncio.sleep(0.015)
        assert probe.report is not None
        self.assertFalse(probe.report.ok)
        self.assertGreaterEqual(probe.report.max_lag_ms, 100.0)
        with self.assertRaises(AssertionError):
            probe.assert_healthy("deliberate_sync_block")

    async def test_core_status_and_query_paths_run_off_loop_while_loop_ticks(self) -> None:
        """Barrier-prove all core store status, listing, and transcode paths stay off-loop."""
        loop_thread = threading.get_ident()
        read_cases = (
            ("stats", "_stats_sync", lambda: self.store.stats()),
            ("database_health_snapshot", "_database_health_snapshot_sync", lambda: self.store.database_health_snapshot()),
            ("list_memories", "_list_memories_sync", lambda: self.store.list_memories(limit=30, scope="group")),
            ("list_candidate_memories", "_list_candidate_memories_sync", lambda: self.store.list_candidate_memories(limit=60)),
            ("list_memory_buckets", "_list_memory_buckets_sync", lambda: self.store.list_memory_buckets(limit=20)),
        )
        read_barrier = OffLoopBarrier(expected=len(read_cases), timeout=2.0)
        per_path_threads: dict[str, list[int]] = {name: [] for name, _, _ in read_cases}
        patches = []
        for name, sync_attr, _ in read_cases:
            original = getattr(self.store, sync_attr)
            bucket = per_path_threads[name]

            def _barrier_wrapper(*args: Any, __orig=original, __threads=bucket, **kwargs: Any) -> Any:
                __threads.append(threading.get_ident())
                read_barrier.arrive_and_wait()
                return __orig(*args, **kwargs)

            patches.append(patch.object(self.store, sync_attr, side_effect=_barrier_wrapper))

        for p in patches:
            p.start()
        try:
            driver = asyncio.create_task(read_barrier.drive_from_loop(ticks_while_blocked=3))
            results = await asyncio.gather(*(factory() for _, _, factory in read_cases))
            await driver
        finally:
            for p in reversed(patches):
                p.stop()

        for (name, sync_attr, _), res in zip(read_cases, results):
            with self.subTest(path=name):
                self.assertIsNotNone(res)
                self.assertTrue(per_path_threads[name], f"{name} did not invoke {sync_attr}")
                self.assertTrue(all(tid != loop_thread for tid in per_path_threads[name]))
        read_barrier.assert_off_loop(loop_thread, "concurrent_status_and_query_reads")

        # Write-side transcode path barrier proof
        tx_barrier = OffLoopBarrier(expected=1, timeout=2.0)
        original_tx = self.store._transcode_memory_embeddings_sync

        def _barrier_tx(*args: Any, **kwargs: Any) -> Any:
            tx_barrier.arrive_and_wait()
            return original_tx(*args, **kwargs)

        with patch.object(self.store, "_transcode_memory_embeddings_sync", side_effect=_barrier_tx):
            driver = asyncio.create_task(tx_barrier.drive_from_loop(ticks_while_blocked=3))
            tx_result = await self.store.transcode_memory_embeddings(target_precision="float16", max_rows=5)
            await driver

        self.assertIsInstance(tx_result, dict)
        tx_barrier.assert_off_loop(loop_thread, "transcode_memory_embeddings")

    async def test_vector_retrieval_and_hybrid_ranking_keep_event_loop_responsive(self) -> None:
        """Vector scoring and hybrid ranking must run off-loop and pass real-time slow-callback checks."""
        loop_thread = threading.get_ident()
        score_barrier = OffLoopBarrier(expected=1, timeout=2.0)
        original_block_scores = vector_search.block_scores

        def _barrier_block_scores(block: vector_search.VectorBlock, query: list[float]) -> list[float]:
            score_barrier.arrive_and_wait()
            return original_block_scores(block, query)

        provider = SimpleNamespace(get_embedding=AsyncMock(return_value=self.query))
        engine = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            embedding_enabled=True,
            embedding_provider=provider,
            embedding_provider_id="test",
            embedding_candidate_limit=64,
            embedding_top_k=8,
            embedding_score_threshold=-1.0,
            knowledge_graph_enabled=False,
        )

        with patch.object(vector_search, "block_scores", side_effect=_barrier_block_scores):
            driver = asyncio.create_task(score_barrier.drive_from_loop(ticks_while_blocked=3))
            memories, scores, info = await engine._embedding_candidate_memories(
                "咖啡与旅行安排", self.ctx, include_pending=False
            )
            await driver

        self.assertEqual(8, len(memories))
        self.assertEqual("float16", info["embedding_vector_precision"])
        score_barrier.assert_off_loop(loop_thread, "vector_search_block_scores")

        # End-to-end un-mocked concurrent burst: hybrid ranking + stats + health + buckets + summary status
        burst_probe = EventLoopSlowCallbackProbe(threshold_ms=250.0, tick_interval=0.01)
        async with burst_probe:
            ranked, stats, health, buckets, summary_snap = await asyncio.gather(
                engine._rank_candidates("咖啡与旅行安排", self.ctx),
                self.store.stats(),
                self.store.database_health_snapshot(),
                self.store.list_memory_buckets(limit=20),
                self.store.summary_status_snapshot(max_events=20),
            )
            await asyncio.sleep(0.03)

        self.assertTrue(ranked[0])
        self.assertEqual(120, stats["total_memories"])
        self.assertEqual(120, health["embeddings"]["total_rows"])
        self.assertTrue(buckets)
        self.assertEqual(60, summary_snap["raw_events"])
        burst_probe.assert_healthy("concurrent_retrieval_and_status_burst", min_ticks=2)


if __name__ == "__main__":
    unittest.main()

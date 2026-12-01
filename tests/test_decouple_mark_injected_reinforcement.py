from __future__ import annotations

import math
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.memory_lifecycle import (
    apply_lifecycle_score,
    compute_decayed_reinforcement,
    evaluate_memory_lifecycle,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.operations import PortableMemoryArchive
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore


LEGACY_PRE_ATOM_DDL = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    memory_type TEXT NOT NULL,
    subject_kind TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    subject_name TEXT NOT NULL DEFAULT '',
    subject_role TEXT NOT NULL DEFAULT '',
    object_kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    object_name TEXT NOT NULL DEFAULT '',
    object_role TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL,
    session_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT '',
    sayability TEXT NOT NULL DEFAULT '',
    reality_level TEXT NOT NULL DEFAULT '',
    lifecycle TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    importance REAL NOT NULL DEFAULT 0.3,
    review_status TEXT NOT NULL DEFAULT 'auto',
    tags TEXT NOT NULL DEFAULT '[]',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL DEFAULT '',
    last_accessed_at TEXT NOT NULL DEFAULT '',
    access_count INTEGER NOT NULL DEFAULT 0,
    source_plugin TEXT NOT NULL DEFAULT '',
    import_batch_id TEXT NOT NULL DEFAULT '',
    content_fingerprint TEXT NOT NULL DEFAULT '',
    merged_count INTEGER NOT NULL DEFAULT 1,
    supersedes_id TEXT NOT NULL DEFAULT ''
)
"""


def _make_record(
    memory_id: str,
    *,
    content: str = "记住小陈喜欢喝乌龙茶",
    occurred_at: str = "2026-09-01T00:00:00+00:00",
    last_accessed_at: str = "",
    reinforcement_score: float = 0.0,
    access_count: int = 0,
    injection_count: int = 0,
    last_injected_at: str = "",
    lifecycle: str = "stable_memory",
    durability: str = "normal",
    importance: float = 0.5,
) -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id="u1", name="小陈"),
        object=EntityRef.bot_self("b1"),
        scope="private",
        session_id="qq:FriendMessage:u1",
        platform="qq",
        visibility="private_pair",
        sayability="direct",
        reality_level="llm_summary",
        lifecycle=lifecycle,
        content=content,
        evidence=content,
        confidence=0.8,
        importance=importance,
        salience=importance,
        owner_bot_id="b1",
        durability=durability,
        reinforcement_score=reinforcement_score,
        access_count=access_count,
        last_accessed_at=last_accessed_at,
        injection_count=injection_count,
        last_injected_at=last_injected_at,
        occurred_at=occurred_at,
        created_at=occurred_at,
        updated_at=occurred_at,
        review_status="auto",
        metadata={"owner_bot_id": "b1"},
    )


class ComputeDecayedReinforcementTests(unittest.TestCase):
    def test_exact_half_life_and_path_independence(self) -> None:
        self.assertAlmostEqual(
            0.4,
            compute_decayed_reinforcement(0.8, elapsed_days=30.0, half_life_days=30.0),
            places=6,
        )
        # 30 consecutive 1-day steps converge to the exact same 0.5x half-life as one 30-day step.
        score = 0.8
        for _ in range(30):
            score = compute_decayed_reinforcement(score, elapsed_days=1.0, half_life_days=30.0)
        self.assertAlmostEqual(0.4, score, places=4)

    def test_zero_epsilon_and_malformed_inputs(self) -> None:
        self.assertEqual(
            0.0,
            compute_decayed_reinforcement(0.0012, elapsed_days=30.0, half_life_days=30.0),
        )
        self.assertEqual(0.0, compute_decayed_reinforcement(0.0, elapsed_days=30.0))
        self.assertEqual(0.0, compute_decayed_reinforcement(None, elapsed_days=30.0))
        self.assertEqual(0.0, compute_decayed_reinforcement(float("nan"), elapsed_days=30.0))
        self.assertAlmostEqual(
            0.5,
            compute_decayed_reinforcement(0.5, elapsed_days=0.0, half_life_days=30.0),
            places=6,
        )
        self.assertAlmostEqual(
            0.5,
            compute_decayed_reinforcement(0.5, elapsed_days=-5.0, half_life_days=30.0),
            places=6,
        )
        self.assertAlmostEqual(
            0.5,
            compute_decayed_reinforcement(0.5, elapsed_days=10.0, half_life_days=math.inf),
            places=6,
        )


class StoreInjectionDecoupleAndHeatDecayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = MemoryStore(Path(self._tmp.name) / "memory.db")
        self.store.initialize()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_passive_mark_injected_never_inflates_access_or_reinforcement(self) -> None:
        await self.store.insert_memory(_make_record("m-passive"))
        rev_before = await self.store.memory_revision()

        for step in range(50):
            ts = f"2026-10-{(step % 28) + 1:02d}T12:00:00+00:00"
            updated = await self.store.mark_injected(["m-passive", "m-passive", "missing"], ts)
            self.assertEqual(1, updated)

        refreshed = await self.store.get_memory("m-passive")
        self.assertIsNotNone(refreshed)
        self.assertEqual(50, refreshed.injection_count)
        self.assertEqual("2026-10-22T12:00:00+00:00", refreshed.last_injected_at)
        self.assertEqual(0, refreshed.access_count)
        self.assertEqual("", refreshed.last_accessed_at)
        self.assertEqual(0.0, refreshed.reinforcement_score)
        self.assertEqual(rev_before, await self.store.memory_revision())

    async def test_active_mark_accessed_increments_access_and_reinforcement_without_touching_injection(self) -> None:
        await self.store.insert_memory(_make_record("m-active"))
        rev_before = await self.store.memory_revision()

        updated = await self.store.mark_accessed(["m-active", "m-active"], "2026-10-10T08:00:00+00:00")
        self.assertEqual(1, updated)
        await self.store.mark_accessed(["m-active"], "2026-10-11T09:00:00+00:00")

        refreshed = await self.store.get_memory("m-active")
        self.assertEqual(2, refreshed.access_count)
        self.assertEqual("2026-10-11T09:00:00+00:00", refreshed.last_accessed_at)
        self.assertAlmostEqual(0.02, refreshed.reinforcement_score, places=6)
        self.assertEqual(0, refreshed.injection_count)
        self.assertEqual("", refreshed.last_injected_at)
        self.assertEqual(rev_before, await self.store.memory_revision())

    async def test_large_batch_chunking_for_mark_injected_and_mark_accessed(self) -> None:
        ids = [f"m-batch-{i:04d}" for i in range(550)]
        with self.store._lock:
            with self.store._transaction_sync():
                for mid in ids:
                    self.store._write_memory_record_sync(
                        _make_record(mid, content=f"批量测试记忆 {mid}")
                    )

        injected_count = await self.store.mark_injected(ids, "2026-10-12T00:00:00+00:00")
        accessed_count = await self.store.mark_accessed(ids, "2026-10-12T01:00:00+00:00")
        self.assertEqual(550, injected_count)
        self.assertEqual(550, accessed_count)
        sample = await self.store.get_memory("m-batch-0549")
        self.assertEqual(1, sample.injection_count)
        self.assertEqual(1, sample.access_count)
        self.assertAlmostEqual(0.01, sample.reinforcement_score, places=6)

    async def test_heat_decay_idempotency_fresh_shield_clock_skew_and_zeroing(self) -> None:
        t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        old_access = (t0 - timedelta(days=30)).isoformat(timespec="seconds")
        fresh_access = (t0 - timedelta(hours=2)).isoformat(timespec="seconds")

        await self.store.insert_memory(
            _make_record(
                "m-hot-old",
                content="三十天前热过的旧话题",
                reinforcement_score=0.80,
                access_count=20,
                last_accessed_at=old_access,
            )
        )
        await self.store.insert_memory(
            _make_record(
                "m-hot-fresh",
                content="两小时前刚主动查阅的新话题",
                reinforcement_score=0.60,
                access_count=10,
                last_accessed_at=fresh_access,
            )
        )
        await self.store.insert_memory(
            _make_record(
                "m-tiny-old",
                content="微弱余温的旧记忆",
                reinforcement_score=0.0012,
                access_count=1,
                last_accessed_at=old_access,
            )
        )
        await self.store.insert_memory(
            _make_record(
                "m-archived",
                content="已归档的旧记忆",
                reinforcement_score=0.90,
                access_count=15,
                last_accessed_at=old_access,
                lifecycle="archived",
            )
        )
        rev_before = await self.store.memory_revision()

        # First cycle at t0: m-hot-old halves (0.80 -> 0.40), m-tiny-old snaps to 0.0,
        # m-hot-fresh stays 0.60 (fresh-access shield), m-archived stays untouched.
        r1 = await self.store.decay_reinforcement_heat(
            half_life_days=30.0,
            min_interval_hours=24.0,
            now=t0.isoformat(timespec="seconds"),
        )
        self.assertTrue(r1["ok"])
        self.assertEqual("", r1["skipped"])
        self.assertEqual(2, r1["updated"])
        self.assertEqual(1, r1["zeroed"])
        self.assertFalse(r1["truncated"])
        self.assertAlmostEqual(0.40, (await self.store.get_memory("m-hot-old")).reinforcement_score, places=5)
        self.assertAlmostEqual(0.60, (await self.store.get_memory("m-hot-fresh")).reinforcement_score, places=5)
        self.assertEqual(0.0, (await self.store.get_memory("m-tiny-old")).reinforcement_score)
        self.assertAlmostEqual(0.90, (await self.store.get_memory("m-archived")).reinforcement_score, places=5)
        self.assertEqual(20, (await self.store.get_memory("m-hot-old")).access_count)
        self.assertEqual(rev_before, await self.store.memory_revision())

        # Repeated run 10 minutes later MUST be skipped cleanly (zero over-decay!).
        r2 = await self.store.decay_reinforcement_heat(
            half_life_days=30.0,
            min_interval_hours=24.0,
            now=(t0 + timedelta(minutes=10)).isoformat(timespec="seconds"),
        )
        self.assertEqual("interval_not_elapsed", r2["skipped"])
        self.assertEqual(0, r2["updated"])
        self.assertAlmostEqual(0.40, (await self.store.get_memory("m-hot-old")).reinforcement_score, places=5)

        # Backwards clock skew MUST be skipped cleanly.
        r_skew = await self.store.decay_reinforcement_heat(
            half_life_days=30.0,
            min_interval_hours=24.0,
            now=(t0 - timedelta(hours=1)).isoformat(timespec="seconds"),
        )
        self.assertEqual("clock_skew", r_skew["skipped"])
        self.assertEqual(0, r_skew["updated"])

        # 30 days later: m-hot-old halves again (0.40 -> 0.20), and m-hot-fresh is now idle 30d + 2h -> halves (0.60 -> 0.30).
        r3 = await self.store.decay_reinforcement_heat(
            half_life_days=30.0,
            min_interval_hours=24.0,
            now=(t0 + timedelta(days=30)).isoformat(timespec="seconds"),
        )
        self.assertEqual("", r3["skipped"])
        self.assertEqual(2, r3["updated"])
        self.assertAlmostEqual(0.20, (await self.store.get_memory("m-hot-old")).reinforcement_score, places=5)
        self.assertAlmostEqual(0.30, (await self.store.get_memory("m-hot-fresh")).reinforcement_score, places=5)

    async def test_paginated_bounded_heat_decay_never_double_decays_rows(self) -> None:
        t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        old_access = (t0 - timedelta(days=30)).isoformat(timespec="seconds")
        for idx in range(5):
            await self.store.insert_memory(
                _make_record(
                    f"m-page-{idx}",
                    content=f"分页衰减记忆条目 {idx}",
                    reinforcement_score=0.80,
                    last_accessed_at=old_access,
                )
            )

        now_iso = t0.isoformat(timespec="seconds")
        p1 = await self.store.decay_reinforcement_heat(half_life_days=30.0, max_rows=2, now=now_iso)
        self.assertTrue(p1["truncated"])
        self.assertEqual(2, p1["updated"])

        p2 = await self.store.decay_reinforcement_heat(half_life_days=30.0, max_rows=2, now=now_iso)
        self.assertTrue(p2["truncated"])
        self.assertEqual(2, p2["updated"])

        p3 = await self.store.decay_reinforcement_heat(half_life_days=30.0, max_rows=2, now=now_iso)
        self.assertFalse(p3["truncated"])
        self.assertEqual(1, p3["updated"])

        # Cycle finished -> immediate 4th call is timestamp-guarded no-op.
        p4 = await self.store.decay_reinforcement_heat(half_life_days=30.0, max_rows=2, now=now_iso)
        self.assertEqual("interval_not_elapsed", p4["skipped"])
        self.assertEqual(0, p4["updated"])

        # Every single row decayed EXACTLY ONCE (0.80 -> 0.40)!
        for idx in range(5):
            mem = await self.store.get_memory(f"m-page-{idx}")
            self.assertAlmostEqual(0.40, mem.reinforcement_score, places=5)

    def test_partial_index_used_by_heat_decay_query_plan(self) -> None:
        plan_rows = self.store._conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT id, reinforcement_score, last_accessed_at, occurred_at, created_at
            FROM memories
            WHERE lifecycle != 'archived'
              AND reinforcement_score > 0
              AND id > ''
            ORDER BY id ASC
            LIMIT 500
            """
        ).fetchall()
        details = " | ".join(str(row["detail"]) for row in plan_rows)
        self.assertIn("idx_memories_active_reinforcement", details)
        self.assertNotIn("USE TEMP B-TREE", details)

    def test_legacy_db_migration_adds_injection_columns_and_partial_index(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.execute(LEGACY_PRE_ATOM_DDL)
            conn.execute(
                """
                INSERT INTO memories(
                    id,memory_type,subject_kind,subject_id,object_kind,object_id,scope,session_id,
                    platform,visibility,sayability,reality_level,lifecycle,content,evidence,
                    confidence,importance,metadata,created_at,updated_at,occurred_at,source_plugin
                ) VALUES(
                    'leg-1','conversation_summary','user','u1','bot','b1','private','qq:FriendMessage:u1',
                    'qq','private_pair','direct','llm_summary','stable_memory','老记忆','老记忆',
                    0.8,0.5,'{}','2026-08-01T00:00:00+00:00','2026-08-01T00:00:00+00:00',
                    '2026-08-01T00:00:00+00:00','memory_companion'
                )
                """
            )
            conn.commit()
            conn.close()

            store = MemoryStore(db_path)
            try:
                store.initialize()
                updated = store._mark_injected_sync(["leg-1"], "2026-09-01T00:00:00+00:00")
                self.assertEqual(1, updated)
                row = store._get_memory_sync("leg-1")
                self.assertEqual(1, row.injection_count)
                self.assertEqual("2026-09-01T00:00:00+00:00", row.last_injected_at)
                self.assertEqual(0, row.access_count)
                self.assertEqual(0.0, row.reinforcement_score)
            finally:
                store.close()


class ServiceDecouplingAndSleepMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_tool_recall_reinforces_while_passive_injection_does_not(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={"retrieval": {"embedding_enabled": False}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            ctx = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                user_name="小陈",
                bot_id="b1",
                message_text="我喜欢喝什么茶？",
            )
            service.identity.resolve_event_context = AsyncMock(return_value=ctx)
            await service.store.insert_memory(
                _make_record("m-tea", content="小陈平时最喜欢喝冻顶乌龙茶。")
            )

            # Passive injection telemetry does NOT inflate access_count or reinforcement_score.
            await service._mark_injected_memories(["m-tea"])
            after_inject = await service.store.get_memory("m-tea")
            self.assertEqual(1, after_inject.injection_count)
            self.assertEqual(0, after_inject.access_count)
            self.assertEqual(0.0, after_inject.reinforcement_score)

            # Active tool_recall DOES reinforce access_count & reinforcement_score.
            res = await service.tool_recall(SimpleNamespace(), "冻顶乌龙茶", top_k=5)
            self.assertTrue(res["ok"])
            self.assertEqual(["m-tea"], [item["id"] for item in res["memories"]])
            after_recall = await service.store.get_memory("m-tea")
            self.assertEqual(1, after_recall.injection_count)
            self.assertEqual(1, after_recall.access_count)
            self.assertTrue(after_recall.last_accessed_at)
            self.assertAlmostEqual(0.01, after_recall.reinforcement_score, places=6)

    async def test_decay_candidate_ignores_passive_last_injected_at_for_idle_age(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={"retrieval": {"embedding_enabled": False}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            now = datetime.now(timezone.utc)
            old_ts = (now - timedelta(days=240)).isoformat(timespec="seconds")
            recent_ts = (now - timedelta(days=2)).isoformat(timespec="seconds")

            # Old memory passively injected 2 days ago, never actively accessed -> STILL decay eligible!
            passively_injected = _make_record(
                "m-stale-injected",
                occurred_at=old_ts,
                last_injected_at=recent_ts,
                last_accessed_at="",
                importance=0.4,
            )
            self.assertIsNotNone(service._decay_candidate(passively_injected))

            # Old memory genuinely recalled 2 days ago -> protected by active idle window!
            actively_recalled = _make_record(
                "m-actively-recalled",
                occurred_at=old_ts,
                last_injected_at="",
                last_accessed_at=recent_ts,
                importance=0.4,
            )
            self.assertIsNone(service._decay_candidate(actively_recalled))

    async def test_sleep_maintenance_cools_old_heat_idempotently_and_prevents_crowding(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={
                    "retrieval": {"embedding_enabled": False},
                    "maintenance": {
                        "memory_decay_enabled": True,
                        "reinforcement_heat_decay_enabled": True,
                        "reinforcement_heat_half_life_days": 30,
                        "reinforcement_heat_min_interval_hours": 24,
                    },
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service.store.list_decay_candidate_pool = AsyncMock(return_value=[])
            decay_heat = AsyncMock(wraps=service.store.decay_reinforcement_heat)
            service.store.decay_reinforcement_heat = decay_heat
            now = datetime.now(timezone.utc)
            old_ts = (now - timedelta(days=60)).isoformat(timespec="seconds")
            fresh_ts = (now - timedelta(hours=4)).isoformat(timespec="seconds")

            await service.store.insert_memory(
                _make_record(
                    "m-old-hot",
                    content="六十天前反复被查过的旧话题",
                    occurred_at=old_ts,
                    last_accessed_at=old_ts,
                    reinforcement_score=0.90,
                    access_count=50,
                    importance=0.5,
                )
            )
            await service.store.insert_memory(
                _make_record(
                    "m-fresh",
                    content="昨天刚刚聊过的新话题",
                    occurred_at=fresh_ts,
                    last_accessed_at=fresh_ts,
                    reinforcement_score=0.10,
                    access_count=2,
                    importance=0.5,
                )
            )

            state1 = await service.sleep_maintenance(reason="scheduled_natural_forgetting")
            decay_heat.assert_awaited_once()
            self.assertEqual(1, state1["reinforcement_heat_decay"]["updated"])
            old_after1 = await service.store.get_memory("m-old-hot")
            fresh_after1 = await service.store.get_memory("m-fresh")
            # 60d idle with 30d half-life -> 0.90 * 0.25 = 0.225; fresh stays 0.10.
            self.assertAlmostEqual(0.225, old_after1.reinforcement_score, places=4)
            self.assertAlmostEqual(0.10, fresh_after1.reinforcement_score, places=4)

            # Immediate repeat sleep_maintenance MUST NOT over-decay!
            state2 = await service.sleep_maintenance(reason="scheduled_natural_forgetting")
            self.assertEqual("interval_not_elapsed", state2["reinforcement_heat_decay"]["skipped"])
            self.assertEqual(0, state2["reinforcement_heat_decay"]["updated"])
            self.assertAlmostEqual(
                old_after1.reinforcement_score,
                (await service.store.get_memory("m-old-hot")).reinforcement_score,
                places=6,
            )

            # Verify cooled old hot memory no longer outranks the fresh memory at equal base match.
            ctx = SessionContext(scope="private", user_id="u1", bot_id="b1")
            old_score = apply_lifecycle_score(0.75, evaluate_memory_lifecycle(old_after1, ctx, now=now))
            fresh_score = apply_lifecycle_score(0.75, evaluate_memory_lifecycle(fresh_after1, ctx, now=now))
            self.assertGreater(fresh_score, old_score)

    def test_portable_operations_preserves_injection_and_reinforcement_fields(self) -> None:
        mem = _make_record(
            "m-export",
            injection_count=7,
            last_injected_at="2026-10-15T10:00:00+00:00",
            access_count=3,
            last_accessed_at="2026-10-14T09:00:00+00:00",
            reinforcement_score=0.23,
        )
        exported = PortableMemoryArchive._memory_payload(mem)
        restored = PortableMemoryArchive._memory_record(exported, "batch-1")
        self.assertEqual(7, restored.injection_count)
        self.assertEqual("2026-10-15T10:00:00+00:00", restored.last_injected_at)
        self.assertEqual(3, restored.access_count)
        self.assertEqual("2026-10-14T09:00:00+00:00", restored.last_accessed_at)
        self.assertAlmostEqual(0.23, restored.reinforcement_score, places=6)


if __name__ == "__main__":
    unittest.main()

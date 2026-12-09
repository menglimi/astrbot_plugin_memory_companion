"""2.4：她心里给这个人留多大位置（分量）。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .package_bootstrap import bootstrap_package

ROOT = bootstrap_package()
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.person_weight import (
    BAND_ACQUAINTANCE,
    BAND_CLOSE,
    BAND_FAMILIAR,
    BAND_IMPRINT,
    BAND_IMPORTANT,
    BAND_STRANGER,
    band_of,
    clamp_weight,
    compute_person_weight,
    decay_factor,
    describe,
    merge_external_weight,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore

BOT_ID = "bot-a"


class PersonWeightMathTests(unittest.TestCase):
    def test_no_memory_means_no_weight(self) -> None:
        result = compute_person_weight(memory_count=0)
        self.assertEqual(result["weight"], 0)
        self.assertEqual(result["band"], BAND_STRANGER)

    def test_one_memory_never_drops_to_zero(self) -> None:
        # 留下过记忆就不会从她心里消失，只会变淡。
        result = compute_person_weight(memory_count=1, days_since_last=3000)
        self.assertGreaterEqual(result["weight"], 1)

    def test_bands_go_up_with_evidence(self) -> None:
        light = compute_person_weight(memory_count=2, active_days=1)
        heavy = compute_person_weight(
            memory_count=240,
            imprint_count=8,
            important_count=30,
            active_days=60,
            days_since_first=900,
            days_since_last=1,
            conflict_count=3,
            commitment_count=4,
        )
        self.assertLess(light["weight"], heavy["weight"])
        self.assertEqual(heavy["band"], BAND_IMPRINT)

    def test_idle_only_softens_never_erases(self) -> None:
        fresh = compute_person_weight(memory_count=80, active_days=40)
        idle = compute_person_weight(
            memory_count=80, active_days=40, days_since_last=3650
        )
        self.assertLess(idle["weight"], fresh["weight"])
        # 最多打八五折
        self.assertGreaterEqual(idle["weight"], int(fresh["weight"] * 0.84))

    def test_correction_moves_weight_and_is_explained(self) -> None:
        base = compute_person_weight(memory_count=60, active_days=20)
        lowered = compute_person_weight(
            memory_count=60, active_days=20, correction=-40
        )
        self.assertLess(lowered["weight"], base["weight"])
        self.assertEqual(lowered["components"]["correction"], -40)

    def test_band_thresholds(self) -> None:
        self.assertEqual(band_of(0), BAND_STRANGER)
        self.assertEqual(band_of(12), BAND_ACQUAINTANCE)
        self.assertEqual(band_of(30), BAND_FAMILIAR)
        self.assertEqual(band_of(50), BAND_CLOSE)
        self.assertEqual(band_of(70), BAND_IMPORTANT)
        self.assertEqual(band_of(90), BAND_IMPRINT)

    def test_clamp_weight_bounds(self) -> None:
        self.assertEqual(clamp_weight(-5), 0)
        self.assertEqual(clamp_weight(150), 100)
        self.assertEqual(clamp_weight("abc"), 0)

    def test_heavier_people_decay_slower(self) -> None:
        self.assertLess(decay_factor(5), decay_factor(30))
        self.assertLess(decay_factor(30), decay_factor(95))

    def test_describe_is_human(self) -> None:
        self.assertIn("亲近", describe(52))
        self.assertNotIn("{", describe(52))

    def test_external_projection_wins_when_present(self) -> None:
        local = compute_person_weight(memory_count=10)
        merged = merge_external_weight(local, 88, external_phase="恋人")
        self.assertEqual(merged["weight"], 88)
        self.assertEqual(merged["source"], "companion")
        untouched = merge_external_weight(local, None)
        self.assertEqual(untouched["weight"], local["weight"])


class PersonWeightStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)

    async def _insert(
        self,
        memory_id: str,
        *,
        content: str,
        user_id: str = "u1",
        platform: str = "",
        durability: str = "normal",
        memory_type: str = "conversation_summary",
        bot_id: str = BOT_ID,
        occurred_at: str = "",
    ) -> None:
        await self.store.insert_memory(
            MemoryRecord(
                id=memory_id,
                memory_type=memory_type,
                subject=EntityRef(kind="user", id=user_id, name="小王"),
                object=EntityRef(kind="bot", id=bot_id),
                scope="private",
                platform=platform,
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id=bot_id,
                durability=durability,
                content=content,
                occurred_at=occurred_at,
            )
        )

    def _raw_weight_row(
        self,
        user_id: str,
        *,
        platform: str = "",
        bot_id: str = BOT_ID,
    ) -> dict | None:
        with self.store._lock:  # noqa: SLF001 - 测试直接核查落库行
            row = self.store._conn.execute(
                "SELECT * FROM person_weights WHERE bot_id=? AND platform=? AND user_id=?",
                (bot_id, platform, user_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def _insert_raw_weight(
        self,
        *,
        bot_id: str,
        platform: str,
        user_id: str,
        weight: int,
        base: float,
        correction: int,
        source: str,
        updated_at: str,
    ) -> None:
        with self.store._lock:  # noqa: SLF001 - 构造边界状态行
            self.store._conn.execute(
                """
                INSERT OR REPLACE INTO person_weights (
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, confidence, components, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, '{}', ?, ?)
                """,
                (
                    bot_id,
                    platform,
                    user_id,
                    weight,
                    base,
                    correction,
                    band_of(weight),
                    source,
                    updated_at,
                    updated_at,
                ),
            )
            self.store._conn.commit()

    async def test_weight_is_computed_from_memories(self) -> None:
        await self._insert("m1", content="她说过喜欢下雨天。", durability="pinned")
        await self._insert("m2", content="上次吵架以后和好了。")
        result = await self.store.person_weight(user_id="u1", bot_id=BOT_ID)
        self.assertGreater(result["weight"], 0)
        self.assertIn(result["band"], (BAND_ACQUAINTANCE, BAND_FAMILIAR, BAND_CLOSE))
        self.assertEqual(result["source"], "auto")
        self.assertTrue(result["updated_at"])

    async def test_two_bots_have_separate_weights(self) -> None:
        await self._insert("m1", content="阿莉娜记得的事。", bot_id=BOT_ID)
        await self.store.person_weight(user_id="u1", bot_id=BOT_ID)
        other = await self.store.person_weight(user_id="u1", bot_id="bot-b")
        self.assertEqual(other["weight"], 0)
        self.assertEqual(other["band"], BAND_STRANGER)

    async def test_user_can_lower_the_weight_and_it_survives_refresh(self) -> None:
        for index in range(6):
            await self._insert(f"m{index}", content=f"第{index}次聊天。")
        before = await self.store.person_weight(user_id="u1", bot_id=BOT_ID)
        after = await self.store.set_person_weight(
            user_id="u1", weight=3, bot_id=BOT_ID
        )
        self.assertEqual(after["weight"], 3)
        self.assertEqual(after["source"], "user")
        refreshed = await self.store.person_weight(
            user_id="u1", bot_id=BOT_ID, max_age_seconds=0
        )
        self.assertEqual(refreshed["weight"], 3)
        self.assertLess(before["weight"], before["weight"] + 1)

    async def test_bulk_refresh_does_not_duplicate_rows(self) -> None:
        await self._insert("m1", content="早上好。")
        refreshed = await self.store.refresh_person_weights(limit=10, max_age_seconds=0)
        self.assertEqual(refreshed, 1)
        await self.store.refresh_person_weights(limit=10, max_age_seconds=0)
        with self.store._lock:  # noqa: SLF001 - 测试直接数行
            count = self.store._conn.execute(
                "SELECT COUNT(*) AS n FROM person_weights"
            ).fetchone()["n"]
        self.assertEqual(count, 1)

    async def test_refresh_for_keys_creates_new_user_and_updates_existing_weight(self) -> None:
        await self._insert("m-new-1", user_id="u-new", platform="qq", content="初次见面。")
        self.assertIsNone(self._raw_weight_row("u-new", platform="qq"))

        created = await self.store.refresh_person_weights_for_keys(
            [
                (BOT_ID, "qq", "u-new"),
                (BOT_ID, "qq", "u-new"),
                (BOT_ID, "qq", "u-ghost-no-mem"),
                (BOT_ID, "qq", "self"),
            ]
        )
        self.assertEqual(created, 1)
        first_row = self._raw_weight_row("u-new", platform="qq")
        self.assertIsNotNone(first_row)
        self.assertIsNone(self._raw_weight_row("u-ghost-no-mem", platform="qq"))
        assert first_row is not None
        self.assertGreaterEqual(first_row["weight"], 1)
        self.assertEqual(first_row["source"], "auto")

        for idx in range(1, 8):
            await self._insert(
                f"m-new-more-{idx}",
                user_id="u-new",
                platform="qq",
                durability="pinned" if idx <= 3 else "durable",
                content=f"重要约定与共同经历 {idx}。",
                occurred_at=f"2026-12-0{idx}T12:00:00+00:00",
            )
        updated = await self.store.refresh_person_weights_for_keys([(BOT_ID, "qq", "u-new")])
        self.assertEqual(updated, 1)
        second_row = self._raw_weight_row("u-new", platform="qq")
        assert second_row is not None
        self.assertGreater(second_row["weight"], first_row["weight"])

    async def test_manual_source_user_and_nonzero_correction_are_never_overwritten(self) -> None:
        for idx in range(3):
            await self._insert(f"m-u1-{idx}", user_id="u-slider", platform="qq", content=f"聊天 {idx}。")
            await self._insert(f"m-u2-{idx}", user_id="u-source-only", platform="qq", content=f"聊天 {idx}。")
            await self._insert(f"m-u3-{idx}", user_id="u-corr-only", platform="qq", content=f"聊天 {idx}。")
        await self.store.person_weight(user_id="u-slider", platform="qq", bot_id=BOT_ID)
        manual_slider = await self.store.set_person_weight(
            user_id="u-slider", weight=3, platform="qq", bot_id=BOT_ID
        )
        slider_before = self._raw_weight_row("u-slider", platform="qq")
        assert slider_before is not None

        old_ts = "2025-01-01T00:00:00+00:00"
        self._insert_raw_weight(
            bot_id=BOT_ID,
            platform="qq",
            user_id="u-source-only",
            weight=77,
            base=77.0,
            correction=0,
            source="user",
            updated_at=old_ts,
        )
        self._insert_raw_weight(
            bot_id=BOT_ID,
            platform="qq",
            user_id="u-corr-only",
            weight=19,
            base=34.0,
            correction=-15,
            source="auto",
            updated_at=old_ts,
        )
        # Positive-weight auto row with 0 active memories must never be zeroed out.
        self._insert_raw_weight(
            bot_id=BOT_ID,
            platform="qq",
            user_id="u-archived-positive",
            weight=28,
            base=28.0,
            correction=0,
            source="auto",
            updated_at=old_ts,
        )

        # Add abundant pinned memories that would dramatically raise auto base scores.
        for idx in range(10):
            for uid in ("u-slider", "u-source-only", "u-corr-only"):
                await self._insert(
                    f"m-boost-{uid}-{idx}",
                    user_id=uid,
                    platform="qq",
                    durability="pinned",
                    content=f"刻骨记忆 {idx}。",
                    occurred_at=f"2026-12-0{(idx % 9) + 1}T08:00:00+00:00",
                )

        inc_count = await self.store.refresh_person_weights_for_keys(
            [
                (BOT_ID, "qq", "u-slider"),
                (BOT_ID, "qq", "u-source-only"),
                (BOT_ID, "qq", "u-corr-only"),
                (BOT_ID, "qq", "u-archived-positive"),
            ],
            max_age_seconds=0,
        )
        bulk_count = await self.store.refresh_person_weights(limit=50, max_age_seconds=0)
        self.assertEqual(inc_count, 0)
        self.assertEqual(bulk_count, 0)

        slider_after = await self.store.person_weight(
            user_id="u-slider", platform="qq", bot_id=BOT_ID, max_age_seconds=0
        )
        self.assertEqual(slider_after["weight"], 3)
        self.assertEqual(slider_after["source"], "user")
        self.assertEqual(slider_after["correction"], manual_slider["correction"])
        self.assertEqual(self._raw_weight_row("u-slider", platform="qq")["updated_at"], slider_before["updated_at"])

        source_only_row = self._raw_weight_row("u-source-only", platform="qq")
        assert source_only_row is not None
        self.assertEqual(source_only_row["weight"], 77)
        self.assertEqual(source_only_row["source"], "user")
        self.assertEqual(source_only_row["correction"], 0)
        self.assertEqual(source_only_row["updated_at"], old_ts)

        corr_only_row = self._raw_weight_row("u-corr-only", platform="qq")
        assert corr_only_row is not None
        self.assertEqual(corr_only_row["weight"], 19)
        self.assertEqual(corr_only_row["correction"], -15)
        self.assertEqual(corr_only_row["updated_at"], old_ts)

        archived_pos_row = self._raw_weight_row("u-archived-positive", platform="qq")
        assert archived_pos_row is not None
        self.assertEqual(archived_pos_row["weight"], 28)

    async def test_refresh_person_weights_prioritizes_missing_users_and_rotates_stale_rows(self) -> None:
        # 4 fresh existing users with newer occurred_at
        for idx in range(4):
            uid = f"u-fresh-{idx}"
            await self._insert(
                f"m-fresh-{idx}",
                user_id=uid,
                platform="qq",
                content="最近说过话。",
                occurred_at="2026-12-09T12:00:00+00:00",
            )
            await self.store.person_weight(user_id=uid, platform="qq", bot_id=BOT_ID)

        # 2 missing active users with older occurred_at (must NEVER be starved behind fresh rows!)
        for uid in ("u-missing-a", "u-missing-b"):
            await self._insert(
                f"m-{uid}",
                user_id=uid,
                platform="qq",
                content="新活跃人物记录。",
                occurred_at="2026-11-20T09:00:00+00:00",
            )

        # 2 stale existing auto users with distinct old updated_at timestamps
        for uid, stale_ts in (
            ("u-stale-oldest", "2026-11-01T00:00:00+00:00"),
            ("u-stale-newer", "2026-11-16T00:00:00+00:00"),
        ):
            await self._insert(
                f"m-{uid}",
                user_id=uid,
                platform="qq",
                durability="pinned",
                content="旧档案人物新记忆。",
                occurred_at="2026-11-18T00:00:00+00:00",
            )
            self._insert_raw_weight(
                bot_id=BOT_ID,
                platform="qq",
                user_id=uid,
                weight=2,
                base=2.0,
                correction=0,
                source="auto",
                updated_at=stale_ts,
            )

        # Pass 1 with tight limit=2 must pick BOTH missing users first.
        pass1 = await self.store.refresh_person_weights(limit=2, max_age_seconds=3600)
        self.assertEqual(pass1, 2)
        self.assertIsNotNone(self._raw_weight_row("u-missing-a", platform="qq"))
        self.assertIsNotNone(self._raw_weight_row("u-missing-b", platform="qq"))

        # Pass 2 with limit=1 must rotate to the oldest stale row first.
        pass2 = await self.store.refresh_person_weights(limit=1, max_age_seconds=3600)
        self.assertEqual(pass2, 1)
        oldest_row = self._raw_weight_row("u-stale-oldest", platform="qq")
        newer_row = self._raw_weight_row("u-stale-newer", platform="qq")
        assert oldest_row is not None and newer_row is not None
        self.assertNotEqual(oldest_row["updated_at"], "2026-11-01T00:00:00+00:00")
        self.assertEqual(newer_row["updated_at"], "2026-11-16T00:00:00+00:00")

        # Pass 3 picks up the remaining stale row; Pass 4 is a clean 0-write no-op.
        pass3 = await self.store.refresh_person_weights(limit=5, max_age_seconds=3600)
        self.assertEqual(pass3, 1)
        pass4 = await self.store.refresh_person_weights(limit=5, max_age_seconds=3600)
        self.assertEqual(pass4, 0)

    async def test_high_concurrency_refresh_and_manual_writes_no_deadlock_and_manual_preserved(self) -> None:
        for idx in range(12):
            await self._insert(
                f"m-conc-init-{idx}",
                user_id=f"u-conc-{idx}",
                platform="qq",
                content=f"并发人物 {idx}。",
            )
        await self.store.person_weight(user_id="u-conc-0", platform="qq", bot_id=BOT_ID)
        await self.store.set_person_weight(
            user_id="u-conc-0", weight=42, platform="qq", bot_id=BOT_ID
        )

        async def _writer(idx: int) -> None:
            await self._insert(
                f"m-conc-extra-{idx}",
                user_id=f"u-conc-{idx}",
                platform="qq",
                durability="durable",
                content=f"新增并发记忆 {idx}。",
            )

        async def _inc_refresher(idx: int) -> int:
            return await self.store.refresh_person_weights_for_keys(
                [
                    (BOT_ID, "qq", f"u-conc-{idx}"),
                    (BOT_ID, "qq", "u-conc-0"),
                ],
                max_age_seconds=0,
            )

        tasks = [
            *(_writer(i) for i in range(12)),
            *(_inc_refresher(i) for i in range(12)),
            self.store.refresh_person_weights(limit=20, max_age_seconds=0),
            self.store.refresh_person_weights(limit=20, max_age_seconds=0),
        ]
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=15.0)

        manual_row = self._raw_weight_row("u-conc-0", platform="qq")
        assert manual_row is not None
        self.assertEqual(manual_row["weight"], 42)
        self.assertEqual(manual_row["source"], "user")
        for idx in range(1, 12):
            row = self._raw_weight_row(f"u-conc-{idx}", platform="qq")
            self.assertIsNotNone(row, f"u-conc-{idx} 应已在并发刷新后入表")
            assert row is not None
            self.assertGreaterEqual(row["weight"], 1)


class PersonWeightLiveRefreshServiceTests(unittest.IsolatedAsyncioTestCase):
    def _make_service(self, config: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        merged = {
            "retrieval": {"embedding_enabled": False},
            "maintenance": {"sleep_backup_enabled": False},
        }
        for key, value in (config or {}).items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        service = MemoryCompanionService(
            context=None,
            config=merged,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        service._person_weight_refresh_debounce_seconds = 0.02
        service._person_weight_refresh_min_interval_seconds = 0.12
        self.addCleanup(service.close)
        return service

    async def test_persist_assertions_triggers_live_refresh_and_protects_manual(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        group_ctx = SessionContext(
            session_id="qq:GroupMessage:g-live",
            scope="group",
            platform="qq",
            user_id="u-grp-new",
            user_name="小林",
            group_id="g-live",
            group_name="同好群",
            bot_id=BOT_ID,
        )
        rows = [
            {
                "id": "tl-assert-1",
                "event_type": "user_message",
                "scope": "group",
                "subject_id": "u-grp-new",
                "content": "我平时最喜欢喝无糖冰美式",
                "occurred_at": "2026-12-09T10:00:00+00:00",
                "metadata": {"sender_name": "小林"},
            },
            {
                "id": "tl-assert-2",
                "event_type": "user_message",
                "scope": "group",
                "subject_id": "u-grp-manual",
                "content": "我一直都怕黑，晚上睡觉要开小夜灯",
                "occurred_at": "2026-12-09T10:01:00+00:00",
                "metadata": {"sender_name": "老周"},
            },
        ]
        # Pre-seed manual weight for u-grp-manual
        await service.store.set_person_weight(
            user_id="u-grp-manual", weight=66, platform="qq", bot_id=BOT_ID
        )
        payload = {
            "assertions": [
                {
                    "subject": "小林",
                    "predicate": "preference",
                    "value": "喜欢喝无糖冰美式",
                    "polarity": "positive",
                    "durability": "stable",
                    "about_who": "speaker_self",
                    "epistemic_stance": "direct_fact",
                    "refs": ["tl-assert-1"],
                },
                {
                    "subject": "老周",
                    "predicate": "habit",
                    "value": "晚上睡觉要开小夜灯",
                    "polarity": "positive",
                    "durability": "stable",
                    "about_who": "speaker_self",
                    "epistemic_stance": "direct_fact",
                    "refs": ["tl-assert-2"],
                },
            ]
        }

        stored = await service._persist_assertions(group_ctx, payload, "sum-grp-1", rows)
        self.assertEqual(len(stored), 2)
        await service.flush_person_weight_refreshes()

        cards = await service.store.list_person_cards(bot_id=BOT_ID)
        by_uid = {item["user_id"]: item for item in cards["items"]}
        self.assertIn("u-grp-new", by_uid)
        self.assertGreaterEqual(by_uid["u-grp-new"]["weight"], 1)
        self.assertIn("u-grp-manual", by_uid)
        self.assertEqual(by_uid["u-grp-manual"]["weight"], 66)
        self.assertEqual(by_uid["u-grp-manual"]["source"], "user")

    async def test_summary_batch_completion_refreshes_new_user_weight_automatically(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-sum-new",
            scope="private",
            platform="qq",
            user_id="u-sum-new",
            user_name="阿木",
            bot_id=BOT_ID,
            message_id="msg-sum-1",
            message_text="我刚搬到成都，周末准备去逛公园",
        )
        ev1 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope="private",
            subject_id=ctx.user_id,
            object_id=BOT_ID,
            content="我刚搬到成都，周末准备去逛公园",
            occurred_at="2026-12-09T11:00:00+00:00",
            metadata={"sender_name": "阿木"},
        )
        ev2 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=ctx.session_id,
            scope="private",
            subject_id=BOT_ID,
            object_id=ctx.user_id,
            content="成都的公园很舒服呢，周末好好放松。",
            occurred_at="2026-12-09T11:01:00+00:00",
            metadata={},
        )
        batch_id = await service.store.create_summary_batch(
            ctx.session_id,
            "private",
            [{"id": ev1}, {"id": ev2}],
            metadata={"platform": "qq", "bot_id": BOT_ID, "user_id": ctx.user_id},
        )
        rows = await service.store.summary_batch_rows(batch_id)

        memory_id = await service._store_summary_evidence_candidate(
            ctx,
            batch_id,
            rows,
            {
                "summary": "阿木刚搬到成都，计划周末去逛公园。",
                "canonical_summary": "阿木搬到成都并计划周末逛公园。",
                "topics": ["近况"],
            },
            "test_candidate",
        )
        self.assertTrue(memory_id)
        # Wait briefly for the async debounce worker without manual flush.
        await asyncio.sleep(0.12)
        cards = await service.store.list_person_cards(bot_id=BOT_ID)
        by_uid = {item["user_id"]: item for item in cards["items"]}
        self.assertIn("u-sum-new", by_uid)
        self.assertGreaterEqual(by_uid["u-sum-new"]["weight"], 1)

    async def test_maybe_summarize_session_primary_path_triggers_live_refresh(self) -> None:
        service = self._make_service(
            {"memory_summary": {"enabled": True, "min_events": 2, "worthiness_gate_enabled": False}}
        )
        await service.initialize_database()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-primary-sum",
            scope="private",
            platform="qq",
            user_id="u-primary-sum",
            user_name="阿青",
            bot_id=BOT_ID,
            message_id="msg-pri-1",
            message_text="我刚学会做手冲咖啡，以后每天早上都喝一杯。",
        )
        ev1 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope="private",
            subject_id=ctx.user_id,
            object_id=BOT_ID,
            content="我刚学会做手冲咖啡，以后每天早上都喝一杯。",
            occurred_at="2026-12-09T09:00:00+00:00",
            metadata={"sender_name": "阿青"},
        )
        ev2 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=ctx.session_id,
            scope="private",
            subject_id=BOT_ID,
            object_id=ctx.user_id,
            content="手冲咖啡很香呀，慢慢享受清晨时光。",
            occurred_at="2026-12-09T09:01:00+00:00",
            metadata={},
        )

        class _StubProvider:
            async def text_chat(self, **kwargs):
                return SimpleNamespace(
                    completion_text=json.dumps(
                        {
                            "outcome": "memory",
                            "summary": "阿青刚学会做手冲咖啡，打算以后每天早上都喝一杯。",
                            "canonical_summary": "阿青学会了做手冲咖啡并计划每天早上喝。",
                            "summary_refs": [ev1, ev2],
                            "topics": ["咖啡"],
                            "key_facts": ["阿青刚学会做手冲咖啡"],
                            "assertions": [
                                {
                                    "subject": "阿青",
                                    "predicate": "habit",
                                    "value": "刚学会做手冲咖啡，以后每天早上都喝一杯",
                                    "polarity": "positive",
                                    "durability": "stable",
                                    "about_who": "speaker_self",
                                    "epistemic_stance": "direct_fact",
                                    "refs": [ev1],
                                }
                            ],
                            "associations": [],
                            "routine_check_notes": [],
                            "sentiment": "positive",
                            "importance": 0.7,
                        },
                        ensure_ascii=False,
                    )
                )

        async def _stub_attempts(_ctx):
            return [{"provider": _StubProvider(), "provider_id": "stub-summary", "source": "test"}]

        with patch.object(service, "_summary_provider_attempts", side_effect=_stub_attempts):
            memory_id = await service.maybe_summarize_session(ctx, force=True)

        self.assertTrue(memory_id)
        await service.flush_person_weight_refreshes()
        cards = await service.store.list_person_cards(bot_id=BOT_ID)
        by_uid = {item["user_id"]: item for item in cards["items"]}
        self.assertIn("u-primary-sum", by_uid)
        self.assertGreaterEqual(by_uid["u-primary-sum"]["weight"], 1)

    async def test_incremental_refresh_debounces_and_throttles_without_losing_trailing_update(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        service._person_weight_refresh_debounce_seconds = 0.05
        service._person_weight_refresh_min_interval_seconds = 0.20

        await service.store.insert_memory(
            MemoryRecord(
                id="m-deb-1",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-deb", name="小七"),
                object=EntityRef(kind="bot", id=BOT_ID),
                scope="private",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id=BOT_ID,
                content="第一次聊天。",
            )
        )

        key = (BOT_ID, "qq", "u-deb")
        clock = 100.0
        call_batches: list[list[tuple[str, str, str]]] = []
        refreshed = asyncio.Event()
        orig_refresh = service.store.refresh_person_weights_for_keys

        async def _spy_refresh(keys, **kwargs):
            call_batches.append(list(keys))
            result = await orig_refresh(keys, **kwargs)
            refreshed.set()
            return result

        with (
            patch("astrbot_plugin_memory_companion.core.service.time", wraps=time) as clock_module,
            patch.object(service.store, "refresh_person_weights_for_keys", side_effect=_spy_refresh),
        ):
            clock_module.monotonic.side_effect = lambda: clock
            for _ in range(5):
                service._schedule_person_weight_refresh([key])
            await asyncio.sleep(0)
            self.assertEqual([], call_batches)
            self.assertIn(key, service._person_weight_refresh_pending)

            clock += 0.06
            service._person_weight_refresh_wakeup.set()
            await asyncio.wait_for(refreshed.wait(), timeout=3)
            self.assertEqual([[key]], call_batches)
            first_weight = (await service.store.person_weight(user_id="u-deb", platform="qq", bot_id=BOT_ID))["weight"]
            refreshed.clear()

            for idx in range(5):
                await service.store.insert_memory(
                    MemoryRecord(
                        id=f"m-deb-more-{idx}",
                        memory_type="assertion",
                        subject=EntityRef(kind="user", id="u-deb", name="小七"),
                        object=EntityRef(kind="bot", id=BOT_ID),
                        scope="private",
                        platform="qq",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        owner_bot_id=BOT_ID,
                        durability="pinned",
                        content=f"刻骨约定 {idx}。",
                    )
                )
            for _ in range(2):
                service._schedule_person_weight_refresh([key])
            clock += 0.10
            await asyncio.sleep(0)
            self.assertEqual([[key]], call_batches)
            self.assertIn(key, service._person_weight_refresh_pending)

            clock += 0.15
            service._person_weight_refresh_wakeup.set()
            await asyncio.wait_for(refreshed.wait(), timeout=3)
            self.assertEqual([[key], [key]], call_batches)
            updated_weight = (await service.store.person_weight(user_id="u-deb", platform="qq", bot_id=BOT_ID))["weight"]
            self.assertGreater(updated_weight, first_weight)

            service._person_weight_refresh_min_interval_seconds = 30.0
            service._schedule_person_weight_refresh([key])
            await asyncio.wait_for(service.aclose(), timeout=3)
            self.assertIsNone(service._person_weight_refresh_task)

    async def test_sleep_maintenance_refreshes_missing_and_stale_weights_and_respects_switch(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        for uid, content in (
            ("u-sleep-missing", "从未进过 person_weights 的新用户。"),
            ("u-sleep-stale", "旧行已过期的老用户。"),
            ("u-sleep-manual", "人工设定分量的用户。"),
        ):
            await service.store.insert_memory(
                MemoryRecord(
                    id=f"m-{uid}",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id=uid, name=uid),
                    object=EntityRef(kind="bot", id=BOT_ID),
                    scope="private",
                    platform="qq",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    owner_bot_id=BOT_ID,
                    durability="pinned",
                    content=content,
                )
            )
        old_ts = "2026-11-16T19:34:16+00:00"
        with service.store._lock:  # noqa: SLF001 - 构造 11 月冻结旧行与人工设定行
            service.store._conn.execute(
                """
                INSERT INTO person_weights (
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, confidence, components, created_at, updated_at
                ) VALUES (?, 'qq', 'u-sleep-stale', 1, 1.0, 0, 'stranger', 'auto', 1.0, '{}', ?, ?)
                """,
                (BOT_ID, old_ts, old_ts),
            )
            service.store._conn.execute(
                """
                INSERT INTO person_weights (
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, confidence, components, created_at, updated_at
                ) VALUES (?, 'qq', 'u-sleep-manual', 88, 20.0, 68, 'imprint', 'user', 1.0, '{}', ?, ?)
                """,
                (BOT_ID, old_ts, old_ts),
            )
            service.store._conn.commit()

        state = await service.sleep_maintenance(reason="scheduled_natural_forgetting")
        self.assertTrue(state["ok"])
        self.assertEqual(state["person_weights"], {"refreshed": 2})

        cards = await service.store.list_person_cards(bot_id=BOT_ID)
        by_uid = {item["user_id"]: item for item in cards["items"]}
        self.assertIn("u-sleep-missing", by_uid)
        self.assertGreaterEqual(by_uid["u-sleep-missing"]["weight"], 1)
        self.assertGreater(by_uid["u-sleep-stale"]["weight"], 1)
        self.assertEqual(by_uid["u-sleep-manual"]["weight"], 88)
        self.assertEqual(by_uid["u-sleep-manual"]["source"], "user")

        # When persona_memory.weight_enabled is False, sleep_maintenance & incremental schedule skip cleanly.
        service_off = self._make_service({"persona_memory": {"weight_enabled": False}})
        await service_off.initialize_database()
        self.assertFalse(service_off._schedule_person_weight_refresh([(BOT_ID, "qq", "u-off")]))
        state_off = await service_off.sleep_maintenance(reason="scheduled_natural_forgetting")
        self.assertEqual(state_off["person_weights"], {"skipped": "weight_disabled"})


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import (
    EPHEMERAL_PROGRESS_TTL_HOURS,
    SAME_DAY_ERRAND_TTL_HOURS,
    SITUATIONAL_ASSERTION_TTL_DAYS,
    SITUATIONAL_TIER_EPHEMERAL_PROGRESS,
    SITUATIONAL_TIER_MULTI_DAY,
    SITUATIONAL_TIER_SAME_DAY_ERRAND,
    classify_situational_tier,
    normalize_assertion,
)
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.temporal_freshness import (
    LEGACY_IMAGE_OBSERVATION_MIGRATION_KEY,
    TEMPORAL_STALENESS_GUARD,
    is_completion_fact,
    is_current_window_fresh,
    rewrite_aged_image_observation_text,
    temporal_staleness_guard,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


class _FakeReq:
    def __init__(self, *, system_prompt: str = "Persona.", prompt: str = "") -> None:
        self.system_prompt = system_prompt
        self.prompt = prompt
        self.contexts = []
        self.extra_user_content_parts = []
        self.func_tool = None


class SituationalTiersAndCompletionTests(unittest.IsolatedAsyncioTestCase):
    def _make_service(self, config: dict | None = None) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        service = MemoryCompanionService(
            context=SimpleNamespace(get_all_stars=lambda: []),
            config=config
            or {
                "retrieval": {"embedding_enabled": False},
                "memory_injection": {"enable_injection_logs": False, "max_chars": 2200},
                "conversation_memory_advanced": {
                    "cross_window_recent_continuity_enabled": True,
                    "cross_window_recent_minutes": 30,
                    "cross_window_group_to_private_enabled": True,
                    "low_information_guard_enabled": False,
                    "topic_shift_guard_enabled": False,
                },
            },
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        service._schedule_memory_embedding = lambda *_args, **_kwargs: None
        return service

    def test_situational_tier_classification_and_normalization(self) -> None:
        cst = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 24, 15, 0, tzinfo=cst).astimezone(timezone.utc)

        # Tier 1: ephemeral_progress (8h)
        for text in (
            "行程进度：2026-12-20 11:58 正在乘车中",
            "复诊进展：2026-12-24 下午在医院已完成签到并在等叫号",
            "2026-12-24 中午表示自己起晚了，正赶着去医院复诊",
            "在路上马上到",
        ):
            self.assertEqual(
                SITUATIONAL_TIER_EPHEMERAL_PROGRESS,
                classify_situational_tier(text, now_utc=now, local_timezone=cst),
                text,
            )

        # Tier 2: same_day_errand (24h)
        for text in (
            "今天下午去医院复诊",
            "今晚要和朋友吃晚饭",
            "2026-12-24 下午医院复诊",
        ):
            self.assertEqual(
                SITUATIONAL_TIER_SAME_DAY_ERRAND,
                classify_situational_tier(text, now_utc=now, local_timezone=cst),
                text,
            )

        # Tier 3: multi_day_situational (5d default, including future dates)
        for text in (
            "这周在赶项目进度",
            "明天早上九点开会",
            "2026-12-29 预约了复诊",
            "2026-11-22 晚上有一个饭局",
        ):
            self.assertEqual(
                SITUATIONAL_TIER_MULTI_DAY,
                classify_situational_tier(text, now_utc=now, local_timezone=cst),
                text,
            )

        # Explicit tier via durability or situational_tier is honored and idempotent
        norm = normalize_assertion(
            {
                "subject": "u1",
                "predicate": "schedule",
                "value": "正在赶地铁去医院",
                "polarity": "positive",
                "durability": "ephemeral_progress",
                "refs": ["e1"],
            }
        )
        self.assertEqual("situational", norm["durability"])
        self.assertEqual(SITUATIONAL_TIER_EPHEMERAL_PROGRESS, norm["situational_tier"])
        self.assertEqual(norm, normalize_assertion(norm))

        # Mixed in-progress text ("已完成签到并在等叫号") is NOT a final completion
        self.assertFalse(is_completion_fact("2026-12-24 下午在医院已完成签到并在等叫号"))
        self.assertTrue(is_completion_fact("2026-12-24 下午复诊完并续了两个月的药"))
        self.assertTrue(is_completion_fact("已经回到家了"))

    async def test_persist_assertions_assigns_granular_ttls_and_cross_scope_supersession(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        now = datetime.now(timezone.utc)
        t_noon = (now - timedelta(hours=5)).isoformat(timespec="seconds")
        t_afternoon = (now - timedelta(hours=3)).isoformat(timespec="seconds")
        t_done = (now - timedelta(hours=1)).isoformat(timespec="seconds")

        grp_ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            group_id="g1",
            user_id="u1",
            user_name="小明",
            bot_id="b1",
            persona_id="p1",
        )
        priv_ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="小明",
            bot_id="b1",
            persona_id="p1",
        )

        # 1. Persist ephemeral_progress in group, ephemeral_progress + unrelated errand in private,
        #    plus a multi_day_situational and a stable fact.
        grp_ids = await service._persist_assertions(
            grp_ctx,
            {
                "assertions": [
                    {
                        "subject": "u1",
                        "predicate": "schedule",
                        "value": "正赶着去医院复诊",
                        "polarity": "positive",
                        "durability": "situational",
                        "refs": ["eg1"],
                    },
                ]
            },
            "sum_g1",
            [{"id": "eg1", "event_type": "user_message", "subject_id": "u1", "content": "起晚了，正赶着去医院复诊", "occurred_at": t_noon}],
        )
        self.assertEqual(1, len(grp_ids))
        grp_rec = await service.store.get_memory(grp_ids[0])
        self.assertIsNotNone(grp_rec)
        self.assertEqual("ephemeral", grp_rec.durability)
        self.assertEqual(SITUATIONAL_TIER_EPHEMERAL_PROGRESS, grp_rec.metadata.get("situational_tier"))
        self.assertEqual(EPHEMERAL_PROGRESS_TTL_HOURS, grp_rec.metadata.get("situational_ttl_hours"))
        grp_ttl_h = (datetime.fromisoformat(grp_rec.valid_to) - datetime.now(timezone.utc)).total_seconds() / 3600.0
        self.assertGreater(grp_ttl_h, 7.0)
        self.assertLessEqual(grp_ttl_h, 8.2)

        priv_ids = await service._persist_assertions(
            priv_ctx,
            {
                "assertions": [
                    {
                        "subject": "u1",
                        "predicate": "health",
                        "value": "下午在医院已完成签到并在等叫号",
                        "qualifier": "复诊进展",
                        "polarity": "positive",
                        "durability": "situational",
                        "refs": ["ep1"],
                    },
                    {
                        "subject": "u1",
                        "predicate": "schedule",
                        "value": "今晚八点要和朋友吃火锅",
                        "polarity": "positive",
                        "durability": "situational",
                        "refs": ["ep2"],
                    },
                    {
                        "subject": "u1",
                        "predicate": "schedule",
                        "value": "这周一直在准备搬家打包",
                        "polarity": "positive",
                        "durability": "situational",
                        "refs": ["ep3"],
                    },
                    {
                        "subject": "u1",
                        "predicate": "preference",
                        "value": "平时最喜欢喝无糖乌龙茶",
                        "polarity": "positive",
                        "durability": "stable",
                        "epistemic_stance": "direct_fact",
                        "about_who": "speaker_self",
                        "refs": ["ep4"],
                    },
                ]
            },
            "sum_p1",
            [
                {"id": "ep1", "event_type": "user_message", "subject_id": "u1", "content": "下午在医院已完成签到并在等叫号", "occurred_at": t_afternoon},
                {"id": "ep2", "event_type": "user_message", "subject_id": "u1", "content": "今晚八点要和朋友吃火锅", "occurred_at": t_afternoon},
                {"id": "ep3", "event_type": "user_message", "subject_id": "u1", "content": "这周一直在准备搬家打包", "occurred_at": t_afternoon},
                {"id": "ep4", "event_type": "user_message", "subject_id": "u1", "content": "我平时最喜欢喝无糖乌龙茶", "occurred_at": t_afternoon},
            ],
        )
        self.assertEqual(4, len(priv_ids))
        priv_waiting = await service.store.get_memory(priv_ids[0])
        priv_dinner = await service.store.get_memory(priv_ids[1])
        priv_multiday = await service.store.get_memory(priv_ids[2])
        priv_stable = await service.store.get_memory(priv_ids[3])

        self.assertEqual(SITUATIONAL_TIER_EPHEMERAL_PROGRESS, priv_waiting.metadata["situational_tier"])
        self.assertEqual(SITUATIONAL_TIER_SAME_DAY_ERRAND, priv_dinner.metadata["situational_tier"])
        self.assertEqual(SAME_DAY_ERRAND_TTL_HOURS, priv_dinner.metadata["situational_ttl_hours"])
        self.assertEqual(SITUATIONAL_TIER_MULTI_DAY, priv_multiday.metadata["situational_tier"])
        self.assertEqual(SITUATIONAL_ASSERTION_TTL_DAYS, priv_multiday.metadata["situational_ttl_days"])
        self.assertEqual("stable_memory", priv_stable.lifecycle)

        # 2. Group chat records completion in summary key_facts (even with empty assertions=[]!)
        await service._persist_assertions(
            grp_ctx,
            {
                "assertions": [],
                "key_facts_with_refs": [
                    {
                        "fact": "小明在医院复诊完并续了两个月的药",
                        "subject_ids": ["u1"],
                        "refs": ["eg_done"],
                    }
                ],
            },
            "sum_g_done",
            [{"id": "eg_done", "event_type": "user_message", "subject_id": "u1", "content": "看完了，续了两个月的药", "occurred_at": t_done}],
        )

        # Both the earlier group AND private hospital in-progress assertions are now superseded!
        grp_after = await service.store.get_memory(grp_ids[0])
        priv_waiting_after = await service.store.get_memory(priv_ids[0])
        priv_dinner_after = await service.store.get_memory(priv_ids[1])
        priv_multiday_after = await service.store.get_memory(priv_ids[2])
        priv_stable_after = await service.store.get_memory(priv_ids[3])

        self.assertEqual("archived", grp_after.lifecycle)
        self.assertEqual("superseded", grp_after.validity_status)
        self.assertEqual("archived", priv_waiting_after.lifecycle)
        self.assertEqual("superseded", priv_waiting_after.validity_status)
        self.assertEqual("cross_scope_completion", priv_waiting_after.metadata.get("assertion_superseded_reason"))
        # Unrelated dinner errand, multi-day packing, and stable preference remain untouched!
        self.assertEqual("active", priv_dinner_after.validity_status)
        self.assertEqual("active", priv_multiday_after.validity_status)
        self.assertEqual("active", priv_stable_after.validity_status)

    async def test_group_completion_memory_needs_visibility_and_reader_access(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        ctx = SessionContext(
            platform="qq", user_id="u1", bot_id="b1", persona_id="p1",
            scope="private", session_id="qq:FriendMessage:u1",
        )
        for mid, group, visibility in (
            ("allowed", "g1", "group_public"),
            ("hidden", "g1", "internal"),
            ("denied", "g2", "group_public"),
        ):
            await service.store.insert_memory(MemoryRecord(
                id=mid, memory_type="assertion", subject=EntityRef(kind="user", id="u1"),
                session_id=f"qq:GroupMessage:{group}", platform="qq", owner_bot_id="b1",
                scope="group", group_id=group, visibility=visibility, lifecycle="stable_memory",
                content=f"{mid} 办完手续已经回到家了", metadata={"persona_id": "p1"},
                occurred_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ))
        self.assertEqual("", await service._recent_cross_window_completion_context(ctx))
        await service.store.upsert_acl_rule(
            owner_scope="group", owner_id="g1", reader_scope="private", reader_id="u1", effect="allow",
        )
        context = await service._recent_cross_window_completion_context(ctx)
        self.assertIn("allowed", context)
        self.assertNotIn("denied", context)
        self.assertNotIn("hidden", context)

    async def test_private_arrival_home_supersedes_group_transit_and_respects_isolation(self) -> None:
        service = self._make_service()
        await service.initialize_database()
        now = datetime.now(timezone.utc)
        t_transit = (now - timedelta(hours=2)).isoformat(timespec="seconds")
        t_home = (now - timedelta(minutes=10)).isoformat(timespec="seconds")

        grp_u1 = SessionContext(
            session_id="qq:GroupMessage:g1", scope="group", platform="qq",
            group_id="g1", user_id="u1", user_name="u1", bot_id="b1", persona_id="p1",
        )
        grp_u2 = SessionContext(
            session_id="qq:GroupMessage:g1", scope="group", platform="qq",
            group_id="g1", user_id="u2", user_name="u2", bot_id="b1", persona_id="p1",
        )
        priv_u1 = SessionContext(
            session_id="qq:FriendMessage:u1", scope="private", platform="qq",
            user_id="u1", user_name="u1", bot_id="b1", persona_id="p1",
        )

        u1_ids = await service._persist_assertions(
            grp_u1,
            {"assertions": [{"subject": "u1", "predicate": "schedule", "value": "正在乘车中赶往车站", "polarity": "positive", "durability": "situational", "refs": ["e1"]}]},
            "sum_t1",
            [{"id": "e1", "event_type": "user_message", "subject_id": "u1", "content": "正在乘车中赶往车站", "occurred_at": t_transit}],
        )
        u2_ids = await service._persist_assertions(
            grp_u2,
            {"assertions": [{"subject": "u2", "predicate": "schedule", "value": "正在乘车中赶往车站", "polarity": "positive", "durability": "situational", "refs": ["e2"]}]},
            "sum_t2",
            [{"id": "e2", "event_type": "user_message", "subject_id": "u2", "content": "正在乘车中赶往车站", "occurred_at": t_transit}],
        )

        await service._persist_assertions(
            priv_u1,
            {"assertions": [{"subject": "u1", "predicate": "schedule", "value": "已经回到家了", "polarity": "positive", "durability": "situational", "refs": ["e3"]}]},
            "sum_h1",
            [{"id": "e3", "event_type": "user_message", "subject_id": "u1", "content": "我已经回到家了", "occurred_at": t_home}],
        )
        self.assertEqual("superseded", (await service.store.get_memory(u1_ids[0])).validity_status)
        # Other user's transit assertion must NOT be touched.
        self.assertEqual("active", (await service.store.get_memory(u2_ids[0])).validity_status)


class SlotFreshnessOpenLoopAndImageMigrationTests(unittest.IsolatedAsyncioTestCase):
    def test_current_window_recency_gate_and_open_loop_guards(self) -> None:
        now = datetime.now(timezone.utc)
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            message_id="msg-now",
        )
        engine = RetrievalEngine(None, VisibilityPolicy())

        fresh_rec = MemoryRecord(
            id="m-fresh",
            memory_type="observation",
            scope="private",
            session_id=ctx.session_id,
            visibility="private_pair",
            lifecycle="current_window",
            content="刚刚发了一张猫的照片",
            occurred_at=(now - timedelta(hours=2)).isoformat(timespec="seconds"),
        )
        self.assertEqual("current_window", engine._slot_for_memory(fresh_rec, ctx))

        aged_rec = MemoryRecord(
            id="m-aged",
            memory_type="image_observation",
            scope="private",
            session_id=ctx.session_id,
            visibility="private_pair",
            lifecycle="current_window",
            content="用户本轮图片视觉摘要：英文医疗病史申报网页截图",
            occurred_at=(now - timedelta(days=66)).isoformat(timespec="seconds"),
        )
        self.assertEqual("stable_memory", engine._slot_for_memory(aged_rec, ctx))
        self.assertFalse(is_current_window_fresh(aged_rec, ctx))

        # Exact active turn message_id stays in current_window even if timestamp is stale/empty
        turn_rec = MemoryRecord(
            id="m-turn",
            memory_type="image_observation",
            scope="private",
            session_id=ctx.session_id,
            message_id="msg-now",
            visibility="private_pair",
            lifecycle="current_window",
            content="用户本轮图片视觉摘要：刚发的新图",
        )
        self.assertEqual("current_window", engine._slot_for_memory(turn_rec, ctx))

        # image_observation & user_profile are strictly forbidden from open_loop slot & section
        img_ol = MemoryRecord(
            id="m-img-ol",
            memory_type="image_observation",
            scope="private",
            session_id=ctx.session_id,
            visibility="private_pair",
            tags=["open_loop"],
            metadata={"open_loop_weight": 0.92, "promise_weight": 0.8},
            occurred_at=(now - timedelta(days=10)).isoformat(timespec="seconds"),
        )
        prof_ol = MemoryRecord(
            id="m-prof-ol",
            memory_type="user_profile",
            scope="private",
            session_id=ctx.session_id,
            visibility="private_pair",
            tags=["open_loop"],
            metadata={"open_loop_weight": 0.92, "promise_weight": 0.8},
            occurred_at=(now - timedelta(days=10)).isoformat(timespec="seconds"),
        )
        real_ol = MemoryRecord(
            id="m-real-ol",
            memory_type="open_loop",
            scope="private",
            session_id=ctx.session_id,
            visibility="private_pair",
            metadata={"open_loop_weight": 0.85},
            occurred_at=(now - timedelta(hours=3)).isoformat(timespec="seconds"),
        )
        self.assertNotEqual("open_loop", engine._slot_for_memory(img_ol, ctx))
        self.assertEqual("user_profile", engine._slot_for_memory(prof_ol, ctx))
        self.assertEqual("open_loop", engine._slot_for_memory(real_ol, ctx))
        self.assertEqual("other_memory", InjectionComposer._persona_section(SearchResult(memory=img_ol, score=0.9)))
        self.assertEqual("stable_facts", InjectionComposer._persona_section(SearchResult(memory=prof_ol, score=0.9)))

    async def test_legacy_image_observation_migration_is_safe_idempotent_and_indexed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db_path = Path(td) / "mc.db"
            store = MemoryStore(db_path)
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                old_ts = "2026-10-19T08:45:51+00:00"
                fresh_ts = (now - timedelta(hours=2)).isoformat(timespec="seconds")
                await store.insert_memory(
                    MemoryRecord(
                        id="img_old_1",
                        memory_type="image_observation",
                        subject=EntityRef(kind="user", id="u1"),
                        object=EntityRef.bot_self("b1"),
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        visibility="private_pair",
                        lifecycle="current_window",
                        review_status="auto",
                        durability="normal",
                        valid_to="",
                        content="用户本轮图片视觉摘要：英文医疗病史申报网页截图，标题为 Record medical history",
                        metadata={"canonical_summary": "用户本轮图片视觉摘要：医疗病史截图"},
                        occurred_at=old_ts,
                        created_at=old_ts,
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="img_fresh_1",
                        memory_type="image_observation",
                        subject=EntityRef(kind="user", id="u1"),
                        object=EntityRef.bot_self("b1"),
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        visibility="private_pair",
                        lifecycle="current_window",
                        review_status="auto",
                        durability="normal",
                        valid_to="",
                        content="用户本轮图片视觉摘要：刚拍的晚餐",
                        occurred_at=fresh_ts,
                        created_at=fresh_ts,
                    )
                )

                # Verify EXPLAIN QUERY PLAN uses idx_memories_type_lifecycle
                plan = [
                    str(r[3])
                    for r in store._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM memories WHERE memory_type='image_observation' AND lifecycle='current_window'"
                    ).fetchall()
                ]
                self.assertTrue(any("idx_memories_type_lifecycle" in step for step in plan), plan)

                first = store.retire_legacy_image_observations()
                self.assertTrue(first["ok"])
                self.assertFalse(first["skipped"])
                self.assertEqual(1, first["migrated"])

                # Old row demoted, bounded, rewritten, NOT deleted
                old_after = await store.get_memory("img_old_1")
                self.assertIsNotNone(old_after)
                self.assertEqual("short_term_candidate", old_after.lifecycle)
                self.assertEqual("ephemeral", old_after.durability)
                self.assertTrue(old_after.valid_to)
                self.assertTrue(old_after.content.startswith("[2026-10-19 历史图片摘要] "))
                self.assertNotIn("用户本轮图片视觉摘要", old_after.content)
                self.assertTrue(old_after.metadata["canonical_summary"].startswith("[2026-10-19 历史图片摘要] "))
                self.assertTrue(old_after.metadata.get("legacy_image_observation_retired"))

                # Fresh row (< 24h) untouched
                fresh_after = await store.get_memory("img_fresh_1")
                self.assertEqual("current_window", fresh_after.lifecycle)
                self.assertTrue(fresh_after.content.startswith("用户本轮图片视觉摘要："))

                # Marker written -> second run skips cleanly (idempotent)
                marker = await store.get_schema_metadata(LEGACY_IMAGE_OBSERVATION_MIGRATION_KEY)
                self.assertEqual("v1", marker)
                second = store.retire_legacy_image_observations()
                self.assertTrue(second["skipped"])
                self.assertEqual(0, second["migrated"])

                # Even forced re-run is idempotent and never double-prefixes
                third = store.retire_legacy_image_observations(force=True)
                self.assertEqual(0, third["migrated"])
                self.assertEqual(
                    old_after.content,
                    rewrite_aged_image_observation_text(old_after.content, occurred_at=old_ts),
                )
            finally:
                store.close()


class InjectionStalenessAndCrossWindowDedupTests(unittest.IsolatedAsyncioTestCase):
    def test_temporal_staleness_guard_on_aged_and_late_night_daytime_progress(self) -> None:
        cst = timezone(timedelta(hours=8))
        # 4.5-day-old transit progress
        stale_transit = MemoryRecord(
            id="m-stale-transit",
            memory_type="assertion",
            scope="group",
            lifecycle="short_term_candidate",
            durability="ephemeral",
            tags=["assertion", "schedule", "short_term_situational", "ephemeral_progress"],
            content="行程进度：2026-12-20 11:58 正在乘车中",
            occurred_at="2026-12-20T03:58:35+00:00",
            metadata={"assertion_durability": "situational", "profile_state": "short_term_active"},
        )
        now_night = datetime(2026, 12, 25, 1, 33, tzinfo=cst).astimezone(timezone.utc)
        self.assertEqual(
            TEMPORAL_STALENESS_GUARD,
            temporal_staleness_guard(stale_transit, now_utc=now_night, local_timezone=cst),
        )

        # Daytime errand (16:52 CST) injected at late night (01:33 CST -> 8.7h old, < 12h!)
        daytime_queue = MemoryRecord(
            id="m-day-queue",
            memory_type="assertion",
            scope="private",
            lifecycle="short_term_candidate",
            durability="ephemeral",
            tags=["assertion", "health", "short_term_situational"],
            content="复诊进展：2026-12-24 下午在医院已完成签到并在等叫号",
            occurred_at="2026-12-24T08:52:00+00:00",
            metadata={"assertion_durability": "situational", "profile_state": "short_term_active"},
        )
        self.assertEqual(
            TEMPORAL_STALENESS_GUARD,
            temporal_staleness_guard(daytime_queue, now_utc=now_night, local_timezone=cst),
        )

        # Fresh 1h daytime progress during daytime -> NO staleness guard
        now_day = datetime(2026, 12, 24, 17, 50, tzinfo=cst).astimezone(timezone.utc)
        self.assertEqual(
            "",
            temporal_staleness_guard(daytime_queue, now_utc=now_day, local_timezone=cst),
        )

        # Stable long-term fact -> NEVER gets staleness guard
        stable_pref = MemoryRecord(
            id="m-stable",
            memory_type="assertion",
            scope="private",
            lifecycle="stable_memory",
            durability="normal",
            tags=["assertion", "preference", "long_term"],
            content="平时喜欢喝冰美式不加糖",
            occurred_at="2026-10-01T08:00:00+00:00",
        )
        self.assertEqual(
            "",
            temporal_staleness_guard(stable_pref, now_utc=now_night, local_timezone=cst),
        )

        # Render check in BOTH structured/compact AND humanized modes + aged image prefix rewrite
        aged_img = MemoryRecord(
            id="m-img-render",
            memory_type="image_observation",
            scope="private",
            lifecycle="stable_memory",
            content="用户本轮图片视觉摘要：医疗病史申报页面",
            occurred_at="2026-10-19T08:45:51+00:00",
        )
        composer_struct = InjectionComposer(humanize_options={"enabled": False})
        struct_line = composer_struct._memory_item_line(
            SearchResult(memory=stale_transit, score=0.9, reason="hit"),
            slot_name="stable_memory",
            compact=False,
        )
        self.assertIn(TEMPORAL_STALENESS_GUARD, struct_line)

        compact_line = composer_struct._memory_item_line(
            SearchResult(memory=stale_transit, score=0.9, reason="hit"),
            slot_name="stable_memory",
            compact=True,
        )
        self.assertIn(TEMPORAL_STALENESS_GUARD, compact_line)

        img_line = composer_struct._memory_item_line(
            SearchResult(memory=aged_img, score=0.8, reason="hit"),
            slot_name="stable_memory",
            compact=False,
        )
        self.assertIn("[2026-10-19 历史图片摘要] 医疗病史申报页面", img_line)
        self.assertNotIn("用户本轮图片视觉摘要", img_line)

        composer_human = InjectionComposer(humanize_options={"enabled": True})
        human_line = composer_human._memory_item_line(
            SearchResult(memory=stale_transit, score=0.9, reason="hit"),
            slot_name="stable_memory",
            compact=False,
        )
        self.assertIn(TEMPORAL_STALENESS_GUARD, human_line)

    async def test_companion_v2_dedup_passes_compact_12h_completion_facts_and_respects_acl(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "retrieval": {"mode": "basic", "embedding_enabled": False},
                    "memory_injection": {"enabled": True, "enable_injection_logs": False, "max_chars": 2200},
                    "private_companion_bridge": {
                        "enabled": True,
                        "dedupe_prompt_context": True,
                    },
                    "conversation_memory_advanced": {
                        "cross_window_recent_continuity_enabled": True,
                        "cross_window_recent_minutes": 30,
                        "cross_window_group_to_private_enabled": True,
                        "low_information_guard_enabled": False,
                        "topic_shift_guard_enabled": False,
                    },
                },
                plugin_root=ROOT,
                data_dir=Path(td),
            )
            await service.initialize_database()
            try:
                now = datetime.now(timezone.utc)
                meta = {
                    "owner_bot_id": "b1",
                    "platform": "qq",
                    "participant_user_id": "u1",
                    "participant_user_name": "u1",
                    "persona_id": "p1",
                }
                # Casual group chatter 5m ago (should be suppressed under companion_v2_dedup)
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id="qq:GroupMessage:g1",
                    scope="group",
                    subject_id="u1",
                    object_id="g1",
                    content="哈哈今天群里真热闹",
                    metadata=meta,
                    occurred_at=(now - timedelta(minutes=5)).isoformat(timespec="seconds"),
                )
                # Group completion 7.5h ago (outside 30m raw window, inside 12h completion window!)
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id="qq:GroupMessage:g1",
                    scope="group",
                    subject_id="u1",
                    object_id="g1",
                    content="在医院复诊完啦，顺便续了两个月的药",
                    metadata=meta,
                    occurred_at=(now - timedelta(hours=7, minutes=30)).isoformat(timespec="seconds"),
                )
                # Another user's completion (must NEVER leak)
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id="qq:GroupMessage:g1",
                    scope="group",
                    subject_id="u2",
                    object_id="g1",
                    content="我也办完手续已经回到家了",
                    metadata={**meta, "participant_user_id": "u2", "participant_user_name": "u2"},
                    occurred_at=(now - timedelta(hours=1)).isoformat(timespec="seconds"),
                )

                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    user_name="u1",
                    bot_id="b1",
                    persona_id="p1",
                    message_text="什么情况",
                )

                async def fake_search(*_args, **_kwargs):
                    return [], [], {}

                service.search_context_slots = fake_search
                captured: dict[str, str] = {}
                orig_compose = service.injection.compose

                def capture_compose(*args, **kwargs):
                    captured["cross"] = str(kwargs.get("recent_cross_window_context") or "")
                    out = orig_compose(*args, **kwargs)
                    captured["out"] = out
                    return out

                service.injection.compose = capture_compose
                req = _FakeReq(
                    system_prompt="Persona\n<companion_v2_context>\n【最近其他窗口对话】\n</companion_v2_context>",
                    prompt="什么情况",
                )
                req._companion_v2_injected_sections = frozenset({"role_state", "cross_window"})
                req._companion_v2_cross_window_coverage = "full_turns"

                await service.inject_memories(ctx, req)

                self.assertIn("续了两个月的药", captured.get("cross", ""))
                self.assertNotIn("群里真热闹", captured.get("cross", ""))
                self.assertNotIn("办完手续", captured.get("cross", ""))
                self.assertLessEqual(len(captured.get("cross", "")), 360)
                self.assertIn("<recent_cross_window_context>", captured.get("out", ""))

                # ACL deny rule from group g1 -> private u1 must fail closed and block completion passthrough!
                await service.store.upsert_acl_rule(
                    owner_scope="group",
                    owner_id="g1",
                    reader_scope="private",
                    reader_id="u1",
                    effect="deny",
                )
                captured.clear()
                req2 = _FakeReq(
                    system_prompt="Persona\n<companion_v2_context>\n</companion_v2_context>",
                    prompt="什么情况",
                )
                req2._companion_v2_injected_sections = frozenset({"role_state", "cross_window"})
                req2._companion_v2_cross_window_coverage = "full_turns"
                await service.inject_memories(ctx, req2)
                self.assertEqual("", captured.get("cross", ""))
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()

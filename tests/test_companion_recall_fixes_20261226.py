from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.portrait_service import PortraitService
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _policy() -> VisibilityPolicy:
    return VisibilityPolicy(
        allow_self_timeline_everywhere=True,
        allow_group_public_in_private=False,
        hide_pending_review=True,
        include_raw_events=False,
        enable_acl_rules=False,
    )


def _engine(store: MemoryStore) -> RetrievalEngine:
    return RetrievalEngine(
        store,
        _policy(),
        retrieval_mode="basic",
        embedding_enabled=False,
        knowledge_graph_enabled=False,
    )


def _group_ctx(user_id: str = "u1") -> SessionContext:
    return SessionContext(
        session_id="qq:GroupMessage:g1",
        scope="group",
        platform="qq",
        group_id="g1",
        user_id=user_id,
        bot_id="b1",
        message_text="嗯",
    )


def _record(**overrides) -> MemoryRecord:
    data = dict(
        id="mem-1",
        memory_type="conversation_summary",
        subject=EntityRef(kind="bot", id="b1", name="Bot"),
        object=EntityRef(kind="group", id="g1", name="群"),
        scope="group",
        group_id="g1",
        session_id="qq:GroupMessage:g1",
        platform="qq",
        visibility="group_public",
        lifecycle="stable_memory",
        review_status="auto",
        validity_status="active",
        owner_bot_id="b1",
        content="群里最近在聊旅行，大家想去大理。",
        importance=0.8,
        confidence=0.8,
    )
    data.update(overrides)
    return MemoryRecord(**data)


class _StoreCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(Path(self._tmp.name) / "test.db")
        self.store.initialize()
        self.addCleanup(self.store.close)


class GroupRecallFloorTests(_StoreCase):
    async def test_group_summary_gets_a_slot_without_query_terms(self) -> None:
        await self.store.insert_memory(_record())
        engine = _engine(self.store)
        results, _blocked, slots = await engine.search_by_slots(
            "嗯",
            _group_ctx(),
            slot_limits={"conversation_summary": 1, "user_profile": 1, "stable_memory": 1},
            total_limit=3,
        )
        self.assertTrue(results)
        self.assertEqual(1, len(slots.get("conversation_summary", [])))

    async def test_group_current_speaker_profile_gets_a_slot_without_query_terms(self) -> None:
        await self.store.insert_memory(
            _record(
                id="profile-1",
                memory_type="user_profile",
                subject=EntityRef(kind="user", id="u1", name="阿灰"),
                object=EntityRef(kind="bot", id="b1", name="Bot"),
                content="阿灰喜欢喝无糖乌龙。",
                metadata={"profile_dimension": "preference", "profile_state": "active"},
            )
        )
        engine = _engine(self.store)
        results, _blocked, slots = await engine.search_by_slots(
            "嗯",
            _group_ctx("u1"),
            slot_limits={"conversation_summary": 1, "user_profile": 1, "stable_memory": 1},
            total_limit=3,
        )
        self.assertTrue(results)
        self.assertEqual(1, len(slots.get("user_profile", [])))

    async def test_group_shareable_private_birthday_is_visible_and_slotted(self) -> None:
        await self.store.insert_memory(
            _record(
                id="birthday-1",
                memory_type="assertion",
                scope="private",
                group_id="",
                session_id="qq:FriendMessage:u1",
                visibility="shareable",
                subject=EntityRef(kind="user", id="u1", name="阿灰"),
                content="农历九月十八",
                metadata={
                    "profile_dimension": "birthday",
                    "profile_state": "active",
                    "assertion_cross_scene": True,
                },
            )
        )
        engine = _engine(self.store)
        results, _blocked, slots = await engine.search_by_slots(
            "嗯",
            _group_ctx("u1"),
            slot_limits={"conversation_summary": 1, "user_profile": 1, "stable_memory": 1},
            total_limit=3,
        )
        self.assertTrue(results)
        self.assertEqual(1, len(slots.get("user_profile", [])))
        self.assertEqual("birthday-1", slots["user_profile"][0].memory.id)


class PrivateAssertionVisibilityTests(_StoreCase):
    async def test_cross_scene_classification_does_not_grant_visibility(self) -> None:
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"embedding_enabled": False}, "source_semantic": {"enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(self._tmp.name),
        )
        self.addCleanup(service.close)
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            message_text="我生日是农历九月十八",
        )
        record = service._assertion_record(
            ctx,
            {
                "dimension": "birthday",
                "value": "农历九月十八",
                "qualifier": "",
                "polarity": "positive",
                "normalized_value": "农历九月十八",
                "durability": "stable",
                "refs": ["e1"],
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "sensitivity": "low",
                "cross_scene_safe": True,
            },
            summary_memory_id="sum-1",
            evidence=["我生日是农历九月十八"],
            promotable=True,
        )
        self.assertEqual("private_pair", record.visibility)
        self.assertTrue(record.metadata.get("assertion_cross_scene"))

    async def test_recall_repair_preserves_private_birthday(self) -> None:
        await self.store.insert_memory(
            _record(
                id="birthday-assertion",
                memory_type="assertion",
                scope="private",
                group_id="",
                session_id="qq:FriendMessage:u1",
                visibility="private_pair",
                subject=EntityRef(kind="user", id="u1", name="阿灰"),
                content="农历九月十八",
                sensitivity="internal",
                metadata={
                    "profile_dimension": "birthday",
                    "profile_state": "active",
                    "assertion_cross_scene": False,
                },
            )
        )
        from types import SimpleNamespace

        await MemoryCompanionService._background_recall_repair(SimpleNamespace(store=self.store))
        row = self.store._conn.execute(
            "SELECT visibility, metadata FROM memories WHERE id=?", ("birthday-assertion",)
        ).fetchone()
        self.assertEqual("private_pair", row["visibility"])
        self.assertIn('"assertion_cross_scene":false', row["metadata"])


class PendingReleaseTests(_StoreCase):
    async def test_only_cleanup_warning_summaries_are_released(self) -> None:
        safe = _record(
            id="pending-safe",
            lifecycle="short_term_candidate",
            review_status="pending",
            content="群里讨论了周末去爬山的事。",
            metadata={
                "quality_warnings": ["部分关键事实没有有效引用或不受原文支持，已从本批事实中剔除"],
            },
        )
        unsafe = _record(
            id="pending-unsafe",
            lifecycle="short_term_candidate",
            review_status="pending",
            content="群里讨论了晚上吃什么。",
            metadata={"quality_warnings": ["摘要正文与所引用消息缺乏对应"]},
        )
        weak_body = _record(
            id="pending-weak-body", lifecycle="short_term_candidate", review_status="pending",
            content="仍需审核的正文。",
            metadata={"quality_warnings": ["摘要正文与本批原文的词面对应较弱，已保留本批"]},
        )
        await self.store.insert_memory(safe)
        await self.store.insert_memory(unsafe)
        await self.store.insert_memory(weak_body)
        self.assertEqual(1, await self.store.auto_release_pending_summaries())
        rows = {
            row["id"]: row
            for row in self.store._conn.execute(
                "SELECT id, review_status, lifecycle FROM memories"
            ).fetchall()
        }
        self.assertEqual("auto", rows["pending-safe"]["review_status"])
        self.assertEqual("stable_memory", rows["pending-safe"]["lifecycle"])
        self.assertEqual("pending", rows["pending-weak-body"]["review_status"])
        self.assertEqual("pending", rows["pending-unsafe"]["review_status"])
        self.assertEqual("short_term_candidate", rows["pending-unsafe"]["lifecycle"])


class GroupPortraitTests(_StoreCase):
    async def test_group_scope_builds_a_portrait_dto_without_private_profile(self) -> None:
        service = PortraitService(self.store, {})
        dto = await service._self_built_profile_dto(
            _group_ctx("u1"), legacy_scope="group:qq:g1"
        )
        self.assertIsNotNone(dto)
        self.assertIn("group:qq:g1", dto["dto"]["bridge_status"]["namespace"])


if __name__ == "__main__":
    unittest.main()

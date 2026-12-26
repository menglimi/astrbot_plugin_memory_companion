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
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _policy(*, allow_group_public_in_private: bool = False) -> VisibilityPolicy:
    return VisibilityPolicy(
        allow_self_timeline_everywhere=True,
        allow_group_public_in_private=allow_group_public_in_private,
        hide_pending_review=True,
        include_raw_events=False,
        enable_acl_rules=False,
    )


def _engine(
    store: MemoryStore,
    *,
    allow_group_public_in_private: bool = False,
) -> RetrievalEngine:
    return RetrievalEngine(
        store,
        _policy(allow_group_public_in_private=allow_group_public_in_private),
        retrieval_mode="basic",
        embedding_enabled=False,
        knowledge_graph_enabled=False,
    )


def _private_ctx(user_id: str = "u1", message_text: str = "我今天想喝无糖拿铁") -> SessionContext:
    return SessionContext(
        session_id=f"qq:FriendMessage:{user_id}",
        scope="private",
        platform="qq",
        user_id=user_id,
        bot_id="b1",
        message_text=message_text,
    )


def _group_ctx(user_id: str = "u1") -> SessionContext:
    return SessionContext(
        session_id="qq:GroupMessage:g1",
        scope="group",
        platform="qq",
        group_id="g1",
        user_id=user_id,
        bot_id="b1",
        message_text="无糖拿铁",
    )


def _record(**overrides) -> MemoryRecord:
    data = dict(
        id="other-public",
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id="u2", name="小明"),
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
        content="小明说他最近喜欢喝无糖拿铁。",
        metadata={"associations": [{"cue": "无糖拿铁", "content": "小明喜欢无糖拿铁"}]},
        importance=0.8,
        confidence=0.8,
    )
    data.update(overrides)
    return MemoryRecord(**data)


class PrivateMemoryAssociationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(Path(self._tmp.name) / "test.db")
        self.store.initialize()
        self.addCleanup(self.store.close)

    async def test_private_chat_gets_other_person_public_association(self) -> None:
        await self.store.insert_memory(_record())
        await self.store.insert_memory(
            _record(
                id="other-private",
                memory_type="user_profile",
                scope="private",
                group_id="",
                session_id="qq:FriendMessage:u2",
                visibility="private_pair",
                content="小明私聊里说他也喜欢无糖拿铁。",
            )
        )
        await self.store.insert_memory(
            _record(
                id="self-public",
                memory_type="user_profile",
                subject=EntityRef(kind="user", id="u1", name="阿灰"),
                content="阿灰喜欢喝无糖拿铁。",
            )
        )
        engine = _engine(self.store, allow_group_public_in_private=True)
        results, _blocked, slots = await engine.search_by_slots(
            "我今天想喝无糖拿铁",
            _private_ctx(),
            slot_limits={"memory_association": 1, "stable_memory": 2},
            total_limit=3,
        )
        self.assertTrue(results)
        association = slots.get("memory_association", [])
        self.assertEqual(1, len(association))
        item = association[0]
        self.assertEqual("other-public", item.memory.id)
        self.assertIn("另一个人的群公开记忆", item.memory.content)
        self.assertIn("memory_association", item.memory.tags)
        self.assertNotIn("other-private", [entry.memory.id for entry in results])
        self.assertNotIn("self-public", [entry.memory.id for entry in association])

    async def test_private_association_requires_group_public_switch(self) -> None:
        await self.store.insert_memory(_record())
        engine = _engine(self.store)
        results, _blocked, slots = await engine.search_by_slots(
            "无糖拿铁",
            _private_ctx(),
            slot_limits={"memory_association": 1, "stable_memory": 2},
            total_limit=3,
        )
        self.assertEqual([], slots.get("memory_association", []))
        self.assertFalse(any(item.memory.id == "other-public" for item in results))

    async def test_private_association_is_not_added_in_group_scope(self) -> None:
        await self.store.insert_memory(_record())
        engine = _engine(self.store, allow_group_public_in_private=True)
        _results, _blocked, slots = await engine.search_by_slots(
            "无糖拿铁",
            _group_ctx(),
            slot_limits={"memory_association": 1, "stable_memory": 2},
            total_limit=3,
        )
        self.assertEqual([], slots.get("memory_association", []))

    def test_private_slot_limits_and_injection_section_expose_association(self) -> None:
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"embedding_enabled": False}, "source_semantic": {"enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(self._tmp.name),
        )
        self.addCleanup(service.close)
        self.assertEqual(1, service._slot_limits(6, scope="private").get("memory_association"))
        self.assertNotIn("memory_association", service._slot_limits(6, scope="group"))
        sections = service._slot_sections({"memory_association": [object()]})
        self.assertEqual([("memory_association", sections[0][1])], sections)


if __name__ == "__main__":
    unittest.main()

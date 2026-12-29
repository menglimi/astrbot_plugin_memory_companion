from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.memory_revision import memory_ref
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.time_intent import TimeIntent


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


def _own_record() -> MemoryRecord:
    return _record(
        id="mine",
        memory_type="fact",
        scope="private",
        group_id="",
        session_id="qq:FriendMessage:u1",
        subject=EntityRef(kind="user", id="u1"),
        object=EntityRef(kind="bot", id="b1"),
        visibility="private_pair",
        content="我喜欢无糖拿铁，豆奶打泡。",
        metadata={},
        sayability="direct",
    )


class PrivateMemoryAssociationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.service = MemoryCompanionService(
            context=None,
            config={
                "visibility": {"enable_acl_rules": True, "allow_group_public_in_private": True},
                "context_orchestration": {"enabled": True, "query_mode": "current_message"},
                "retrieval": {"mode": "basic", "embedding_enabled": False, "knowledge_graph_enabled": False},
                "source_semantic": {"enabled": False},
                "recall_gate": {"enabled": False},
            },
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(self.service.close)
        await self.service.initialize_database()
        self.store = self.service.store
        self.visibility = self.service.config.raw["visibility"]
        self.visibility["private_memory_association_enabled"] = False
        self.ctx = _private_ctx(message_text="我想喝无糖拿铁")

    async def _participate(self, **overrides) -> None:
        ctx = replace(_group_ctx(), **overrides)
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope=ctx.scope,
            subject_id=ctx.user_id,
            object_id=ctx.group_id,
            content="一起讨论别的话题。",
            metadata=self.service._cross_window_event_metadata(ctx),
        )

    async def _search(self, *, ctx=None, top_k=6, time_intent=None):
        ctx = ctx or self.ctx
        return await self.service.search_context_slots_with_trace(
            ctx.message_text, ctx, top_k=top_k, time_intent=time_intent,
        )

    async def test_opt_in_and_group_switch_preserve_own_public_memory(self):
        await self._participate()
        await self.store.insert_memory(_record())
        await self.store.insert_memory(_record(
            id="self-public", subject=EntityRef(kind="user", id="u1"), content="我常喝无糖拿铁。", metadata={},
        ))
        default = await self._search()
        self.assertNotIn("memory_association", default.path_info["slot_limits"])
        self.assertEqual(["self-public"], [item.memory.id for item in default.results])
        self.visibility["private_memory_association_enabled"] = True
        self.assertIn("memory_association", (await self._search()).slot_map)
        with patch.object(self.store, "has_group_participation", AsyncMock(return_value=False)):
            revoked = await self._search()
        self.assertEqual("hit", revoked.path_info["cache"])
        self.assertEqual(["self-public"], [item.memory.id for item in revoked.results])
        group = await self._search(ctx=_group_ctx())
        self.assertNotIn("memory_association", group.slot_map)
        self.assertIn("other-public", [item.memory.id for item in group.results])
        self.visibility["allow_group_public_in_private"] = False
        self.assertFalse((await self._search()).results)

    async def test_private_injection_keeps_original_refs_and_anonymous_hint_on_cache_hit(self):
        self.visibility["private_memory_association_enabled"] = True
        await self._participate()
        await self.store.insert_memory(_own_record())
        await self.store.insert_memory(_record(
            subject=EntityRef(kind="bot", id="b1"),
            metadata={
                "participant_user_ids": ["u2", "u3"],
                "key_facts": ["小明喜欢无糖拿铁，住在南城。"],
                "canonical_summary": "小明在南城养猫。",
            },
        ))
        original = await self.store.get_memory("other-public")
        for cache in ("miss", "hit"):
            request = SimpleNamespace(prompt=self.ctx.message_text, contexts=[], extra_user_content_parts=[], system_prompt="")
            await self.service.inject_memories(self.ctx, request, event=SimpleNamespace())
            state = request.memory_companion_injection_state
            self.assertEqual(cache, self.service._last_retrieval_path_info["cache"])
            self.assertTrue(state["injected"], state["reason_code"])
            self.assertIn(memory_ref(original), state["memory_refs"])
            self.assertIn("mine", state["injected_memory_ids"])
            self.assertNotIn(original.id, state["feedback_target_memory_ids"])
            text = str(request.extra_user_content_parts) + str(request.contexts) + request.system_prompt + request.prompt
            self.assertIn("豆奶打泡", text)
            self._assert_anonymous(text)
        bridge = await self.service.bridge_compose_injection(self.ctx.message_text, session_context=self.ctx)
        self._assert_anonymous(bridge)

    def _assert_anonymous(self, text):
        self.assertEqual(1, text.count("匿名话题联想"))
        for private_detail in ("小明", "南城", "养猫", "qq:GroupMessage:g1", "u2", "u3"):
            self.assertNotIn(private_detail, text)

    async def test_one_spare_place_and_no_raw_tool_result(self):
        self.visibility["private_memory_association_enabled"] = True
        await self._participate()
        await self.store.insert_memory(_own_record())
        for index in range(4):
            await self.store.insert_memory(_record(
                id=f"other-{index}", content=f"小明聊过无糖拿铁，配{index}号点心。",
            ))
        single = await self._search(top_k=1)
        self.assertEqual(["mine"], [item.memory.id for item in single.results])
        many = await self._search()
        self.assertEqual(1, len(many.slot_map["memory_association"]))
        self.assertEqual(2, len(many.results))
        self.assertEqual("mine", many.results[0].memory.id)
        primary = self.service._flatten_slot_map(many.slot_map)
        compose = self.service.injection.compose
        own_only = compose(self.ctx, primary, max_chars=1800, slot_sections=self.service._slot_sections(single.slot_map))
        limited = compose(
            self.ctx, primary, max_chars=len(own_only),
            slot_sections=self.service._slot_sections(many.slot_map),
        )
        self.assertEqual(own_only, limited)
        self.assertEqual(["mine"], [ref["id"] for ref in limited.memory_refs])
        with patch.object(self.service.identity, "resolve_event_context", AsyncMock(return_value=self.ctx)):
            event = SimpleNamespace(message_str=self.ctx.message_text)
            response = await self.service.tool_recall(event, query=self.ctx.message_text, top_k=6)
        self.assertTrue(response["ok"])
        self.assertEqual(["mine"], [item["id"] for item in response["memories"]])
        self.assertNotIn("小明", str(response))
        with patch.object(self.service.identity, "resolve_event_context", AsyncMock(return_value=self.ctx)):
            _, selected, _, diagnostic_slots = await self.service.explain_context_for_event(event, self.ctx.message_text)
        self.assertNotIn("memory_association", diagnostic_slots)
        self.assertEqual(["mine"], [item.memory.id for item in selected])

    async def test_source_requires_participation_or_allow_and_rechecks_on_cache_hit(self):
        self.visibility["private_memory_association_enabled"] = True
        await self.store.insert_memory(_record())
        await self._participate(user_id="u4")
        await self._participate(bot_id="different")
        await self._participate(persona_id="different")
        await self._participate(platform="different")
        self.assertFalse((await self._search()).results)
        rule = dict(owner_scope="group", owner_id="g1", reader_scope="private", reader_id="u1")
        await self.store.upsert_acl_rule(**rule, effect="allow")
        self.assertIn("memory_association", (await self._search()).slot_map)
        await self._participate()
        with patch.object(self.service, "_cross_window_excluded_groups", return_value=frozenset({"g1"})):
            self.assertFalse((await self._search()).results)
        await self.store.upsert_acl_rule(**rule, effect="deny")
        self.assertFalse((await self._search()).results)

    async def test_private_pair_sensitive_expired_future_and_other_scopes_stay_out(self):
        self.visibility["private_memory_association_enabled"] = True
        await self._participate()
        for index, fields in enumerate((
            dict(scope="private", visibility="private_pair", group_id="", session_id="qq:FriendMessage:u2"),
            dict(sensitivity="restricted"),
            dict(sensitivity="private"),
            dict(valid_to="2020-01-01T00:00:00+00:00"),
            dict(valid_from="2099-01-01T00:00:00+00:00"),
            dict(metadata={"expires_at": "2020-01-01T00:00:00+00:00"}),
            dict(metadata={"persona_id": "other"}),
            dict(owner_bot_id="b2"),
            dict(platform="telegram", session_id="telegram:GroupMessage:g1"),
        )):
            await self.store.insert_memory(_record(id=f"blocked-{index}", **fields))
        self.assertFalse((await self._search()).results)
        await self.store.insert_memory(_record())
        self.assertFalse((await self._search(ctx=replace(self.ctx, strict_session_only=True))).results)

    async def test_single_common_word_and_out_of_window_are_insufficient(self):
        self.visibility["private_memory_association_enabled"] = True
        await self._participate()
        await self.store.insert_memory(_record(content="小明今天预约看牙医，周六要爬山。", metadata={}))
        for query in ("我今天想喝无糖拿铁", "周六能帮我复习英语吗？", "你还记得周六的英语考试吗？"):
            self.assertFalse((await self._search(ctx=_private_ctx(message_text=query))).results)
        old = "2020-02-01T00:00:00+00:00"
        await self.store.insert_memory(_record(id="old", occurred_at=old, created_at=old, updated_at=old))
        window = TimeIntent(
            active=True, start_at="2025-05-01T00:00:00+00:00", end_at="2025-05-02T00:00:00+00:00",
            display_start="2025-05-01", display_end="2025-05-01", granularity="day", strict_window=True,
        )
        self.assertFalse((await self._search(time_intent=window)).results)

    async def test_bridge_omits_low_confidence_and_tone_only_hints(self):
        self.visibility["private_memory_association_enabled"] = True
        await self._participate()
        await self.store.insert_memory(_record(confidence=0.4))
        await self.store.insert_memory(_record(id="tone", metadata={"mention_policy": "tone_only"}))
        bridge = await self.service.bridge_compose_injection(self.ctx.message_text, session_context=self.ctx)
        self.assertNotIn("匿名话题联想", bridge)
        self.assertNotIn("小明", bridge)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.identity import (
    IdentityResolver,
    clean_group_display_name,
)
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class _FakeGroupObj:
    def __init__(self, group_id: str, group_name: str):
        self.group_id = group_id
        self.group_name = group_name

    def __str__(self) -> str:
        return f"Group ID: {self.group_id} Name: {self.group_name} Avatar: N/A Owner ID: N/A Admin IDs: N/A"


class _FakeStrOnlyGroupObj:
    def __str__(self) -> str:
        return "Group ID: 200001 Name: 测试主群 Avatar: N/A Owner ID: N/A"


class AclWindowHygieneTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"mode": "basic"}},
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    def test_clean_group_display_name_strips_stringified_group_repr(self) -> None:
        self.assertEqual(
            "测试主群",
            clean_group_display_name(
                "Group ID: 200001 Name: 测试主群 Avatar: N/A Owner ID: N/A Admin IDs: N/A"
            ),
        )
        self.assertEqual(
            "读书交流群",
            clean_group_display_name("200002 Name: 读书交流群"),
        )
        self.assertEqual(
            "项目协作群",
            MemoryStore._clean_window_display_name(
                "Group ID: 200003 Name: 项目协作群 Avatar: N/A"
            ),
        )
        self.assertEqual("", clean_group_display_name("Group ID: 123456 Name: N/A Avatar: N/A"))
        self.assertEqual("普通群聊名", clean_group_display_name("普通群聊名"))

    async def test_identity_resolver_extracts_clean_name_from_group_object(self) -> None:
        resolver = IdentityResolver()
        event = SimpleNamespace(
            unified_msg_origin="onebot_qq:GroupMessage:200001",
            get_platform_name=lambda: "onebot_qq",
            get_group_id=lambda: "200001",
            get_group_name=lambda: "",
            get_sender_id=lambda: "100001",
            get_sender_name=lambda: "测试用户甲",
            get_self_id=lambda: "900001",
            message_obj=SimpleNamespace(group=_FakeGroupObj("200001", "测试主群")),
            message_str="你好",
        )
        ctx = await resolver.resolve_event_context(event, resolve_persona=False)
        self.assertEqual("测试主群", ctx.group_name)

        event.get_group_name = lambda: {"group_name": "渠道群聊"}
        ctx_from_getter = await resolver.resolve_event_context(event, resolve_persona=False)
        self.assertEqual("渠道群聊", ctx_from_getter.group_name)

        event_str_only = SimpleNamespace(
            unified_msg_origin="onebot_qq:GroupMessage:200001",
            get_platform_name=lambda: "onebot_qq",
            get_group_id=lambda: "200001",
            get_group_name=lambda: "",
            get_sender_id=lambda: "100001",
            get_sender_name=lambda: "测试用户甲",
            get_self_id=lambda: "900001",
            message_obj=SimpleNamespace(group=_FakeStrOnlyGroupObj()),
            message_str="你好",
        )
        ctx2 = await resolver.resolve_event_context(event_str_only, resolve_persona=False)
        self.assertEqual("测试主群", ctx2.group_name)

    def test_window_category_and_friendly_display_names(self) -> None:
        self.assertEqual(("group", False), MemoryStore.classify_window_category("group", "200001"))
        self.assertEqual(("private", False), MemoryStore.classify_window_category("private", "100001"))
        self.assertEqual(
            ("bot_personal_archive", True),
            MemoryStore.classify_window_category("private", "bot_personal:aa11bb22cc33dd44ee55"),
        )
        self.assertEqual(
            ("companion_bridge", True),
            MemoryStore.classify_window_category("private", "private_companion_v2:proactive:100001"),
        )
        self.assertEqual(
            ("webchat_ephemeral", True),
            MemoryStore.classify_window_category(
                "private",
                "webchat!DemoUser!11223344-5566-7788-99aa-bbccddeeff00",
                "webchat:FriendMessage:webchat!DemoUser!11223344-5566-7788-99aa-bbccddeeff00",
            ),
        )
        self.assertEqual(
            "Bot 自我日程归档 #aa11",
            MemoryStore.friendly_window_display_name(
                "private",
                "bot_personal:aa11bb22cc33dd44ee55",
                window_category="bot_personal_archive",
            ),
        )
        self.assertEqual(
            "主动陪伴通道 · 测试用户甲",
            MemoryStore.friendly_window_display_name(
                "private",
                "private_companion_v2:proactive:100001",
                window_category="companion_bridge",
                known_user_names={"100001": "测试用户甲"},
            ),
        )
        self.assertEqual(
            "网页对话 · DemoUser (112233)",
            MemoryStore.friendly_window_display_name(
                "private",
                "webchat!DemoUser!11223344-5566-7788-99aa-bbccddeeff00",
                window_category="webchat_ephemeral",
            ),
        )

    async def test_acl_matrix_filters_unreferenced_bot_personal_and_keeps_referenced_or_archived(self) -> None:
        service = self.make_service()
        store = service.store
        await store.insert_memory(
            MemoryRecord(
                id="m-group-dirty",
                memory_type="stable_fact",
                subject=EntityRef.bot_self("900001"),
                object=EntityRef(
                    kind="group",
                    id="200001",
                    name="Group ID: 200001 Name: 测试主群 Avatar: N/A Owner ID: N/A",
                ),
                scope="group",
                session_id="onebot_qq:GroupMessage:200001",
                group_id="200001",
                visibility="group_public",
                lifecycle="stable_memory",
                content="群里讨论了周末活动。",
                occurred_at="2026-10-01T00:00:00+00:00",
            )
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-private-real",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="100001", name="测试用户甲"),
                object=EntityRef.bot_self("900001"),
                scope="private",
                session_id="onebot_qq:FriendMessage:100001",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="喜欢热茶。",
                occurred_at="2026-10-01T01:00:00+00:00",
            )
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-archived-real-group",
                memory_type="stable_fact",
                subject=EntityRef.bot_self("900001"),
                object=EntityRef(kind="group", id="200099", name="旧项目群"),
                scope="group",
                session_id="onebot_qq:GroupMessage:200099",
                group_id="200099",
                visibility="group_public",
                lifecycle="archived",
                content="已归档的真实群聊。",
                occurred_at="2026-09-01T00:00:00+00:00",
            )
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-bp-unreferenced",
                memory_type="bot_detail_fragment",
                subject=EntityRef(kind="bot", id="bot_self"),
                object=EntityRef(kind="bot", id="bot_self"),
                scope="private",
                session_id="bot_personal:1111aaaa2222bbbb",
                visibility="bot_self",
                lifecycle="planned_projection",
                source_plugin="bot_personal_bridge",
                content="Bot Personal archive reference [bot_detail_fragment]",
                occurred_at="2026-10-02T00:00:00+00:00",
            )
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-bp-referenced",
                memory_type="bot_detail_fragment",
                subject=EntityRef(kind="bot", id="bot_self"),
                object=EntityRef(kind="bot", id="bot_self"),
                scope="private",
                session_id="bot_personal:aa11bb22cc33dd44ee55",
                visibility="bot_self",
                lifecycle="planned_projection",
                source_plugin="bot_personal_bridge",
                content="Bot Personal archive reference [bot_detail_fragment]",
                occurred_at="2026-10-02T01:00:00+00:00",
            )
        )
        await store.upsert_acl_rule(
            owner_scope="private",
            owner_id="bot_personal:aa11bb22cc33dd44ee55",
            reader_scope="private",
            reader_id="100001",
            effect="allow",
        )

        api = PluginPageApi(SimpleNamespace(service=service))
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            resp = await api.acl_matrix()
        self.assertEqual(200, resp.status_code)
        windows = {(w["scope"], w["id"]): w for w in resp.json["windows"]}

        self.assertIn(("group", "200001"), windows)
        self.assertEqual("测试主群", windows[("group", "200001")]["display_name"])
        self.assertEqual("测试主群", windows[("group", "200001")]["target_name"])
        self.assertEqual("group", windows[("group", "200001")]["window_category"])
        self.assertFalse(windows[("group", "200001")]["is_system"])

        self.assertIn(("group", "200099"), windows)
        self.assertTrue(windows[("group", "200099")]["is_archived"])

        # Unreferenced bot_personal archive must not leak into ACL topology
        self.assertNotIn(("private", "bot_personal:1111aaaa2222bbbb"), windows)
        # Referenced bot_personal archive remains inspectable & marked as system so old rules can be cleaned up
        self.assertIn(("private", "bot_personal:aa11bb22cc33dd44ee55"), windows)
        bp_win = windows[("private", "bot_personal:aa11bb22cc33dd44ee55")]
        self.assertEqual("bot_personal_archive", bp_win["window_category"])
        self.assertTrue(bp_win["is_system"])
        self.assertEqual("Bot 自我日程归档 #aa11", bp_win["display_name"])


if __name__ == "__main__":
    unittest.main()

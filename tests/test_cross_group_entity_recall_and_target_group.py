# -*- coding: utf-8 -*-
"""Regression & security tests for unified cross-group ACL, entity-linked recall, target_group, and always_load."""
from __future__ import annotations

import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from jsonschema import Draft202012Validator

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.acl_explain import (  # noqa: E402
    AclEvaluationContext,
    evaluate_window_access,
)
from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
)
from astrbot_plugin_memory_companion.core.query_session import (  # noqa: E402
    request_schema,
    request_schema_v3,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService  # noqa: E402


_FIXED_LOCAL_NOW = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone(timedelta(hours=8)))
_FIXED_UTC_NOW = _FIXED_LOCAL_NOW.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _group_event(
    *,
    group_id: str = "g_sub_202",
    group_name: str = "排练小分队",
    user_id: str = "u_sender_002",
    user_name: str = "阿明",
    bot_id: str = "bot_test_001",
    platform: str = "aiocqhttp",
    text: str = "检索总群记忆",
):
    return types.SimpleNamespace(
        unified_msg_origin=f"onebot_qq:GroupMessage:{group_id}",
        get_platform_name=lambda: platform,
        get_group_id=lambda: group_id,
        get_group_name=lambda: group_name,
        get_sender_id=lambda: user_id,
        get_sender_name=lambda: user_name,
        get_self_id=lambda: bot_id,
        message_obj=types.SimpleNamespace(message_str=text, message_id="msg-cg-1"),
    )


class CrossGroupAclExplainUnityTests(unittest.TestCase):
    def test_group_to_group_explicit_allow_is_never_marked_redundant(self) -> None:
        scope_ctrl = {
            "private_capture_enabled": True,
            "group_capture_enabled": True,
            "private_recall_enabled": True,
            "group_recall_enabled": True,
            "private_topology_enabled": True,
            "group_topology_enabled": True,
        }
        vis_cfg = {"enable_acl_rules": True, "allow_group_public_in_private": True}

        # 1. Default blacklist without explicit rule offers explicit allow action and honest copy
        default_ctx = AclEvaluationContext(
            scope_control=scope_ctrl, visibility=vis_cfg, rules=[], policies={}
        )
        v_default = evaluate_window_access("group", "g_main_101", "group", "g_sub_202", default_ctx)
        self.assertTrue(v_default.effective_allowed)
        self.assertEqual("implicit_allow", v_default.effective_state)
        self.assertEqual("acl_blacklist_default", v_default.reason_code)
        self.assertIn("允许跨群共享", v_default.reason_zh)
        action_ids = [item["action"] for item in v_default.suggested_actions]
        self.assertEqual(["allow", "deny"], action_ids)

        # 2. Explicit ALLOW rule between two default-blacklist groups is NEVER redundant
        allow_ctx = AclEvaluationContext(
            scope_control=scope_ctrl,
            visibility=vis_cfg,
            rules=[
                {
                    "id": "r-g2g",
                    "owner_scope": "group",
                    "owner_id": "g_main_101",
                    "reader_scope": "group",
                    "reader_id": "g_sub_202",
                    "effect": "allow",
                    "enabled": True,
                }
            ],
            policies={},
        )
        v_allow = evaluate_window_access("group", "g_main_101", "group", "g_sub_202", allow_ctx)
        self.assertTrue(v_allow.effective_allowed)
        self.assertEqual("explicit_allow", v_allow.effective_state)
        self.assertFalse(v_allow.redundant_rule)
        self.assertNotIn("冗余", v_allow.reason_zh)
        self.assertNotIn("清除冗余规则", [item["label"] for item in v_allow.suggested_actions])


class CrossGroupEntityRecallAndTargetGroupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for target_path in (
            "astrbot_plugin_memory_companion.core.time_intent._now",
            "astrbot_plugin_memory_companion.core.local_time.local_now",
        ):
            clock_patch = patch(target_path, return_value=_FIXED_LOCAL_NOW)
            clock_patch.start()
            self.addCleanup(clock_patch.stop)
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.service = MemoryCompanionService(
            context=None,
            config={
                "visibility": {
                    "enable_acl_rules": True,
                    "allow_group_public_in_private": True,
                    "allow_self_timeline_everywhere": True,
                    "hide_pending_review": True,
                },
                "retrieval": {
                    "mode": "basic",
                    "embedding_enabled": False,
                },
                "knowledge_graph": {
                    "retrieval_expansion_enabled": False,
                },
                "memory_tools": {
                    "enable_recall_tool": True,
                    "enable_query_progress": True,
                },
            },
            plugin_root=ROOT,
            data_dir=Path(self.temp.name),
        )
        self.addCleanup(self.service.close)

    async def _seed_two_groups(self) -> None:
        ts = _iso_utc(_FIXED_UTC_NOW - timedelta(hours=2))
        await self.service.store.upsert_identity(
            platform="aiocqhttp",
            entity=EntityRef(kind="group", id="g_main_101", name="轻音社总群"),
            aliases=["轻音社总群", "轻音总群"],
        )
        await self.service.store.upsert_identity(
            platform="aiocqhttp",
            entity=EntityRef(kind="group", id="g_sub_202", name="排练小分队"),
            aliases=["排练小分队"],
        )
        await self.service.store.upsert_identity(
            platform="aiocqhttp",
            entity=EntityRef(kind="group", id="g_secret_303", name="秘密隔离群"),
            aliases=["秘密隔离群"],
        )
        await self.service.store.upsert_identity(
            platform="aiocqhttp",
            entity=EntityRef(kind="user", id="u_target_001", name="林知夏"),
            aliases=["海风旧昵称", "林知夏"],
            profile={
                "group_names": {
                    "g_main_101": {"name": "旧名知夏"},
                    "g_sub_202": {"name": "林知夏"},
                },
                "group_aliases": {"g_main_101": ["海风旧昵称", "旧名知夏"]},
            },
        )
        await self.service.store.upsert_identity(
            platform="aiocqhttp",
            entity=EntityRef(kind="user", id="u_sender_002", name="阿明"),
            aliases=["阿明", "阿明总群名"],
            profile={"group_names": {"g_main_101": {"name": "阿明总群名"}}},
        )
        # 1) Group summary in g_main_101 using ONLY old alias (NO participant_user_ids in metadata!),
        #    linked via memory_person_links to u_target_001.
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-big-alias-summary",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="bot_test_001", name="Bot"),
                object=EntityRef(kind="group", id="g_main_101", name="轻音社总群"),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_main_101",
                platform="aiocqhttp",
                group_id="g_main_101",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_001",
                content="在总群里，旧名知夏分享了自己的美术专业和咖啡口味偏好。",
                confidence=0.92,
                importance=0.85,
                occurred_at=ts,
                metadata={"owner_bot_id": "bot_test_001"},
            )
        )
        # 2) Legacy group_id='' summary in g_main_101 (session_id carries group ID)
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-big-legacy-empty-gid",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="bot_test_001", name="Bot"),
                object=EntityRef(kind="group", id="", name=""),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_main_101",
                platform="aiocqhttp",
                group_id="",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_001",
                content="晚上在群里，海风旧昵称聊起了维也纳音乐会和钢琴曲。",
                confidence=0.9,
                importance=0.82,
                occurred_at=ts,
                metadata={"owner_bot_id": "bot_test_001"},
            )
        )
        # 3) Third-party assertion in g_main_101 (subject_name is raw ID, not in query text!)
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-big-assertion",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="u_target_001", name="u_target_001"),
                object=EntityRef(kind="bot", id="bot_test_001", name="Bot"),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_main_101",
                platform="aiocqhttp",
                group_id="g_main_101",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_001",
                content="最喜欢古典钢琴曲《月光奏鸣曲》。",
                confidence=0.95,
                importance=0.9,
                occurred_at=ts,
                metadata={"owner_bot_id": "bot_test_001"},
            )
        )
        # 4) Current group g_sub_202 summary
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-small-summary",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="bot_test_001", name="Bot"),
                object=EntityRef(kind="group", id="g_sub_202", name="排练小分队"),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_sub_202",
                platform="aiocqhttp",
                group_id="g_sub_202",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_001",
                content="在小分队里，林知夏夸赞了新排练室的灯光布置。",
                confidence=0.9,
                importance=0.8,
                occurred_at=ts,
                metadata={"owner_bot_id": "bot_test_001"},
            )
        )
        # 5) Private memory of u_target_001 (MUST NEVER LEAK into group g_sub_202!)
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-secret-private",
                memory_type="explicit_memory",
                subject=EntityRef(kind="user", id="u_target_001", name="林知夏"),
                object=EntityRef(kind="bot", id="bot_test_001", name="Bot"),
                scope="private",
                session_id="onebot_qq:FriendMessage:u_target_001",
                platform="aiocqhttp",
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_001",
                content="私聊秘密：绝密银行卡密码与私人心事。",
                confidence=0.99,
                importance=0.99,
                occurred_at=ts,
                metadata={"owner_bot_id": "bot_test_001"},
            )
        )
        # 6) Unauthorized remote group g_secret_303 memory (MUST NEVER LEAK!)
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-unauth-group",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="bot_test_001", name="Bot"),
                object=EntityRef(kind="group", id="g_secret_303", name="秘密隔离群"),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_secret_303",
                platform="aiocqhttp",
                group_id="g_secret_303",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_001",
                content="秘密隔离群的内部机密讨论。",
                confidence=0.95,
                importance=0.95,
                occurred_at=ts,
                metadata={"owner_bot_id": "bot_test_001"},
            )
        )
        # Explicitly populate memory_person_links for the 2 group summaries without participant_user_ids
        with self.service.store._lock:
            conn = self.service.store._conn
            for mid, gid in (
                ("mem-big-alias-summary", "g_main_101"),
                ("mem-big-legacy-empty-gid", ""),
            ):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO memory_person_links
                    (memory_id, user_id, bot_id, platform, scope, group_id, link_role, fact_excerpt, occurred_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (mid, "u_target_001", "bot_test_001", "aiocqhttp", "group", gid, "participant", "", ts, ts, ts),
                )
            conn.commit()

    async def test_target_group_authorize_before_resolve_blocks_unauthorized_and_nonexistent_identically(
        self,
    ) -> None:
        await self._seed_two_groups()
        ev = _group_event()

        # Without explicit ALLOW g_main_101 -> g_sub_202, both existing unauthorized group
        # and nonexistent group collapse into the EXACT SAME fail-closed response.
        unauth_res = await self.service.tool_recall(
            ev,
            query="美术专业",
            target_person="u_target_001",
            target_group="轻音社总群",
            target_scope="group",
        )
        nonexist_res = await self.service.tool_recall(
            ev,
            query="美术专业",
            target_person="u_target_001",
            target_group="根本不存在的群999888",
            target_scope="group",
        )
        self.assertTrue(unauth_res["ok"])
        self.assertEqual([], unauth_res["memories"])
        self.assertEqual("unauthorized_cross_group", unauth_res["group_access_status"])
        self.assertEqual(unauth_res["group_access_status"], nonexist_res["group_access_status"])
        self.assertEqual(unauth_res["group_resolution"], nonexist_res["group_resolution"])
        self.assertEqual(unauth_res["hint"], nonexist_res["hint"])
        self.assertIn("允许跨群共享", unauth_res["hint"])

        # Scope conflict with target_scope="private"
        conflict_res = await self.service.tool_recall(
            ev,
            query="美术专业",
            target_group="排练小分队",
            target_scope="private",
        )
        self.assertEqual("scope_conflict", conflict_res["group_access_status"])
        self.assertEqual([], conflict_res["memories"])

    async def test_explicit_allow_unlocks_entity_linked_alias_summaries_assertions_and_target_group(
        self,
    ) -> None:
        await self._seed_two_groups()
        await self.service.store.upsert_acl_rule(
            owner_scope="group",
            owner_id="g_main_101",
            reader_scope="group",
            reader_id="g_sub_202",
            effect="allow",
        )
        ev = _group_event()

        # 1a) Open-ended combined target_group (by display name) + target_person (by ID)
        #     recalls memory_person_links alias summary, legacy empty group_id summary, AND
        #     user_preference assertion while strictly excluding small-group, unauthorized-group,
        #     and private memories!
        open_res = await self.service.tool_recall(
            ev,
            query="轻音社总群 林知夏",
            top_k=10,
            target_person="u_target_001",
            target_group="轻音社总群",
            target_scope="group",
        )
        self.assertTrue(open_res["ok"])
        self.assertEqual("resolved", open_res["group_resolution"]["status"])
        self.assertEqual("g_main_101", open_res["group_resolution"]["group_id"])
        self.assertEqual("resolved", open_res["target_resolution"]["status"])
        open_ids = {m["id"] for m in open_res["memories"]}
        self.assertIn("mem-big-alias-summary", open_ids)
        self.assertIn("mem-big-legacy-empty-gid", open_ids)
        self.assertIn("mem-big-assertion", open_ids)
        self.assertNotIn("mem-small-summary", open_ids)
        self.assertNotIn("mem-secret-private", open_ids)
        self.assertNotIn("mem-unauth-group", open_ids)

        # 1b) Topic-specific third-party assertion recall where subject_name ("u_target_001") is NOT
        #     in query text must NOT be dropped by _filter_group_actor_memory_slots!
        pref_res = await self.service.tool_recall(
            ev,
            query="古典钢琴曲",
            top_k=5,
            target_person="u_target_001",
            target_group="轻音社总群",
            target_scope="group",
        )
        self.assertTrue(pref_res["ok"])
        self.assertIn("mem-big-assertion", {m["id"] for m in pref_res["memories"]})

        # 1c) Topic-specific legacy empty-group_id summary recall via memory_person_links
        legacy_res = await self.service.tool_recall(
            ev,
            query="维也纳 钢琴",
            top_k=5,
            target_person="u_target_001",
            target_group="轻音社总群",
            target_scope="group",
        )
        self.assertTrue(legacy_res["ok"])
        self.assertIn("mem-big-legacy-empty-gid", {m["id"] for m in legacy_res["memories"]})

        # 2) Resolving target_person via cross-group profile alias ("旧名知夏") works cleanly
        alias_res = await self.service.tool_recall(
            ev,
            query="美术专业",
            top_k=5,
            target_person="旧名知夏",
            target_group="轻音总群",
        )
        self.assertTrue(alias_res["ok"])
        self.assertEqual("resolved", alias_res["target_resolution"]["status"])
        self.assertIn("mem-big-alias-summary", {m["id"] for m in alias_res["memories"]})

        # 3) Group-only recall (target_group without target_person) works cleanly
        grp_only = await self.service.tool_recall(
            ev,
            query="维也纳音乐会",
            top_k=5,
            target_group="g_main_101",
        )
        self.assertTrue(grp_only["ok"])
        self.assertEqual("resolved", grp_only["group_resolution"]["status"])
        self.assertNotIn("target_resolution", grp_only)
        self.assertIn("mem-big-legacy-empty-gid", {m["id"] for m in grp_only["memories"]})
        self.assertNotIn("mem-small-summary", {m["id"] for m in grp_only["memories"]})

        # 4) Unauthorized group g_secret_303 remains strictly fail-closed even after g_main_101 is allowed
        still_blocked = await self.service.tool_recall(
            ev,
            query="机密讨论",
            target_group="秘密隔离群",
        )
        self.assertEqual("unauthorized_cross_group", still_blocked["group_access_status"])
        self.assertEqual([], still_blocked["memories"])

    async def test_query_session_schemas_accept_target_group(self) -> None:
        for schema in (request_schema(), request_schema_v3()):
            validator = Draft202012Validator(schema)
            self.assertTrue(
                validator.is_valid(
                    {
                        "operation": "recall",
                        "parameters": {
                            "query": "美术专业",
                            "target_person": "u_target_001",
                            "target_scope": "group",
                            "target_group": "轻音社总群",
                        },
                    }
                )
            )

    async def test_recall_tool_always_load_opt_in_respects_config(self) -> None:
        from astrbot_plugin_memory_companion import main as plugin_main

        cls = plugin_main.MemoryCompanionPlugin
        self.assertTrue(getattr(cls.memory_companion_recall_tool, "always_load", False))

        fake_tool = types.SimpleNamespace(
            name="memory_companion_recall",
            handler_module_path=cls.__module__,
            always_load=False,
        )
        fake_manager = types.SimpleNamespace(
            get_func=lambda name: fake_tool if name == "memory_companion_recall" else None
        )
        plugin = object.__new__(cls)
        plugin.context = types.SimpleNamespace(get_llm_tool_manager=lambda: fake_manager)
        plugin.service = types.SimpleNamespace(
            initialize_database=AsyncMock(return_value=True),
            config=types.SimpleNamespace(bool=lambda key, default=False: key == "memory_tools.enable_recall_tool"),
            _ensure_lifecycle_maintenance_dispatcher=lambda: None,
            _ensure_portrait_daily_dispatcher=lambda: None,
            _ensure_summary_drain_dispatcher=lambda: None,
            capture=types.SimpleNamespace(start=lambda: None),
            schedule_startup_vector_warmup=lambda: None,
        )
        plugin.companion_linkage = types.SimpleNamespace(start=lambda: None)
        plugin.external_http_server = types.SimpleNamespace(start=AsyncMock())
        plugin._log_disabled_tools = lambda: None
        with patch.object(plugin_main, "bind_event_tool_schema", return_value=True), patch.object(
            plugin_main, "bind_query_tool_schema", return_value=True
        ), patch.object(plugin_main, "bind_query_tool_v3_schema", return_value=True), patch.object(
            plugin_main, "bind_source_query_v2_schema", return_value=True
        ):
            await plugin.initialize()
        self.assertTrue(fake_tool.always_load)

        # Disabled in config -> always_load explicitly False
        plugin.service.config = types.SimpleNamespace(bool=lambda key, default=False: False)
        with patch.object(plugin_main, "bind_event_tool_schema", return_value=True), patch.object(
            plugin_main, "bind_query_tool_schema", return_value=True
        ), patch.object(plugin_main, "bind_query_tool_v3_schema", return_value=True), patch.object(
            plugin_main, "bind_source_query_v2_schema", return_value=True
        ):
            await plugin.initialize()
        self.assertFalse(fake_tool.always_load)


if __name__ == "__main__":
    unittest.main()

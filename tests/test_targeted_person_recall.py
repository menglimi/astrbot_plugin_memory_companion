# -*- coding: utf-8 -*-
"""Regression & security tests for ACL-first targeted-person recall (pr/mc-20)."""
from __future__ import annotations

import json
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.query_session import (  # noqa: E402
    CONTRACT_ROOT,
    CONTRACT_ROOT_V3,
    request_schema,
    request_schema_v3,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine  # noqa: E402
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService  # noqa: E402
from astrbot_plugin_memory_companion.core.tool_schema import (  # noqa: E402
    tool_parameters_from_contract,
)


_FIXED_LOCAL_NOW = datetime(2026, 6, 15, 14, 30, 0, tzinfo=timezone(timedelta(hours=8)))
_FIXED_UTC_NOW = _FIXED_LOCAL_NOW.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _provider_problems(node, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        if "const" in node:
            found.append(f"{path}.const={node['const']!r}")
        enum = node.get("enum")
        if isinstance(enum, list) and (
            not enum or any(val in (None, []) or val == "" for val in enum)
        ):
            found.append(f"{path}.enum={enum}")
        if node.get("type") == "array" and not isinstance(node.get("items"), dict):
            found.append(f"{path}: array without items")
        for key, value in node.items():
            found.extend(_provider_problems(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            found.extend(_provider_problems(value, f"{path}[{idx}]"))
    return found


def _event_for(
    *,
    scope: str = "private",
    user_id: str = "u-alpha",
    user_name: str = "林秋",
    group_id: str = "",
    bot_id: str = "bot-test-1",
    platform: str = "onebot",
    text: str = "帮我回忆一下",
):
    session_id = (
        f"{platform}:GroupMessage:{group_id}"
        if scope == "group"
        else f"{platform}:FriendMessage:{user_id}"
    )
    return types.SimpleNamespace(
        unified_msg_origin=session_id,
        get_platform_name=lambda: platform,
        get_group_id=lambda: group_id if scope == "group" else "",
        get_group_name=lambda: f"测试群-{group_id}" if scope == "group" else "",
        get_sender_id=lambda: user_id,
        get_sender_name=lambda: user_name,
        get_self_id=lambda: bot_id,
        message_obj=types.SimpleNamespace(message_str=text, message_id="msg-1"),
    )


def _memory(
    mem_id: str,
    *,
    scope: str,
    visibility: str,
    user_id: str,
    user_name: str = "",
    group_id: str = "",
    bot_id: str = "bot-test-1",
    platform: str = "onebot",
    content: str = "",
    memory_type: str = "conversation_summary",
    importance: float = 0.72,
    occurred_at: str = "",
    subject_kind: str = "user",
) -> MemoryRecord:
    ts = occurred_at or _iso_utc(_FIXED_UTC_NOW)
    session_id = (
        f"{platform}:GroupMessage:{group_id}"
        if scope == "group"
        else f"{platform}:FriendMessage:{user_id}"
    )
    subject = (
        EntityRef(kind="group", id=group_id, name=f"测试群-{group_id}")
        if subject_kind == "group"
        else EntityRef(kind="user", id=user_id, name=user_name or user_id)
    )
    obj = (
        EntityRef(kind="group", id=group_id, name=f"测试群-{group_id}")
        if scope == "group"
        else EntityRef(kind="bot", id=bot_id, name="助手")
    )
    return MemoryRecord(
        id=mem_id,
        memory_type=memory_type,
        subject=subject,
        object=obj,
        platform=platform,
        scope=scope,
        visibility=visibility,
        lifecycle="stable_memory",
        session_id=session_id,
        group_id=group_id if scope == "group" else "",
        owner_bot_id=bot_id,
        content=content,
        importance=importance,
        confidence=0.9,
        occurred_at=ts,
        created_at=ts,
        updated_at=ts,
        metadata={
            "owner_bot_id": bot_id,
            "start_at": ts,
            "end_at": ts,
        },
    )


class TargetedPersonRecallContractTests(unittest.TestCase):
    def test_query_session_v1_v2_v3_schemas_accept_target_params_and_stay_provider_safe(
        self,
    ) -> None:
        v2_path = ROOT / "docs" / "contracts" / "query-session" / "v2" / "schemas" / "request.schema.json"
        schemas = [
            ("v1", request_schema()),
            ("v2", json.loads(v2_path.read_text(encoding="utf-8"))),
            ("v3", request_schema_v3()),
        ]
        for label, schema in schemas:
            with self.subTest(version=label):
                Draft202012Validator.check_schema(schema)
                cleaned = tool_parameters_from_contract(schema)
                self.assertEqual([], _provider_problems(cleaned))

                validator = Draft202012Validator(schema)
                self.assertTrue(
                    validator.is_valid({"operation": "recall", "parameters": {"query": "咖啡"}})
                )
                self.assertTrue(
                    validator.is_valid(
                        {
                            "operation": "recall",
                            "parameters": {
                                "query": "今天说了什么",
                                "top_k": 5,
                                "target_person": "林夏",
                                "target_scope": "private",
                            },
                        }
                    )
                )
                # additionalProperties=false and invalid target_scope remain strictly rejected
                self.assertFalse(
                    validator.is_valid(
                        {
                            "operation": "recall",
                            "parameters": {"query": "咖啡", "target_scope": "invalid_scope"},
                        }
                    )
                )
                self.assertFalse(
                    validator.is_valid(
                        {
                            "operation": "recall",
                            "parameters": {"query": "咖啡", "raw_sql": "1=1"},
                        }
                    )
                )


class TargetedPersonRecallServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # Anchor local clock to deterministic midday so `now - 10min` never crosses
        # midnight into yesterday when the suite runs during 00:00-00:10 local time.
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
                    "allow_group_public_in_private": False,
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

    async def _seed_identities_and_all_green_acl(self) -> datetime:
        now = _FIXED_UTC_NOW
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-alpha", name="林秋"),
        )
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-beta", name="林夏"),
            aliases=["小夏"],
            profile={"relation_address": "夏同学"},
        )
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-gamma", name="周明"),
            aliases=["阿明"],
        )
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-secret", name="隐秘访客"),
        )
        # All-green matrix for u-alpha: u-beta, u-gamma, g-1, g-2 all allowed (u-secret NOT allowed)
        for o_scope, o_id in (
            ("private", "u-beta"),
            ("private", "u-gamma"),
            ("group", "g-1"),
            ("group", "g-2"),
        ):
            await self.service.store.upsert_acl_rule(
                owner_scope=o_scope,
                owner_id=o_id,
                reader_scope="private",
                reader_id="u-alpha",
                effect="allow",
            )
        return now

    async def test_targeted_recall_prevents_all_green_bleed_and_honors_scopes(self) -> None:
        now = await self._seed_identities_and_all_green_acl()
        ts = _iso_utc(now - timedelta(minutes=10))
        await self.service.store.insert_memory(
            _memory(
                "m-beta-priv",
                scope="private",
                visibility="private_pair",
                user_id="u-beta",
                user_name="林夏",
                content="今天去公园散步，买了一本推理小说。",
                importance=0.7,
                occurred_at=ts,
            )
        )
        await self.service.store.insert_memory(
            _memory(
                "m-beta-grp",
                scope="group",
                visibility="group_public",
                user_id="u-beta",
                user_name="林夏",
                group_id="g-1",
                content="今天在群里分享了黑胶唱片歌单。",
                importance=0.72,
                occurred_at=ts,
            )
        )
        await self.service.store.insert_memory(
            _memory(
                "m-gamma-priv",
                scope="private",
                visibility="private_pair",
                user_id="u-gamma",
                user_name="周明",
                content="今天聊了很久显卡超频和装机方案。",
                importance=0.95,
                occurred_at=ts,
            )
        )
        await self.service.store.insert_memory(
            _memory(
                "m-gamma-grp",
                scope="group",
                visibility="group_public",
                user_id="u-gamma",
                user_name="周明",
                group_id="g-2",
                content="今天在二群组织了周末羽毛球局。",
                importance=0.95,
                occurred_at=ts,
            )
        )

        ev = _event_for(user_id="u-alpha", user_name="林秋", text="林夏今天和你说了什么")

        # 1) Untargeted general query still works with zero regression
        general = await self.service.tool_recall(ev, query="装机方案", top_k=5)
        self.assertTrue(general["ok"])
        self.assertNotIn("target_resolution", general)
        self.assertIn("m-gamma-priv", [m["id"] for m in general["memories"]])

        # 2) target_scope=private returns ONLY u-beta's private memory (zero bleed from u-gamma or groups!)
        priv_only = await self.service.tool_recall(
            ev,
            query="林夏今天和你说了什么",
            top_k=5,
            target_person="林夏",
            target_scope="private",
        )
        self.assertTrue(priv_only["ok"])
        self.assertEqual("resolved", priv_only["target_resolution"]["status"])
        self.assertEqual("private", priv_only["target_resolution"]["scope"])
        self.assertEqual(["m-beta-priv"], [m["id"] for m in priv_only["memories"]])

        # 3) target_scope=group returns ONLY u-beta's authorized group memory (also matches relation_address!)
        grp_only = await self.service.tool_recall(
            ev,
            query="今天聊了什么",
            top_k=5,
            target_person="夏同学",
            target_scope="group",
        )
        self.assertTrue(grp_only["ok"])
        self.assertEqual("resolved", grp_only["target_resolution"]["status"])
        self.assertEqual(["m-beta-grp"], [m["id"] for m in grp_only["memories"]])

        # 4) target_scope=auto returns BOTH authorized private & group memories of u-beta, zero bleed from u-gamma!
        auto_res = await self.service.tool_recall(
            ev,
            query="小夏今天说了什么",
            top_k=5,
            target_person="小夏",
            target_scope="auto",
        )
        self.assertTrue(auto_res["ok"])
        self.assertEqual({"m-beta-priv", "m-beta-grp"}, {m["id"] for m in auto_res["memories"]})

        # 4b) Specific topical query that target did NOT discuss must stay empty (no false fallback)
        off_topic = await self.service.tool_recall(
            ev,
            query="林夏今天聊了火箭发射吗",
            top_k=5,
            target_person="林夏",
            target_scope="private",
        )
        self.assertTrue(off_topic["ok"])
        self.assertEqual([], off_topic["memories"])

        # 5) Cache isolation: untargeted query with identical query string must NOT reuse targeted cache
        untargeted_same = await self.service.tool_recall(
            ev,
            query="今天聊了什么",
            top_k=5,
        )
        self.assertTrue(untargeted_same["ok"])
        self.assertNotIn("target_resolution", untargeted_same)

    async def test_unauthorized_and_nonexistent_targets_are_indistinguishable_fail_closed(
        self,
    ) -> None:
        now = await self._seed_identities_and_all_green_acl()
        await self.service.store.insert_memory(
            _memory(
                "m-secret",
                scope="private",
                visibility="private_pair",
                user_id="u-secret",
                user_name="隐秘访客",
                content="绝密私人计划内容。",
                occurred_at=_iso_utc(now),
            )
        )
        ev = _event_for(user_id="u-alpha", user_name="林秋")

        res_unauth_name = await self.service.tool_recall(
            ev, query="今天说了什么", target_person="隐秘访客", target_scope="auto"
        )
        res_unauth_id = await self.service.tool_recall(
            ev, query="今天说了什么", target_person="u-secret", target_scope="auto"
        )
        res_missing = await self.service.tool_recall(
            ev, query="今天说了什么", target_person="完全不存在的陌生人", target_scope="auto"
        )

        self.assertEqual(res_missing, res_unauth_name)
        self.assertEqual(res_missing, res_unauth_id)
        self.assertEqual("no_authorized_target", res_unauth_name["target_resolution"]["status"])
        self.assertEqual([], res_unauth_name["memories"])
        self.assertNotIn("u-secret", json.dumps(res_unauth_name, ensure_ascii=False))
        self.assertNotIn("隐秘访客", json.dumps(res_unauth_name, ensure_ascii=False))

    async def test_ambiguous_authorized_targets_return_structured_disambiguation(self) -> None:
        now = await self._seed_identities_and_all_green_acl()
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-m1", name="陈默（同学）"),
        )
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-m2", name="陈默（琴友）"),
        )
        await self.service.store.upsert_acl_rule(
            owner_scope="private",
            owner_id="u-m1",
            reader_scope="private",
            reader_id="u-alpha",
            effect="allow",
        )
        await self.service.store.insert_memory(
            _memory(
                "m-m1-priv",
                scope="private",
                visibility="private_pair",
                user_id="u-m1",
                user_name="陈默（同学）",
                content="聊了论文答辩安排。",
                occurred_at=_iso_utc(now),
            )
        )
        await self.service.store.insert_memory(
            _memory(
                "m-m2-grp",
                scope="group",
                visibility="group_public",
                user_id="u-m2",
                user_name="陈默（琴友）",
                group_id="g-1",
                content="聊了肖邦练习曲指法。",
                occurred_at=_iso_utc(now),
            )
        )
        ev = _event_for(user_id="u-alpha", user_name="林秋")

        ambiguous = await self.service.tool_recall(
            ev, query="最近聊了什么", target_person="陈默", target_scope="auto"
        )
        self.assertTrue(ambiguous["ok"])
        self.assertEqual([], ambiguous["memories"])
        self.assertEqual("ambiguous", ambiguous["target_resolution"]["status"])
        names = {item["display_name"] for item in ambiguous["target_resolution"]["ambiguous_targets"]}
        self.assertEqual({"陈默（同学）", "陈默（琴友）"}, names)
        # Never leak raw user IDs in ambiguous_targets
        serialized = json.dumps(ambiguous["target_resolution"], ensure_ascii=False)
        self.assertNotIn("u-m1", serialized)
        self.assertNotIn("u-m2", serialized)

        # Narrowing via target_scope="private" cleanly resolves to u-m1
        resolved = await self.service.tool_recall(
            ev, query="论文答辩", target_person="陈默", target_scope="private"
        )
        self.assertEqual("resolved", resolved["target_resolution"]["status"])
        self.assertEqual(["m-m1-priv"], [m["id"] for m in resolved["memories"]])

    async def test_large_db_targeted_fetch_survives_small_materialize_limit(self) -> None:
        now = await self._seed_identities_and_all_green_acl()
        ts = _iso_utc(now - timedelta(hours=1))
        for idx in range(25):
            await self.service.store.insert_memory(
                _memory(
                    f"m-noise-{idx}",
                    scope="private",
                    visibility="private_pair",
                    user_id="u-gamma",
                    user_name="周明",
                    content=f"高权重无关记忆第 {idx} 条。",
                    importance=0.98,
                    occurred_at=ts,
                )
            )
        await self.service.store.insert_memory(
            _memory(
                "m-beta-needle",
                scope="private",
                visibility="private_pair",
                user_id="u-beta",
                user_name="林夏",
                content="买了一套手工陶瓷茶具。",
                importance=0.35,
                occurred_at=_iso_utc(now - timedelta(days=3)),
            )
        )
        ev = _event_for(user_id="u-alpha", user_name="林秋")

        with patch.object(RetrievalEngine, "DEFAULT_MATERIALIZE_LIMIT", 5):
            res = await self.service.tool_recall(
                ev,
                query="陶瓷茶具",
                top_k=5,
                target_person="林夏",
                target_scope="private",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(["m-beta-needle"], [m["id"] for m in res["memories"]])

    async def test_unsummarized_private_timeline_notice_is_sanitized_and_acl_gated(self) -> None:
        now = await self._seed_identities_and_all_green_acl()
        ts = _iso_utc(now - timedelta(minutes=5))
        secret_line = "绝密未总结私聊原文_NEVER_EXPOSE_98765"
        for idx in range(3):
            await self.service.store.add_timeline_event(
                event_type="user_message",
                session_id="onebot:FriendMessage:u-beta",
                scope="private",
                subject_id="u-beta",
                object_id="u-beta",
                content=f"{secret_line}_{idx}",
                metadata={"platform": "onebot", "bot_id": "bot-test-1", "owner_bot_id": "bot-test-1"},
                occurred_at=ts,
            )
        # Also add unsummarized rows for unauthorized u-secret
        await self.service.store.add_timeline_event(
            event_type="user_message",
            session_id="onebot:FriendMessage:u-secret",
            scope="private",
            subject_id="u-secret",
            object_id="u-secret",
            content="未授权私聊绝密原文",
            metadata={"platform": "onebot", "bot_id": "bot-test-1", "owner_bot_id": "bot-test-1"},
            occurred_at=ts,
        )

        ev = _event_for(user_id="u-alpha", user_name="林秋")
        res = await self.service.tool_recall(
            ev,
            query="林夏今天和你说了什么",
            top_k=5,
            target_person="林夏",
            target_scope="private",
        )
        self.assertTrue(res["ok"])
        self.assertEqual([], res["memories"])
        self.assertEqual("resolved", res["target_resolution"]["status"])
        notice = res.get("unsummarized_notice")
        self.assertIsInstance(notice, dict)
        self.assertTrue(notice["has_pending_private_timeline"])
        self.assertEqual(3, notice["pending_event_count"])
        # Raw timeline content MUST NEVER leak into the response
        self.assertNotIn(secret_line, json.dumps(res, ensure_ascii=False))

        # Unauthorized target must never receive unsummarized_notice
        unauth = await self.service.tool_recall(
            ev,
            query="隐秘访客今天和你说了什么",
            top_k=5,
            target_person="隐秘访客",
            target_scope="private",
        )
        self.assertNotIn("unsummarized_notice", unauth)

    async def test_cross_platform_isolation_prevents_existence_and_timeline_count_leaks(
        self,
    ) -> None:
        # Enable allow_group_public_in_private so allow_all_groups=True on private reader
        self.service.config.raw.setdefault("visibility", {})["allow_group_public_in_private"] = True
        now = await self._seed_identities_and_all_green_acl()
        ts = _iso_utc(now - timedelta(minutes=5))

        # Seed a telegram-only user in a telegram group
        await self.service.store.upsert_identity(
            platform="telegram",
            entity=EntityRef(kind="user", id="u-tg-only", name="艾莉丝"),
        )
        await self.service.store.insert_memory(
            _memory(
                "m-tg-grp",
                scope="group",
                visibility="group_public",
                user_id="u-tg-only",
                user_name="艾莉丝",
                group_id="g-tg-1",
                platform="telegram",
                content="Telegram 群里的聊天记录。",
                occurred_at=ts,
            )
        )
        # Seed telegram-only unsummarized private timeline rows sharing u-beta's numeric-style ID
        for idx in range(2):
            await self.service.store.add_timeline_event(
                event_type="user_message",
                session_id="telegram:FriendMessage:u-beta",
                scope="private",
                subject_id="u-beta",
                object_id="u-beta",
                content=f"跨平台私聊未总结_{idx}",
                metadata={"platform": "telegram", "bot_id": "bot-test-1", "owner_bot_id": "bot-test-1"},
                occurred_at=ts,
            )

        ev = _event_for(user_id="u-alpha", user_name="林秋", platform="onebot")

        # 1) Probing a telegram-only group user from onebot must be indistinguishable from nonexistent
        cross_plat = await self.service.tool_recall(
            ev, query="今天说了什么", target_person="艾莉丝", target_scope="auto"
        )
        nonexistent = await self.service.tool_recall(
            ev, query="今天说了什么", target_person="不存在的陌生人", target_scope="auto"
        )
        self.assertEqual(nonexistent, cross_plat)
        self.assertEqual("no_authorized_target", cross_plat["target_resolution"]["status"])

        # 2) Telegram unsummarized timeline rows for u-beta must NOT trigger unsummarized_notice on onebot
        onebot_check = await self.service.tool_recall(
            ev, query="林夏今天和你说了什么", target_person="林夏", target_scope="private"
        )
        self.assertEqual("resolved", onebot_check["target_resolution"]["status"])
        self.assertEqual([], onebot_check["memories"])
        self.assertNotIn("unsummarized_notice", onebot_check)

    async def test_private_reader_blacklist_mode_honors_group_share_mode_parity(self) -> None:
        now = await self._seed_identities_and_all_green_acl()
        ts = _iso_utc(now - timedelta(minutes=5))
        # Private reader sets read_mode=blacklist; g-open has default blacklist share, g-closed has whitelist share
        await self.service.store.upsert_acl_policy(
            window_scope="private",
            window_id="u-alpha",
            read_mode="blacklist",
            share_mode="whitelist",
        )
        await self.service.store.upsert_acl_policy(
            window_scope="group",
            window_id="g-closed",
            read_mode="whitelist",
            share_mode="whitelist",
        )
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-open", name="开放群友"),
        )
        await self.service.store.upsert_identity(
            platform="onebot",
            entity=EntityRef(kind="user", id="u-closed", name="封闭群友"),
        )
        await self.service.store.insert_memory(
            _memory(
                "m-open-grp",
                scope="group",
                visibility="group_public",
                user_id="u-open",
                user_name="开放群友",
                group_id="g-open",
                content="开放群聊里讨论了新番。",
                occurred_at=ts,
            )
        )
        await self.service.store.insert_memory(
            _memory(
                "m-closed-grp",
                scope="group",
                visibility="group_public",
                user_id="u-closed",
                user_name="封闭群友",
                group_id="g-closed",
                content="封闭群聊里的讨论。",
                occurred_at=ts,
            )
        )
        ev = _event_for(user_id="u-alpha", user_name="林秋", platform="onebot")

        open_res = await self.service.tool_recall(
            ev, query="新番", target_person="开放群友", target_scope="group"
        )
        self.assertEqual("resolved", open_res["target_resolution"]["status"])
        self.assertEqual(["m-open-grp"], [m["id"] for m in open_res["memories"]])

        closed_res = await self.service.tool_recall(
            ev, query="讨论", target_person="封闭群友", target_scope="group"
        )
        self.assertEqual("no_authorized_target", closed_res["target_resolution"]["status"])
        self.assertEqual([], closed_res["memories"])

    async def test_query_session_routes_targeted_recall_and_validates_scope(self) -> None:
        now = await self._seed_identities_and_all_green_acl()
        await self.service.store.insert_memory(
            _memory(
                "m-beta-q",
                scope="private",
                visibility="private_pair",
                user_id="u-beta",
                user_name="林夏",
                content="今天去看了现代艺术展。",
                occurred_at=_iso_utc(now - timedelta(minutes=2)),
            )
        )
        ev = _event_for(user_id="u-alpha", user_name="林秋")
        # Valid via tool_query with blank target_scope normalized to auto
        ok = await self.service.tool_query(
            ev,
            "recall",
            {"query": "现代艺术展", "target_person": "林夏", "target_scope": ""},
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(["m-beta-q"], [m["id"] for m in ok["result"]["memories"]])

        # Invalid target_scope rejected at schema boundary before owner work
        bad = await self.service.tool_query(
            ev,
            "recall",
            {"query": "现代艺术展", "target_person": "林夏", "target_scope": "universe"},
        )
        self.assertFalse(bad["ok"])
        self.assertEqual("invalid_query_arguments", bad["error"])


if __name__ == "__main__":
    unittest.main()

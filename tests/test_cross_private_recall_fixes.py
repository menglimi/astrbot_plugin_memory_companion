from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SearchResult, SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.time_intent import TimeIntent


class CrossPrivateRecallFixesTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {"mode": "basic"},
                "visibility": {"enable_acl_rules": True},
                "memory_tools": {"enable_query_progress": False},
            },
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def _private_ctx(
        user_id: str,
        *,
        user_name: str = "测试用户甲",
        bot_id: str = "b1",
        platform: str = "qq",
        subject_person_id: str = "",
        identity_assurance: str = "observed",
        message_text: str = "今天讨论了什么",
    ) -> SessionContext:
        return SessionContext(
            session_id=f"{platform}:FriendMessage:{user_id}",
            scope="private",
            platform=platform,
            user_id=user_id,
            user_name=user_name,
            bot_id=bot_id,
            subject_person_id=subject_person_id,
            identity_assurance=identity_assurance,
            message_text=message_text,
        )

    async def test_tool_recall_passes_time_intent_and_filters_to_today(self) -> None:
        service = self.make_service()
        now = datetime.now(timezone.utc)
        today_iso = now.isoformat()
        old_iso = (now - timedelta(days=10)).isoformat()

        await service.store.insert_memory(
            MemoryRecord(
                id="m-today",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u_alpha", name="测试用户甲"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id="qq:FriendMessage:u_alpha",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="测试用户甲今天上午讨论了乌龙茶冲泡方案。",
                importance=0.7,
                confidence=0.9,
                occurred_at=today_iso,
                created_at=today_iso,
                metadata={"owner_bot_id": "b1"},
            )
        )
        await service.store.insert_memory(
            MemoryRecord(
                id="m-old",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u_alpha", name="测试用户甲"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id="qq:FriendMessage:u_alpha",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="测试用户甲十天前讨论了乌龙茶冲泡方案。",
                importance=0.95,
                confidence=0.95,
                occurred_at=old_iso,
                created_at=old_iso,
                metadata={"owner_bot_id": "b1"},
            )
        )

        ctx = self._private_ctx("u_alpha", message_text="今天讨论了什么乌龙茶方案")
        fake_event = SimpleNamespace(message_str="今天讨论了什么乌龙茶方案")

        with patch.object(service.identity, "resolve_event_context", AsyncMock(return_value=ctx)):
            today_res = await service.tool_recall(fake_event, query="今天讨论了什么乌龙茶方案", top_k=5)
            all_res = await service.tool_recall(fake_event, query="乌龙茶冲泡方案", top_k=5)

        self.assertTrue(today_res["ok"])
        today_ids = [item["id"] for item in today_res["memories"]]
        self.assertIn("m-today", today_ids)
        self.assertNotIn("m-old", today_ids)

        self.assertTrue(all_res["ok"])
        all_ids = [item["id"] for item in all_res["memories"]]
        self.assertIn("m-today", all_ids)
        self.assertIn("m-old", all_ids)

    async def test_tool_recall_returns_empty_for_today_when_only_stale_cross_private_summary_exists(self) -> None:
        service = self.make_service()
        old_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()

        await service.store.insert_memory(
            MemoryRecord(
                id="m-b-old",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u_beta", name="测试用户乙"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id="qq:FriendMessage:u_beta",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="测试用户乙上周聊了蓝莓芝士蛋糕的做法。",
                importance=0.9,
                confidence=0.9,
                occurred_at=old_iso,
                created_at=old_iso,
                metadata={"owner_bot_id": "b1"},
            )
        )
        await service.store.upsert_acl_rule(
            owner_scope="private",
            owner_id="u_beta",
            reader_scope="private",
            reader_id="u_alpha",
            effect="allow",
        )

        ctx = self._private_ctx("u_alpha", message_text="测试用户乙今天聊了什么蓝莓芝士蛋糕")
        fake_event = SimpleNamespace(message_str="测试用户乙今天聊了什么蓝莓芝士蛋糕")

        with patch.object(service.identity, "resolve_event_context", AsyncMock(return_value=ctx)):
            today_res = await service.tool_recall(fake_event, query="测试用户乙今天聊了什么蓝莓芝士蛋糕", top_k=5)

        self.assertTrue(today_res["ok"])
        self.assertEqual([], today_res["memories"])

    async def test_cross_private_acl_allows_explicit_linked_other_person_without_weakening_isolation(self) -> None:
        service = self.make_service()
        now_iso = datetime.now(timezone.utc).isoformat()

        mem_b = MemoryRecord(
            id="m-linked-b",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u_beta", name="测试用户乙"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:u_beta",
            platform="qq",
            subject_person_id="person_bbbbbbbbbbbbbbbbbbbbbbbb",
            identity_assurance="explicit_linked",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="测试用户乙今天推荐了一家安静的咖啡馆。",
            importance=0.9,
            confidence=0.9,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "b1"},
        )
        mem_other_bot = MemoryRecord(
            id="m-linked-other-bot",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u_beta", name="测试用户乙"),
            object=EntityRef.bot_self("b_other"),
            scope="private",
            session_id="qq:FriendMessage:u_beta",
            platform="qq",
            subject_person_id="person_bbbbbbbbbbbbbbbbbbbbbbbb",
            identity_assurance="explicit_linked",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="测试用户乙对别的机器人推荐了咖啡馆。",
            importance=0.9,
            confidence=0.9,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "b_other"},
        )
        mem_other_platform = MemoryRecord(
            id="m-linked-other-platform",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u_beta", name="测试用户乙"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="telegram:FriendMessage:u_beta",
            platform="telegram",
            subject_person_id="person_bbbbbbbbbbbbbbbbbbbbbbbb",
            identity_assurance="explicit_linked",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="测试用户乙在另一个平台推荐了咖啡馆。",
            importance=0.9,
            confidence=0.9,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "b1"},
        )
        await service.store.insert_memory(mem_b)
        await service.store.insert_memory(mem_other_bot)
        await service.store.insert_memory(mem_other_platform)

        ctx_a = self._private_ctx(
            "u_alpha",
            user_name="测试用户甲",
            bot_id="b1",
            platform="qq",
            subject_person_id="person_aaaaaaaaaaaaaaaaaaaaaaaa",
            identity_assurance="explicit_linked",
            message_text="测试用户乙推荐了什么咖啡馆",
        )
        fake_event = SimpleNamespace(message_str=ctx_a.message_text)

        # Confirm VisibilityPolicy returns "other_person" for distinct explicit_linked users
        vis_ok, vis_reason = service.visibility_policy().is_visible(mem_b, ctx_a)
        self.assertFalse(vis_ok)
        self.assertEqual("other_person", vis_reason)

        # 1. Without ACL rule: strictly isolated
        with patch.object(service.identity, "resolve_event_context", AsyncMock(return_value=ctx_a)):
            blocked_res = await service.tool_recall(fake_event, query="测试用户乙推荐了什么咖啡馆", top_k=5)
        self.assertEqual([], blocked_res["memories"])

        for user_id in ("u_alpha", "u_beta"):
            await service.store.upsert_acl_policy(
                window_scope="private", window_id=user_id, read_mode="blacklist", share_mode="blacklist",
            )
        engine = service._retrieval_validation_engine()
        allowed, reason = engine._search_visibility_reason(mem_b, ctx_a, await engine._acl_state())
        self.assertEqual("", allowed)
        self.assertEqual("other_person", reason)

        # 2. With explicit ACL allow rule: same bot & platform memory passes, foreign bot/platform stay blocked
        await service.store.upsert_acl_rule(
            owner_scope="private",
            owner_id="u_beta",
            reader_scope="private",
            reader_id="u_alpha",
            effect="allow",
        )
        allowed_reason, deny_reason = engine._search_visibility_reason(mem_b, ctx_a, await engine._acl_state())
        self.assertIn("acl_allowed:private:u_beta->private:u_alpha", allowed_reason)
        self.assertEqual("", deny_reason)
        with patch.object(service.identity, "resolve_event_context", AsyncMock(return_value=ctx_a)):
            allowed_res = await service.tool_recall(fake_event, query="测试用户乙推荐了什么咖啡馆", top_k=5)
        allowed_ids = [item["id"] for item in allowed_res["memories"]]
        self.assertEqual(["m-linked-b"], allowed_ids)
        self.assertTrue(allowed_res["memories"][0].get("acl_private"))
        self.assertNotIn("reason", allowed_res["memories"][0])

        # 3. With explicit ACL deny rule: veto blocks immediately
        await service.store.upsert_acl_rule(
            owner_scope="private",
            owner_id="u_beta",
            reader_scope="private",
            reader_id="u_alpha",
            effect="deny",
        )
        with patch.object(service.identity, "resolve_event_context", AsyncMock(return_value=ctx_a)):
            denied_res = await service.tool_recall(fake_event, query="测试用户乙推荐了什么咖啡馆", top_k=5)
        self.assertEqual([], denied_res["memories"])

    async def test_explicit_linked_private_to_group_privacy_guard_remains_enforced(self) -> None:
        service = self.make_service()
        now_iso = datetime.now(timezone.utc).isoformat()
        mem_b = MemoryRecord(
            id="m-linked-b-group-guard",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id="u_beta", name="测试用户乙"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:u_beta",
            platform="qq",
            subject_person_id="person_bbbbbbbbbbbbbbbbbbbbbbbb",
            identity_assurance="explicit_linked",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="测试用户乙的私密备忘。",
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "b1"},
        )
        await service.store.insert_memory(mem_b)
        await service.store.upsert_acl_policy(
            window_scope="private",
            window_id="u_beta",
            read_mode="blacklist",
            share_mode="blacklist",
        )
        await service.store.upsert_acl_policy(
            window_scope="group",
            window_id="g_test",
            read_mode="blacklist",
            share_mode="blacklist",
        )

        group_ctx = SessionContext(
            session_id="qq:GroupMessage:g_test",
            scope="group",
            platform="qq",
            user_id="u_alpha",
            user_name="测试用户甲",
            group_id="g_test",
            bot_id="b1",
            subject_person_id="person_aaaaaaaaaaaaaaaaaaaaaaaa",
            identity_assurance="explicit_linked",
            message_text="测试用户乙的私密备忘",
        )
        engine = await service._retrieval_engine(group_ctx)
        acl_state = await engine._acl_state()
        vis_reason, blocked_reason = engine._search_visibility_reason(mem_b, group_ctx, acl_state)
        self.assertEqual("", vis_reason)
        self.assertEqual("acl_privacy_guard_requires_allow:private:u_beta->group:g_test", blocked_reason)

    async def test_private_time_intent_with_authorized_group_self_timeline_validates_and_publishes(self) -> None:
        service = self.make_service()
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        start_iso = (now - timedelta(hours=12)).isoformat()
        end_iso = (now + timedelta(hours=12)).isoformat()

        private_mem = MemoryRecord(
            id="m-priv-stable",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u_alpha", name="测试用户甲"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:u_alpha",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="测试用户甲打算周末去听室内乐音乐会。",
            importance=0.85,
            confidence=0.92,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "b1", "persona_id": "persona-main"},
        )
        await service.store.insert_memory(private_mem)

        group_self_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g_allow",
            scope="group",
            subject_id="u_alpha",
            object_id="g_allow",
            content="我刚才在群里说下午要去买松香和琴弦",
            metadata={
                "platform": "qq",
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "persona_id": "persona-main",
                "participant_user_id": "u_alpha",
                "sender_name": "测试用户甲",
            },
            occurred_at=now_iso,
        )
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g_allow",
            scope="group",
            subject_id="u_other",
            object_id="g_allow",
            content="别的群友提到的机密话题",
            metadata={
                "platform": "qq",
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "persona_id": "persona-main",
                "participant_user_id": "u_other",
                "sender_name": "测试路人",
            },
            occurred_at=now_iso,
        )
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g_denied",
            scope="group",
            subject_id="u_alpha",
            object_id="g_denied",
            content="我在未授权群里的发言",
            metadata={
                "platform": "qq",
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "persona_id": "persona-main",
                "participant_user_id": "u_alpha",
                "sender_name": "测试用户甲",
            },
            occurred_at=now_iso,
        )
        await service.store.upsert_acl_rule(
            owner_scope="group",
            owner_id="g_allow",
            reader_scope="private",
            reader_id="u_alpha",
            effect="allow",
        )
        await service.store.upsert_acl_rule(
            owner_scope="group",
            owner_id="g_denied",
            reader_scope="private",
            reader_id="u_alpha",
            effect="deny",
        )

        ctx = SessionContext(
            session_id="qq:FriendMessage:u_alpha",
            scope="private",
            platform="qq",
            user_id="u_alpha",
            user_name="测试用户甲",
            bot_id="b1",
            persona_id="persona-main",
            message_id="turn-priv-time-1",
            message_text="我今天刚才聊了什么安排？",
        )
        day_intent = TimeIntent(
            active=True,
            label="今天",
            source="test",
            start_at=start_iso,
            end_at=end_iso,
            display_start=now.strftime("%Y-%m-%d"),
            display_end=now.strftime("%Y-%m-%d"),
        )
        slot_map: dict[str, list[SearchResult]] = {
            "stable_memory": [SearchResult(memory=private_mem, score=0.92, reason="mention")]
        }
        await service._add_time_window_timeline_slot(ctx, slot_map, day_intent)
        self.assertEqual([f"timeline_{group_self_id}"], [item.memory.id for item in slot_map["time_window_timeline"]])

        results = service._flatten_slot_map(slot_map)
        injection = service.injection.compose(
            ctx,
            results,
            max_chars=3200,
            slot_sections=service._slot_sections(slot_map),
        )
        self.assertIn("松香和琴弦", injection)
        self.assertNotIn("机密话题", injection)
        self.assertNotIn("未授权群", injection)

        timeline_reads: list[dict[str, str]] = []
        current, _revision = await service._validate_reply_memory_refs(
            ctx, injection.memory_refs, slot_map, timeline_reads=timeline_reads
        )
        self.assertTrue(current)
        self.assertEqual([group_self_id], [item["source_id"] for item in timeline_reads])

        req = SimpleNamespace(prompt="用户提问", contexts=[], extra_user_content_parts=[])
        event = SimpleNamespace()
        published = await service._publish_reply_memory_context(
            ctx,
            req,
            event=event,
            injection=injection,
            slot_map=slot_map,
            strategy_id="existing.search_context_slots",
        )
        self.assertTrue(published)
        state = req.memory_companion_injection_state
        self.assertTrue(state["injected"])
        self.assertEqual("", state["reason_code"])
        self.assertIn("m-priv-stable", state["injected_memory_ids"])
        self.assertIn(f"timeline_{group_self_id}", state["injected_memory_ids"])

        # Global allow_group_public_in_private=True also validates while honoring cross_window_excluded_groups
        service.config.raw["visibility"]["allow_group_public_in_private"] = True
        service.config.raw.setdefault("conversation_memory_advanced", {})["cross_window_excluded_groups"] = "g_denied"
        current_global, _ = await service._validate_reply_memory_refs(ctx, injection.memory_refs, slot_map)
        self.assertTrue(current_global)

    async def test_validate_reply_memory_refs_rejects_denied_wrong_user_and_deleted_cross_window_rows(self) -> None:
        service = self.make_service()
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        start_iso = (now - timedelta(hours=12)).isoformat()
        end_iso = (now + timedelta(hours=12)).isoformat()

        group_self_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g_allow",
            scope="group",
            subject_id="u_alpha",
            object_id="g_allow",
            content="我今天下午去琴行调试乐器",
            metadata={
                "platform": "qq",
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "persona_id": "persona-main",
                "participant_user_id": "u_alpha",
                "sender_name": "测试用户甲",
            },
            occurred_at=now_iso,
        )
        other_user_group_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g_allow",
            scope="group",
            subject_id="u_other",
            object_id="g_allow",
            content="路人甲在群里聊的私事",
            metadata={
                "platform": "qq",
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "persona_id": "persona-main",
                "participant_user_id": "u_other",
                "sender_name": "测试路人",
            },
            occurred_at=now_iso,
        )
        bot_group_id = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id="qq:GroupMessage:g_allow",
            scope="group",
            subject_id="b1",
            object_id="g_allow",
            content="机器人自己在群里的回复",
            metadata={
                "platform": "qq",
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "persona_id": "persona-main",
            },
            occurred_at=now_iso,
        )
        other_bot_group_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g_allow",
            scope="group",
            subject_id="u_alpha",
            object_id="g_allow",
            content="发给另一个机器人的群消息",
            metadata={
                "platform": "qq",
                "bot_id": "b_other",
                "owner_bot_id": "b_other",
                "persona_id": "persona-main",
                "participant_user_id": "u_alpha",
            },
            occurred_at=now_iso,
        )
        await service.store.upsert_acl_rule(
            owner_scope="group",
            owner_id="g_allow",
            reader_scope="private",
            reader_id="u_alpha",
            effect="allow",
        )

        ctx = SessionContext(
            session_id="qq:FriendMessage:u_alpha",
            scope="private",
            platform="qq",
            user_id="u_alpha",
            user_name="测试用户甲",
            bot_id="b1",
            persona_id="persona-main",
            message_id="turn-priv-deny-1",
            message_text="今天下午有什么安排",
        )
        day_intent = TimeIntent(
            active=True,
            label="今天",
            source="test",
            start_at=start_iso,
            end_at=end_iso,
            display_start=now.strftime("%Y-%m-%d"),
            display_end=now.strftime("%Y-%m-%d"),
        )
        slot_map: dict[str, list[SearchResult]] = {}
        await service._add_time_window_timeline_slot(ctx, slot_map, day_intent)
        injection = service.injection.compose(
            ctx,
            service._flatten_slot_map(slot_map),
            max_chars=3200,
            slot_sections=service._slot_sections(slot_map),
        )
        valid_before, _ = await service._validate_reply_memory_refs(ctx, injection.memory_refs, slot_map)
        self.assertTrue(valid_before)

        # 1. strict_session_only blocks cross-window group timeline rows
        strict_ctx = SessionContext(
            session_id=ctx.session_id,
            scope=ctx.scope,
            platform=ctx.platform,
            user_id=ctx.user_id,
            user_name=ctx.user_name,
            bot_id=ctx.bot_id,
            persona_id=ctx.persona_id,
            strict_session_only=True,
        )
        valid_strict, _ = await service._validate_reply_memory_refs(strict_ctx, injection.memory_refs, slot_map)
        self.assertFalse(valid_strict)

        # 2. Forged slot_map referencing another user's row, bot_response, or foreign-bot row must be rejected
        for forbidden_id in (other_user_group_id, bot_group_id, other_bot_group_id):
            row = (await service.store.get_timeline_by_ids([forbidden_id]))[forbidden_id]
            forged_record = service._timeline_row_as_memory(ctx, row)
            self.assertIsNotNone(forged_record)
            assert forged_record is not None
            forged_slots = {
                "time_window_timeline": [
                    SearchResult(memory=forged_record, score=1.0, reason="time_window_timeline")
                ]
            }
            forged_inj = service.injection.compose(
                ctx,
                [forged_slots["time_window_timeline"][0]],
                max_chars=3200,
                slot_sections=service._slot_sections(forged_slots),
            )
            valid_forged, _ = await service._validate_reply_memory_refs(ctx, forged_inj.memory_refs, forged_slots)
            self.assertFalse(valid_forged, f"expected forbidden row {forbidden_id} to fail validation")

        # 3. Switching ACL rule from allow -> deny blocks validation & fails closed in publish
        await service.store.upsert_acl_rule(
            owner_scope="group",
            owner_id="g_allow",
            reader_scope="private",
            reader_id="u_alpha",
            effect="deny",
        )
        valid_after_deny, _ = await service._validate_reply_memory_refs(ctx, injection.memory_refs, slot_map)
        self.assertFalse(valid_after_deny)
        req = SimpleNamespace(prompt="用户提问", contexts=[], extra_user_content_parts=[])
        event = SimpleNamespace()
        published = await service._publish_reply_memory_context(
            ctx,
            req,
            event=event,
            injection=injection,
            slot_map=slot_map,
            strategy_id="existing.search_context_slots",
        )
        self.assertFalse(published)
        self.assertFalse(req.memory_companion_injection_state["injected"])
        self.assertEqual("memory_changed_or_unavailable", req.memory_companion_injection_state["reason_code"])

        # 4. Re-allowing ACL, modifying content or deleting the timeline row still fails validation cleanly
        await service.store.upsert_acl_rule(
            owner_scope="group",
            owner_id="g_allow",
            reader_scope="private",
            reader_id="u_alpha",
            effect="allow",
        )
        with service.store._lock:
            service.store._conn.execute(
                "UPDATE timeline SET content = ? WHERE id = ?",
                ("已改口的群消息内容", group_self_id),
            )
            service.store._conn.commit()
        valid_after_edit, _ = await service._validate_reply_memory_refs(ctx, injection.memory_refs, slot_map)
        self.assertFalse(valid_after_edit)

        with service.store._lock:
            service.store._conn.execute("DELETE FROM timeline WHERE id = ?", (group_self_id,))
            service.store._conn.commit()
        valid_after_delete, _ = await service._validate_reply_memory_refs(ctx, injection.memory_refs, slot_map)
        self.assertFalse(valid_after_delete)

    async def test_validate_reply_memory_refs_accepts_authorized_explicit_linked_cross_private_memory(self) -> None:
        service = self.make_service()
        now_iso = datetime.now(timezone.utc).isoformat()
        mem_b = MemoryRecord(
            id="m-linked-b-reply",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u_beta", name="测试用户乙"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:u_beta",
            platform="qq",
            subject_person_id="person_bbbbbbbbbbbbbbbbbbbbbbbb",
            identity_assurance="explicit_linked",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="测试用户乙分享了一份安静的咖啡馆清单。",
            importance=0.9,
            confidence=0.92,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "b1"},
        )
        await service.store.insert_memory(mem_b)
        await service.store.upsert_acl_rule(
            owner_scope="private",
            owner_id="u_beta",
            reader_scope="private",
            reader_id="u_alpha",
            effect="allow",
        )
        ctx_a = self._private_ctx(
            "u_alpha",
            user_name="测试用户甲",
            bot_id="b1",
            platform="qq",
            subject_person_id="person_aaaaaaaaaaaaaaaaaaaaaaaa",
            identity_assurance="explicit_linked",
            message_text="测试用户乙推荐了什么咖啡馆",
        )
        db_mem = await service.store.get_memory("m-linked-b-reply")
        self.assertIsNotNone(db_mem)
        assert db_mem is not None
        slot_map = {"stable_memory": [SearchResult(memory=db_mem, score=0.9, reason="mention")]}
        injection = service.injection.compose(
            ctx_a,
            [slot_map["stable_memory"][0]],
            max_chars=3200,
            slot_sections=service._slot_sections(slot_map),
        )
        valid, _ = await service._validate_reply_memory_refs(ctx_a, injection.memory_refs, slot_map)
        self.assertTrue(valid)

        # Archiving the memory must immediately invalidate reply memory refs
        self.assertEqual(1, await service.store.archive_memories(["m-linked-b-reply"], reason="test_archive"))
        valid_archived, _ = await service._validate_reply_memory_refs(ctx_a, injection.memory_refs, slot_map)
        self.assertFalse(valid_archived)


if __name__ == "__main__":
    unittest.main()

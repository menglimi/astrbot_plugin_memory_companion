"""Regression tests for raw slash-command filtering, begin_dialogs skipping, and /reset window isolation."""
from __future__ import annotations

import ast
import importlib
import inspect
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from core.astrbot_compat import is_static_begin_dialog_context_item  # noqa: E402
from core.capture_runtime import CaptureRuntime  # noqa: E402
from core.identity import (  # noqa: E402
    event_indicates_context_reset,
    event_looks_like_command,
    extract_raw_event_message_texts,
    has_command_prefix,
)
from core.models import EntityRef, MemoryRecord, SessionContext  # noqa: E402
from core.service import MemoryCompanionService  # noqa: E402
from core.turn_signal import analyze_turn_signal  # noqa: E402


class Plain:
    """Minimal stand-in for AstrBot's Plain message component."""

    def __init__(self, text: str) -> None:
        self.text = text


class At:
    """Minimal stand-in for AstrBot's At message component."""

    def __init__(self, qq: str) -> None:
        self.qq = qq


class _FakeMessageObj:
    def __init__(
        self,
        *,
        message_id: str = "msg-1",
        message: list | None = None,
        message_str: str | None = None,
        raw_message=None,
        timestamp: float | None = None,
    ) -> None:
        self.message_id = message_id
        self.message = list(message) if message is not None else []
        if message_str is not None:
            self.message_str = message_str
        self.raw_message = raw_message
        self.timestamp = timestamp


class _FakeEvent:
    def __init__(
        self,
        *,
        session_id: str = "qq:FriendMessage:u100",
        message_str: str = "",
        raw_components: list | None = None,
        raw_message_str: str | None = None,
        raw_message=None,
        user_id: str = "u100",
        user_name: str = "小星",
        group_id: str = "",
        bot_id: str = "bot1",
        platform: str = "qq",
        message_id: str = "msg-1",
        is_at_or_wake_command: bool = False,
        extras: dict | None = None,
    ) -> None:
        self.unified_msg_origin = session_id
        self.message_str = message_str
        self._user_id = user_id
        self._user_name = user_name
        self._group_id = group_id
        self._bot_id = bot_id
        self._platform = platform
        self.is_at_or_wake_command = is_at_or_wake_command
        self.is_wake = is_at_or_wake_command
        self._extras = dict(extras or {})
        self.message_obj = _FakeMessageObj(
            message_id=message_id,
            message=raw_components,
            message_str=raw_message_str,
            raw_message=raw_message,
        )

    def get_platform_name(self) -> str:
        return self._platform

    def get_sender_id(self) -> str:
        return self._user_id

    def get_sender_name(self) -> str:
        return self._user_name

    def get_group_id(self) -> str:
        return self._group_id

    def get_self_id(self) -> str:
        return self._bot_id

    def get_message_str(self) -> str:
        return self.message_str

    def get_messages(self) -> list:
        return list(self.message_obj.message)

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self._extras[key] = value


class _FakeProviderRequest:
    def __init__(self, *, prompt: str = "", contexts: list | None = None) -> None:
        self.prompt = prompt
        self.system_prompt = ""
        self.contexts = list(contexts) if contexts is not None else []
        self.extra_user_content_parts = []
        self.func_tool = None


class _FakeLLMResponse:
    def __init__(self, text: str) -> None:
        self.role = "assistant"
        self.completion_text = text
        self.tools_call_name = None
        self.tools_call_extra_content = None


class ResetCommandFilterAndWindowIsolationTests(unittest.IsolatedAsyncioTestCase):
    def make_service(
        self,
        config: dict | None = None,
        *,
        with_capture_runtime: bool = False,
    ) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        base_config: dict = {
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "capture_bot_responses": True,
                "extract_stable_facts": False,
                "record_relationship_edges": False,
                "reliable_sources_enabled": with_capture_runtime,
                "source_capture_enabled": with_capture_runtime,
            },
            "conversation_memory": {
                "enabled": True,
                "capture_private_messages": True,
                "capture_group_messages": True,
            },
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 20,
            },
            "portrait": {
                "daily_dispatch_enabled": False,
            },
            "private_companion_bridge": {
                "cross_window_emotional_continuity_enabled": True,
                "legacy_emotion_compatibility_enabled": True,
            },
            "context_orchestration": {
                "recent_fact_guard_enabled": True,
                "recent_fact_guard_hours": 3,
                "contextual_query_expansion_enabled": True,
                "cross_window_continuity_enabled": True,
                "cross_window_group_to_private_enabled": True,
                "cross_window_recent_minutes": 30,
            },
        }
        if config:
            for section, values in config.items():
                if isinstance(values, dict) and isinstance(base_config.get(section), dict):
                    base_config[section].update(values)
                else:
                    base_config[section] = values
        service = MemoryCompanionService(
            context=None,
            config=base_config,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        service._background_grace_seconds = 0
        if with_capture_runtime:
            service.capture = CaptureRuntime(service)
        self.addCleanup(service.close)
        return service

    async def _flush_capture_tasks(self, service: MemoryCompanionService) -> None:
        for _ in range(5):
            pending = [
                task
                for task in list(getattr(service, "_background_tasks", set()) or ())
                if not task.done() and "capture-async" in (task.get_name() or "")
            ]
            if not pending:
                break
            await self._await_tasks(pending)

    @staticmethod
    async def _await_tasks(tasks: list) -> None:
        import asyncio

        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # 1. Raw slash command filtering (post AstrBot waking_check stripping)
    # ------------------------------------------------------------------

    def test_raw_command_detector_handles_stripped_slash_and_preserves_prose(self) -> None:
        # AstrBot waking_check strips leading '/' from event.message_str -> "reset",
        # while message_obj.message retains Plain("/reset").
        for stripped, raw_cmd in (
            ("reset", "/reset"),
            ("new", "/new"),
            ("switch 2", "/switch 2"),
            ("help", "/help"),
            ("mcomp status", "/mcomp status"),
            ("reset", "／reset"),
            ("help", "!help"),
        ):
            ev = _FakeEvent(
                message_str=stripped,
                raw_components=[Plain(raw_cmd)],
                is_at_or_wake_command=True,
            )
            self.assertTrue(event_looks_like_command(ev, stripped), raw_cmd)
            self.assertIn(raw_cmd, extract_raw_event_message_texts(ev))

        # Group @bot /reset with leading At component.
        ev_at = _FakeEvent(
            session_id="qq:GroupMessage:g1",
            group_id="g1",
            message_str="reset",
            raw_components=[At("bot1"), Plain(" /reset")],
            is_at_or_wake_command=True,
        )
        self.assertTrue(event_looks_like_command(ev_at, "reset"))

        # OneBot CQ reply + at in raw_message dict.
        ev_cq = _FakeEvent(
            message_str="reset",
            raw_components=[],
            raw_message={"raw_message": "[CQ:reply,id=42][CQ:at,qq=999] /reset"},
        )
        self.assertTrue(event_looks_like_command(ev_cq, "reset"))

        # Raw message_obj.message_str fallback when components are absent.
        ev_msg_str = _FakeEvent(
            message_str="new",
            raw_components=[],
            raw_message_str="/new",
        )
        self.assertTrue(event_looks_like_command(ev_msg_str, "new"))

        # Host context reset extra marker alone is recognized as a command.
        ev_marker = _FakeEvent(
            message_str="reset",
            raw_components=[],
            extras={"_clean_group_context_session": True},
        )
        self.assertTrue(event_indicates_context_reset(ev_marker))
        self.assertTrue(event_looks_like_command(ev_marker, "reset"))

        # Natural human prose containing "reset" or mid-sentence "/reset" MUST NOT be blocked!
        for prose in (
            "我想 reset 一下心态",
            "帮我 reset 电脑",
            "reset是什么",
            "帮我看看 /reset 怎么用",
            "小爱 今天天气怎么样",
        ):
            ev_prose = _FakeEvent(
                message_str=prose,
                raw_components=[Plain(prose)],
                raw_message_str=prose,
                is_at_or_wake_command=True,
            )
            self.assertFalse(event_looks_like_command(ev_prose, prose), prose)
            self.assertFalse(has_command_prefix(prose), prose)

        # Text wake-prefix stripped by AstrBot (e.g., "小爱 今天天气怎么样" -> "今天天气怎么样").
        ev_text_wake = _FakeEvent(
            message_str="今天天气怎么样",
            raw_components=[Plain("小爱 今天天气怎么样")],
            raw_message_str="小爱 今天天气怎么样",
            is_at_or_wake_command=True,
        )
        self.assertFalse(event_looks_like_command(ev_text_wake, "今天天气怎么样"))

    async def test_slash_wake_message_still_reaches_capture(self) -> None:
        service = self.make_service(with_capture_runtime=True)
        await service.initialize_database()
        session_id = "qq:FriendMessage:u100"
        observer = SimpleNamespace(handler_full_name="memory.observe")
        command = SimpleNamespace(handler_full_name="astrbot.help")
        ordinary = _FakeEvent(
            message_id="wake-question",
            message_str="今天天气怎么样",
            raw_components=[Plain("/ 今天天气怎么样")],
            extras={"activated_handlers": [observer], "handlers_parsed_params": {}},
        )
        help_event = _FakeEvent(
            message_id="actual-command",
            message_str="help",
            raw_components=[Plain("/help")],
            extras={
                "activated_handlers": [observer, command],
                "handlers_parsed_params": {"astrbot.help": {}},
            },
        )

        self.assertFalse(event_looks_like_command(ordinary, ordinary.message_str))
        self.assertTrue(event_looks_like_command(help_event, help_event.message_str))
        await service.handle_group_message(ordinary)
        await service.handle_group_message(help_event)

        receipt = await service.capture.incoming(ordinary)
        self.assertEqual("committed", receipt["status"])
        self.assertIsNone(await service.capture.incoming(help_event))
        rows = await service.store.recent_timeline(limit=10, scope="private", session_id=session_id)
        self.assertEqual(["wake-question"], [row["message_id"] for row in rows])

    async def test_same_second_capture_is_ordered_by_observation_time(self) -> None:
        service = self.make_service(with_capture_runtime=True)
        await service.initialize_database()
        session_id = "qq:FriendMessage:u100"
        second = datetime.now(timezone.utc).replace(microsecond=0)
        reset_at = second.replace(microsecond=500_000)
        for message_id, usec in (("before-reset", 200_000), ("after-reset", 800_000)):
            event = _FakeEvent(
                message_id=message_id,
                message_str=f"{message_id} 的消息",
                raw_components=[Plain(f"{message_id} 的消息")],
            )
            event.message_obj.timestamp = second.timestamp()
            event._memory_companion_capture_observed_at = second.replace(microsecond=usec).isoformat()
            receipt = await service.capture.incoming(event)
            self.assertEqual("committed", receipt["status"])

        service.mark_window_reset(session_id, reset_at=reset_at)
        rows = await service.store.recent_timeline(limit=10, scope="private", session_id=session_id)
        self.assertEqual(2, len(rows))
        self.assertEqual(
            ["after-reset"],
            [row["message_id"] for row in service._filter_rows_after_window_reset(session_id, rows)],
        )

    async def test_stripped_slash_commands_never_enter_timeline_or_summaries(self) -> None:
        service = self.make_service(with_capture_runtime=True)
        await service.initialize_database()
        session_id = "qq:FriendMessage:u-cmd-priv"
        group_session_id = "qq:GroupMessage:g-cmd-grp"

        # 1) Private & group observer hooks with AstrBot-stripped slash commands.
        for idx, (stripped, raw_cmd) in enumerate(
            (
                ("reset", "/reset"),
                ("new", "/new"),
                ("switch 2", "/switch 2"),
                ("help", "/help"),
            ),
            start=1,
        ):
            priv_ev = _FakeEvent(
                session_id=session_id,
                user_id="u-cmd-priv",
                message_id=f"priv-cmd-{idx}",
                message_str=stripped,
                raw_components=[Plain(raw_cmd)],
                raw_message_str=raw_cmd,
                is_at_or_wake_command=True,
            )
            await service.handle_group_message(priv_ev)
            req = _FakeProviderRequest(prompt=stripped)
            await service.handle_llm_request(priv_ev, req)
            await self._flush_capture_tasks(service)
            await service.handle_llm_response(priv_ev, _FakeLLMResponse("会话已重置。"))

            grp_ev = _FakeEvent(
                session_id=group_session_id,
                group_id="g-cmd-grp",
                user_id="u-cmd-grp",
                message_id=f"grp-cmd-{idx}",
                message_str=stripped,
                raw_components=[At("bot1"), Plain(f" {raw_cmd}")],
                is_at_or_wake_command=True,
            )
            await service.handle_group_message(grp_ev)

        priv_rows = await service.store.recent_timeline(limit=20, scope="private", session_id=session_id)
        grp_rows = await service.store.recent_timeline(limit=20, scope="group", session_id=group_session_id)
        self.assertEqual([], priv_rows)
        self.assertEqual([], grp_rows)

        # 2) Normal prose containing "reset" IS captured cleanly!
        for idx, prose in enumerate(("我想 reset 一下心态", "帮我 reset 电脑"), start=1):
            prose_ev = _FakeEvent(
                session_id=session_id,
                user_id="u-cmd-priv",
                message_id=f"prose-{idx}",
                message_str=prose,
                raw_components=[Plain(prose)],
                raw_message_str=prose,
                is_at_or_wake_command=True,
            )
            await service.handle_group_message(prose_ev)

        await service.flush_observation_queues()
        captured_rows = await service.store.recent_timeline(limit=20, scope="private", session_id=session_id)
        captured_texts = {row["content"] for row in captured_rows}
        self.assertIn("我想 reset 一下心态", captured_texts)
        self.assertIn("帮我 reset 电脑", captured_texts)
        self.assertEqual(2, len(captured_rows))

    # ------------------------------------------------------------------
    # 2. Filter _no_save / _is_begin_dialog persona examples from req.contexts
    # ------------------------------------------------------------------

    def test_is_static_begin_dialog_context_item_variants(self) -> None:
        self.assertTrue(is_static_begin_dialog_context_item({"role": "user", "content": "x", "_no_save": True}))
        self.assertTrue(is_static_begin_dialog_context_item({"role": "assistant", "content": "y", "_is_begin_dialog": True}))
        self.assertTrue(is_static_begin_dialog_context_item({"role": "user", "content": "x", "extra": {"_no_save": True}}))
        self.assertTrue(is_static_begin_dialog_context_item({"role": "user", "content": "x", "metadata": {"_is_begin_dialog": True}}))
        self.assertTrue(is_static_begin_dialog_context_item(SimpleNamespace(role="user", content="x", _no_save=True)))
        self.assertTrue(is_static_begin_dialog_context_item(SimpleNamespace(role="assistant", content="y", _is_begin_dialog=True)))
        self.assertFalse(is_static_begin_dialog_context_item({"role": "user", "content": "正常消息"}))
        self.assertFalse(is_static_begin_dialog_context_item(SimpleNamespace(role="assistant", content="正常回复")))

    async def test_contextual_expansion_skips_static_begin_dialogs_without_mutating_req(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-begin",
            scope="private",
            platform="qq",
            user_id="u-begin",
            user_name="小星",
            bot_id="bot1",
            message_text="还有呢？",
        )
        # Only static begin_dialogs in req.contexts (e.g. immediately after /reset):
        # static example anchors MUST NOT leak into the expanded query.
        req_only_static = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "你平时喜欢研究量子咖啡机吗？", "_no_save": True},
                {"role": "assistant", "content": "当然，我还常去火星观测站喝手冲！", "_is_begin_dialog": True},
                SimpleNamespace(role="user", content="银河航线时刻表呢？", _no_save=True),
            ]
        )
        original_snapshot = deepcopy(req_only_static.contexts)
        intent = service.intent_builder.build(ctx, req=req_only_static)
        expanded = await service._expand_contextual_retrieval_intent(
            ctx,
            intent,
            analyze_turn_signal(ctx.message_text),
            req=req_only_static,
        )
        self.assertEqual("还有呢？", expanded.query)
        for leaked in ("量子", "咖啡机", "火星", "观测站", "银河", "航线"):
            self.assertNotIn(leaked, expanded.query)
        self.assertEqual(original_snapshot, req_only_static.contexts)

        # Mix of static begin_dialogs + real user/assistant turns: ONLY real turns are used.
        req_mixed = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "人设示例：量子咖啡机与火星观测站", "_no_save": True},
                {"role": "assistant", "content": "人设示例答复：火星手冲豆", "_is_begin_dialog": True},
                {"role": "user", "content": "我们刚才讨论的蓝绿发布灰度方案还差一步。"},
                {"role": "assistant", "content": "蓝绿发布可以先做小流量灰度验证。"},
            ]
        )
        intent_mixed = service.intent_builder.build(ctx, req=req_mixed)
        expanded_mixed = await service._expand_contextual_retrieval_intent(
            ctx,
            intent_mixed,
            analyze_turn_signal(ctx.message_text),
            req=req_mixed,
        )
        self.assertTrue("蓝绿" in expanded_mixed.query or "灰度" in expanded_mixed.query)
        self.assertNotIn("量子", expanded_mixed.query)
        self.assertNotIn("火星", expanded_mixed.query)

    # ------------------------------------------------------------------
    # 3. Honor AstrBot /reset (_clean_group_context_session) window boundary
    # ------------------------------------------------------------------

    async def test_main_on_decorating_result_hook_wiring_and_lifecycle_guards(self) -> None:
        main_source = (ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(main_source)
        found_hook = None
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_decorating_result":
                found_hook = node
                break
        self.assertIsNotNone(found_hook)
        has_priority_decorator = any(
            isinstance(dec, ast.Call)
            and (
                (isinstance(dec.func, ast.Attribute) and dec.func.attr == "on_decorating_result")
                or (isinstance(dec.func, ast.Name) and dec.func.id == "_on_decorating_result")
            )
            and any(
                kw.arg == "priority"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == 100000
                for kw in dec.keywords
            )
            for dec in found_hook.decorator_list
        )
        self.assertTrue(has_priority_decorator)

        main_mod = importlib.import_module("astrbot_plugin_memory_companion.main")
        # Verify _on_decorating_result delegates to real filter.on_decorating_result
        # and degrades cleanly when filter is a minimal stub lacking that hook.
        orig_filter = main_mod.filter
        try:
            recorded: list[tuple[tuple, dict]] = []
            def _fake_deco(*a, **kw):
                recorded.append((a, kw))
                return lambda fn: fn
            main_mod.filter = SimpleNamespace(on_decorating_result=_fake_deco)
            sentinel = object()
            self.assertIs(sentinel, main_mod._on_decorating_result(priority=100000)(sentinel))
            self.assertEqual([((), {"priority": 100000})], recorded)
            main_mod.filter = SimpleNamespace()
            self.assertIs(sentinel, main_mod._on_decorating_result(priority=100000)(sentinel))
        finally:
            main_mod.filter = orig_filter
        plugin = main_mod.MemoryCompanionPlugin.__new__(main_mod.MemoryCompanionPlugin)
        service = self.make_service()
        plugin.service = service
        plugin._terminated = False
        plugin._init_failed = False

        handler = inspect.unwrap(main_mod.MemoryCompanionPlugin.on_decorating_result)
        session_id = "qq:FriendMessage:u-hook-reset"

        # Non-reset event does nothing and does NOT touch DB.
        service.initialize_database = AsyncMock(side_effect=AssertionError("must not init DB"))
        normal_ev = _FakeEvent(session_id=session_id, message_str="晚安")
        await handler(plugin, normal_ev)
        self.assertIsNone(service.get_window_reset_at(session_id))

        # Terminated plugin ignores reset event.
        plugin._terminated = True
        reset_ev = _FakeEvent(
            session_id=session_id,
            message_str="reset",
            raw_components=[Plain("/reset")],
            extras={"_clean_group_context_session": True},
        )
        await handler(plugin, reset_ev)
        self.assertIsNone(service.get_window_reset_at(session_id))

        # Active plugin observes _clean_group_context_session=True and sets window_reset_at!
        plugin._terminated = False
        await handler(plugin, reset_ev)
        self.assertIsNotNone(service.get_window_reset_at(session_id))

    async def test_window_reset_isolates_recent_fact_guard_and_contextual_fallback(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        session_id = "qq:FriendMessage:u-reset-iso"
        now = datetime.now(timezone.utc)
        t_pre = (now - timedelta(minutes=10)).isoformat(timespec="seconds")
        t_reset = now - timedelta(minutes=5)
        t_post = (now - timedelta(minutes=1)).isoformat(timespec="seconds")

        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-reset-iso",
            object_id="u-reset-iso",
            content="我刚吃过红烧牛肉面。你还记得我们讨论的蓝绿发布方案吗？",
            occurred_at=t_pre,
            metadata={"message_id": "m-pre-1", "bot_id": "bot1"},
        )

        ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform="qq",
            user_id="u-reset-iso",
            user_name="小星",
            bot_id="bot1",
            message_id="m-cur",
            message_text="还有呢？",
        )

        # Before /reset: both _recent_fact_guard_context and empty-context expansion see pre-reset row.
        guard_before = await service._recent_fact_guard_context(ctx)
        self.assertIn("红烧牛肉面", guard_before)

        req_empty = _FakeProviderRequest(
            contexts=[{"role": "user", "content": "人设示例：量子咖啡机", "_no_save": True}]
        )
        expanded_before = await service._expand_contextual_retrieval_intent(
            ctx,
            service.intent_builder.build(ctx, req=req_empty),
            analyze_turn_signal(ctx.message_text),
            req=req_empty,
        )
        self.assertTrue("蓝绿" in expanded_before.query or "灰度" in expanded_before.query)

        # Apply /reset window boundary at t_reset!
        service.mark_window_reset(session_id, reset_at=t_reset)

        # Immediately after /reset: pre-reset rows are completely isolated.
        self.assertEqual("", await service._recent_fact_guard_context(ctx))
        self.assertIsNone(await service._previous_context_gap_minutes(ctx))
        expanded_after = await service._expand_contextual_retrieval_intent(
            ctx,
            service.intent_builder.build(ctx, req=req_empty),
            analyze_turn_signal(ctx.message_text),
            req=req_empty,
        )
        self.assertEqual("还有呢？", expanded_after.query)
        self.assertNotIn("蓝绿", expanded_after.query)
        self.assertNotIn("量子", expanded_after.query)

        # Post-reset row IS visible in both _recent_fact_guard_context and empty-context expansion!
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-reset-iso",
            object_id="u-reset-iso",
            content="晚饭刚喝了小米粥。你还记得我们计划的青城山徒步路线吗？",
            occurred_at=t_post,
            metadata={"message_id": "m-post-1", "bot_id": "bot1"},
        )
        guard_post = await service._recent_fact_guard_context(ctx)
        self.assertIn("小米粥", guard_post)
        self.assertNotIn("红烧牛肉面", guard_post)
        self.assertIsNotNone(await service._previous_context_gap_minutes(ctx))

        expanded_post = await service._expand_contextual_retrieval_intent(
            ctx,
            service.intent_builder.build(ctx, req=req_empty),
            analyze_turn_signal(ctx.message_text),
            req=req_empty,
        )
        self.assertTrue("青城山" in expanded_post.query or "徒步" in expanded_post.query or "小米粥" in expanded_post.query)
        self.assertNotIn("蓝绿", expanded_post.query)

    async def test_window_reset_clears_and_gates_cross_window_emotional_hints(self) -> None:
        service = self.make_service()
        session_a = "qq:FriendMessage:u-emo"
        session_b = "qq:FriendMessage:u-emo-alt"
        now = time.time()

        def _emo_event(ev_id: str, ts: float, event_type: str = "scar_touched") -> dict:
            return {
                "id": ev_id,
                "event_type": event_type,
                "bot_id": "bot1",
                "scope": "private",
                "platform": "qq",
                "actor_ref": {"kind": "user", "id": "u-emo"},
                "target_ref": {"kind": "bot", "id": "bot1"},
                "ts": ts,
                "energy_delta": -0.2,
                "mood_hint": "reflective",
            }

        service._emotional_event_queue[session_a] = [_emo_event("emo-pre-1", now - 120.0, "scar_touched")]
        ctx_b = SessionContext(
            session_id=session_b,
            scope="private",
            platform="qq",
            user_id="u-emo",
            bot_id="bot1",
        )
        # Before reset: session_b sees cross-window emotional residue from session_a.
        self.assertTrue(service._get_cross_window_emotional_hint(ctx_b))

        # Case 1: Resetting session_b suppresses pre-reset cues from session_a.
        service.mark_window_reset(session_b, reset_at=datetime.fromtimestamp(now - 60.0, tz=timezone.utc))
        self.assertEqual("", service._get_cross_window_emotional_hint(ctx_b))

        # A fresh post-reset cue in session_a (ts > session_b reset_at) IS visible again.
        service._emotional_event_queue[session_a].append(_emo_event("emo-post-1", now - 10.0, "warm_memory"))
        hint_post = service._get_cross_window_emotional_hint(ctx_b)
        self.assertIn("温暖", hint_post)
        self.assertNotIn("旧事", hint_post)

        # Case 2: Resetting session_a purges session_a's pre-reset queue immediately.
        service.mark_window_reset(session_a, reset_at=datetime.fromtimestamp(now, tz=timezone.utc))
        self.assertEqual([], service._emotional_event_queue.get(session_a, []))
        self.assertEqual([], service.bridge_get_emotional_events(session_id=session_a))
        self.assertEqual("", service._get_cross_window_emotional_hint(ctx_b))

    async def test_long_term_stable_and_core_memory_survive_window_reset_intact(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        session_id = "qq:FriendMessage:u-durable"
        now = datetime.now(timezone.utc)
        t_pre = (now - timedelta(minutes=8)).isoformat(timespec="seconds")

        # Seed durable stable_memory + core_memory + pre-reset short-term timeline row.
        stable_rec = MemoryRecord(
            id="mem_durable_allergy",
            memory_type="user_profile",
            scope="private",
            session_id=session_id,
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            subject=EntityRef(kind="user", id="u-durable", name="小星"),
            object=EntityRef(kind="user", id="u-durable", name="小星"),
            content="小星对花生严重过敏，点餐和零食必须避开花生。",
            evidence="用户明确告知过敏体质",
            importance=0.92,
            confidence=0.95,
            owner_bot_id="bot1",
            durability="durable",
            metadata={"bot_id": "bot1", "owner_bot_id": "bot1"},
        )
        core_rec = MemoryRecord(
            id="mem_core_style",
            memory_type="core_memory",
            scope="private",
            session_id=session_id,
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            subject=EntityRef(kind="user", id="u-durable", name="小星"),
            object=EntityRef.bot_self("bot1"),
            content="回复时保持自然温暖、简洁直接的风格。",
            evidence="panel",
            importance=0.95,
            confidence=1.0,
            owner_bot_id="bot1",
            durability="pinned",
            review_status="manual",
            metadata={
                "bot_id": "bot1",
                "owner_bot_id": "bot1",
                "core_memory": True,
                "core_enabled": True,
                "core_scope": "private",
                "core_kind": "rule",
                "core_priority": 90,
                "target_id": "u-durable",
                "core_label": "沟通风格",
            },
        )
        await service.store.insert_memory(stable_rec)
        await service.store.save_core_memory(core_rec, expected_revision=0)
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-durable",
            object_id="u-durable",
            content="刚吃过重庆老火锅，辣得冒汗。",
            occurred_at=t_pre,
            metadata={"message_id": "m-hotpot", "bot_id": "bot1"},
        )

        # Trigger host /reset via handle_decorating_result!
        reset_ev = _FakeEvent(
            session_id=session_id,
            user_id="u-durable",
            message_str="reset",
            raw_components=[Plain("/reset")],
            extras={"_clean_group_context_session": True},
        )
        self.assertTrue(await service.handle_decorating_result(reset_ev))

        # Immediately after /reset, user asks about their allergy in a brand-new window
        # (with only static persona begin_dialogs in req.contexts).
        turn_ev = _FakeEvent(
            session_id=session_id,
            user_id="u-durable",
            message_id="m-after-reset",
            message_str="帮我确认一下我对花生过敏的忌口注意事项",
            raw_components=[Plain("帮我确认一下我对花生过敏的忌口注意事项")],
        )
        req = _FakeProviderRequest(
            prompt="帮我确认一下我对花生过敏的忌口注意事项",
            contexts=[
                {"role": "user", "content": "人设示例：量子咖啡机", "_no_save": True},
                {"role": "assistant", "content": "人设示例回复", "_is_begin_dialog": True},
            ],
        )
        ctx = await service.identity.resolve_event_context(turn_ev)
        await service.inject_memories(ctx, req, event=turn_ev)

        injected_parts = [getattr(part, "text", "") for part in req.extra_user_content_parts]
        injected_surface = "\n".join([getattr(req, "system_prompt", "") or "", req.prompt, *injected_parts])
        # Durable stable_memory & core_memory MUST still be recalled and injected!
        self.assertIn("花生", injected_surface)
        self.assertIn("自然温暖", injected_surface)
        # Pre-reset short-term raw timeline fact MUST NOT leak into <recent_fact_context>!
        self.assertNotIn("重庆老火锅", injected_surface)
        self.assertNotIn("<recent_fact_context>", injected_surface)

    async def test_window_reset_isolates_recent_cross_window_context(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        priv_session = "qq:FriendMessage:u-cw"
        grp_session = "qq:GroupMessage:g-cw"
        now = datetime.now(timezone.utc)
        t_pre = (now - timedelta(minutes=10)).isoformat(timespec="seconds")
        t_reset = now - timedelta(minutes=5)
        t_post = (now - timedelta(minutes=1)).isoformat(timespec="seconds")

        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=grp_session,
            scope="group",
            subject_id="u-cw",
            object_id="g-cw",
            content="群里刚说今晚想去吃烤肉。",
            occurred_at=t_pre,
            metadata={
                "owner_bot_id": "bot1",
                "bot_id": "bot1",
                "platform": "qq",
                "participant_user_id": "u-cw",
            },
        )
        ctx = SessionContext(
            session_id=priv_session,
            scope="private",
            platform="qq",
            user_id="u-cw",
            bot_id="bot1",
            message_text="晚安",
        )
        self.assertIn("烤肉", await service._recent_cross_window_context(ctx))

        service.mark_window_reset(priv_session, reset_at=t_reset)
        self.assertEqual("", await service._recent_cross_window_context(ctx))

        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=grp_session,
            scope="group",
            subject_id="u-cw",
            object_id="g-cw",
            content="群里后来改约周末去看展。",
            occurred_at=t_post,
            metadata={
                "owner_bot_id": "bot1",
                "bot_id": "bot1",
                "platform": "qq",
                "participant_user_id": "u-cw",
            },
        )
        cw_post = await service._recent_cross_window_context(ctx)
        self.assertIn("看展", cw_post)
        self.assertNotIn("烤肉", cw_post)

    async def test_window_reset_boundaries_bounded_lru_ttl_and_clear_hygiene(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        service._WINDOW_RESET_BOUNDARY_MAX = 3
        service._WINDOW_RESET_BOUNDARY_TTL = 100.0

        t0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        service.mark_window_reset("qq:FriendMessage:s1", reset_at=t0, now_monotonic=10.0)
        service.mark_window_reset("qq:FriendMessage:s2", reset_at=t0, now_monotonic=20.0)
        service.mark_window_reset("qq:FriendMessage:s3", reset_at=t0, now_monotonic=30.0)
        # Touch s1 so s2 becomes LRU.
        self.assertEqual(t0, service.get_window_reset_at("qq:FriendMessage:s1", now_monotonic=35.0))
        service.mark_window_reset("qq:FriendMessage:s4", reset_at=t0, now_monotonic=40.0)

        self.assertEqual(3, len(service._window_reset_boundaries))
        self.assertIsNone(service.get_window_reset_at("qq:FriendMessage:s2", now_monotonic=40.0))
        self.assertIsNotNone(service.get_window_reset_at("qq:FriendMessage:s1", now_monotonic=40.0))

        # TTL expiry evicts stale entries.
        self.assertIsNone(service.get_window_reset_at("qq:FriendMessage:s1", now_monotonic=200.0))

        # Scoped clear & full clear remove matching reset boundaries.
        service.mark_window_reset("qq:FriendMessage:u-clear-a", reset_at=t0, now_monotonic=210.0)
        service.mark_window_reset("qq:GroupMessage:g-keep", reset_at=t0, now_monotonic=210.0)
        await service.clear_scoped_memory(target_type="private", user_id="u-clear-a")
        self.assertIsNone(service.get_window_reset_at("qq:FriendMessage:u-clear-a", now_monotonic=215.0))
        self.assertIsNotNone(service.get_window_reset_at("qq:GroupMessage:g-keep", now_monotonic=215.0))

        await service.clear_all_memory_data()
        self.assertEqual(0, len(service._window_reset_boundaries))


if __name__ == "__main__":
    unittest.main()

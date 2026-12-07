from __future__ import annotations

import importlib
import inspect
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.forward_extractor import (
    _fetch_forward_messages,
    extract_forwards,
)
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.qq_history import QQHistoryReader
from astrbot_plugin_memory_companion.core.reply_chain import ReplyChainResolver
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService


LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def _local_ts(iso_local: str) -> int:
    return int(datetime.fromisoformat(iso_local).replace(tzinfo=LOCAL_TZ).timestamp())


class _FakeEvent:
    def __init__(
        self,
        *,
        stopped: bool = False,
        extras: dict | None = None,
        message_str: str = "你好呀",
        message_id: str = "msg-1",
        bot: object | None = None,
        components: list | None = None,
    ) -> None:
        self._stopped = stopped
        self._extras = dict(extras or {})
        self.message_str = message_str
        self.bot = bot
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            message=list(components or []),
            raw_message=message_str,
        )

    def is_stopped(self) -> bool:
        return self._stopped

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def get_messages(self):
        return list(self.message_obj.message)


class NegativeOneBotIdTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_chain_resolves_negative_signed_message_id_as_int_first(self) -> None:
        seen_message_ids: list[object] = []

        async def call_action(action: str, **kwargs):
            self.assertEqual("get_msg", action)
            msg_id = kwargs.get("message_id")
            seen_message_ids.append(msg_id)
            if type(msg_id) is int and msg_id == -2066291913:
                return {
                    "message_id": -2066291913,
                    "sender": {"user_id": "20001", "nickname": "好友A"},
                    "message": [{"type": "text", "data": {"text": "这是原消息内容"}}],
                }
            raise RuntimeError("typed OneBot RPC requires signed int message_id")

        reply_seg = SimpleNamespace(type="Reply", id="-2066291913", data={"id": "-2066291913"})
        event = _FakeEvent(
            bot=SimpleNamespace(api=SimpleNamespace(call_action=call_action)),
            components=[reply_seg],
        )
        resolver = ReplyChainResolver(get_msg_timeout_seconds=1.0)
        chain = await resolver.resolve(event, max_depth=2)

        self.assertEqual([-2066291913], seen_message_ids)
        self.assertEqual(1, len(chain))
        self.assertEqual("-2066291913", chain[0]["message_id"])
        self.assertEqual("这是原消息内容", chain[0]["text"])

    async def test_reply_chain_skips_zero_int_attempt_and_keeps_string_fallback(self) -> None:
        seen_ids: list[object] = []

        async def call_action(action: str, **kwargs):
            seen_ids.append(kwargs.get("message_id"))
            return None

        resolver = ReplyChainResolver(get_msg_timeout_seconds=1.0)
        event = _FakeEvent(bot=SimpleNamespace(api=SimpleNamespace(call_action=call_action)))

        await resolver._get_message_obj_by_id(event, "0")
        await resolver._get_message_obj_by_id(event, "-0")
        await resolver._get_message_obj_by_id(event, "12345")

        self.assertEqual(["0", "-0", 12345, "12345"], seen_ids)

    async def test_forward_extractor_fetches_negative_signed_forward_id_as_int(self) -> None:
        attempts: list[dict] = []

        async def call_action(action: str, **kwargs):
            self.assertEqual("get_forward_msg", action)
            attempts.append(dict(kwargs))
            if type(kwargs.get("id")) is int and kwargs["id"] == -2066291913:
                return {
                    "data": {
                        "messages": [
                            {
                                "sender": {"user_id": "20001", "nickname": "好友A"},
                                "time": 1760000000,
                                "content": [{"type": "text", "data": {"text": "合并转发正文"}}],
                            }
                        ]
                    }
                }
            raise RuntimeError("int forward id required")

        rows = await _fetch_forward_messages(
            call_action,
            "-2066291913",
            deadline_mono=time.monotonic() + 2.0,
        )
        self.assertIsNotNone(rows)
        self.assertEqual(1, len(rows or []))
        self.assertEqual(
            [{"id": "-2066291913"}, {"message_id": "-2066291913"}, {"id": -2066291913}],
            attempts,
        )

        # End-to-end through extract_forwards as well
        fwd_seg = SimpleNamespace(type="Forward", id="-2066291913", data={"id": "-2066291913"})
        event = _FakeEvent(
            bot=SimpleNamespace(api=SimpleNamespace(call_action=call_action)),
            components=[fwd_seg],
        )
        parsed = await extract_forwards(event)
        self.assertIsNotNone(parsed)
        self.assertEqual(1, len(parsed.cards))
        self.assertIn("合并转发正文", parsed.cards[0].summary_text)

    async def test_forward_extractor_does_not_attempt_zero_int_id(self) -> None:
        attempts: list[dict] = []

        async def call_action(action: str, **kwargs):
            attempts.append(dict(kwargs))
            return {}

        await _fetch_forward_messages(call_action, "0", deadline_mono=time.monotonic() + 2.0)
        await _fetch_forward_messages(call_action, "-0", deadline_mono=time.monotonic() + 2.0)

        self.assertEqual(
            [{"id": "0"}, {"message_id": "0"}, {"id": "-0"}, {"message_id": "-0"}],
            attempts,
        )

    async def test_qq_history_sequence_accepts_negative_and_treats_zero_as_unset(self) -> None:
        self.assertEqual(-2066291913, QQHistoryReader._sequence({"message_seq": -2066291913}))
        self.assertEqual(-2066291913, QQHistoryReader._sequence({"msg_seq": "-2066291913"}))
        self.assertEqual(0, QQHistoryReader._sequence({"message_seq": 0}))
        self.assertEqual(-42, QQHistoryReader._sequence({"message_seq": "0", "msg_seq": -42}))
        self.assertEqual(77, QQHistoryReader._sequence({"sequence": 77}))

    async def test_qq_history_read_paginates_with_negative_signed_sequences(self) -> None:
        seen_cursors: list[int] = []

        class _NegativeSeqBot:
            async def call_action(self, action: str, **kwargs):
                if action == "get_login_info":
                    return {"status": "ok", "retcode": 0, "data": {"user_id": 12345, "nickname": "助手"}}
                if action == "get_stranger_info":
                    return {"user_id": 23456, "nickname": "好友"}
                if action != "get_friend_msg_history":
                    raise RuntimeError(f"unexpected action: {action}")
                cursor = int(kwargs.get("message_seq") or 0)
                seen_cursors.append(cursor)
                pages = {
                    0: [
                        self._msg("-2066291912", -2066291912, "2026-07-15T12:00:00", 12345, "范围外"),
                        self._msg("-2066291913", -2066291913, "2026-07-15T11:00:00", 23456, "刚到家"),
                    ],
                    -2066291913: [
                        self._msg("-2066291913", -2066291913, "2026-07-15T11:00:00", 23456, "刚到家"),
                        self._msg("-2066291914", -2066291914, "2026-07-15T10:30:00", 12345, "辛苦啦"),
                    ],
                    -2066291914: [
                        self._msg("-2066291915", -2066291915, "2026-07-15T09:30:00", 23456, "更早消息"),
                    ],
                }
                return {"status": "ok", "retcode": 0, "data": {"messages": pages.get(cursor, [])}}

            @staticmethod
            def _msg(msg_id: str, seq: int, local_time: str, sender_id: int, text: str):
                return {
                    "message_id": msg_id,
                    "message_seq": seq,
                    "time": _local_ts(local_time),
                    "self_id": 12345,
                    "user_id": 23456,
                    "sender": {"user_id": sender_id, "nickname": "助手" if sender_id == 12345 else "好友"},
                    "message": [{"type": "text", "data": {"text": text}}],
                }

        class _Config:
            def int(self, key: str, default: int) -> int:
                return {
                    "historical_chat_import.qq_page_size": 2,
                    "historical_chat_import.qq_max_pages": 10,
                    "historical_chat_import.qq_request_timeout_seconds": 5,
                }.get(key, default)

        platform = SimpleNamespace(
            bot=_NegativeSeqBot(),
            meta=lambda: SimpleNamespace(id="default", name="aiocqhttp"),
        )
        service = SimpleNamespace(
            context=SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[platform])),
            config=_Config(),
        )
        result = await QQHistoryReader(service).read(
            platform_id="default",
            user_id="23456",
            start_at="2026-07-15T10:00",
            end_at="2026-07-15T11:30",
        )

        self.assertEqual([0, -2066291913, -2066291914], seen_cursors)
        self.assertFalse(result["truncated"])
        self.assertTrue(result["read_stats"]["complete"])
        self.assertEqual(["-2066291914", "-2066291913"], [m["source_message_id"] for m in result["messages"]])
        self.assertEqual([-2066291914, -2066291913], [m["source_message_seq"] for m in result["messages"]])


class SuppressedTurnAndSanitizeTests(unittest.IsolatedAsyncioTestCase):
    def _make_service(self, config: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config=config or {"memory_summary": {"enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def _ctx(
        *,
        session_id: str = "qq:FriendMessage:u100",
        message_id: str = "-2066291913",
        message_text: str = "今天好累呀",
    ) -> SessionContext:
        return SessionContext(
            session_id=session_id,
            scope="private",
            platform="qq",
            user_id="u100",
            user_name="好友",
            bot_id="b100",
            message_id=message_id,
            message_text=message_text,
        )

    async def test_handle_llm_response_skips_stopped_and_suppressed_events(self) -> None:
        service = self._make_service()
        ctx = self._ctx()

        async def resolve_ctx(_event, **_kwargs):
            return ctx

        service.identity.resolve_event_context = resolve_ctx
        response = SimpleNamespace(role="assistant", completion_text="这条回复不应该入库。")

        suppressed_events = [
            _FakeEvent(stopped=True),
            _FakeEvent(extras={"agent_stop_requested": True}),
            _FakeEvent(extras={"_companion_v2_core_reply_context": {"recall_aborted": True}}),
            _FakeEvent(extras={"_companion_v2_core_reply_context": {"silent_suppressed": True}}),
            _FakeEvent(extras={"_companion_v2_core_reply_context": {"group_participation": {"mode": "skip"}}}),
            _FakeEvent(extras={"_companion_v2_core_reply_context": {"_text_presentation_removed": True}}),
            _FakeEvent(extras={"_companion_v2_core_reply": {"recall_aborted": True}}),
            _FakeEvent(extras={"_companion_v2_core_reply": {"silent_suppressed": True}}),
            _FakeEvent(extras={"_companion_v2_core_reply": {"group_participation": {"mode": "skip"}}}),
            _FakeEvent(extras={"_companion_v2_core_reply": {"_text_presentation_removed": True}}),
        ]
        for ev in suppressed_events:
            await service.handle_llm_response(ev, response)

        rows = await service.store.recent_timeline(
            limit=20,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        self.assertEqual([], rows)

        # Normal active turn with non-skip group_participation persists cleanly.
        active_event = _FakeEvent(
            extras={
                "_companion_v2_core_reply_context": {
                    "recall_aborted": False,
                    "silent_suppressed": False,
                    "group_participation": {"mode": "reply"},
                }
            }
        )
        await service.handle_llm_response(
            active_event,
            SimpleNamespace(role="assistant", completion_text="辛苦啦，早点休息。"),
        )
        rows_after = await service.store.recent_timeline(
            limit=20,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        self.assertEqual(1, len(rows_after))
        self.assertEqual("辛苦啦，早点休息。", rows_after[0]["content"])

    async def test_sanitize_visible_timeline_text_and_handle_llm_response_strip_protocol_tags(self) -> None:
        service = self._make_service()
        long_thinking = "<thinking>" + ("内部推理" * 400) + "</thinking>"
        dirty = (
            f"{long_thinking}"
            "<think>简短思考</think>"
            "<pc_meta>{\"tone\":\"warm\",\"user_feedback\":\"positive\"}</pc_meta>"
            "早安呀<<PRIVATE_COMPANION_SPLIT>>昨晚睡得好吗？"
            "<pc_tts>早安呀</pc_tts>"
            "<pc_reaction_expression>smile</pc_reaction_expression>"
            "<pc_member_safety>safe</pc_member_safety>"
            "<personality_sync>{\"delta\":0.1}</personality_sync>"
            "<pc_closing/>"
            "<pc_boundary_flag reason=\"none\" />"
        )
        sanitized = service._sanitize_visible_timeline_text(dirty)
        self.assertEqual("早安呀 昨晚睡得好吗？", sanitized)

        # Tag-only text must collapse to empty string.
        tag_only = (
            "<thinking>内部思考</thinking>"
            "<pc_meta>{\"mode\":\"skip\"}</pc_meta>"
            "<personality_sync>{}</personality_sync>"
            "<pc_closing/><pc_boundary_flag/>"
        )
        self.assertEqual("", service._sanitize_visible_timeline_text(tag_only))

        # End-to-end via handle_llm_response
        ctx = self._ctx(message_id="msg-sanitize-1")

        async def resolve_ctx(_event, **_kwargs):
            return ctx

        service.identity.resolve_event_context = resolve_ctx
        await service.handle_llm_response(_FakeEvent(), SimpleNamespace(role="assistant", completion_text=tag_only))
        await service.handle_llm_response(_FakeEvent(), SimpleNamespace(role="assistant", completion_text=dirty))

        rows = await service.store.recent_timeline(
            limit=10,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        self.assertEqual(1, len(rows))
        self.assertEqual("早安呀 昨晚睡得好吗？", rows[0]["content"])
        for forbidden in ("<thinking>", "<think>", "<pc_", "personality_sync", "PRIVATE_COMPANION_SPLIT"):
            self.assertNotIn(forbidden, rows[0]["content"])

    async def test_stopped_event_is_blocked_at_message_hooks_and_service(self) -> None:
        service = self._make_service()
        ctx = self._ctx(message_id="msg-stopped-1", message_text="已停止的消息")

        async def resolve_ctx(_event, **_kwargs):
            return ctx

        service.identity.resolve_event_context = resolve_ctx
        stopped_event = _FakeEvent(stopped=True, message_id="msg-stopped-1", message_str="已停止的消息")

        await service.handle_group_message(stopped_event)
        rows = await service.store.recent_timeline(
            limit=10,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        self.assertEqual([], rows)

        # Also test main.py hook guards directly with a recording stub service.
        plugin_mod = importlib.import_module("astrbot_plugin_memory_companion.main")
        calls: list[str] = []

        class _StubService:
            async def initialize_database(self) -> bool:
                calls.append("init")
                return True

            async def handle_group_message(self, _ev) -> None:
                calls.append("group")

            async def handle_llm_response(self, _ev, _resp) -> None:
                calls.append("llm_resp")

            async def withdraw_message(self, session_id, message_id, **_kwargs) -> dict:
                calls.append(f"withdraw:{session_id}:{message_id}")
                return {"ok": True, "withdrawn": True}

        plugin = plugin_mod.MemoryCompanionPlugin.__new__(plugin_mod.MemoryCompanionPlugin)
        plugin.service = _StubService()
        plugin._terminated = False
        plugin._init_failed = False

        await inspect.unwrap(plugin_mod.MemoryCompanionPlugin.on_private_message)(plugin, stopped_event)
        await inspect.unwrap(plugin_mod.MemoryCompanionPlugin.on_group_message)(plugin, stopped_event)
        await inspect.unwrap(plugin_mod.MemoryCompanionPlugin.on_llm_response)(
            plugin,
            stopped_event,
            SimpleNamespace(role="assistant", completion_text="不应写入"),
        )
        self.assertEqual([], calls)

        # Plugin-level withdraw_message forwards cleanly when initialized.
        plugin_withdraw = await plugin.withdraw_message("qq:FriendMessage:u100", "-2066291913")
        self.assertTrue(plugin_withdraw["ok"])
        self.assertEqual(["init", "withdraw:qq:FriendMessage:u100:-2066291913"], calls)

    async def test_bridge_withdraw_message_marks_withdrawn_and_excludes_from_summary_batches(self) -> None:
        service = self._make_service()
        bridge = MemoryCompanionBridge(service)
        session_id = "qq:FriendMessage:u200"

        recalled_tl_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u200",
            object_id="u200",
            content="我刚刚发错消息了",
            metadata={"message_id": "-2066291913", "platform": "qq", "owner_bot_id": "b100"},
        )
        kept_tl_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u200",
            object_id="u200",
            content="这是一条保留消息",
            metadata={"message_id": "msg-keep-1", "platform": "qq", "owner_bot_id": "b100"},
        )
        self.assertTrue(recalled_tl_id)
        self.assertTrue(kept_tl_id)

        # Create a pending summary batch containing ONLY the recalled row so we can verify
        # both detachment and automatic batch closure.
        batch_id = await service.store.create_summary_batch(
            session_id,
            "private",
            [{"id": recalled_tl_id}],
        )
        self.assertTrue(batch_id)

        # Also create a second batch with BOTH a recalled-later row and a kept row to verify
        # partial detachment keeps the batch pending for remaining events.
        recalled_partial_tl_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u200",
            object_id="u200",
            content="这条也会撤回",
            metadata={"message_id": "-2066291999", "platform": "qq", "owner_bot_id": "b100"},
        )
        shared_batch_id = await service.store.create_summary_batch(
            session_id,
            "private",
            [{"id": recalled_partial_tl_id}, {"id": kept_tl_id}],
        )
        self.assertTrue(shared_batch_id)

        # Pass negative signed int to verify int/str normalization on withdraw_message.
        result = await bridge.withdraw_message(session_id, -2066291913, reason="onebot_recall")
        self.assertTrue(result["ok"])
        self.assertTrue(result["withdrawn"])
        self.assertEqual(1, result["withdrawn_count"])
        self.assertEqual([recalled_tl_id], result["withdrawn_ids"])
        self.assertIn(batch_id, result["detached_batch_ids"])
        self.assertIn(batch_id, result["closed_batch_ids"])

        # Partial detachment keeps shared_batch_id open for kept_tl_id.
        partial_res = await bridge.withdraw_message(session_id, "-2066291999", reason="onebot_recall")
        self.assertTrue(partial_res["ok"])
        self.assertTrue(partial_res["withdrawn"])
        self.assertIn(shared_batch_id, partial_res["detached_batch_ids"])
        self.assertNotIn(shared_batch_id, partial_res["closed_batch_ids"])
        shared_row = service.store._conn.execute(
            "SELECT state FROM summary_batches WHERE id=?",
            (shared_batch_id,),
        ).fetchone()
        self.assertEqual("pending", shared_row["state"])
        shared_events = service.store._conn.execute(
            "SELECT event_id FROM summary_batch_events WHERE batch_id=?",
            (shared_batch_id,),
        ).fetchall()
        self.assertEqual([kept_tl_id], [r["event_id"] for r in shared_events])

        # Visible timeline and unsummarized window must exclude the withdrawn row while keeping the other row.
        visible = await service.store.recent_timeline(
            limit=10,
            scope="private",
            session_id=session_id,
            entity_id="u200",
        )
        self.assertEqual([kept_tl_id], [row["id"] for row in visible])

        window = await service.store.unsummarized_timeline_window(
            session_id=session_id,
            scope="private",
            limit=20,
        )
        self.assertEqual(1, window["total"])
        self.assertEqual([kept_tl_id], [row["id"] for row in window["rows"]])

        # Verify raw row metadata & closed summary batch state.
        raw_row = service.store._conn.execute(
            "SELECT checkpoint_discarded_at, metadata FROM timeline WHERE id=?",
            (recalled_tl_id,),
        ).fetchone()
        self.assertTrue(raw_row["checkpoint_discarded_at"])
        raw_meta = json.loads(raw_row["metadata"])
        self.assertTrue(raw_meta["withdrawn"])
        self.assertEqual("onebot_recall", raw_meta["withdrawn_reason"])

        batch_row = service.store._conn.execute(
            "SELECT state, last_error FROM summary_batches WHERE id=?",
            (batch_id,),
        ).fetchone()
        self.assertEqual("completed", batch_row["state"])
        self.assertEqual("withdrawn_message", batch_row["last_error"])

        # Idempotent second call.
        second = await bridge.withdraw_message(session_id, "-2066291913", reason="onebot_recall")
        self.assertTrue(second["ok"])
        self.assertFalse(second["withdrawn"])
        self.assertTrue(second["already_withdrawn"])

        # In-flight delayed handle_group_message / handle_llm_response for the withdrawn message_id
        # must NOT re-insert phantom rows.
        ctx = self._ctx(session_id=session_id, message_id="-2066291913", message_text="延迟到达的已撤回消息")

        async def resolve_ctx(_event, **_kwargs):
            return ctx

        service.identity.resolve_event_context = resolve_ctx
        await service.handle_group_message(_FakeEvent(message_id="-2066291913", message_str="延迟到达的已撤回消息"))
        await service.handle_llm_response(_FakeEvent(message_id="-2066291913"), SimpleNamespace(role="assistant", completion_text="延迟回复"))
        visible_after = await service.store.recent_timeline(
            limit=10,
            scope="private",
            session_id=session_id,
            entity_id="u200",
        )
        self.assertEqual([kept_tl_id], [row["id"] for row in visible_after])

        # Minimal/inactive bridge degrades safely without raising.
        stub_res = await MemoryCompanionBridge(object()).withdraw_message(session_id, "-2066291913")
        self.assertFalse(stub_res["ok"])
        self.assertEqual("withdraw_message_unavailable", stub_res["error_code"])

        bridge.deactivate()
        inactive_res = await bridge.withdraw_message(session_id, "-2066291913")
        self.assertFalse(inactive_res["ok"])
        self.assertEqual("bridge_inactive", inactive_res["error_code"])

    async def test_withdraw_timeline_message_routes_through_run_sync_or_recoverable_runner(self) -> None:
        service = self._make_service()
        store = service.store

        # Without _run_sync, withdraw_timeline_message must delegate to _run_recoverable_database_operation
        # (never bare asyncio.to_thread).
        recoverable_calls: list[tuple] = []
        run_sync = store._run_sync

        async def _tracked_recoverable(op, *args, **kwargs):
            recoverable_calls.append((op, args, kwargs))
            return await run_sync(op, *args, **kwargs)

        store._run_recoverable_database_operation = _tracked_recoverable  # type: ignore[method-assign]
        with patch.object(store, "_run_sync", None, create=True):
            res1 = await store.withdraw_timeline_message("qq:FriendMessage:u999", "missing-id")
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["withdrawn"])
        self.assertEqual(1, len(recoverable_calls))

        # When _run_sync is present (e.g. merged with #200), it is preferred automatically.
        run_sync_calls: list[tuple] = []

        async def _fake_run_sync(op, *args, **kwargs):
            run_sync_calls.append((op, args, kwargs))
            return op(*args, **kwargs)

        store._run_sync = _fake_run_sync  # type: ignore[attr-defined]
        res2 = await store.withdraw_timeline_message("qq:FriendMessage:u999", "missing-id")
        self.assertTrue(res2["ok"])
        self.assertEqual(1, len(run_sync_calls))
        self.assertEqual(1, len(recoverable_calls))

    async def test_withdraw_timeline_message_uses_indexed_ro_lookup_and_recent_fallback(self) -> None:
        service = self._make_service()
        store = service.store
        session_id = "qq:FriendMessage:u300"

        # Verify direct lookup query plan uses idx_timeline_session_message_id (no full table scan).
        plan_rows = store._conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT id, checkpoint_discarded_at FROM timeline "
            "WHERE session_id=? AND message_id=? ORDER BY rowid DESC LIMIT 50",
            (session_id, "msg-1"),
        ).fetchall()
        plan_text = " | ".join(str(r[3]) for r in plan_rows)
        self.assertIn("idx_timeline_session_message_id", plan_text)
        self.assertNotIn("SCAN timeline", plan_text)

        # Verify a legacy row whose message_id column is empty but metadata.message_id is set
        # is still found via the bounded recent-window read-only fallback.
        legacy_id = await store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u300",
            object_id="u300",
            content="旧版仅 metadata 存 message_id 的消息",
            metadata={"message_id": "legacy-meta-42", "platform": "qq", "owner_bot_id": "b100"},
        )
        with store._lock, store._conn:
            store._conn.execute("UPDATE timeline SET message_id='' WHERE id=?", (legacy_id,))

        res = await store.withdraw_timeline_message(session_id, "legacy-meta-42", reason="onebot_recall")
        self.assertTrue(res["ok"])
        self.assertTrue(res["withdrawn"])
        self.assertEqual([legacy_id], res["withdrawn_ids"])

        # Missing message lookup completes on the read-only pool even while self._lock is held
        # by a concurrent writer, without ever blocking on or acquiring the write lock.
        class _HeldWriteLock:
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                if not blocking:
                    return False
                raise AssertionError("blocking write lock must not be acquired for not_found withdraw lookup")

            def release(self) -> None:
                return None

            def __enter__(self):
                raise AssertionError("write lock must not be acquired for not_found withdraw lookup")

            def __exit__(self, *args):
                return False

        orig_lock = store._lock
        store._lock = _HeldWriteLock()  # type: ignore[assignment]
        try:
            miss = store._withdraw_timeline_message_sync(session_id, "definitely-absent-id")
            self.assertTrue(miss["ok"])
            self.assertFalse(miss["withdrawn"])
            self.assertEqual("not_found", miss["reason"])
        finally:
            store._lock = orig_lock

    async def test_qq_history_handles_signed_int32_wraparound_and_breaks_multi_step_cursor_cycle(self) -> None:
        # 1) Signed int32 wraparound: newest message wrapped to -2147483648, older messages at +2147483647/+2147483646.
        wrap_cursors: list[int] = []

        class _WraparoundBot:
            async def call_action(self, action: str, **kwargs):
                if action == "get_login_info":
                    return {"status": "ok", "retcode": 0, "data": {"user_id": 12345, "nickname": "助手"}}
                if action == "get_stranger_info":
                    return {"user_id": 23456, "nickname": "好友"}
                cursor = int(kwargs.get("message_seq") or 0)
                wrap_cursors.append(cursor)
                pages = {
                    0: [
                        self._msg("-2147483648", -2147483648, "2026-07-15T11:20:00", 23456, "回绕后的最新消息"),
                        self._msg("2147483647", 2147483647, "2026-07-15T11:00:00", 12345, "回绕边界消息"),
                    ],
                    2147483647: [
                        self._msg("2147483647", 2147483647, "2026-07-15T11:00:00", 12345, "回绕边界消息"),
                        self._msg("2147483646", 2147483646, "2026-07-15T10:30:00", 23456, "回绕前的较早消息"),
                    ],
                    2147483646: [
                        self._msg("2147483645", 2147483645, "2026-07-15T09:50:00", 12345, "早于起点"),
                    ],
                }
                return {"status": "ok", "retcode": 0, "data": {"messages": pages.get(cursor, [])}}

            @staticmethod
            def _msg(msg_id: str, seq: int, local_time: str, sender_id: int, text: str):
                return {
                    "message_id": msg_id,
                    "message_seq": seq,
                    "time": _local_ts(local_time),
                    "self_id": 12345,
                    "user_id": 23456,
                    "sender": {"user_id": sender_id, "nickname": "助手" if sender_id == 12345 else "好友"},
                    "message": [{"type": "text", "data": {"text": text}}],
                }

        class _Config:
            def int(self, key: str, default: int) -> int:
                return {
                    "historical_chat_import.qq_page_size": 2,
                    "historical_chat_import.qq_max_pages": 10,
                    "historical_chat_import.qq_request_timeout_seconds": 5,
                }.get(key, default)

        platform = SimpleNamespace(
            bot=_WraparoundBot(),
            meta=lambda: SimpleNamespace(id="default", name="aiocqhttp"),
        )
        service = SimpleNamespace(
            context=SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[platform])),
            config=_Config(),
        )
        result = await QQHistoryReader(service).read(
            platform_id="default",
            user_id="23456",
            start_at="2026-07-15T10:00",
            end_at="2026-07-15T11:30",
        )
        self.assertEqual([0, 2147483647, 2147483646], wrap_cursors)
        self.assertFalse(result["truncated"])
        self.assertEqual(
            ["2147483646", "2147483647", "-2147483648"],
            [m["source_message_id"] for m in result["messages"]],
        )

        # 2) 3-step cursor cycle (0 -> 100 -> 200 -> 300 -> 100) must be broken immediately by seen_cursors.
        cycle_cursors: list[int] = []

        class _CycleBot:
            async def call_action(self, action: str, **kwargs):
                if action == "get_login_info":
                    return {"status": "ok", "retcode": 0, "data": {"user_id": 12345, "nickname": "助手"}}
                if action == "get_stranger_info":
                    return {"user_id": 23456, "nickname": "好友"}
                cursor = int(kwargs.get("message_seq") or 0)
                cycle_cursors.append(cursor)
                next_map = {0: 100, 100: 200, 200: 300, 300: 100}
                nxt = next_map[cursor]
                return {
                    "status": "ok",
                    "retcode": 0,
                    "data": {
                        "messages": [
                            _WraparoundBot._msg(f"m-{cursor}-a", cursor or 999, "2026-07-15T11:20:00", 23456, "循环A"),
                            _WraparoundBot._msg(f"m-{cursor}-b", nxt, "2026-07-15T11:10:00", 12345, "循环B"),
                        ]
                    },
                }

        cycle_platform = SimpleNamespace(
            bot=_CycleBot(),
            meta=lambda: SimpleNamespace(id="default", name="aiocqhttp"),
        )
        cycle_service = SimpleNamespace(
            context=SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[cycle_platform])),
            config=_Config(),
        )
        cycle_res = await QQHistoryReader(cycle_service).read(
            platform_id="default",
            user_id="23456",
            start_at="2026-07-15T10:00",
            end_at="2026-07-15T11:30",
        )
        self.assertEqual([0, 100, 200, 300], cycle_cursors)
        self.assertTrue(cycle_res["truncated"])

    def test_sanitize_visible_timeline_text_truncates_unclosed_think_and_reasoning_tags(self) -> None:
        service = self._make_service()
        # Unclosed <think> from start -> drops entire CoT to empty string.
        self.assertEqual(
            "",
            service._sanitize_visible_timeline_text("<think>内部推理：用户刚才问了秘密，因为 max_tokens 截断"),
        )
        # Visible prefix followed by unclosed <reasoning> -> keeps prefix only, zero CoT leaked.
        self.assertEqual(
            "晚安，明天见！",
            service._sanitize_visible_timeline_text(
                "晚安，明天见！<reasoning>接下来内部评估用户的关系权重与隐私边界..."
            ),
        )
        # Closed <think> + visible body + trailing unclosed <thinking> -> keeps only visible body.
        self.assertEqual(
            "正常回复内容",
            service._sanitize_visible_timeline_text(
                "<think>第一段内部思考</think>正常回复内容<thinking>第二段被截断的内部推演"
            ),
        )
        # Self-closing <think/> does not swallow visible text after it.
        self.assertEqual(
            "可见正文",
            service._sanitize_visible_timeline_text("<think/>可见正文"),
        )


if __name__ == "__main__":
    unittest.main()

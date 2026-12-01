"""Regression guards for all 4 upstream PR #166 regressions.

Locks in:
1. ``platform == "cron"`` exits ``handle_llm_request`` BEFORE identity
   resolution, ``capture_runtime.incoming()``, and ``_absorb_relation_hints()``.
2. ``_private_companion_internal_generation_event(event)`` exits
   ``handle_llm_request`` BEFORE identity resolution,
   ``capture_runtime.incoming()``, and ``_absorb_relation_hints()``.
3. PR #117 summary recovery guards remain intact: synthetic ``cron`` platform
   rejection, per-event ``row_bot_id`` mismatch rejection, and
   ``recover_unassigned`` verification.
4. Bare ``"记得"`` is never re-added to ``_message_has_long_term_recall_cue``
   so everyday reminders ("记得吃饭", "记得早点睡") do not trigger long-term
   recall.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

bootstrap_package()

from astrbot_plugin_memory_companion.core.capture_runtime import CaptureRuntime
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService


def _stub_service() -> MemoryCompanionService:
    service = object.__new__(MemoryCompanionService)
    service.config = ConfigView({"memory_injection": {"debug_stage_timing_enabled": False}})
    service._last_retrieval_path_info = None
    service._hook_stage_timer = None
    service._mark_memory_companion_injection_state = Mock()
    service._ensure_lifecycle_maintenance_dispatcher = Mock()
    service._ensure_wal_checkpoint_loop = Mock()
    service._ensure_acl_projection_reconcile_loop = Mock()
    service.identity = SimpleNamespace(
        resolve_event_context=AsyncMock(
            return_value=SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                bot_id="b1",
                message_text="hello",
            )
        )
    )
    service.capture = SimpleNamespace(incoming=AsyncMock(return_value={"status": "committed"}))
    service._absorb_relation_hints = AsyncMock()
    service._emit_hook_stage_timing = Mock()
    return service


class UpstreamPR166RegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cron_event_skips_identity_capture_and_relation_hints(self) -> None:
        service = _stub_service()
        event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:u1",
            message_str="定时巡检：检查日程",
            get_platform_name=lambda: "cron",
            get_self_id=lambda: "astrbot",
        )
        req = SimpleNamespace(system_prompt="", prompt="", extra_user_content_parts=[])

        await service.handle_llm_request(event, req)

        service.identity.resolve_event_context.assert_not_awaited()
        service.capture.incoming.assert_not_awaited()
        service._absorb_relation_hints.assert_not_awaited()

    async def test_internal_generation_event_skips_identity_capture_and_relation_hints(self) -> None:
        service = _stub_service()
        for event in (
            SimpleNamespace(
                private_companion_proactive_framework=True,
                unified_msg_origin="qq:FriendMessage:u1",
                message_str="主动消息草稿",
                get_platform_name=lambda: "qq",
            ),
            SimpleNamespace(
                unified_msg_origin="qq:FriendMessage:u1",
                message_str="这不是用户消息，这是 Private Companion 主动消息内部生成任务",
                get_platform_name=lambda: "qq",
            ),
        ):
            req = SimpleNamespace(system_prompt="", prompt="", extra_user_content_parts=[])
            await service.handle_llm_request(event, req)

        service.identity.resolve_event_context.assert_not_awaited()
        service.capture.incoming.assert_not_awaited()
        service._absorb_relation_hints.assert_not_awaited()

    async def test_capture_runtime_incoming_blocks_cron_platform_directly(self) -> None:
        service = _stub_service()
        service.config = ConfigView({"memory_capture": {"reliable_sources_enabled": True}})
        store = SimpleNamespace(prepare=Mock())
        runtime = object.__new__(CaptureRuntime)
        runtime.service = service
        runtime.store = store
        runtime.source_capture_enabled = Mock(return_value=True)
        event = SimpleNamespace(
            unified_msg_origin="qq:FriendMessage:u1",
            message_str="cron job prompt",
            get_platform_name=lambda: "cron",
        )

        receipt = await runtime.incoming(event)

        self.assertIsNone(receipt)
        store.prepare.assert_not_called()

    def test_summary_context_rejects_synthetic_cron_platform_and_row_bot_mismatch(self) -> None:
        service = _stub_service()
        base_event = {
            "session_id": "qq:FriendMessage:u1",
            "scope": "private",
            "event_type": "user_message",
            "subject_id": "u1",
            "object_id": "u1",
        }
        with self.subTest("synthetic_cron_platform_with_non_astrbot_owner"):
            ctx, reason = service._summary_context_from_sources(
                "qq:FriendMessage:u1",
                "private",
                {},
                [
                    {
                        **base_event,
                        "bot_id": "b1",
                        "metadata": {
                            "platform": "cron",
                            "bot_id": "b1",
                            "persona_id": "p1",
                            "user_id": "u1",
                        },
                    }
                ],
            )
            self.assertIsNone(ctx)
            self.assertEqual("platform_synthetic", reason)

        with self.subTest("row_bot_id_mismatch_is_rejected"):
            ctx, reason = service._summary_context_from_sources(
                "qq:FriendMessage:u1",
                "private",
                {},
                [
                    {
                        **base_event,
                        "bot_id": "b1",
                        "metadata": {
                            "platform": "qq",
                            "owner_bot_id": "b1",
                            "persona_id": "p1",
                            "user_id": "u1",
                        },
                    },
                    {
                        **base_event,
                        "bot_id": "b2",
                        "metadata": {
                            "platform": "qq",
                            "persona_id": "p1",
                            "user_id": "u1",
                        },
                    },
                ],
            )
            self.assertIsNone(ctx)
            self.assertEqual("event_bot_mismatch", reason)

    def test_bare_jide_does_not_trigger_long_term_recall_cue(self) -> None:
        everyday_reminders = (
            "记得吃饭",
            "晚上记得早点睡",
            "出门记得带伞",
            "多喝热水，记得休息",
            "明早记得关闹钟",
        )
        for text in everyday_reminders:
            with self.subTest(everyday=text):
                self.assertFalse(MemoryCompanionService._message_has_long_term_recall_cue(text))

        explicit_recall_queries = (
            "你还记得我喜欢什么花吗？",
            "记不记得我们那次去海边？",
            "你记得吗，我之前提过我的猫",
            "记得上次你推荐的那首歌吗",
            "我说过我怕黑",
            "你忘了我们说好的吗",
        )
        for text in explicit_recall_queries:
            with self.subTest(recall=text):
                self.assertTrue(MemoryCompanionService._message_has_long_term_recall_cue(text))


if __name__ == "__main__":
    unittest.main()

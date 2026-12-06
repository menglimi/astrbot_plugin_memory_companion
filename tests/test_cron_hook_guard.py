from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.main import MemoryCompanionPlugin


class CronHookGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_hook_skips_database_initialization_for_cron(self) -> None:
        plugin = MemoryCompanionPlugin.__new__(MemoryCompanionPlugin)
        plugin._terminated = False
        plugin._init_failed = False
        plugin.service = SimpleNamespace(
            _event_platform_name=AsyncMock(return_value="cron"),
            initialize_database=AsyncMock(return_value=True),
            handle_llm_request=AsyncMock(),
        )
        event = SimpleNamespace()
        request = SimpleNamespace(system_prompt="host cron prompt")

        await plugin.on_llm_request(event, request)

        plugin.service._event_platform_name.assert_awaited_once_with(event)
        plugin.service.initialize_database.assert_not_awaited()
        plugin.service.handle_llm_request.assert_not_awaited()
        self.assertEqual("host cron prompt", request.system_prompt)

    async def test_service_hook_skips_capture_and_relationship_mutation_for_cron(self) -> None:
        service = object.__new__(MemoryCompanionService)
        service._event_platform_name = AsyncMock(return_value="cron")
        service._last_retrieval_path_info = {"previous": "turn"}
        service.identity = SimpleNamespace(resolve_event_context=AsyncMock())
        service.capture = SimpleNamespace(incoming=AsyncMock())
        service._apply_companion_relationship_projection = Mock()
        service._apply_companion_expression_decision = Mock()
        service._absorb_relation_hints = AsyncMock()
        event = SimpleNamespace(get_platform_name=lambda: "cron")
        request = SimpleNamespace(system_prompt="scheduled task prompt")

        with patch("astrbot_plugin_memory_companion.core.service.event_capture_observed_at") as capture_time:
            await service.handle_llm_request(event, request)

        service.identity.resolve_event_context.assert_not_awaited()
        service.capture.incoming.assert_not_awaited()
        service._apply_companion_relationship_projection.assert_not_called()
        service._apply_companion_expression_decision.assert_not_called()
        service._absorb_relation_hints.assert_not_awaited()
        capture_time.assert_not_called()
        self.assertEqual("scheduled task prompt", request.system_prompt)
        self.assertEqual({"previous": "turn"}, service._last_retrieval_path_info)

    async def test_observe_message_and_llm_response_skip_db_init_for_cron(self) -> None:
        plugin = MemoryCompanionPlugin.__new__(MemoryCompanionPlugin)
        plugin._terminated = False
        plugin._init_failed = False
        plugin.service = SimpleNamespace(
            _event_platform_name=Mock(return_value="CRON"),
            initialize_database=AsyncMock(return_value=True),
            handle_group_message=AsyncMock(),
            handle_llm_response=AsyncMock(),
        )
        event = SimpleNamespace(unified_msg_origin="cron:FriendMessage:job_1")
        resp = SimpleNamespace(role="assistant", completion_text="done")

        await plugin._observe_message_event(event)
        await plugin.on_llm_response(event, resp)

        plugin.service.initialize_database.assert_not_awaited()
        plugin.service.handle_group_message.assert_not_awaited()
        plugin.service.handle_llm_response.assert_not_awaited()

    async def test_event_platform_name_casefolds_and_falls_back_to_umo(self) -> None:
        ev_upper = SimpleNamespace(get_platform_name=lambda: "  CrOn  ")
        self.assertEqual("cron", await MemoryCompanionService._event_platform_name(ev_upper))
        self.assertEqual("cron", MemoryCompanionService._event_platform_name_sync(ev_upper))

        ev_umo = SimpleNamespace(unified_msg_origin="CRON:FriendMessage:scheduler_42")
        self.assertEqual("cron", await MemoryCompanionService._event_platform_name(ev_umo))
        self.assertEqual("cron", MemoryCompanionService._event_platform_name_sync(ev_umo))

    async def test_handle_group_message_skips_cron_before_dispatchers(self) -> None:
        service = object.__new__(MemoryCompanionService)
        service._private_companion_internal_generation_event = Mock(return_value=False)
        service._ensure_lifecycle_maintenance_dispatcher = Mock()
        service._ensure_wal_checkpoint_loop = Mock()
        service._ensure_acl_projection_reconcile_loop = Mock()
        event = SimpleNamespace(unified_msg_origin="CRON:GroupMessage:nightly_1")

        with patch("astrbot_plugin_memory_companion.core.service.event_capture_observed_at") as capture_time:
            await service.handle_group_message(event)

        capture_time.assert_not_called()
        service._ensure_lifecycle_maintenance_dispatcher.assert_not_called()
        service._ensure_wal_checkpoint_loop.assert_not_called()
        service._ensure_acl_projection_reconcile_loop.assert_not_called()

    def test_direct_fallback_entry_skips_cron_before_prefix_mutation(self) -> None:
        service = object.__new__(MemoryCompanionService)
        service._apply_core_memory_prefix_text = Mock()
        service._apply_remember_tool_contract = Mock()
        service._private_companion_internal_generation_event = Mock(return_value=False)
        event = SimpleNamespace(unified_msg_origin="cron:FriendMessage:nightly")
        req = SimpleNamespace(system_prompt="raw cron prompt")

        service.ensure_request_prefix_contracts_on_fallback(event, req)

        service._apply_core_memory_prefix_text.assert_not_called()
        service._apply_remember_tool_contract.assert_not_called()
        self.assertEqual("raw cron prompt", req.system_prompt)


if __name__ == "__main__":
    unittest.main()
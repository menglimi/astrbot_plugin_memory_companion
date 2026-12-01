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


if __name__ == "__main__":
    unittest.main()
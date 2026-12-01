from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={},
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        service._event_platform_name = AsyncMock(return_value="cron")
        service._last_retrieval_path_info = {"previous": "turn"}
        event = SimpleNamespace(get_platform_name=lambda: "cron")
        request = SimpleNamespace(system_prompt="scheduled task prompt")

        with (
            patch.object(service.identity, "resolve_event_context", new_callable=AsyncMock) as resolve_ctx,
            patch.object(service.capture, "incoming", new_callable=AsyncMock) as capture_incoming,
            patch.object(service, "_apply_companion_relationship_projection") as apply_relation,
            patch.object(service, "_apply_companion_expression_decision") as apply_expression,
            patch.object(service, "_absorb_relation_hints", new_callable=AsyncMock) as absorb_hints,
            patch("astrbot_plugin_memory_companion.core.service.event_capture_observed_at") as capture_time,
        ):
            await service.handle_llm_request(event, request)

        resolve_ctx.assert_not_awaited()
        capture_incoming.assert_not_awaited()
        apply_relation.assert_not_called()
        apply_expression.assert_not_called()
        absorb_hints.assert_not_awaited()
        capture_time.assert_not_called()
        self.assertEqual("scheduled task prompt", request.system_prompt)
        self.assertEqual({"previous": "turn"}, service._last_retrieval_path_info)


if __name__ == "__main__":
    unittest.main()
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import aiohttp

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.astrbot_compat import (  # noqa: E402
    detect_private_companion_request,
)
from astrbot_plugin_memory_companion.core.external_api import (  # noqa: E402
    ExternalApiStore,
    MCP_HTTP_ENDPOINT,
)
from astrbot_plugin_memory_companion.core.external_http_server import (  # noqa: E402
    ExternalApiHttpServer,
)
from astrbot_plugin_memory_companion.core.external_mcp import (  # noqa: E402
    handle_mcp_http_message,
    mcp_message_uses_external_dispatch,
)
from astrbot_plugin_memory_companion.core.proactive_identity_repair import (  # noqa: E402
    _resolve_target_identity,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService  # noqa: E402
from astrbot_plugin_memory_companion.core.tool_schema import (  # noqa: E402
    _compact_node,
    compact_tool_schema,
)


class V2615CronMcpAndSchemaHardeningTests(unittest.IsolatedAsyncioTestCase):
    def test_tool_schema_compact_node_guards_non_dict_items_and_recurses_unions_and_defs(self) -> None:
        schema = {
            "type": "object",
            "title": "RootSchema",
            "properties": {
                "title": {
                    "type": "string",
                    "title": "ParameterTitleMeta",
                    "description": "must strip description",
                    "minLength": 1,
                },
                "tuple_field": {
                    "type": "array",
                    "items": [
                        {"type": "string", "title": "First", "pattern": "^a"},
                        True,
                    ],
                },
                "bool_items_field": {
                    "type": "array",
                    "items": False,
                },
                "union_field": {
                    "anyOf": [
                        {"type": "string", "title": "StrOpt", "description": "desc"},
                        {"type": "integer", "minimum": 0},
                    ],
                    "oneOf": [{"type": "boolean", "default": False}],
                    "allOf": [{"type": "object", "additionalProperties": False}],
                },
            },
            "$defs": {
                "SharedItem": {
                    "type": "object",
                    "title": "DefTitle",
                    "description": "strip me",
                    "properties": {
                        "id": {"type": "string", "maxLength": 64},
                    },
                }
            },
        }
        compacted = _compact_node(schema, strip_descriptions=True)
        self.assertNotIn("title", compacted)
        self.assertIn("title", compacted["properties"])
        self.assertEqual({"type": "string"}, compacted["properties"]["title"])
        self.assertEqual([{"type": "string"}, True], compacted["properties"]["tuple_field"]["items"])
        self.assertFalse(compacted["properties"]["bool_items_field"]["items"])
        self.assertEqual([{"type": "string"}, {"type": "integer"}], compacted["properties"]["union_field"]["anyOf"])
        self.assertEqual([{"type": "boolean"}], compacted["properties"]["union_field"]["oneOf"])
        self.assertEqual([{"type": "object"}], compacted["properties"]["union_field"]["allOf"])
        self.assertEqual({"type": "object", "properties": {"id": {"type": "string"}}}, compacted["$defs"]["SharedItem"])
        self.assertTrue(_compact_node(True, strip_descriptions=True))
        self.assertEqual(
            {"type": "object", "properties": {"title": {"type": "string"}}},
            compact_tool_schema(
                {"type": "object", "properties": {"title": {"type": "string", "title": "Meta", "description": "desc"}}}
            ),
        )

    def test_proactive_identity_repair_trims_display_name_and_normalizes_platform(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE memories (
                session_id TEXT,
                platform TEXT,
                owner_bot_id TEXT,
                scope TEXT,
                lifecycle TEXT,
                subject_kind TEXT,
                subject_id TEXT,
                subject_name TEXT
            );
            CREATE TABLE identities (
                entity_kind TEXT,
                entity_id TEXT,
                display_name TEXT,
                confidence REAL,
                platform TEXT,
                updated_at TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO memories(session_id, platform, owner_bot_id, scope, lifecycle, subject_kind, subject_id, subject_name)
            VALUES ('aiocqhttp:FriendMessage:u42', 'aiocqhttp', 'bot_1', 'private', 'stable_memory', 'user', 'u42', 'Alice')
            """
        )
        conn.execute(
            """
            INSERT INTO identities(entity_kind, entity_id, display_name, confidence, platform, updated_at)
            VALUES ('user', 'u42', '  Alice  ', 0.9, ' AIOCQHTTP ', '2026-12-01T00:00:00Z')
            """
        )
        resolved = _resolve_target_identity(conn, "u42")
        self.assertEqual("Alice", resolved["display_name"])
        self.assertFalse(resolved["name_ambiguous"])
        self.assertEqual("aiocqhttp", resolved["platform"])
        conn.close()

    def test_has_group_context_includes_v2_group_markers(self) -> None:
        req = SimpleNamespace(
            system_prompt="【群聊参与参考】\n当前群聊话题为周末郊游。",
            extra_user_content_parts=[],
        )
        detected = detect_private_companion_request(req)
        self.assertTrue(detected["has_v2_group_context"])
        self.assertTrue(detected["has_group_context"])

    async def test_mcp_control_methods_enforce_per_key_rate_limit_without_double_charging_tools(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "external_api": {
                        "enabled": True,
                        "listen_host": "127.0.0.1",
                        "listen_port": 0,
                        "default_rate_limit_rpm": 2,
                    }
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            api_store = ExternalApiStore(service.store)
            key_obj, plaintext = await api_store.create_key(
                name="mcp-control-rpm",
                scopes=["read"],
                rate_limit_rpm=2,
            )
            self.assertFalse(mcp_message_uses_external_dispatch({"jsonrpc": "2.0", "id": 1, "method": "ping"}))
            self.assertFalse(mcp_message_uses_external_dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            self.assertFalse(
                mcp_message_uses_external_dispatch(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "unknown_tool", "arguments": {}}}
                )
            )
            self.assertTrue(
                mcp_message_uses_external_dispatch(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_health", "arguments": {}}}
                )
            )
            self.assertTrue(
                mcp_message_uses_external_dispatch(
                    {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "memory://health"}}
                )
            )
            server = ExternalApiHttpServer(service, api_store=api_store)
            try:
                await server.start()
                base_url = server.server_origin
                headers = {"Authorization": f"Bearer {plaintext}"}
                async with aiohttp.ClientSession() as client:
                    # 1st control call consumes token #1 -> 200
                    async with client.post(
                        f"{base_url}{MCP_HTTP_ENDPOINT}",
                        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                        headers=headers,
                    ) as r1:
                        self.assertEqual(200, r1.status)
                    # 2nd call is tools/call -> must NOT double-charge (consumes token #2 only) -> 200
                    async with client.post(
                        f"{base_url}{MCP_HTTP_ENDPOINT}",
                        json={
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "memory_health", "arguments": {}},
                        },
                        headers=headers,
                    ) as r2:
                        self.assertEqual(200, r2.status)
                        body2 = await r2.json()
                        self.assertFalse(body2["result"]["isError"])
                    # 3rd call is control method tools/list -> bucket exhausted -> HTTP 429 + Retry-After
                    async with client.post(
                        f"{base_url}{MCP_HTTP_ENDPOINT}",
                        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                        headers=headers,
                    ) as r3:
                        self.assertEqual(429, r3.status)
                        self.assertIn("Retry-After", r3.headers)
                        body3 = await r3.json()
                        self.assertEqual("rate_limited", body3["code"])

                # Direct handle_mcp_http_message also enforces rate_limit_rpm on control methods
                direct_resp = await handle_mcp_http_message(
                    service,
                    api_store,
                    {"jsonrpc": "2.0", "id": 4, "method": "ping"},
                    authenticated_key=key_obj,
                    headers={"authorization": f"Bearer {plaintext}"},
                    remote_addr="127.0.0.1",
                )
                self.assertIsNotNone(direct_resp)
                self.assertEqual(-32029, direct_resp["error"]["code"])
                self.assertEqual(429, direct_resp["error"]["data"]["http_status"])

                # Direct notification when rate-limited silently returns None (no JSON-RPC response)
                notif_resp = await handle_mcp_http_message(
                    service,
                    api_store,
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    authenticated_key=key_obj,
                    headers={"authorization": f"Bearer {plaintext}"},
                    remote_addr="127.0.0.1",
                )
                self.assertIsNone(notif_resp)
            finally:
                await server.stop()
                service.close()


if __name__ == "__main__":
    unittest.main()

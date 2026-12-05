from __future__ import annotations

import hashlib
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.astrbot_compat import (
    detect_private_companion_request,
)
from astrbot_plugin_memory_companion.core.external_api import (
    ExternalApiStore,
    MCP_HTTP_ENDPOINT,
)
from astrbot_plugin_memory_companion.core.external_http_server import ExternalApiHttpServer
from astrbot_plugin_memory_companion.core.external_mcp import (
    handle_mcp_http_message,
    mcp_message_uses_external_dispatch,
)
from astrbot_plugin_memory_companion.core.injection import CORE_MEMORY_PREFIX_HEADER
from astrbot_plugin_memory_companion.core.proactive_identity_repair import (
    _resolve_target_identity,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.tool_schema import (
    _compact_node,
    compact_tool_schema,
)
from astrbot_plugin_memory_companion.main import PLUGIN_VERSION


class _FakeReq:
    def __init__(self, prompt: str = "你好") -> None:
        self.system_prompt = "Base persona prompt."
        self.prompt = prompt
        self.extra_user_content_parts: list[object] = []
        self.contexts: list[dict[str, str]] = []
        self.func_tool = None


class _FakeEvent:
    def __init__(self, text: str = "你好") -> None:
        self.unified_msg_origin = "qq:FriendMessage:u1"
        self.message_str = text
        self.message_obj = SimpleNamespace(message_id="msg-1", sender=SimpleNamespace(nickname="Alpha"))

    def get_platform_name(self) -> str:
        return "qq"

    def get_sender_id(self) -> str:
        return "u1"

    def get_sender_name(self) -> str:
        return "Alpha"

    def get_group_id(self) -> str:
        return ""

    def get_self_id(self) -> str:
        return "bot1"

    def get_message_str(self) -> str:
        return self.message_str


class V2615HardeningFixesTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_prefix_preserved_on_skip_long_memory_and_logged_as_core_prefix_only(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "memory_injection": {"enabled": True, "debug_log_injection_enabled": True},
                    "core_memory": {"enabled": True},
                    "memory_capture": {"enabled": False},
                    "conversation_memory": {"enabled": False},
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            try:
                saved = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "platform": "qq",
                        "label": "称呼",
                        "content": "称呼用户为阿明。",
                        "kind": "preference",
                        "priority": 90,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved["ok"])

                debug_notes: list[str] = []
                original_log = service._log_injection_debug

                def capture_log(*args, **kwargs):
                    debug_notes.append(str(kwargs.get("note") or ""))
                    return original_log(*args, **kwargs)

                with patch.object(service, "_log_injection_debug", side_effect=capture_log):
                    req_normal = _FakeReq(prompt="你好")
                    await service.handle_llm_request(_FakeEvent("你好"), req_normal)
                    self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_normal.system_prompt)
                    self.assertIn("称呼用户为阿明。", req_normal.system_prompt)
                    self.assertIn("core_prefix_only", debug_notes)

                    # Low-information affection turn triggers skip_long_memory=True and must keep Layer-2 prefix warm.
                    req_low = _FakeReq(prompt="抱抱")
                    await service.handle_llm_request(_FakeEvent("抱抱"), req_low)
                    self.assertEqual(
                        hashlib.sha256(req_normal.system_prompt.encode("utf-8")).hexdigest(),
                        hashlib.sha256(req_low.system_prompt.encode("utf-8")).hexdigest(),
                    )
            finally:
                service.close()

    async def test_fallback_core_prefix_performs_zero_sqlite_read_pool_io(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "memory_injection": {"enabled": True, "enable_injection_logs": False},
                    "core_memory": {"enabled": True},
                    "memory_capture": {"enabled": False},
                    "conversation_memory": {"enabled": False},
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            try:
                saved = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "platform": "qq",
                        "label": "偏好",
                        "content": "喜欢乌龙茶。",
                        "kind": "preference",
                        "priority": 90,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved["ok"])
                req_warm = _FakeReq(prompt="你好")
                await service.handle_llm_request(_FakeEvent("你好"), req_warm)
                self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_warm.system_prompt)
                self.assertIn("喜欢乌龙茶。", req_warm.system_prompt)

                # Fallback path must never touch SQLite read-pool or sync revision queries on the event loop.
                def _forbid_db(*_args, **_kwargs):
                    raise AssertionError("sync SQLite read I/O must not run on fallback path")

                with (
                    patch.object(service.store, "_acquire_pooled_read_conn_sync", side_effect=_forbid_db),
                    patch.object(service.store, "_read_conn_sync", side_effect=_forbid_db),
                    patch.object(service.store, "_memory_revision_sync", side_effect=_forbid_db),
                ):
                    req_fallback = _FakeReq(prompt="timeout")
                    service.ensure_request_prefix_contracts_on_fallback(_FakeEvent("timeout"), req_fallback)
                    self.assertEqual(
                        hashlib.sha256(req_warm.system_prompt.encode("utf-8")).hexdigest(),
                        hashlib.sha256(req_fallback.system_prompt.encode("utf-8")).hexdigest(),
                    )

                # Direct store deletion advances the lock-free counter so fallback invalidates with zero DB I/O.
                deleted = await service.store.delete_memory(saved["id"])
                self.assertTrue(deleted)

                with (
                    patch.object(service.store, "_acquire_pooled_read_conn_sync", side_effect=_forbid_db),
                    patch.object(service.store, "_read_conn_sync", side_effect=_forbid_db),
                    patch.object(service.store, "_memory_revision_sync", side_effect=_forbid_db),
                ):
                    req_after_del = _FakeReq(prompt="timeout")
                    req_after_del.system_prompt = req_warm.system_prompt
                    service.ensure_request_prefix_contracts_on_fallback(_FakeEvent("timeout"), req_after_del)
                    self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_after_del.system_prompt)
            finally:
                service.close()

    def test_atlas_asset_versions_align_with_plugin_version_and_app_ui_guards(self) -> None:
        panel_dir = ROOT / "pages" / "记忆面板"
        app_js = (panel_dir / "app.js").read_text(encoding="utf-8")
        atlas_js = (panel_dir / "atlas-view.js").read_text(encoding="utf-8")

        self.assertIn(f'const ATLAS_ASSET_VERSION = "{PLUGIN_VERSION}";', app_js)
        self.assertIn(f'params.set("v", "{PLUGIN_VERSION}");', atlas_js)
        self.assertNotIn("2.6.10-atlas10", app_js)
        self.assertNotIn("2.6.10-atlas10", atlas_js)
        self.assertNotIn("inspectItems:", app_js)

        acl_mount_match = re.search(
            r'state\.pendingViewFocus\?\.viewId === "acl"[\s\S]{0,900}',
            app_js,
        )
        self.assertIsNotNone(acl_mount_match)
        acl_block = acl_mount_match.group(0)
        self.assertIn("try {", acl_block)
        self.assertIn("scrollIntoView(", acl_block)
        self.assertIn("target.focus(", acl_block)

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
        self.assertEqual({"type": "object", "properties": {"title": {"type": "string"}}}, compact_tool_schema(
            {"type": "object", "properties": {"title": {"type": "string", "title": "Meta", "description": "desc"}}}
        ))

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
            self.assertTrue(
                mcp_message_uses_external_dispatch(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_health", "arguments": {}}}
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
            finally:
                await server.stop()
                service.close()


if __name__ == "__main__":
    unittest.main()

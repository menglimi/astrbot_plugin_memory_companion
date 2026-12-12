from __future__ import annotations

import ast
import importlib
import json
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from jsonschema import Draft202012Validator

from core.config import ConfigView
from core.event_query import CONTRACT_ROOT as EVENT_CONTRACT_ROOT
from core.event_query import EventQueryError, bind_event_tool_schema, parse_plan
from core.models import SessionContext
from core.query_session import (
    bind_query_tool_schema,
    bind_query_tool_v3_schema,
    bind_source_query_v2_schema,
    offer_query_tool,
)
from core.tool_schema import compact_tool_schema

from .package_bootstrap import bootstrap_package
from .test_tool_schema_contract import provider_problems

ROOT = bootstrap_package()


def _parse_main_tools() -> list[dict]:
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    parsed = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and getattr(dec.func, "attr", "") == "llm_tool":
                name = node.name
                for kw in dec.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        name = str(kw.value.value)
                doc = ast.get_docstring(node) or ""
                parts = re.split(r"\n\s*Args:\s*\n", doc, maxsplit=1)
                desc = parts[0].strip()
                props: dict[str, dict] = {}
                if len(parts) == 2:
                    current = None
                    for line in parts[1].splitlines():
                        match = re.match(r"^\s*([a-zA-Z0-9_]+)\s*\(([^)]+)\)\s*:\s*(.*)$", line)
                        if match:
                            current = match.group(1)
                            raw_type = match.group(2).strip().lower()
                            if "bool" in raw_type:
                                jtype = "boolean"
                            elif "number" in raw_type or "int" in raw_type or "float" in raw_type:
                                jtype = "number"
                            elif "object" in raw_type or "dict" in raw_type:
                                jtype = "object"
                            elif "array" in raw_type or "list" in raw_type:
                                jtype = "array"
                            else:
                                jtype = "string"
                            prop: dict = {"type": jtype, "description": match.group(3).strip()}
                            if jtype == "array":
                                prop["items"] = {"type": "string"}
                            props[current] = prop
                        elif current and line.strip():
                            props[current]["description"] += " " + line.strip()
                parsed.append(
                    {
                        "name": name,
                        "description": desc,
                        "parameters": {"type": "object", "properties": props},
                    }
                )
    return parsed


class ToolSchemaSlimmingTests(unittest.IsolatedAsyncioTestCase):
    def test_compact_event_schema_shrinks_wire_size_while_keeping_contract_and_parser_strict(self) -> None:
        raw_contract = json.loads(
            (EVENT_CONTRACT_ROOT / "schemas/request.schema.json").read_text(encoding="utf-8")
        )
        week_request = json.loads(
            (EVENT_CONTRACT_ROOT / "examples/week-request.json").read_text(encoding="utf-8")
        )
        compact = compact_tool_schema(raw_contract, strip_descriptions=True)

        self.assertEqual([], provider_problems(compact, require_string_enum=True))
        Draft202012Validator(compact).validate(week_request)
        serialized = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(serialized), 2200)
        self.assertNotIn("pattern", serialized)
        self.assertNotIn("additionalProperties", serialized)

        # Runtime parse_plan() still enforces full strict contract bounds.
        bad_plan = json.loads(json.dumps(week_request["plan"]))
        bad_plan["owner_id"] = "forged"
        with self.assertRaises(EventQueryError):
            parse_plan(bad_plan)

    def test_runtime_offered_tool_schemas_stay_slim_and_provider_safe(self) -> None:
        async def _wrap(event, operation="status", parameters=None):
            return ""

        async def _disc(event, query="", terms=None, start_at="", end_at="", limit=0):
            return ""

        async def _src(
            event,
            action="search",
            terms=None,
            start_at="",
            end_at="",
            source_ref="",
            direction="around",
            cursor="",
            limit=0,
            excerpt_offset=0,
        ):
            return ""

        async def _dummy(event, **kwargs):
            return ""

        handlers = {
            "memory_companion_query": _wrap,
            "memory_companion_discover_sources": _disc,
            "memory_companion_sources": _src,
        }

        class _Tool:
            def __init__(self, spec: dict) -> None:
                self.name = spec["name"]
                self.description = spec["description"]
                self.parameters = spec["parameters"]
                self.handler = handlers.get(spec["name"], _dummy)
                self.handler_module_path = "mc.slim.main"
                self.active = True

        class _Mgr:
            def __init__(self, items) -> None:
                self.func_list = list(items)
                self._by_name = {item.name: item for item in self.func_list}

            def get_func(self, name: str):
                return self._by_name.get(name)

        tools = [_Tool(spec) for spec in _parse_main_tools()]
        self.assertEqual(11, len(tools))
        mgr = _Mgr(tools)
        self.assertTrue(bind_event_tool_schema(mgr, "mc.slim.main"))
        self.assertTrue(bind_query_tool_schema(mgr, "mc.slim.main"))
        self.assertTrue(bind_query_tool_v3_schema(mgr, "mc.slim.main"))
        self.assertTrue(bind_source_query_v2_schema(mgr, "mc.slim.main"))

        req = SimpleNamespace(func_tool=SimpleNamespace(tools=list(mgr.func_list)))
        cfg = ConfigView(
            {
                "memory_reconstruction": {"enabled": True},
                "memory_tools": {
                    "enable_reconstruction_tool": True,
                    "enable_recall_tool": True,
                    "enable_source_query_v2": True,
                },
                "source_semantic": {"enabled": True},
            }
        )
        fake_service = SimpleNamespace(
            config=cfg,
            _normalized_session_context=lambda c: c,
            _memory_reconstruction_enabled=lambda c: True,
            _reconstruction_budget_key=lambda e, c: "turn-1",
            tool_discover_sources=lambda *a, **k: None,
        )
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="b1"
        )
        offer_query_tool(fake_service, req, ctx, SimpleNamespace())

        sizes = {}
        for tool in req.func_tool.tools:
            self.assertEqual([], provider_problems(tool.parameters, require_string_enum=True))
            wire = {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            sizes[tool.name] = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")))

        self.assertIn("memory_companion_note", sizes)
        self.assertNotIn("memory_companion_note_create", sizes)
        self.assertNotIn("memory_companion_note_read", sizes)
        self.assertNotIn("memory_companion_note_delete", sizes)
        self.assertLess(sizes["memory_companion_events"], 2500)
        self.assertLess(sizes["memory_companion_sources"], 900)
        self.assertLess(sizes["memory_companion_people"], 900)
        # #240 added valid_from/valid_to to core_memory and #248 added memory_companion_people (current total ~8524).
        self.assertLess(sum(sizes.values()), 8700)

    async def test_consolidated_memory_companion_note_dispatches_all_actions_and_gates(self) -> None:
        main_mod = importlib.import_module("astrbot_plugin_memory_companion.main")
        plugin = main_mod.MemoryCompanionPlugin.__new__(main_mod.MemoryCompanionPlugin)
        plugin._terminated = False
        plugin._init_failed = False
        plugin.service = SimpleNamespace(
            config=ConfigView({"memory_tools": {"enable_note_tools": True}}),
            tool_note_create=AsyncMock(return_value={"ok": True, "memory_id": "note-1"}),
            tool_note_read=AsyncMock(return_value={"ok": True, "items": [{"memory_id": "note-1"}]}),
            tool_note_delete=AsyncMock(return_value={"ok": True, "deleted": True}),
        )
        event = SimpleNamespace()

        created = json.loads(
            await plugin.memory_companion_note_tool(event, action="create", title="日程", content="周三看展")
        )
        self.assertTrue(created["ok"])
        plugin.service.tool_note_create.assert_awaited_once_with(event, "日程", "周三看展")

        read = json.loads(
            await plugin.memory_companion_note_tool(event, action="read", query="日程", limit=8)
        )
        self.assertTrue(read["ok"])
        plugin.service.tool_note_read.assert_awaited_once_with(event, "日程", 8)

        deleted = json.loads(
            await plugin.memory_companion_note_tool(event, action="delete", memory_id="note-1", title="日程")
        )
        self.assertTrue(deleted["ok"])
        plugin.service.tool_note_delete.assert_awaited_once_with(event, "note-1", title="日程")

        invalid = json.loads(await plugin.memory_companion_note_tool(event, action="purge"))
        self.assertFalse(invalid["ok"])
        self.assertIn("invalid action", invalid["error"])

        plugin.service.config.raw["memory_tools"]["enable_note_tools"] = False
        disabled = json.loads(await plugin.memory_companion_note_tool(event, action="read"))
        self.assertFalse(disabled["ok"])
        self.assertEqual("note tools disabled", disabled["error"])

        plugin._terminated = True
        terminated = json.loads(await plugin.memory_companion_note_tool(event, action="read"))
        self.assertFalse(terminated["ok"])
        self.assertEqual("plugin_terminated", terminated["code"])


if __name__ == "__main__":
    unittest.main()

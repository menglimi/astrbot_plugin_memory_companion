from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.query_session import (
    _RANGE_BATCH_DESC,
    bind_query_tool_schema,
    bind_source_query_v2_schema,
    execute as execute_query,
    execute_v3 as execute_query_v3,
    offer_query_tool,
    source_range_batch_offered,
)
from core.source_query import diagnose_source_query_parameters, explain_source_query_error
from .test_query_session import _V3Tool, _V3ToolSet
from .test_source_query import ctx, service


def _build_sources_toolset():
    from scripts.evaluate_recall_model import load_plugin

    plugin = load_plugin()
    path = plugin.__name__
    sources_handler = plugin.MemoryCompanionPlugin.memory_companion_sources_tool
    query_handler = plugin.MemoryCompanionPlugin.memory_companion_query_tool
    sources_tool = _V3Tool("memory_companion_sources", inspect.unwrap(sources_handler), path)
    sources_tool.description = inspect.getdoc(sources_handler) or ""
    query_tool = _V3Tool("memory_companion_query", inspect.unwrap(query_handler), path)
    query_tool.description = inspect.getdoc(query_handler) or ""
    tools = [sources_tool, query_tool]
    manager = SimpleNamespace(get_func=lambda name: next((tool for tool in tools if tool.name == name), None))
    assert bind_query_tool_schema(manager, path)
    assert bind_source_query_v2_schema(manager, path)
    return _V3ToolSet(tools), sources_handler


def test_sources_docstring_has_no_range_batch_by_default():
    _toolset, sources_handler = _build_sources_toolset()
    doc = inspect.getdoc(sources_handler) or ""
    assert "range_batch" not in doc
    assert "search" in doc and "range" in doc and "context" in doc and "read" in doc


@pytest.mark.asyncio
async def test_disable_source_query_v2_removes_range_batch_from_all_surfaces(service, ctx):
    service.config.raw.setdefault("memory_tools", {})["enable_source_query_v2"] = False
    toolset, _ = _build_sources_toolset()
    req = SimpleNamespace(system_prompt="", func_tool=toolset)
    event = SimpleNamespace()

    # 1) Tool schema + description + system guidance
    service._apply_static_recall_contract(req, ctx, event=event)
    assert source_range_batch_offered(service, ctx, event) is False
    projected = req.func_tool.get_tool("memory_companion_sources")
    assert projected is not None
    assert "range_batch" not in projected.description
    assert "range_batch" not in projected.parameters["properties"]["action"]["enum"]
    assert "range_batch" not in req.system_prompt
    assert "sources(range)" in req.system_prompt

    # Toggle sanitization: even if a description previously contained _RANGE_BATCH_DESC,
    # disabling v2 cleans it cleanly and stays byte-identical across turns.
    projected.description += _RANGE_BATCH_DESC
    req2 = SimpleNamespace(system_prompt="", func_tool=req.func_tool)
    event2 = SimpleNamespace()
    service._apply_static_recall_contract(req2, ctx, event=event2)
    cleaned_desc = req2.func_tool.get_tool("memory_companion_sources").description
    assert "range_batch" not in cleaned_desc
    assert req2.system_prompt == req.system_prompt

    # 2) tool_recall empty hint
    with patch.object(service, "search_context_slots", new=AsyncMock(return_value=([], [], {}))):
        recall_payload = await service.tool_recall(event, query="不存在的主题")
    assert recall_payload["hint"]
    assert "range_batch" not in recall_payload["hint"]
    assert "sources(search/range)" in recall_payload["hint"]

    # 3) sources(search) empty hint
    empty_search = await service.tool_sources(event, action="search", terms=["绝不会命中的词"])
    assert empty_search["ok"] is True
    assert empty_search["status"] == "empty"
    assert empty_search["hint"]
    assert "range_batch" not in empty_search["hint"]
    assert "range" in empty_search["hint"]

    # 4) sources error hints (cursor_invalid, unsupported_action, range_batch rejected)
    bad_cursor = await service.tool_sources(event, cursor="src_nonexistent")
    assert bad_cursor["ok"] is False and bad_cursor["error"] == "cursor_invalid"
    assert "range_batch" not in (bad_cursor.get("detail", "") + bad_cursor.get("hint", ""))

    bad_action = await service.tool_sources(event, action="invalid_action")
    assert bad_action["ok"] is False and bad_action["error"] == "unsupported_action"
    assert "range_batch" not in (bad_action.get("detail", "") + bad_action.get("hint", ""))

    v2_rejected = await service.tool_sources(
        event,
        action="range_batch",
        start_at="2026-09-08T00:00:00+08:00",
    )
    assert v2_rejected["ok"] is False and v2_rejected["error"] == "source_query_v2_not_offered"
    assert "range_batch" not in (v2_rejected.get("detail", "") + v2_rejected.get("hint", ""))
    assert "action='range'" in v2_rejected["hint"]

    # 5) query_session execute/execute_v3 invalid argument feedback
    for runner in (execute_query, execute_query_v3):
        invalid_resp = await runner(service, event, "sources", {"action": "bad"})
        assert invalid_resp["error"] == "invalid_query_arguments"
        assert "range_batch" not in (invalid_resp.get("detail", "") + invalid_resp.get("hint", ""))
        batch_invalid = await runner(service, event, "sources", {"action": "range_batch"})
        assert batch_invalid["error"] == "invalid_query_arguments"
        assert "range_batch" not in (batch_invalid.get("detail", "") + batch_invalid.get("hint", ""))


@pytest.mark.asyncio
async def test_enable_source_query_v2_exposes_range_batch_consistently(service, ctx):
    service.config.raw.setdefault("memory_tools", {})["enable_source_query_v2"] = True
    toolset, _ = _build_sources_toolset()
    req = SimpleNamespace(system_prompt="", func_tool=toolset)
    event = SimpleNamespace()

    service._apply_static_recall_contract(req, ctx, event=event)
    assert source_range_batch_offered(service, ctx, event) is True
    projected = req.func_tool.get_tool("memory_companion_sources")
    assert projected is not None
    assert "range_batch" in projected.description
    assert "range_batch" in projected.parameters["properties"]["action"]["enum"]
    assert "sources(range/range_batch)" in req.system_prompt

    # Byte-identical static prefix on repeat turns
    req2 = SimpleNamespace(system_prompt="", func_tool=toolset)
    event2 = SimpleNamespace()
    service._apply_static_recall_contract(req2, ctx, event=event2)
    assert req2.system_prompt == req.system_prompt
    assert req2.func_tool.get_tool("memory_companion_sources").description == projected.description

    # Empty recall & empty search hints mention range_batch when enabled
    with patch.object(service, "search_context_slots", new=AsyncMock(return_value=([], [], {}))):
        recall_payload = await service.tool_recall(event, query="不存在的主题")
    assert "range_batch" in recall_payload["hint"]

    empty_search = await service.tool_sources(event, action="search", terms=["绝不会命中的词"])
    assert "range_batch" in empty_search["hint"]

    # Error explanation mentions range_batch only when enabled
    _, hint_off = explain_source_query_error("unsupported_action", range_batch_enabled=False)
    _, hint_on = explain_source_query_error("unsupported_action", range_batch_enabled=True)
    assert "range_batch" not in hint_off
    assert "range_batch" in hint_on

    _, diag_off = diagnose_source_query_parameters({"action": "search"}, range_batch_enabled=False)
    _, diag_on = diagnose_source_query_parameters({"action": "bad"}, range_batch_enabled=True)
    assert "range_batch" not in diag_off
    assert "range_batch" in diag_on

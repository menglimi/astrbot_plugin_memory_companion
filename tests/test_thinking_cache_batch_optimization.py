from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import inspect
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import ConfigView
from core.models import SessionContext, json_dumps
from core.query_session import (
    bind_query_tool_schema,
    bind_source_query_v2_schema,
    offer_query_tool,
    precompile_query_tool_schemas,
)
from core.service import MemoryCompanionService
from core.structured_llm import (
    StructuredCapabilityCache,
    THINKING_MODE_INHERIT,
    THINKING_MODE_LOW,
    THINKING_MODE_OFF,
    TIER_L1_JSON_SCHEMA,
    call_structured_json,
    resolve_thinking_mode,
)
from core.structured_schemas import get_recall_worthiness_schema, get_summarizer_schema
from core.summarizer import MemorySummarizer
from .test_query_session import _V3Tool, _V3ToolSet


ROOT = Path(__file__).resolve().parents[1]


class _FakeThinkingConfig:
    def __init__(self, *, thinking_budget=None, thinking_level=None):
        self.thinking_budget = thinking_budget
        self.thinking_level = thinking_level


class _FakeGeminiProvider:
    def __init__(self, model: str, *, initial_budget: int = 8192):
        self.provider_config = {"id": f"gem-{model}", "type": "googlegenai", "model": model}
        self._initial_budget = initial_budget
        self.seen_configs: list[SimpleNamespace] = []

    async def _prepare_query_config(self, payloads, tools=None):
        return SimpleNamespace(
            tools=tools,
            response_mime_type=None,
            response_schema=None,
            thinking_config=_FakeThinkingConfig(thinking_budget=self._initial_budget),
        )

    async def _query(self, payloads, tools=None, *, request_max_retries=1):
        cfg = await self._prepare_query_config(payloads, tools)
        self.seen_configs.append(cfg)
        return SimpleNamespace(completion_text='{"needs_recall": true}')


class _FakeOpenAIProvider:
    def __init__(self, *, dialect_type: str = "openai", model: str = "gpt-5"):
        self.provider_config = {"id": f"{dialect_type}-{model}", "type": dialect_type, "model": model}
        self.seen_payloads: list[dict] = []

    async def _query(self, payloads, tools=None, *, request_max_retries=1):
        self.seen_payloads.append(dict(payloads))
        return SimpleNamespace(completion_text='{"needs_recall": true}')


class _FakeAnthropicProvider:
    def __init__(self, *, thinking_config=None):
        self.provider_config = {"id": "anth-1", "type": "anthropic", "model": "claude-sonnet-4"}
        self.thinking_config = thinking_config
        self.seen_thinking: list = []

    async def _query(self, payloads, tools=None, *, request_max_retries=1):
        self.seen_thinking.append(self.thinking_config)
        return SimpleNamespace(completion_text='{"needs_recall": true}')


def test_resolve_thinking_mode_precedence():
    assert resolve_thinking_mode("low", disable_thinking=True) == THINKING_MODE_LOW
    assert resolve_thinking_mode("inherit", disable_thinking=True) == THINKING_MODE_INHERIT
    assert resolve_thinking_mode("", disable_thinking=True) == THINKING_MODE_OFF
    assert resolve_thinking_mode("", disable_thinking=False) == THINKING_MODE_INHERIT


@pytest.mark.asyncio
async def test_structured_llm_thinking_mode_adapts_across_gemini_3_4_and_25_and_openai_anthropic():
    cache = StructuredCapabilityCache()
    schema = get_recall_worthiness_schema()

    # Gemini 3/4 Flash -> MINIMAL on off, LOW on low
    g4_flash = _FakeGeminiProvider("gemini-4-flash")
    await call_structured_json(
        g4_flash,
        task="gate",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_OFF,
        capability_cache=cache,
    )
    await call_structured_json(
        g4_flash,
        task="gate",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_LOW,
        capability_cache=cache,
    )
    tc_off = g4_flash.seen_configs[0].thinking_config
    tc_low = g4_flash.seen_configs[1].thinking_config
    assert "MINIMAL" in str(getattr(tc_off, "thinking_level", "")).upper()
    assert "LOW" in str(getattr(tc_low, "thinking_level", "")).upper()

    # Gemini 3/4 Pro / Hydrogen -> LOW on both off and low (never invalid budget=0)
    g4_pro = _FakeGeminiProvider("relay-proxy/gemini-4-pro")
    await call_structured_json(
        g4_pro,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_LOW,
        capability_cache=cache,
    )
    assert "LOW" in str(getattr(g4_pro.seen_configs[0].thinking_config, "thinking_level", "")).upper()

    # Gemini 2.5 -> thinking_budget=0 on off, 512 on low, untouched on inherit
    g25 = _FakeGeminiProvider("gemini-2.5-pro", initial_budget=8192)
    for mode in (THINKING_MODE_OFF, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
        await call_structured_json(
            g25,
            task="summary",
            schema_name="gate",
            schema=schema,
            system_prompt="JSON",
            prompt="hi",
            thinking_mode=mode,
            capability_cache=cache,
        )
    assert [c.thinking_config.thinking_budget for c in g25.seen_configs] == [0, 512, 8192]

    # OpenAI Chat & OpenAI Responses
    oai = _FakeOpenAIProvider(dialect_type="openai")
    for mode in (THINKING_MODE_OFF, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
        await call_structured_json(
            oai,
            task="summary",
            schema_name="gate",
            schema=schema,
            system_prompt="JSON",
            prompt="hi",
            thinking_mode=mode,
            capability_cache=cache,
        )
    assert oai.seen_payloads[0]["reasoning_effort"] == "none"
    assert oai.seen_payloads[1]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in oai.seen_payloads[2]

    oai_resp = _FakeOpenAIProvider(dialect_type="openai_responses")
    for mode in (THINKING_MODE_OFF, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
        await call_structured_json(
            oai_resp,
            task="summary",
            schema_name="gate",
            schema=schema,
            system_prompt="JSON",
            prompt="hi",
            thinking_mode=mode,
            capability_cache=cache,
        )
    assert oai_resp.seen_payloads[0]["reasoning"] == {"effort": "none"}
    assert oai_resp.seen_payloads[1]["reasoning"] == {"effort": "low"}
    assert "reasoning" not in oai_resp.seen_payloads[2]

    # Anthropic L3: low caps enabled thinking without forcing thinking ON when disabled
    anth_on = _FakeAnthropicProvider(thinking_config={"type": "enabled", "budget_tokens": 8000})
    await call_structured_json(
        anth_on,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        mode="off",
        thinking_mode=THINKING_MODE_LOW,
        capability_cache=cache,
    )
    assert anth_on.seen_thinking[0]["budget_tokens"] == 1024

    anth_off = _FakeAnthropicProvider(thinking_config={})
    await call_structured_json(
        anth_off,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        mode="off",
        thinking_mode=THINKING_MODE_LOW,
        capability_cache=cache,
    )
    assert anth_off.seen_thinking[0] == {}


@pytest.mark.asyncio
async def test_summarizer_uses_low_thinking_escalates_on_repair_and_keeps_system_prompt_kv_stable():
    summarizer = MemorySummarizer(provider_timeout_seconds=10)
    captured_calls: list[dict] = []

    async def fake_call_structured_json(provider, **kwargs):
        captured_calls.append(kwargs)
        return SimpleNamespace(
            data={
                "outcome": "memory",
                "summary": "2026-12-10 下午，阿明提到他周末想去爬山。",
                "summary_epistemic_stance": "direct_fact",
                "canonical_summary": "2026-12-10 阿明提到周末想去爬山。",
                "summary_refs": ["ev1"],
                "topics": ["爬山"],
                "key_facts": [],
                "assertions": [],
                "associations": [],
                "routine_check_notes": [],
                "participants": ["阿明"],
                "bot_self_facts": [],
                "self_experience": "",
                "sentiment": "positive",
                "signals": {
                    "emotional_polarity": "positive",
                    "unresolved_hurt": False,
                    "relationship_phase": "neutral",
                    "dimensions": [],
                    "mention_hint": "soft_echo",
                },
                "memory_feedback": [],
                "memory_tier": "normal",
                "tier_reason": "",
                "sensitivity": "internal",
                "open_loops": [],
                "resolved_open_loop_ids": [],
                "weight_adjustment": {"action": "none", "target": "", "reason": ""},
                "importance": 0.6,
            }
        )

    rows_no_fb = [
        {
            "id": "ev1",
            "scope": "group",
            "event_type": "user_message",
            "subject_id": "u1",
            "content": "周末我想去爬山",
            "occurred_at": "2026-12-10T15:00:00+08:00",
            "metadata": json_dumps({"sender_name": "阿明"}),
        }
    ]
    rows_with_fb = [
        *rows_no_fb,
        {
            "id": "ev2",
            "scope": "group",
            "event_type": "bot_response",
            "subject_id": "self",
            "content": "你之前说喜欢看日出呢",
            "occurred_at": "2026-12-10T15:01:00+08:00",
            "metadata": json_dumps(
                {"memory_companion_injection_state": {"feedback_target_memory_ids": ["mem_123"]}}
            ),
        },
    ]

    with patch("core.summarizer.call_structured_json", side_effect=fake_call_structured_json):
        await summarizer.summarize_with_provider(object(), rows=rows_no_fb, session_label="群聊 A")
        await summarizer.summarize_with_provider(object(), rows=rows_with_fb, session_label="群聊 B")
        await summarizer.summarize_with_provider(
            object(),
            rows=rows_no_fb,
            session_label="群聊 A",
            repair_feedback="missing_refs",
            previous_response="{}",
        )

    assert len(captured_calls) == 3
    # 1) Default thinking_mode="low" on normal calls, auto-escalates to "inherit" on repair retry!
    assert captured_calls[0]["thinking_mode"] == THINKING_MODE_LOW
    assert captured_calls[1]["thinking_mode"] == THINKING_MODE_LOW
    assert captured_calls[2]["thinking_mode"] == THINKING_MODE_INHERIT

    # 2) Static rules live in system_prompt (NOT user prompt) and stay 100% byte-identical!
    assert "重要规则：" in captured_calls[0]["system_prompt"]
    assert "重要规则：" not in captured_calls[0]["prompt"]
    assert captured_calls[0]["system_prompt"] == captured_calls[1]["system_prompt"]
    assert captured_calls[0]["system_prompt"] == captured_calls[2]["system_prompt"]

    # 3) Unified schema & schema_name stay 100% identical across injected/non-injected batches!
    assert captured_calls[0]["schema_name"] == "memory_summary_group"
    assert captured_calls[1]["schema_name"] == "memory_summary_group"
    assert captured_calls[0]["schema"] == captured_calls[1]["schema"]
    assert "memory_feedback" in captured_calls[0]["schema"]["properties"]
    assert get_summarizer_schema(True, False) == get_summarizer_schema(True, True)


@pytest.mark.asyncio
async def test_active_group_dynamic_batch_coalescing_avoids_fragmented_calls_without_losing_messages():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        raw_cfg = {
            "memory_summary": {
                "enabled": True,
                "min_events": 4,
                "trigger_event_count": 4,
                "max_events_per_summary": 8,
                "trigger_interval_minutes": 60,
                "group_coalesce_quiet_seconds": 180,
                "group_coalesce_max_wait_seconds": 600,
            }
        }
        service = MemoryCompanionService(context=None, config=raw_cfg, plugin_root=ROOT, data_dir=Path(tmp))
        service._background_grace_seconds = 0.0
        try:
            now = datetime.now(timezone.utc)
            recent_window = {
                "total": 5,
                "first_occurred_at": (now - timedelta(seconds=40)).isoformat(),
                "last_occurred_at": (now - timedelta(seconds=5)).isoformat(),
                "rows": [],
            }
            # Active group between trigger_count (4) and max_events (8) defers to coalesce!
            assert service._summary_window_ready(recent_window, force=False, scope="group") is False
            defer_s = service._group_coalesce_defer_seconds(recent_window, scope="group", force=False)
            assert 160.0 <= defer_s <= 180.0

            # Private chat is NOT deferred by group coalescing
            assert service._summary_window_ready(recent_window, force=False, scope="private") is True
            # force=True always runs immediately
            assert service._summary_window_ready(recent_window, force=True, scope="group") is True

            # Reaching max_events_per_summary (8) flushes immediately!
            full_window = {**recent_window, "total": 8}
            assert service._summary_window_ready(full_window, force=False, scope="group") is True

            # Going quiet for >= quiet_seconds flushes all accumulated messages!
            quiet_window = {
                "total": 5,
                "first_occurred_at": (now - timedelta(seconds=240)).isoformat(),
                "last_occurred_at": (now - timedelta(seconds=185)).isoformat(),
                "rows": [],
            }
            assert service._summary_window_ready(quiet_window, force=False, scope="group") is True

            # Hitting max_wait_seconds forces flush even if messages keep trickling in!
            max_wait_window = {
                "total": 5,
                "first_occurred_at": (now - timedelta(seconds=610)).isoformat(),
                "last_occurred_at": (now - timedelta(seconds=5)).isoformat(),
                "rows": [],
            }
            assert service._summary_window_ready(max_wait_window, force=False, scope="group") is True

            # Quiet-flush timer triggers _schedule_session_summary so no message is stranded
            triggered: list[tuple[str, str]] = []
            service._schedule_session_summary = lambda c, *, reason: triggered.append((c.session_id, reason))
            group_ctx = SessionContext(
                session_id="qq:GroupMessage:10001",
                scope="group",
                platform="qq",
                group_id="10001",
                user_id="u1",
                bot_id="b1",
            )
            service._schedule_group_coalesce_flush(group_ctx, delay_seconds=0.06)
            await asyncio.sleep(0.15)
            assert triggered == [("qq:GroupMessage:10001", "group_coalesce_quiet_flush")]
        finally:
            await service.aclose()


def test_query_session_precompiles_static_tool_schemas_without_per_turn_recompilation():
    from scripts.evaluate_recall_model import load_plugin

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        raw_cfg = {"memory_tools": {"enable_source_query_v2": False}}
        service = MemoryCompanionService(context=None, config=raw_cfg, plugin_root=ROOT, data_dir=Path(tmp))
        try:
            plugin = load_plugin()
            path = plugin.__name__
            sources_handler = plugin.MemoryCompanionPlugin.memory_companion_sources_tool
            query_handler = plugin.MemoryCompanionPlugin.memory_companion_query_tool
            sources_tool = _V3Tool("memory_companion_sources", inspect.unwrap(sources_handler), path)
            sources_tool.description = inspect.getdoc(sources_handler) or ""
            query_tool = _V3Tool("memory_companion_query", inspect.unwrap(query_handler), path)
            query_tool.description = inspect.getdoc(query_handler) or ""
            tools = [sources_tool, query_tool]
            manager = SimpleNamespace(get_func=lambda name: next((t for t in tools if t.name == name), None))
            assert bind_query_tool_schema(manager, path)
            assert bind_source_query_v2_schema(manager, path)

            # Already precompiled during MemoryCompanionService.__init__
            initial_bundle = precompile_query_tool_schemas(service)
            ctx = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                bot_id="b1",
            )
            with patch("core.query_session.compact_tool_schema", side_effect=AssertionError("must not recompile per turn")):
                req1 = SimpleNamespace(func_tool=_V3ToolSet(tools))
                req2 = SimpleNamespace(func_tool=_V3ToolSet(tools))
                offer_query_tool(service, req1, ctx, SimpleNamespace())
                offer_query_tool(service, req2, ctx, SimpleNamespace())

            s1 = req1.func_tool.get_tool("memory_companion_sources")
            s2 = req2.func_tool.get_tool("memory_companion_sources")
            q1 = req1.func_tool.get_tool("memory_companion_query")
            q2 = req2.func_tool.get_tool("memory_companion_query")
            assert s1.parameters is s2.parameters
            assert q1.parameters is q2.parameters
            assert q1.description == q2.description

            # Config change triggers clean recompilation
            service.config.raw["memory_tools"]["enable_source_query_v2"] = True
            updated_bundle = precompile_query_tool_schemas(service)
            assert updated_bundle is not initial_bundle
            req3 = SimpleNamespace(func_tool=_V3ToolSet(tools))
            offer_query_tool(service, req3, ctx, SimpleNamespace())
            assert "range_batch" in req3.func_tool.get_tool("memory_companion_sources").parameters["properties"]["action"]["enum"]
        finally:
            service.close()

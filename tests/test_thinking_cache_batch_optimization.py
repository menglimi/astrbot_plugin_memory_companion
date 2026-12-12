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
    DEFAULT_SUMMARY_THINKING_MODE,
    StructuredCapabilityCache,
    THINKING_MODE_HIGH,
    THINKING_MODE_INHERIT,
    THINKING_MODE_LOW,
    THINKING_MODE_MEDIUM,
    THINKING_MODE_MINIMAL,
    THINKING_MODE_OFF,
    THINKING_MODE_SMART,
    TIER_L1_JSON_SCHEMA,
    call_structured_json,
    provider_has_explicit_thinking_config,
    resolve_smart_thinking_mode,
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

    async def text_chat(self, prompt="", system_prompt="", **kwargs):
        self.seen_thinking.append(self.thinking_config)
        return SimpleNamespace(completion_text='{"needs_recall": true}')

    async def _query(self, payloads, tools=None, *, request_max_retries=1):
        self.seen_thinking.append(self.thinking_config)
        return SimpleNamespace(completion_text='{"needs_recall": true}')


def test_resolve_thinking_mode_precedence_and_defaults():
    import json

    assert DEFAULT_SUMMARY_THINKING_MODE == THINKING_MODE_INHERIT
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    tm = schema["memory_summary"]["items"]["thinking_mode"]
    assert tm["default"] == THINKING_MODE_INHERIT
    assert tm["options"] == ["inherit", "smart", "off", "minimal", "low", "medium", "high"]
    assert len(tm["labels"]) == len(tm["options"])

    # ConfigView.str() & alias support
    cfg = ConfigView({"memory_summary": {"thinking_mode": "smart"}})
    assert cfg.str("memory_summary.thinking_mode", "inherit") == "smart"
    assert ConfigView({"thinking_mode": "minimal"}).str("memory_summary.thinking_mode", "inherit") == "minimal"
    assert ConfigView({}).str("memory_summary.thinking_mode", "inherit") == "inherit"

    assert resolve_thinking_mode("low", disable_thinking=True) == THINKING_MODE_LOW
    assert resolve_thinking_mode("minimal", disable_thinking=True) == THINKING_MODE_MINIMAL
    assert resolve_thinking_mode("inherit", disable_thinking=True) == THINKING_MODE_INHERIT
    assert resolve_thinking_mode("", disable_thinking=True) == THINKING_MODE_OFF
    assert resolve_thinking_mode("", disable_thinking=False) == THINKING_MODE_INHERIT


def test_smart_thinking_mode_respects_dedicated_providers_and_explicit_provider_configs():
    plain_oai = _FakeOpenAIProvider(dialect_type="openai", model="gpt-5")
    assert provider_has_explicit_thinking_config(plain_oai) is False

    # Reusing default/fallback chat provider without explicit thinking config -> low
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=plain_oai, provider_source="current_session") == THINKING_MODE_LOW
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=plain_oai, provider_source="host_fallback") == THINKING_MODE_LOW

    # Dedicated summary providers ALWAYS stay inherit under smart mode
    for dedicated_source in ("primary", "fallback", "scene_primary", "scene_fallback"):
        assert (
            resolve_smart_thinking_mode(plain_oai, provider_source=dedicated_source)
            == THINKING_MODE_INHERIT
        )

    # Explicit custom_extra_body on Provider page ALWAYS stays inherit under smart mode
    for extra in (
        {"reasoning_effort": "high"},
        {"reasoning": {"effort": "medium"}},
        {"thinking": {"type": "enabled", "budget_tokens": 4096}},
        {"enable_thinking": False},
        {"google": {"thinking_config": {"thinking_budget": 2048}}},
    ):
        p = SimpleNamespace(provider_config={"id": "oai-custom", "type": "openai", "model": "gpt-5", "custom_extra_body": extra})
        assert provider_has_explicit_thinking_config(p) is True
        assert resolve_thinking_mode(THINKING_MODE_SMART, provider=p, provider_source="current_session") == THINKING_MODE_INHERIT

    # Native Gemini gm_thinking_config (budget=0 or explicit level) -> inherit; empty/AUTO -> low
    gm_explicit_budget0 = SimpleNamespace(provider_config={"id": "g1", "type": "googlegenai", "model": "gemini-2.5-flash", "gm_thinking_config": {"budget": 0}})
    gm_explicit_level = SimpleNamespace(provider_config={"id": "g2", "type": "googlegenai", "model": "gemini-3-pro", "gm_thinking_config": {"level": "HIGH"}})
    gm_auto = SimpleNamespace(provider_config={"id": "g3", "type": "googlegenai", "model": "gemini-3-pro", "gm_thinking_config": {"level": "AUTO"}})
    gm_empty = SimpleNamespace(provider_config={"id": "g4", "type": "googlegenai", "model": "gemini-3-pro", "gm_thinking_config": {}})
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=gm_explicit_budget0, provider_source="current_session") == THINKING_MODE_INHERIT
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=gm_explicit_level, provider_source="current_session") == THINKING_MODE_INHERIT
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=gm_auto, provider_source="current_session") == THINKING_MODE_LOW
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=gm_empty, provider_source="current_session") == THINKING_MODE_LOW

    # Anthropic anth_thinking_config / thinking_config -> inherit when configured, low when empty
    anth_on = _FakeAnthropicProvider(thinking_config={"type": "enabled", "budget_tokens": 8000})
    anth_off = _FakeAnthropicProvider(thinking_config={})
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=anth_on, provider_source="current_session") == THINKING_MODE_INHERIT
    assert resolve_thinking_mode(THINKING_MODE_SMART, provider=anth_off, provider_source="current_session") == THINKING_MODE_LOW


@pytest.mark.asyncio
async def test_structured_llm_thinking_mode_adapts_across_gemini_3_4_and_25_and_openai_anthropic():
    cache = StructuredCapabilityCache()
    schema = get_recall_worthiness_schema()

    # Gemini 3/4 Flash -> MINIMAL on off/minimal, LOW on low, untouched on inherit
    g4_flash = _FakeGeminiProvider("gemini-4-flash")
    for mode in (THINKING_MODE_OFF, THINKING_MODE_MINIMAL, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
        await call_structured_json(
            g4_flash,
            task="gate",
            schema_name="gate",
            schema=schema,
            system_prompt="JSON",
            prompt="hi",
            thinking_mode=mode,
            capability_cache=cache,
        )
    tc_off = g4_flash.seen_configs[0].thinking_config
    tc_min = g4_flash.seen_configs[1].thinking_config
    tc_low = g4_flash.seen_configs[2].thinking_config
    tc_inh = g4_flash.seen_configs[3].thinking_config
    assert "MINIMAL" in str(getattr(tc_off, "thinking_level", "")).upper()
    assert "MINIMAL" in str(getattr(tc_min, "thinking_level", "")).upper()
    assert "LOW" in str(getattr(tc_low, "thinking_level", "")).upper()
    assert tc_inh.thinking_budget == 8192 and tc_inh.thinking_level is None

    # Gemini 3/4 Pro / Hydrogen -> LOW on off, minimal, and low (never invalid budget=0)
    g4_pro = _FakeGeminiProvider("relay-proxy/gemini-4-pro")
    for mode in (THINKING_MODE_MINIMAL, THINKING_MODE_LOW):
        await call_structured_json(
            g4_pro,
            task="summary",
            schema_name="gate",
            schema=schema,
            system_prompt="JSON",
            prompt="hi",
            thinking_mode=mode,
            capability_cache=cache,
        )
    assert "LOW" in str(getattr(g4_pro.seen_configs[0].thinking_config, "thinking_level", "")).upper()
    assert "LOW" in str(getattr(g4_pro.seen_configs[1].thinking_config, "thinking_level", "")).upper()

    # Gemini 2.5 -> thinking_budget=0 on off, 128 on minimal, 512 on low, untouched on inherit
    g25 = _FakeGeminiProvider("gemini-2.5-pro", initial_budget=8192)
    for mode in (THINKING_MODE_OFF, THINKING_MODE_MINIMAL, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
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
    assert [c.thinking_config.thinking_budget for c in g25.seen_configs] == [0, 128, 512, 8192]

    # OpenAI Chat & OpenAI Responses
    oai = _FakeOpenAIProvider(dialect_type="openai")
    for mode in (THINKING_MODE_OFF, THINKING_MODE_MINIMAL, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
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
    assert oai.seen_payloads[1]["reasoning_effort"] == "minimal"
    assert oai.seen_payloads[2]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in oai.seen_payloads[3]

    # OpenAI with thinking_mode="smart": current_session without explicit config -> low; dedicated primary -> untouched
    oai_smart = _FakeOpenAIProvider(dialect_type="openai")
    await call_structured_json(
        oai_smart,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_SMART,
        provider_source="current_session",
        capability_cache=cache,
    )
    await call_structured_json(
        oai_smart,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_SMART,
        provider_source="primary",
        capability_cache=cache,
    )
    assert oai_smart.seen_payloads[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in oai_smart.seen_payloads[1]

    oai_resp = _FakeOpenAIProvider(dialect_type="openai_responses")
    for mode in (THINKING_MODE_OFF, THINKING_MODE_MINIMAL, THINKING_MODE_LOW, THINKING_MODE_INHERIT):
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
    assert oai_resp.seen_payloads[1]["reasoning"] == {"effort": "minimal"}
    assert oai_resp.seen_payloads[2]["reasoning"] == {"effort": "low"}
    assert "reasoning" not in oai_resp.seen_payloads[3]

    # Anthropic L3: inherit leaves thinking_config untouched; low/minimal caps enabled thinking without forcing ON
    anth_on = _FakeAnthropicProvider(thinking_config={"type": "enabled", "budget_tokens": 8000})
    await call_structured_json(
        anth_on,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        mode="off",
        thinking_mode=THINKING_MODE_INHERIT,
        capability_cache=cache,
    )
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
    assert anth_on.seen_thinking[0]["budget_tokens"] == 8000
    assert anth_on.seen_thinking[1]["budget_tokens"] == 1024

    # Patched text_chat with explicit reasoning_effort param: inherit passes NO reasoning_effort!
    class _PatchedTextChatProvider:
        def __init__(self):
            self.provider_config = {"id": "patched-oai", "type": "openai", "model": "gpt-5"}
            self.seen_kwargs: list[dict] = []

        async def text_chat(self, prompt="", system_prompt="", response_format=None, reasoning_effort=None, **kwargs):
            self.seen_kwargs.append({"reasoning_effort": reasoning_effort, "response_format": response_format})
            return SimpleNamespace(completion_text='{"needs_recall": true}')

    patched = _PatchedTextChatProvider()
    await call_structured_json(
        patched,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_INHERIT,
        capability_cache=cache,
    )
    await call_structured_json(
        patched,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_SMART,
        provider_source="current_session",
        capability_cache=cache,
    )
    await call_structured_json(
        patched,
        task="summary",
        schema_name="gate",
        schema=schema,
        system_prompt="JSON",
        prompt="hi",
        thinking_mode=THINKING_MODE_SMART,
        provider_source="primary",
        capability_cache=cache,
    )
    assert patched.seen_kwargs[0]["reasoning_effort"] is None
    assert patched.seen_kwargs[1]["reasoning_effort"] == "low"
    assert patched.seen_kwargs[2]["reasoning_effort"] is None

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
async def test_summarizer_defaults_to_inherit_supports_smart_and_low_repair_escalation_and_kv_stable_system_prompt():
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

    plain_provider = _FakeOpenAIProvider(dialect_type="openai", model="gpt-5")
    custom_provider = SimpleNamespace(
        provider_config={
            "id": "oai-custom",
            "type": "openai",
            "model": "gpt-5",
            "custom_extra_body": {"reasoning_effort": "high"},
        }
    )

    with patch("core.summarizer.call_structured_json", side_effect=fake_call_structured_json):
        # Default summarizer uses "inherit"
        await summarizer.summarize_with_provider(plain_provider, rows=rows_no_fb, session_label="群聊 A")
        await summarizer.summarize_with_provider(plain_provider, rows=rows_with_fb, session_label="群聊 B")
        # Explicit "low" drops to low, and repair retry auto-escalates to "inherit"
        await summarizer.summarize_with_provider(
            plain_provider,
            rows=rows_no_fb,
            session_label="群聊 A",
            thinking_mode=THINKING_MODE_LOW,
        )
        await summarizer.summarize_with_provider(
            plain_provider,
            rows=rows_no_fb,
            session_label="群聊 A",
            thinking_mode=THINKING_MODE_LOW,
            repair_feedback="missing_refs",
            previous_response="{}",
        )
        # "smart" applies low only to unconfigured default/fallback chat provider, never dedicated or explicit custom_extra_body
        await summarizer.summarize_with_provider(
            plain_provider,
            rows=rows_no_fb,
            session_label="群聊 A",
            thinking_mode=THINKING_MODE_SMART,
            provider_source="current_session",
        )
        await summarizer.summarize_with_provider(
            plain_provider,
            rows=rows_no_fb,
            session_label="群聊 A",
            thinking_mode=THINKING_MODE_SMART,
            provider_source="primary",
        )
        await summarizer.summarize_with_provider(
            custom_provider,
            rows=rows_no_fb,
            session_label="群聊 A",
            thinking_mode=THINKING_MODE_SMART,
            provider_source="current_session",
        )

    assert len(captured_calls) == 7
    # 1) Default thinking_mode="inherit"; explicit "low" is respected on BOTH primary summary AND repair retry; "smart" respects dedicated & custom_extra_body
    assert captured_calls[0]["thinking_mode"] == THINKING_MODE_INHERIT
    assert captured_calls[1]["thinking_mode"] == THINKING_MODE_INHERIT
    assert captured_calls[2]["thinking_mode"] == THINKING_MODE_LOW
    assert captured_calls[3]["thinking_mode"] == THINKING_MODE_LOW
    assert captured_calls[4]["thinking_mode"] == THINKING_MODE_LOW
    assert captured_calls[5]["thinking_mode"] == THINKING_MODE_INHERIT
    assert captured_calls[6]["thinking_mode"] == THINKING_MODE_INHERIT

    # 2) Static rules live in system_prompt (NOT user prompt) and stay 100% byte-identical!
    assert "重要规则：" in captured_calls[0]["system_prompt"]
    assert "重要规则：" not in captured_calls[0]["prompt"]
    assert captured_calls[0]["system_prompt"] == captured_calls[1]["system_prompt"]
    assert captured_calls[0]["system_prompt"] == captured_calls[3]["system_prompt"]

    # 3) Unified schema & schema_name stay 100% identical across injected/non-injected batches!
    assert captured_calls[0]["schema_name"] == "memory_summary_group"
    assert captured_calls[1]["schema_name"] == "memory_summary_group"
    assert captured_calls[0]["schema"] == captured_calls[1]["schema"]
    assert "memory_feedback" in captured_calls[0]["schema"]["properties"]
    assert get_summarizer_schema(True, False) == get_summarizer_schema(True, True)


@pytest.mark.asyncio
async def test_service_wires_summary_thinking_mode_default_inherit_and_live_config_updates():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        service = MemoryCompanionService(context=None, config={}, plugin_root=ROOT, data_dir=Path(tmp))
        service._background_grace_seconds = 0.0
        try:
            assert service._summary_thinking_mode() == THINKING_MODE_INHERIT
            assert service.summarizer._thinking_mode() == THINKING_MODE_INHERIT

            service.config.raw["memory_summary"] = {"thinking_mode": "smart"}
            assert service._summary_thinking_mode() == THINKING_MODE_SMART
            assert service.summarizer._thinking_mode() == THINKING_MODE_SMART

            service.config.raw["memory_summary"]["thinking_mode"] = "minimal"
            assert service.summarizer._thinking_mode() == THINKING_MODE_MINIMAL
        finally:
            await service.aclose()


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


@pytest.mark.asyncio
async def test_boolean_gate_defaults_to_inherit_and_guards_tiny_max_tokens_on_thinking_models():
    from core.structured_llm import call_boolean_gate_json

    cache = StructuredCapabilityCache()

    # 1) Default call_boolean_gate_json inherits provider thinking and omits max_tokens/max_output_tokens
    gem4 = _FakeOpenAIProvider(dialect_type="openai", model="gemini-4-neon")
    verdict = await call_boolean_gate_json(
        gem4,
        task="recall_gate",
        json_key="needs_recall",
        system_prompt="judge",
        prompt="hi",
        provider_id="gem4",
        capability_cache=cache,
    )
    assert verdict is True
    assert "reasoning_effort" not in gem4.seen_payloads[0]
    assert "max_tokens" not in gem4.seen_payloads[0]

    # 2) Explicit tiny max_tokens=32 is guarded (omitted) when thinking remains active or cannot be disabled
    for model, mode in (
        ("gemini-4-neon", THINKING_MODE_INHERIT),
        ("gemini-4-neon", THINKING_MODE_OFF),
        ("gemini-3-pro", THINKING_MODE_OFF),
        ("gemini-2.5-pro", THINKING_MODE_OFF),
        ("o3", THINKING_MODE_OFF),
        ("gpt-5", THINKING_MODE_INHERIT),
        ("qwen3-32b", THINKING_MODE_INHERIT),
        ("glm-4.6", THINKING_MODE_INHERIT),
        ("deepseek-v4", THINKING_MODE_INHERIT),
        ("mimo-v2-flash", THINKING_MODE_INHERIT),
    ):
        prov = _FakeOpenAIProvider(dialect_type="openai", model=model)
        await call_boolean_gate_json(
            prov,
            task="recall_gate",
            json_key="needs_recall",
            system_prompt="judge",
            prompt="hi",
            provider_id=f"p-{model}-{mode}",
            max_tokens=32,
            thinking_mode=mode,
            capability_cache=cache,
        )
        assert "max_tokens" not in prov.seen_payloads[0], f"tiny cap must not starve model={model} mode={mode}"

    # 3) Non-thinking model OR disable-able thinking model with explicit thinking_mode='off' honors explicit max_tokens=32
    fast_prov = _FakeOpenAIProvider(dialect_type="openai", model="gpt-4o-mini")
    await call_boolean_gate_json(
        fast_prov,
        task="recall_gate",
        json_key="needs_recall",
        system_prompt="judge",
        prompt="hi",
        provider_id="p-4o-mini",
        max_tokens=32,
        thinking_mode=THINKING_MODE_INHERIT,
        capability_cache=cache,
    )
    assert fast_prov.seen_payloads[0]["max_tokens"] == 32

    qwen_off = _FakeOpenAIProvider(dialect_type="openai", model="qwen3-32b")
    await call_boolean_gate_json(
        qwen_off,
        task="recall_gate",
        json_key="needs_recall",
        system_prompt="judge",
        prompt="hi",
        provider_id="p-qwen-off",
        max_tokens=32,
        thinking_mode=THINKING_MODE_OFF,
        capability_cache=cache,
    )
    assert qwen_off.seen_payloads[0]["reasoning_effort"] == "none"
    assert qwen_off.seen_payloads[0]["max_tokens"] == 32

    # 4) Anthropic adaptive thinking (non-tool native prompt tier) lifts tiny max_tokens=32 instead of starving
    from core.structured_llm import TIER_L3_PROMPT_ONLY, _dispatch_native_query

    class _AnthropicAdaptivePromptOnly:
        provider_config = {"id": "anth-adaptive", "type": "anthropic", "model": "claude-sonnet-4-6"}

        def __init__(self):
            self.thinking_config = {"type": "adaptive"}
            self.seen_payloads: list[dict] = []

        async def _query(self, payloads, tools=None, *, request_max_retries=1):
            self.seen_payloads.append(dict(payloads))
            return SimpleNamespace(completion_text='{"needs_recall": true}')

    anth = _AnthropicAdaptivePromptOnly()
    _resp, used_native, _meta = await _dispatch_native_query(
        anth,
        dialect="anthropic",
        tier=TIER_L3_PROMPT_ONLY,
        schema_name="recall_gate",
        schema=get_recall_worthiness_schema(),
        system_prompt="judge",
        prompt="hi",
        request_max_retries=1,
        max_tokens=32,
        temperature=0.0,
        thinking_mode=THINKING_MODE_INHERIT,
        strict=True,
    )
    assert used_native is True
    assert anth.seen_payloads[0]["max_tokens"] >= 16384

    # 5) When thinking_mode='off' fails with thinking param error and retries without override,
    # tiny max_tokens=32 is also stripped on retry so thinking does not starve.
    class _RejectOffProvider:
        provider_config = {"id": "rej-off", "type": "openai", "model": "qwen3-32b"}

        def __init__(self):
            self.calls: list[dict] = []

        async def _query(self, payloads, tools=None, *, request_max_retries=1):
            self.calls.append(dict(payloads))
            if "reasoning_effort" in payloads:
                raise RuntimeError("unsupported parameter: reasoning_effort")
            return SimpleNamespace(completion_text='{"needs_recall": true}')

    rej = _RejectOffProvider()
    verdict_retry = await call_boolean_gate_json(
        rej,
        task="recall_gate",
        json_key="needs_recall",
        system_prompt="judge",
        prompt="hi",
        provider_id="rej-off",
        max_tokens=32,
        thinking_mode=THINKING_MODE_OFF,
        capability_cache=cache,
    )
    assert verdict_retry is True
    assert len(rej.calls) == 2
    assert "reasoning_effort" not in rej.calls[1]
    assert "max_tokens" not in rej.calls[1]


@pytest.mark.asyncio
async def test_explicit_medium_high_thinking_propagation_and_unified_single_static_prefix():
    cache = StructuredCapabilityCache()
    schema = get_recall_worthiness_schema()

    g4_pro = _FakeGeminiProvider("gemini-4-pro")
    for mode in (THINKING_MODE_MEDIUM, THINKING_MODE_HIGH):
        await call_structured_json(
            g4_pro,
            task="summary",
            schema_name="gate",
            schema=schema,
            system_prompt="JSON",
            prompt="hi",
            thinking_mode=mode,
            capability_cache=cache,
        )
    assert "MEDIUM" in str(getattr(g4_pro.seen_configs[0].thinking_config, "thinking_level", "")).upper()
    assert "HIGH" in str(getattr(g4_pro.seen_configs[1].thinking_config, "thinking_level", "")).upper()

    g25 = _FakeGeminiProvider("gemini-2.5-pro", initial_budget=1024)
    for mode in (THINKING_MODE_MEDIUM, THINKING_MODE_HIGH):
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
    assert [c.thinking_config.thinking_budget for c in g25.seen_configs] == [2048, 8192]

    oai = _FakeOpenAIProvider(dialect_type="openai")
    for mode in (THINKING_MODE_MEDIUM, THINKING_MODE_HIGH):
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
    assert [p["reasoning_effort"] for p in oai.seen_payloads] == ["medium", "high"]

    # Unified single frozen static prefix across all 4 (is_group x has_injected_memories) combinations
    summarizer = MemorySummarizer(provider_timeout_seconds=10)
    p_priv_no = summarizer.static_prompt_prefix(is_group=False, has_injected_memories=False)
    p_priv_yes = summarizer.static_prompt_prefix(is_group=False, has_injected_memories=True)
    p_grp_no = summarizer.static_prompt_prefix(is_group=True, has_injected_memories=False)
    p_grp_yes = summarizer.static_prompt_prefix(is_group=True, has_injected_memories=True)
    assert p_priv_no == p_priv_yes == p_grp_no == p_grp_yes


@pytest.mark.asyncio
async def test_l1_short_message_embedding_cache_and_batch_coalescing_and_advisory():
    from core.vector_search import clear_short_message_embedding_cache, short_message_embedding_cache_stats

    clear_short_message_embedding_cache()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        service = MemoryCompanionService(context=None, config={}, plugin_root=ROOT, data_dir=Path(tmp))
        service._background_grace_seconds = 0.0
        try:
            class _BatchEmbProvider:
                def __init__(self):
                    self.provider_config = {"id": "emb-1", "model": "qwen3-emb"}
                    self.single_calls = 0
                    self.batch_calls = 0
                    self.seen_batches: list[list[str]] = []

                async def get_embedding(self, text: str):
                    self.single_calls += 1
                    return [1.0, 0.0, float(len(text))]

                async def get_embeddings(self, texts: list[str]):
                    self.batch_calls += 1
                    self.seen_batches.append(list(texts))
                    return [[1.0, 0.0, float(len(t))] for t in texts]

            prov = _BatchEmbProvider()
            v1 = await service._embed_text_with_provider(prov, "周末去吃火锅", provider_id="emb-1", usage_task="memory_embedding")
            v2 = await service._embed_text_with_provider(prov, "  周末去吃火锅 ", provider_id="emb-1", usage_task="memory_embedding")
            assert prov.single_calls == 1
            assert len(v1) == 3 and len(v2) == 3
            stats = short_message_embedding_cache_stats()
            assert stats["hits"] >= 1

            # Batch coalescing: "周末去吃火锅" is an L1 hit; duplicated "明天见" sent only once!
            batch_vecs = await service._embed_texts_batch_with_provider(
                prov,
                ["周末去吃火锅", "明天见", "明天见", "一起看电影"],
                provider_id="emb-1",
            )
            assert len(batch_vecs) == 4
            assert prov.batch_calls == 1
            assert prov.seen_batches == [["明天见", "一起看电影"]]
            assert batch_vecs[1] == batch_vecs[2]

            # High summary output advisory (purely informational, keeps inherit default untouched)
            service._token_usage = {
                "by_task": {
                    "memory_summary": {"calls": 5, "output_tokens": 45000, "total_tokens": 60000}
                }
            }
            summary = service.token_usage_summary()
            advisory = summary["diagnostics"].get("summary_output_advisory")
            assert advisory is not None
            assert advisory["code"] == "high_summary_output_tokens"
            assert advisory["current_thinking_mode"] == "inherit"
            assert service._summary_thinking_mode() == "inherit"
        finally:
            await service.aclose()
            clear_short_message_embedding_cache()

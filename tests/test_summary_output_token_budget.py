"""Regression tests for summary/consolidation/decay output-token budget & param fallback."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.core_memory_consolidator import _invoke_consolidator_llm
from astrbot_plugin_memory_companion.core.models import MemoryRecord, SessionContext, json_dumps
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.structured_llm import (
    DEFAULT_SUMMARY_MAX_OUTPUT_TOKENS,
    StructuredCapabilityCache,
    StructuredTruncationError,
    THINKING_MODE_HIGH,
    THINKING_MODE_INHERIT,
    THINKING_MODE_LOW,
    _is_max_tokens_param_error,
    call_boolean_gate_json,
    call_structured_json,
    normalize_summary_max_output_tokens,
)
from astrbot_plugin_memory_companion.core.structured_schemas import (
    get_decay_summary_schema,
    get_recall_worthiness_schema,
)
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer


class _HttpError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class _Http400Error(_HttpError):
    def __init__(self, message: str) -> None:
        super().__init__(400, message)


def _valid_summary_json() -> str:
    return json.dumps(
        {
            "outcome": "memory",
            "summary": "2026-12-28 下午，阿明提到他打算周末整理书架。",
            "summary_epistemic_stance": "direct_fact",
            "canonical_summary": "2026-12-28 阿明计划周末整理书架。",
            "summary_refs": ["ev-1"],
            "topics": ["整理书架"],
            "key_facts": [],
            "assertions": [],
            "associations": [],
            "routine_check_notes": [],
            "participants": ["阿明"],
            "bot_self_facts": [],
            "self_experience": "",
            "sentiment": "neutral",
            "signals": {
                "emotional_polarity": "neutral",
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
            "importance": 0.5,
        },
        ensure_ascii=False,
    )


def _sample_rows() -> list[dict]:
    return [
        {
            "id": "ev-1",
            "scope": "group",
            "event_type": "user_message",
            "subject_id": "u1",
            "content": "这周末我准备把书架重新整理一遍。",
            "occurred_at": "2026-12-28T15:00:00+08:00",
            "metadata": json_dumps({"sender_name": "阿明"}),
        }
    ]


class SummaryOutputTokenBudgetSchemaTests(unittest.TestCase):
    def test_schema_default_and_normalization(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        item = schema["memory_summary"]["items"]["max_output_tokens"]
        self.assertEqual(item["default"], DEFAULT_SUMMARY_MAX_OUTPUT_TOKENS)
        self.assertEqual(item["default"], 8192)
        self.assertEqual(item["min"], 0)
        self.assertEqual(item["max"], 65536)
        self.assertEqual(item["slider"]["max"], 65536)
        self.assertIn("256", item["hint"])

        self.assertEqual(normalize_summary_max_output_tokens(None), 8192)
        self.assertEqual(normalize_summary_max_output_tokens(True), 8192)
        self.assertEqual(normalize_summary_max_output_tokens("bad"), 8192)
        self.assertEqual(normalize_summary_max_output_tokens(0), 0)
        self.assertEqual(normalize_summary_max_output_tokens(-5), 0)
        self.assertEqual(normalize_summary_max_output_tokens(64), 256)
        self.assertEqual(normalize_summary_max_output_tokens(4096), 4096)
        self.assertEqual(normalize_summary_max_output_tokens(999999), 65536)

        self.assertEqual(ConfigView({}).int("memory_summary.max_output_tokens", 8192), 8192)
        self.assertEqual(ConfigView({"max_output_tokens": 4096}).int("memory_summary.max_output_tokens", 8192), 4096)
        self.assertEqual(
            ConfigView({"memory_summary": {"max_output_tokens": 0}}).int("memory_summary.max_output_tokens", 8192),
            0,
        )


class StructuredLlmOutputBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_enforced_budget_preserved_on_thinking_models_while_tiny_gate_still_guarded(self) -> None:
        cache = StructuredCapabilityCache()

        class _NativeOpenAIProvider:
            def __init__(self, model: str, *, extra_body: dict | None = None, reasoning: bool = False):
                self.provider_config = {
                    "id": f"p-{model}",
                    "type": "openai",
                    "model": model,
                    "reasoning": reasoning,
                    "custom_extra_body": dict(extra_body or {}),
                }
                self.seen_payloads: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        # 1) deepseek-flash with reasoning=True + reasoning_effort=max gets explicit max_tokens=8192 when enforced!
        ds = _NativeOpenAIProvider("deepseek-flash", extra_body={"reasoning_effort": "max"}, reasoning=True)
        await call_structured_json(
            ds,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            thinking_mode=THINKING_MODE_INHERIT,
            capability_cache=cache,
        )
        self.assertEqual(ds.seen_payloads[0].get("max_tokens"), 8192)
        self.assertNotIn("max_completion_tokens", ds.seen_payloads[0])

        # 2) Same deepseek-flash with tiny un-enforced gate cap (32) still omits max_tokens so thinking isn't starved!
        ds_gate = _NativeOpenAIProvider("deepseek-flash", extra_body={"reasoning_effort": "max"}, reasoning=True)
        verdict = await call_boolean_gate_json(
            ds_gate,
            task="recall_gate",
            json_key="needs_recall",
            system_prompt="judge",
            prompt="hi",
            max_tokens=32,
            thinking_mode=THINKING_MODE_INHERIT,
            capability_cache=cache,
        )
        self.assertIs(verdict, True)
        self.assertNotIn("max_tokens", ds_gate.seen_payloads[0])

        # 3) gpt-5 / o3 selects max_completion_tokens automatically when enforced.
        gpt5 = _NativeOpenAIProvider("gpt-5")
        await call_structured_json(
            gpt5,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertEqual(gpt5.seen_payloads[0].get("max_completion_tokens"), 8192)
        self.assertNotIn("max_tokens", gpt5.seen_payloads[0])

    async def test_openai_max_tokens_and_max_completion_tokens_graceful_fallback(self) -> None:
        cache = StructuredCapabilityCache()

        # Case A: model rejects max_tokens -> falls back to max_completion_tokens.
        class _RequireMaxCompletionProvider:
            provider_config = {"id": "oai-req-mct", "type": "openai", "model": "custom-reasoning-1"}

            def __init__(self) -> None:
                self.seen_payloads: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                if "max_tokens" in payloads:
                    raise _Http400Error(
                        "Unsupported parameter: 'max_tokens' is not supported with this model. "
                        "Use 'max_completion_tokens' instead."
                    )
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_a = _RequireMaxCompletionProvider()
        res_a = await call_structured_json(
            p_a,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=6000,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertIs(res_a.data["needs_recall"], True)
        self.assertEqual(len(p_a.seen_payloads), 2)
        self.assertEqual(p_a.seen_payloads[0].get("max_tokens"), 6000)
        self.assertEqual(p_a.seen_payloads[1].get("max_completion_tokens"), 6000)
        self.assertNotIn("max_tokens", p_a.seen_payloads[1])

        # Case B: gpt-5 relay rejects max_completion_tokens -> falls back to max_tokens.
        class _RequireMaxTokensRelay:
            provider_config = {"id": "oai-req-mt", "type": "openai", "model": "gpt-5-relay"}

            def __init__(self) -> None:
                self.seen_payloads: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                if "max_completion_tokens" in payloads:
                    raise _Http400Error("Invalid request: unknown parameter 'max_completion_tokens'")
                return SimpleNamespace(completion_text='{"needs_recall": false}')

        p_b = _RequireMaxTokensRelay()
        res_b = await call_structured_json(
            p_b,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=6000,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertIs(res_b.data["needs_recall"], False)
        self.assertEqual(len(p_b.seen_payloads), 2)
        self.assertEqual(p_b.seen_payloads[0].get("max_completion_tokens"), 6000)
        self.assertEqual(p_b.seen_payloads[1].get("max_tokens"), 6000)
        self.assertNotIn("max_completion_tokens", p_b.seen_payloads[1])

        # Case C: quirky relay rejects BOTH -> omits token cap cleanly on 3rd attempt and succeeds.
        class _RejectBothProvider:
            provider_config = {"id": "oai-req-none", "type": "openai", "model": "deepseek-flash"}

            def __init__(self) -> None:
                self.seen_payloads: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                if "max_tokens" in payloads:
                    raise _Http400Error("unsupported parameter: max_tokens")
                if "max_completion_tokens" in payloads:
                    raise _Http400Error("unsupported parameter: max_completion_tokens")
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_c = _RejectBothProvider()
        res_c = await call_structured_json(
            p_c,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=6000,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertIs(res_c.data["needs_recall"], True)
        self.assertEqual(len(p_c.seen_payloads), 3)
        self.assertNotIn("max_tokens", p_c.seen_payloads[2])
        self.assertNotIn("max_completion_tokens", p_c.seen_payloads[2])

    async def test_native_route_preserves_enforced_max_tokens_when_text_chat_drops_kwargs_and_gemini_cfg(self) -> None:
        cache = StructuredCapabilityCache()

        # Simulates AstrBot's ProviderOpenAIOfficial: text_chat declares response_format + **kwargs
        # (NOT max_tokens!), and ignores kwargs["max_tokens"], while _query honors payloads["max_tokens"].
        class _AstrBotLikeOpenAIProvider:
            provider_config = {"id": "astr-oai", "type": "openai", "model": "deepseek-flash"}

            def __init__(self) -> None:
                self.api_keys = ["k1", "k2"]
                self.query_payloads: list[dict] = []

            async def _prepare_chat_payload(self, prompt="", system_prompt=""):
                return {"model": "deepseek-flash", "messages": [{"role": "user", "content": prompt}]}, []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.query_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text='{"needs_recall": true}')

            async def text_chat(self, prompt="", system_prompt="", response_format=None, **kwargs):
                # Deliberately drops kwargs["max_tokens"], mirroring AstrBot's _prepare_chat_payload!
                payloads, _ = await self._prepare_chat_payload(prompt=prompt, system_prompt=system_prompt)
                return await self._query(payloads, None)

        p_oai = _AstrBotLikeOpenAIProvider()
        await call_structured_json(
            p_oai,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertEqual(len(p_oai.query_payloads), 1)
        self.assertEqual(p_oai.query_payloads[0].get("max_tokens"), 8192)

        # Gemini _prepare_query_config receives cfg.max_output_tokens = 8192.
        class _GeminiWithConfig:
            provider_config = {"id": "gem-cfg", "type": "googlegenai", "model": "gemini-4-flash"}

            def __init__(self) -> None:
                self.seen_configs: list[SimpleNamespace] = []

            async def _prepare_query_config(self, payloads, tools=None):
                return SimpleNamespace(
                    tools=tools,
                    response_mime_type=None,
                    response_schema=None,
                    max_output_tokens=None,
                    thinking_config=SimpleNamespace(thinking_budget=None, thinking_level=None),
                )

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                cfg = await self._prepare_query_config(payloads, tools)
                self.seen_configs.append(cfg)
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_gem = _GeminiWithConfig()
        await call_structured_json(
            p_gem,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertEqual(p_gem.seen_configs[0].max_output_tokens, 8192)

    async def test_is_max_tokens_param_error_rejects_non_400_422_auth_quota_range_and_type_errors(self) -> None:
        # Positive cases: HTTP 400/422 param-name rejection and unexpected keyword TypeError.
        self.assertTrue(_is_max_tokens_param_error(_HttpError(400, "Unsupported parameter: 'max_tokens' is not supported")))
        self.assertTrue(_is_max_tokens_param_error(_HttpError(422, "extra_forbidden: max_completion_tokens is not permitted")))
        self.assertTrue(_is_max_tokens_param_error(TypeError("text_chat() got an unexpected keyword argument 'max_completion_tokens'")))

        # Negative cases: non-400/422 statuses, auth/quota/balance/payment errors, value-range 400s, non-kwarg TypeError.
        negative_errors = (
            _HttpError(401, "Unauthorized: max_tokens not allowed"),
            _HttpError(402, "Payment required: max_tokens not permitted on free tier"),
            _HttpError(403, "Forbidden: max_tokens is not allowed for this key"),
            _HttpError(404, "Not found: unknown parameter max_tokens"),
            _HttpError(429, "Rate limit exceeded: max_tokens not permitted"),
            _HttpError(500, "Internal error: max_tokens unsupported"),
            _HttpError(400, "Quota exceeded: max_tokens not allowed for this account"),
            _HttpError(400, "insufficient_balance: max_tokens not permitted"),
            _HttpError(400, "payment_required: max_tokens not allowed"),
            _HttpError(400, "unauthorized: max_tokens not allowed"),
            _HttpError(400, "permission denied: max_tokens not permitted"),
            _HttpError(400, "Invalid parameter: max_tokens must be between 1 and 4096"),
            _HttpError(400, "max_tokens exceeds maximum allowed (4096); not allowed"),
            TypeError("max_tokens must be int, not str"),
        )
        for exc in negative_errors:
            with self.subTest(exc=repr(exc)):
                self.assertFalse(_is_max_tokens_param_error(exc))

        # End-to-end: HTTP 402 mentioning max_tokens fails immediately with ZERO fallback retries.
        cache = StructuredCapabilityCache()

        class _PaymentRequiredProvider:
            provider_config = {"id": "oai-402", "type": "openai", "model": "gpt-4o"}

            def __init__(self) -> None:
                self.seen_payloads: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                raise _HttpError(402, "Payment required: max_tokens not permitted on free tier")

        p402 = _PaymentRequiredProvider()
        with self.assertRaises(_HttpError):
            await call_structured_json(
                p402,
                task="memory_summary",
                schema_name="gate",
                schema=get_recall_worthiness_schema(),
                system_prompt="JSON",
                prompt="hi",
                max_tokens=8192,
                enforce_max_tokens=True,
                capability_cache=cache,
            )
        self.assertEqual(len(p402.seen_payloads), 1)

    async def test_gpt5_max_tokens_only_text_chat_routes_to_native_or_avoids_duplicate_retries(self) -> None:
        cache = StructuredCapabilityCache()

        # Case 1: Provider has BOTH native _query AND text_chat declaring only max_tokens (no **kwargs) on gpt-5.
        # Must route directly to native _query so max_completion_tokens=8192 is delivered on attempt 1!
        class _Gpt5PatchedWithNative:
            provider_config = {"id": "oai-gpt5-native", "type": "openai", "model": "gpt-5"}

            def __init__(self) -> None:
                self.text_chat_calls = 0
                self.query_payloads: list[dict] = []

            async def text_chat(self, prompt, system_prompt="", response_format=None, max_tokens=None):
                self.text_chat_calls += 1
                return SimpleNamespace(completion_text='{"needs_recall": true}')

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.query_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_native = _Gpt5PatchedWithNative()
        await call_structured_json(
            p_native,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertEqual(p_native.text_chat_calls, 0)
        self.assertEqual(len(p_native.query_payloads), 1)
        self.assertEqual(p_native.query_payloads[0].get("max_completion_tokens"), 8192)
        self.assertNotIn("max_tokens", p_native.query_payloads[0])

        # Case 2: Provider has NO native _query and text_chat declares only max_tokens (no **kwargs) on o3.
        # Attempt 1 sends max_tokens=8192; on 400 rejection, must drop cap cleanly on Attempt 2
        # with ZERO duplicate identical max_tokens retry!
        class _O3TextChatOnly:
            provider_config = {"id": "oai-o3-tconly", "type": "openai", "model": "o3"}

            def __init__(self) -> None:
                self.seen_max_tokens: list[int | None] = []

            async def text_chat(self, prompt, system_prompt="", response_format=None, max_tokens=None):
                self.seen_max_tokens.append(max_tokens)
                if max_tokens is not None:
                    raise _Http400Error(
                        "Unsupported parameter: 'max_tokens' is not supported with this model. "
                        "Use 'max_completion_tokens' instead."
                    )
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_tc = _O3TextChatOnly()
        res_tc = await call_structured_json(
            p_tc,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            capability_cache=cache,
        )
        self.assertEqual(res_tc.data, {"needs_recall": True})
        self.assertEqual(p_tc.seen_max_tokens, [8192, None])

    async def test_anthropic_high_thinking_mode_raises_max_tokens_above_budget_tokens(self) -> None:
        cache = StructuredCapabilityCache()

        class _NativeAnthropicProvider:
            provider_config = {"id": "anth-high", "type": "anthropic", "model": "claude-sonnet-4-5"}

            def __init__(self) -> None:
                self.thinking_config: dict = {}
                self.seen_payloads: list[dict] = []
                self.seen_thinking_cfgs: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                self.seen_thinking_cfgs.append(dict(self.thinking_config))
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_anth = _NativeAnthropicProvider()
        await call_structured_json(
            p_anth,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            mode="off",
            max_tokens=8192,
            enforce_max_tokens=True,
            thinking_mode=THINKING_MODE_HIGH,
            capability_cache=cache,
        )
        self.assertEqual(len(p_anth.seen_payloads), 1)
        self.assertEqual(p_anth.seen_thinking_cfgs[0].get("budget_tokens"), 10240)
        self.assertGreaterEqual(p_anth.seen_payloads[0].get("max_tokens", 0), 10240 + 1024)

    async def test_max_tokens_none_preserves_provider_model_config_cap_on_native_openai(self) -> None:
        cache = StructuredCapabilityCache()

        # Case 1: Direct native _query — _prepare_chat_payload injects model_config.max_tokens=4096.
        # Calling with max_tokens=None must preserve it intact.
        class _NativeOpenAIWithModelCap:
            provider_config = {"id": "oai-model-cap", "type": "openai", "model": "gpt-4o"}

            def __init__(self) -> None:
                self.seen_payloads: list[dict] = []

            async def _prepare_chat_payload(self, prompt="", system_prompt=""):
                return {
                    "model": "gpt-4o",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 4096,
                }, []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_direct = _NativeOpenAIWithModelCap()
        res_direct = await call_structured_json(
            p_direct,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=None,
            capability_cache=cache,
        )
        self.assertIs(res_direct.data["needs_recall"], True)
        self.assertEqual(len(p_direct.seen_payloads), 1)
        self.assertEqual(p_direct.seen_payloads[0].get("max_tokens"), 4096)

        # Case 2: Multi-key text_chat wrapping _query — model_config.max_completion_tokens=6000 preserved.
        class _MultiKeyOpenAIWithModelCap:
            provider_config = {"id": "oai-mk-cap", "type": "openai", "model": "gpt-5"}

            def __init__(self) -> None:
                self.api_keys = ["k1", "k2"]
                self.seen_payloads: list[dict] = []

            async def _prepare_chat_payload(self, prompt="", system_prompt=""):
                return {
                    "model": "gpt-5",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_completion_tokens": 6000,
                }, []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text='{"needs_recall": true}')

            async def text_chat(self, prompt="", system_prompt="", response_format=None, **kwargs):
                payloads, _ = await self._prepare_chat_payload(prompt=prompt, system_prompt=system_prompt)
                return await self._query(payloads, None)

        p_mk = _MultiKeyOpenAIWithModelCap()
        res_mk = await call_structured_json(
            p_mk,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=None,
            capability_cache=cache,
        )
        self.assertIs(res_mk.data["needs_recall"], True)
        self.assertEqual(len(p_mk.seen_payloads), 1)
        self.assertEqual(p_mk.seen_payloads[0].get("max_completion_tokens"), 6000)

        # Case 3: Summarizer configured with max_output_tokens=0 (unbounded) preserves provider cap.
        class _SummaryOpenAIWithModelCap(_NativeOpenAIWithModelCap):
            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text=_valid_summary_json(), finish_reason="stop")

        p_sum = _SummaryOpenAIWithModelCap()
        summarizer = MemorySummarizer(
            provider_timeout_seconds=30,
            max_output_tokens_provider=lambda: 0,
        )
        sum_res = await summarizer.summarize_with_provider(
            p_sum,
            rows=_sample_rows(),
            session_label="群聊:测试群",
            provider_id="oai-model-cap",
        )
        self.assertIsNotNone(sum_res)
        self.assertEqual(len(p_sum.seen_payloads), 1)
        self.assertEqual(p_sum.seen_payloads[0].get("max_tokens"), 4096)

    async def test_text_chat_combined_max_tokens_and_reasoning_effort_fallback_no_resurrection(self) -> None:
        cache = StructuredCapabilityCache()

        # Case 1: Single-param text_chat (max_tokens + reasoning_effort, no **kwargs, no _query) on o3.
        # Attempt 1 rejects max_tokens -> Attempt 2 rejects reasoning_effort -> Attempt 3 sends neither
        # and must NOT resurrect max_tokens=8192!
        class _O3SingleParamRejectBoth:
            provider_config = {"id": "oai-o3-tc-both", "type": "openai", "model": "o3"}

            def __init__(self) -> None:
                self.calls: list[tuple[int | None, str | None]] = []

            async def text_chat(
                self,
                prompt,
                system_prompt="",
                response_format=None,
                max_tokens=None,
                reasoning_effort=None,
            ):
                self.calls.append((max_tokens, reasoning_effort))
                if max_tokens is not None:
                    raise _Http400Error(
                        "Unsupported parameter: 'max_tokens' is not supported with this model."
                    )
                if reasoning_effort is not None:
                    raise _Http400Error(
                        "Unsupported parameter: 'reasoning_effort' is not supported with this model."
                    )
                return SimpleNamespace(completion_text='{"needs_recall": true}')

        p_single = _O3SingleParamRejectBoth()
        res_single = await call_structured_json(
            p_single,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            thinking_mode=THINKING_MODE_LOW,
            capability_cache=cache,
        )
        self.assertEqual(res_single.data, {"needs_recall": True})
        self.assertEqual(p_single.calls, [(8192, "low"), (None, "low"), (None, None)])

        # Case 2: **kwargs text_chat (no _query) on gpt-5 rejecting max_completion_tokens,
        # max_tokens, AND reasoning_effort. Must succeed cleanly on attempt 4 without resurrecting
        # max_tokens or exhausting range(4).
        class _Gpt5VarKwRejectAllThree:
            provider_config = {"id": "oai-gpt5-tc-all3", "type": "openai", "model": "gpt-5"}

            def __init__(self) -> None:
                self.seen_kwargs: list[dict] = []

            async def text_chat(
                self,
                prompt,
                system_prompt="",
                response_format=None,
                reasoning_effort=None,
                **kwargs,
            ):
                seen = dict(kwargs)
                if reasoning_effort is not None:
                    seen["reasoning_effort"] = reasoning_effort
                self.seen_kwargs.append(seen)
                if "max_completion_tokens" in kwargs:
                    raise _Http400Error("Invalid request: unknown parameter 'max_completion_tokens'")
                if "max_tokens" in kwargs:
                    raise _Http400Error("Unsupported parameter: 'max_tokens' is not supported")
                if reasoning_effort is not None:
                    raise _Http400Error("Unsupported parameter: 'reasoning_effort' is not supported")
                return SimpleNamespace(completion_text='{"needs_recall": false}')

        p_varkw = _Gpt5VarKwRejectAllThree()
        res_varkw = await call_structured_json(
            p_varkw,
            task="memory_summary",
            schema_name="gate",
            schema=get_recall_worthiness_schema(),
            system_prompt="JSON",
            prompt="hi",
            max_tokens=8192,
            enforce_max_tokens=True,
            thinking_mode=THINKING_MODE_LOW,
            capability_cache=cache,
        )
        self.assertEqual(res_varkw.data, {"needs_recall": False})
        self.assertEqual(len(p_varkw.seen_kwargs), 4)
        self.assertEqual(p_varkw.seen_kwargs[0].get("max_completion_tokens"), 8192)
        self.assertEqual(p_varkw.seen_kwargs[0].get("reasoning_effort"), "low")
        self.assertEqual(p_varkw.seen_kwargs[1].get("max_tokens"), 8192)
        self.assertEqual(p_varkw.seen_kwargs[1].get("reasoning_effort"), "low")
        self.assertNotIn("max_completion_tokens", p_varkw.seen_kwargs[2])
        self.assertNotIn("max_tokens", p_varkw.seen_kwargs[2])
        self.assertEqual(p_varkw.seen_kwargs[2].get("reasoning_effort"), "low")
        self.assertNotIn("max_completion_tokens", p_varkw.seen_kwargs[3])
        self.assertNotIn("max_tokens", p_varkw.seen_kwargs[3])
        self.assertNotIn("reasoning_effort", p_varkw.seen_kwargs[3])


class SummarizerConsolidatorAndDecayBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_summarizer_enforces_budget_and_recovers_once_from_inherit_thinking_truncation(self) -> None:
        class _RunawayDeepSeekFlashProvider:
            def __init__(self) -> None:
                self.provider_config = {
                    "id": "deepseek/deepseek-flash",
                    "type": "openai",
                    "model": "deepseek-flash",
                    "reasoning": True,
                    "custom_extra_body": {"temperature": 1, "reasoning_effort": "max"},
                }
                self.seen_payloads: list[dict] = []

            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                # Under inherit (no reasoning_effort override), simulates spending all 8192 tokens reasoning.
                if payloads.get("reasoning_effort") != "low":
                    return SimpleNamespace(
                        completion_text='{"outcome": "memory", "summary": "truncated',
                        finish_reason="length",
                    )
                return SimpleNamespace(
                    completion_text=_valid_summary_json(),
                    finish_reason="stop",
                )

        provider = _RunawayDeepSeekFlashProvider()
        summarizer = MemorySummarizer(provider_timeout_seconds=30)
        result = await summarizer.summarize_with_provider(
            provider,
            rows=_sample_rows(),
            session_label="群聊:测试群",
            provider_id="deepseek/deepseek-flash",
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["outcome"], "memory")
        self.assertEqual(len(provider.seen_payloads), 2)
        # Attempt 1: inherit thinking + enforced max_tokens=8192.
        self.assertNotIn("reasoning_effort", provider.seen_payloads[0])
        self.assertEqual(provider.seen_payloads[0].get("max_tokens"), 8192)
        # Attempt 2: automatic low-thinking recovery retry + enforced max_tokens=8192.
        self.assertEqual(provider.seen_payloads[1].get("reasoning_effort"), "low")
        self.assertEqual(provider.seen_payloads[1].get("max_tokens"), 8192)

        # If caller explicitly configured thinking_mode="low" and it STILL truncates, do NOT loop-retry.
        class _AlwaysTruncateDeepSeekProvider(_RunawayDeepSeekFlashProvider):
            async def _query(self, payloads, tools=None, *, request_max_retries=1):
                self.seen_payloads.append(dict(payloads))
                return SimpleNamespace(completion_text='{"outcome": "memory"', finish_reason="length")

        always_trunc = _AlwaysTruncateDeepSeekProvider()
        with self.assertRaises(StructuredTruncationError):
            await summarizer.summarize_with_provider(
                always_trunc,
                rows=_sample_rows(),
                session_label="群聊:测试群",
                provider_id="deepseek/deepseek-flash",
                thinking_mode=THINKING_MODE_LOW,
            )
        self.assertEqual(len(always_trunc.seen_payloads), 1)

    async def test_service_wires_max_output_tokens_live_to_summarizer_consolidator_and_decay(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = MemoryCompanionService(
                context=None,
                config={"memory_summary": {"max_output_tokens": 4096, "thinking_mode": "low"}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            service._background_grace_seconds = 0.0
            try:
                self.assertEqual(service._summary_max_output_tokens(), 4096)
                self.assertEqual(service.summarizer._max_output_tokens(), 4096)

                # Live config update to 0 -> unbounded (None).
                service.config.raw["memory_summary"]["max_output_tokens"] = 0
                self.assertEqual(service._summary_max_output_tokens(), 0)
                self.assertIsNone(service.summarizer._max_output_tokens())

                # Restore to 6144 and verify consolidator & decay pass enforced max_tokens + thinking_mode.
                service.config.raw["memory_summary"]["max_output_tokens"] = 6144

                class _CaptureProvider:
                    provider_config = {"id": "cap-oai", "type": "openai", "model": "deepseek-flash"}

                    def __init__(self, payload_text: str) -> None:
                        self.payload_text = payload_text
                        self.seen: list[dict] = []

                    async def _query(self, payloads, tools=None, *, request_max_retries=1):
                        self.seen.append(dict(payloads))
                        return SimpleNamespace(completion_text=self.payload_text)

                cons_provider = _CaptureProvider('{"actions": []}')
                cons_data = await _invoke_consolidator_llm(service, cons_provider, "cap-oai", "consolidate")
                self.assertEqual(cons_data, {"actions": []})
                self.assertEqual(cons_provider.seen[0].get("max_tokens"), 6144)
                self.assertEqual(cons_provider.seen[0].get("reasoning_effort"), "low")

                decay_provider = _CaptureProvider(
                    '{"summary": "归并后摘要", "sensitivity": "internal", "memory_tier": "normal", "open_loops": []}'
                )
                service._provider_runtime_id = MethodType(lambda _s, _p: "cap-oai", service)
                rec = MemoryRecord(
                    id="m1",
                    memory_type="conversation_summary",
                    content="旧摘要。",
                    occurred_at="2026-10-01T10:00:00+08:00",
                )
                ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", user_id="u1", user_name="阿明")
                decay_res = await service._summarize_decay_records_structured(
                    decay_provider,
                    ctx=ctx,
                    items=[{"record": rec, "score": 0.9}],
                )
                self.assertEqual(decay_res["summary"], "归并后摘要")
                self.assertEqual(decay_provider.seen[0].get("max_tokens"), 6144)
                self.assertEqual(decay_provider.seen[0].get("reasoning_effort"), "low")
            finally:
                await service.aclose()

    async def test_consolidator_and_decay_recover_once_from_inherit_thinking_truncation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = MemoryCompanionService(
                context=None,
                config={"memory_summary": {"max_output_tokens": 8192, "thinking_mode": "inherit"}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            service._background_grace_seconds = 0.0
            try:
                class _RunawayThinkingProvider:
                    def __init__(self, ok_json: str, *, always_truncate: bool = False) -> None:
                        self.provider_config = {
                            "id": "deepseek/deepseek-flash",
                            "type": "openai",
                            "model": "deepseek-flash",
                            "reasoning": True,
                            "custom_extra_body": {"reasoning_effort": "max"},
                        }
                        self.ok_json = ok_json
                        self.always_truncate = always_truncate
                        self.seen_payloads: list[dict] = []

                    async def _query(self, payloads, tools=None, *, request_max_retries=1):
                        self.seen_payloads.append(dict(payloads))
                        if self.always_truncate or payloads.get("reasoning_effort") != "low":
                            return SimpleNamespace(
                                completion_text='{"truncated": true',
                                finish_reason="length",
                            )
                        return SimpleNamespace(
                            completion_text=self.ok_json,
                            finish_reason="stop",
                        )

                # 1) Core memory consolidator recovers on single-shot inherit -> low retry.
                cons_provider = _RunawayThinkingProvider('{"actions": []}')
                cons_res = await _invoke_consolidator_llm(
                    service, cons_provider, "deepseek/deepseek-flash", "consolidate"
                )
                self.assertEqual(cons_res, {"actions": []})
                self.assertEqual(len(cons_provider.seen_payloads), 2)
                self.assertNotIn("reasoning_effort", cons_provider.seen_payloads[0])
                self.assertEqual(cons_provider.seen_payloads[0].get("max_tokens"), 8192)
                self.assertEqual(cons_provider.seen_payloads[1].get("reasoning_effort"), "low")
                self.assertEqual(cons_provider.seen_payloads[1].get("max_tokens"), 8192)

                # 2) Sleep decay recovers on single-shot inherit -> low retry.
                decay_provider = _RunawayThinkingProvider(
                    '{"summary": "衰减自愈摘要", "sensitivity": "internal", "memory_tier": "normal", "open_loops": []}'
                )
                service._provider_runtime_id = MethodType(lambda _s, _p: "deepseek/deepseek-flash", service)
                rec = MemoryRecord(
                    id="m-trunc-1",
                    memory_type="conversation_summary",
                    content="较早期的对话摘要。",
                    occurred_at="2026-10-01T10:00:00+08:00",
                )
                ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", user_id="u1", user_name="阿明")
                decay_res = await service._summarize_decay_records_structured(
                    decay_provider,
                    ctx=ctx,
                    items=[{"record": rec, "score": 0.9}],
                )
                self.assertEqual(decay_res["summary"], "衰减自愈摘要")
                self.assertEqual(len(decay_provider.seen_payloads), 2)
                self.assertNotIn("reasoning_effort", decay_provider.seen_payloads[0])
                self.assertEqual(decay_provider.seen_payloads[0].get("max_tokens"), 8192)
                self.assertEqual(decay_provider.seen_payloads[1].get("reasoning_effort"), "low")
                self.assertEqual(decay_provider.seen_payloads[1].get("max_tokens"), 8192)

                # 3) Explicit thinking_mode="low" does NOT loop-retry on truncation in consolidator or decay.
                service.config.raw["memory_summary"]["thinking_mode"] = "low"
                cons_always = _RunawayThinkingProvider('{"actions": []}', always_truncate=True)
                with self.assertRaises(StructuredTruncationError):
                    await _invoke_consolidator_llm(
                        service, cons_always, "deepseek/deepseek-flash", "consolidate"
                    )
                self.assertEqual(len(cons_always.seen_payloads), 1)

                decay_always = _RunawayThinkingProvider('{"summary": "x"}', always_truncate=True)
                with self.assertRaises(StructuredTruncationError):
                    await service._summarize_decay_records_structured(
                        decay_always,
                        ctx=ctx,
                        items=[{"record": rec, "score": 0.9}],
                    )
                self.assertEqual(len(decay_always.seen_payloads), 1)
            finally:
                await service.aclose()


if __name__ == "__main__":
    unittest.main()

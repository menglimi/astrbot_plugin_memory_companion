"""Unified cross-vendor structured JSON invocation layer for MemoryCompanion.

Routes all JSON-returning LLM tasks through one clean interface featuring:
  - Cross-vendor protocol support (OpenAI Chat, OpenAI Responses, Google Gemini,
    Anthropic typed tool, and generic compatible providers), working seamlessly
    on BOTH patched AstrBot hosts (``text_chat(response_format=...)``) and
    unpatched AstrBot hosts (via shallow-copy native ``_query`` /
    ``_prepare_query_config`` with safe ``text_chat`` fallback).
  - 4-tier automatic downgrade ladder backed by a 30-minute TTL
    negative-capability cache keyed by ``(provider_id, model, config_hash)``:
      L1: strict ``json_schema`` (OpenAI / Responses / Gemini ``response_schema``)
      L2: ``json_object`` / ``gemini_json_mime`` / ``anthropic_typed_tool``
      L3: prompt-only + unified ``JSONDecoder.raw_decode``
  - Truncation & Refusal Guard inspecting ``finish_reason == "length"`` /
    ``max_output_tokens`` / ``MAX_TOKENS`` and explicit ``refusal`` BEFORE JSON
    parsing, raising ``StructuredTruncationError`` or ``StructuredRefusalError``.
  - ``max_tokens``, ``temperature``, and ``disable_thinking`` controls for
    low-latency hot-path classification/gate tasks.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import copy
from dataclasses import dataclass
import hashlib
import inspect
import json
import logging
import re
import threading
import time
from typing import Any

from .models import clean_text
from .prompt_overrides import ensure_json_prompt_anchor
from .structured_schemas import (
    get_boolean_gate_schema,
    normalize_schema_for_gemini,
    to_anthropic_tool_definition,
    to_openai_response_format,
    to_openai_responses_text_format,
)


logger = logging.getLogger("astrbot")

STRUCTURED_OUTPUT_MODES = frozenset({"auto", "json_schema", "json_object", "off"})
DEFAULT_STRUCTURED_OUTPUT_MODE = "auto"

THINKING_MODE_INHERIT = "inherit"
THINKING_MODE_SMART = "smart"
THINKING_MODE_OFF = "off"
THINKING_MODE_MINIMAL = "minimal"
THINKING_MODE_LOW = "low"
THINKING_MODE_MEDIUM = "medium"
THINKING_MODE_HIGH = "high"
DEFAULT_SUMMARY_THINKING_MODE = THINKING_MODE_INHERIT
THINKING_MODES = frozenset({
    THINKING_MODE_INHERIT,
    THINKING_MODE_SMART,
    THINKING_MODE_OFF,
    THINKING_MODE_MINIMAL,
    THINKING_MODE_LOW,
    THINKING_MODE_MEDIUM,
    THINKING_MODE_HIGH,
})
_ACTIVE_OVERRIDE_THINKING_MODES = frozenset({
    THINKING_MODE_OFF,
    THINKING_MODE_MINIMAL,
    THINKING_MODE_LOW,
    THINKING_MODE_MEDIUM,
    THINKING_MODE_HIGH,
})
DEDICATED_SUMMARY_PROVIDER_SOURCES = frozenset({
    "primary",
    "fallback",
    "scene_primary",
    "scene_fallback",
    "dedicated",
    "summary_primary",
    "summary_fallback",
})
_EXPLICIT_THINKING_KEYS = frozenset({
    "reasoning_effort",
    "reasoning",
    "thinking",
    "thinking_config",
    "thinkingconfig",
    "thinking_budget",
    "thinkingbudget",
    "thinking_level",
    "thinkinglevel",
    "enable_thinking",
    "budget_tokens",
    "include_thoughts",
})
_NESTED_THINKING_CONTAINERS = frozenset({
    "google",
    "extra_body",
    "generation_config",
    "generationconfig",
})

_GEMINI_MODEL_VERSION_RE = re.compile(r"gemini[-_\s]*(\d+)(?:\.(\d+))?", re.IGNORECASE)
_THINKING_OFF_EFFORT_VALUES = frozenset({"none", "off", "0", "false", "disabled"})
_THINKING_MODEL_FAMILY_RE = re.compile(
    r"(?:^|[/_\-\s:])(?:"
    r"o1|o3|o4|r1|qwq|thinking|reasoner|deepseek-r1|deepseek-v4|deepseek-flash|"
    r"gemini-2\.5|gemini-3|gemini-4|"
    r"gpt-5|gpt-6|"
    r"qwen3|glm-(?:4\.[5-9]|5|z)|mimo-v2"
    r")(?:$|[/_\-\s:.])"
    r"|-(?:thinking|reasoning|high)\b",
    re.IGNORECASE,
)
_NON_DISABLEABLE_THINKING_MODEL_RE = re.compile(
    r"(?:^|[/_\-\s:])(?:"
    r"o1|o3|o4|r1|qwq|thinking|reasoner|deepseek-r1|"
    r"gemini-2\.5-pro|gemini-3|gemini-4"
    r")(?:$|[/_\-\s:.])"
    r"|-(?:thinking|reasoning)\b",
    re.IGNORECASE,
)
DEFAULT_THINKING_OUTPUT_FALLBACK_CAP = 16384
DEFAULT_SUMMARY_MAX_OUTPUT_TOKENS = 8192
MIN_SUMMARY_MAX_OUTPUT_TOKENS = 256
MAX_SUMMARY_MAX_OUTPUT_TOKENS = 65536
_OPENAI_MAX_COMPLETION_TOKENS_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6")
_MAX_TOKENS_PARAM_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
_MAX_TOKENS_PARAM_ERROR_HINTS = (
    "not supported",
    "unsupported",
    "does not support",
    "doesn't support",
    "unknown parameter",
    "unknown field",
    "unrecognized",
    "extra_forbidden",
    "unexpected keyword",
    "invalid parameter",
    "invalid argument",
    "use 'max_completion_tokens'",
    'use "max_completion_tokens"',
    "use 'max_tokens'",
    'use "max_tokens"',
    "disallowed",
    "not allowed",
    "not permitted",
)

TIER_L1_JSON_SCHEMA = "L1_json_schema"
TIER_L2_JSON_OBJECT = "L2_json_object"
TIER_L2_GEMINI_JSON = "L2_gemini_json"
TIER_L2_ANTHROPIC_TOOL = "L2_anthropic_tool"
TIER_L3_PROMPT_ONLY = "L3_prompt_only"

TIER_LABELS_ZH: dict[str, str] = {
    TIER_L1_JSON_SCHEMA: "L1 严格 Schema",
    TIER_L2_JSON_OBJECT: "L2 JSON 对象",
    TIER_L2_GEMINI_JSON: "L2 Gemini JSON",
    TIER_L2_ANTHROPIC_TOOL: "L2 Anthropic 工具",
    TIER_L3_PROMPT_ONLY: "L3 提示词解析",
    "pending": "待探测",
}

DEFAULT_CAPABILITY_CACHE_TTL_SECONDS = 1800.0  # 30 minutes
_ANTHROPIC_EMIT_TOOL_NAME = "emit_json"

_THINK_BLOCK_RE = re.compile(r"<(?:think|thinking)>[\s\S]*?</(?:think|thinking)>", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"```(?:json)?[ \t]*\r?\n?", re.IGNORECASE)

_TRUNCATION_REASONS = frozenset({
    "length",
    "max_tokens",
    "max_output_tokens",
    "max_token",
    "token_limit",
})
_REFUSAL_REASONS = frozenset({
    "refusal",
    "content_filter",
    "safety",
    "prohibited_content",
    "blocklist",
    "spii",
})
_PROTOCOL_CAPABILITY_KEYWORDS = (
    "response_format",
    "json_schema",
    "json_object",
    "json_mode",
    "json mode",
    "response_schema",
    "response_mime_type",
    "structured output",
    "structured_output",
    "structured outputs",
    "structured_outputs",
    "additionalproperties",
    "additional_properties",
    "text.format",
    "tool_choice",
    "input_schema",
    "invalid schema",
    "schema must",
    "must contain the word 'json'",
    'must contain the word "json"',
)
_CAPABILITY_REJECTION_HINTS = (
    "not supported",
    "unsupported",
    "does not support",
    "doesn't support",
    "not enabled",
    "not allowed",
    "not permitted",
    "cannot be used",
    "can not be used",
    "incompatible",
    "invalid",
    "unknown parameter",
    "unrecognized",
    "extra_forbidden",
    "unexpected keyword argument",
    "schema must",
    "must be",
    "must contain the word 'json'",
    'must contain the word "json"',
    "additionalproperties",
    "additional_properties",
    "rejected",
    "disallowed",
    "forbid",
    "bad request",
)
_NON_CAPABILITY_ERROR_HINTS = (
    "context_length",
    "maximum context",
    "context window",
    "prompt is too long",
    "too long",
    "too many tokens",
    "input length exceeds",
    "token limit",
    "content_policy",
    "content policy",
    "content_filter",
    "content filter",
    "moderation",
    "invalid api key",
    "invalid_api_key",
    "insufficient_quota",
    "quota exceeded",
    "quota_exceeded",
    "quota_exhausted",
    "quota exhausted",
    "insufficient_balance",
    "insufficient balance",
    "balance_insufficient",
    "balance insufficient",
    "upstream_balance_insufficient",
    "payment required",
    "payment_required",
    "unauthorized",
    "authentication",
    "permission",
    "access forbidden",
    "request forbidden",
    "403 forbidden",
    "access denied",
    "access_denied",
    "rate limit",
    "rate_limit",
    "billing",
)
_MAX_TOKENS_VALUE_RANGE_HINTS = (
    "must be between",
    "must be at least",
    "must be at most",
    "must be less than",
    "must be greater than",
    "must be <=",
    "must be >=",
    "out of range",
    "exceeds maximum",
    "exceeds the maximum",
    "greater than the maximum",
    "value is too large",
    "too large",
    "less than or equal",
    "maximum allowed",
    "max allowed",
    "valid range",
    "range [",
    "must be a positive",
    "must be an integer",
)
_TRANSIENT_OR_AUTH_STATUS_CODES = frozenset({401, 402, 403, 408, 429, 500, 502, 503, 504})
_THINKING_UNSUPPORTED_HINTS = (
    "reasoning_effort",
    "reasoning",
    "thinking_config",
    "thinking_budget",
    "thinking_level",
    "thinking",
    "budget 0",
    "budget_tokens",
)


def normalize_structured_output_mode(value: Any) -> str:
    raw = clean_text(value, 32).lower()
    if raw in STRUCTURED_OUTPUT_MODES:
        return raw
    return DEFAULT_STRUCTURED_OUTPUT_MODE


def normalize_thinking_mode(value: Any, *, default: str = THINKING_MODE_INHERIT) -> str:
    raw = clean_text(value, 32).lower()
    if raw in THINKING_MODES:
        return raw
    return default if default in THINKING_MODES else THINKING_MODE_INHERIT


def normalize_summary_max_output_tokens(
    value: Any,
    *,
    default: int = DEFAULT_SUMMARY_MAX_OUTPUT_TOKENS,
) -> int:
    """Normalize ``memory_summary.max_output_tokens`` (``0`` = unbounded, else ``256..65536``)."""
    fallback = 0 if default <= 0 else max(MIN_SUMMARY_MAX_OUTPUT_TOKENS, min(MAX_SUMMARY_MAX_OUTPUT_TOKENS, int(default)))
    if value is None or isinstance(value, bool):
        return fallback
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    if parsed <= 0:
        return 0
    return max(MIN_SUMMARY_MAX_OUTPUT_TOKENS, min(MAX_SUMMARY_MAX_OUTPUT_TOKENS, parsed))


def _openai_max_tokens_field(model_name: str) -> str:
    """Choose ``max_completion_tokens`` for o-series/GPT-5+ models, else ``max_tokens``."""
    base_name = str(model_name or "").strip().casefold().rsplit("/", 1)[-1]
    if base_name.startswith(_OPENAI_MAX_COMPLETION_TOKENS_PREFIXES):
        return "max_completion_tokens"
    return "max_tokens"


def _alternate_max_tokens_field(field: str) -> str:
    return "max_tokens" if field == "max_completion_tokens" else "max_completion_tokens"


def _is_max_tokens_param_error(exc: BaseException) -> bool:
    """Return True only when the provider rejected the output-token parameter name itself."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return False
    status_code = _extract_status_code(exc)
    if status_code is not None and status_code not in (400, 422):
        return False
    msg = str(exc or "").lower()
    if not any(key in msg for key in _MAX_TOKENS_PARAM_KEYS):
        return False
    if any(tok in msg for tok in _NON_CAPABILITY_ERROR_HINTS):
        return False
    if any(tok in msg for tok in _MAX_TOKENS_VALUE_RANGE_HINTS):
        return False
    if isinstance(exc, TypeError):
        return "unexpected keyword" in msg or (
            "keyword" in msg
            and any(tok in msg for tok in ("unexpected", "unknown", "unsupported", "invalid"))
        )
    return any(hint in msg for hint in _MAX_TOKENS_PARAM_ERROR_HINTS)


def _has_explicit_thinking_value(key: str, value: Any) -> bool:
    if value is None:
        return False
    lowered_key = str(key or "").strip().lower()
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if not cleaned:
            return False
        if lowered_key in {"level", "thinking_level", "thinkinglevel", "effort"} and cleaned == "auto":
            return False
        return True
    if isinstance(value, Mapping):
        if not value:
            return False
        return any(_has_explicit_thinking_value(str(k), v) for k, v in value.items())
    return False


def _mapping_has_explicit_thinking(mapping: Any, *, depth: int = 0) -> bool:
    if not isinstance(mapping, Mapping) or depth > 3:
        return False
    for raw_key, val in mapping.items():
        key = str(raw_key or "").strip().lower()
        if key in _EXPLICIT_THINKING_KEYS and _has_explicit_thinking_value(key, val):
            return True
        if key in _NESTED_THINKING_CONTAINERS and isinstance(val, Mapping):
            if _mapping_has_explicit_thinking(val, depth=depth + 1):
                return True
    return False


def _provider_section_has_explicit_thinking(section: Any) -> bool:
    if not isinstance(section, Mapping) or not section:
        return False
    for raw_key, val in section.items():
        key = str(raw_key or "").strip().lower()
        if key in {"type", "budget", "budget_tokens", "thinking_budget", "level", "thinking_level", "effort", "enabled", "enable_thinking"}:
            if _has_explicit_thinking_value(key, val):
                return True
    return _mapping_has_explicit_thinking(section)


def provider_has_explicit_thinking_config(provider: Any) -> bool:
    """Return True when the AstrBot Provider page explicitly configures thinking/reasoning."""
    if provider is None:
        return False
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        if _mapping_has_explicit_thinking(cfg.get("custom_extra_body")):
            return True
        if _provider_section_has_explicit_thinking(cfg.get("gm_thinking_config")):
            return True
        if _provider_section_has_explicit_thinking(cfg.get("anth_thinking_config")):
            return True
        if _mapping_has_explicit_thinking(cfg):
            return True
    attr_thinking = getattr(provider, "thinking_config", None)
    if _provider_section_has_explicit_thinking(attr_thinking):
        return True
    return False


def resolve_smart_thinking_mode(provider: Any, *, provider_source: str = "") -> str:
    """Resolve ``thinking_mode='smart'`` without overriding dedicated or pre-configured providers.

    Applies ``low`` ONLY when reusing a default/fallback chat provider that has
    no explicit thinking/reasoning configuration on the AstrBot Provider page.
    Dedicated summary providers and providers with explicit ``custom_extra_body``
    or native thinking settings keep ``inherit`` untouched.
    """
    source = clean_text(provider_source, 48).lower()
    if source in DEDICATED_SUMMARY_PROVIDER_SOURCES:
        return THINKING_MODE_INHERIT
    if provider_has_explicit_thinking_config(provider):
        return THINKING_MODE_INHERIT
    return THINKING_MODE_LOW


def resolve_thinking_mode(
    thinking_mode: Any = "",
    *,
    disable_thinking: bool = False,
    provider: Any = None,
    provider_source: str = "",
) -> str:
    raw = clean_text(thinking_mode, 32).lower()
    if raw == THINKING_MODE_SMART:
        return resolve_smart_thinking_mode(provider, provider_source=provider_source)
    if raw in THINKING_MODES:
        return raw
    if disable_thinking:
        return THINKING_MODE_OFF
    return THINKING_MODE_INHERIT


def _is_gemini_3_or_newer(model_name: str) -> bool:
    match = _GEMINI_MODEL_VERSION_RE.search(str(model_name or ""))
    if not match:
        return False
    try:
        return int(match.group(1)) >= 3
    except (TypeError, ValueError):
        return False


def _is_gemini_flash_or_lite(model_name: str) -> bool:
    lowered = str(model_name or "").lower()
    return "flash" in lowered or "lite" in lowered


def _gemini_thinking_level_name(model_name: str, thinking_mode: str) -> str:
    if thinking_mode == THINKING_MODE_HIGH:
        return "HIGH"
    if thinking_mode == THINKING_MODE_MEDIUM:
        return "MEDIUM"
    if thinking_mode in {THINKING_MODE_OFF, THINKING_MODE_MINIMAL} and _is_gemini_flash_or_lite(model_name):
        return "MINIMAL"
    return "LOW"


def _gemini_25_thinking_budget(thinking_mode: str) -> int:
    if thinking_mode == THINKING_MODE_OFF:
        return 0
    if thinking_mode == THINKING_MODE_MINIMAL:
        return 128
    if thinking_mode == THINKING_MODE_LOW:
        return 512
    if thinking_mode == THINKING_MODE_MEDIUM:
        return 2048
    if thinking_mode == THINKING_MODE_HIGH:
        return 8192
    return 512


def _reasoning_effort_for_mode(dialect: str, model_name: str, thinking_mode: str) -> str | None:
    if thinking_mode in {THINKING_MODE_INHERIT, THINKING_MODE_SMART}:
        return None
    if dialect == "gemini":
        if _is_gemini_3_or_newer(model_name):
            return _gemini_thinking_level_name(model_name, thinking_mode).lower()
        if thinking_mode == THINKING_MODE_OFF:
            return "none"
        if thinking_mode == THINKING_MODE_MINIMAL:
            return "minimal"
        if thinking_mode == THINKING_MODE_MEDIUM:
            return "medium"
        if thinking_mode == THINKING_MODE_HIGH:
            return "high"
        return "low"
    if thinking_mode == THINKING_MODE_OFF:
        return "none"
    if thinking_mode == THINKING_MODE_MINIMAL:
        return "minimal"
    if thinking_mode == THINKING_MODE_MEDIUM:
        return "medium"
    if thinking_mode == THINKING_MODE_HIGH:
        return "high"
    return "low"


def _apply_gemini_thinking_config(cfg: Any, *, model_name: str, thinking_mode: str) -> bool:
    """Apply Gemini 3/4 ThinkingLevel or Gemini 2.5 thinking_budget safely on ``cfg``."""
    if thinking_mode not in _ACTIVE_OVERRIDE_THINKING_MODES:
        return False
    if not hasattr(cfg, "thinking_config"):
        return False
    is_v3_plus = _is_gemini_3_or_newer(model_name)
    budget = _gemini_25_thinking_budget(thinking_mode)
    level_name = _gemini_thinking_level_name(model_name, thinking_mode)
    try:
        from google.genai import types as genai_types  # type: ignore[import-not-found]
    except Exception:
        genai_types = None

    if is_v3_plus:
        if genai_types is not None:
            level_enum = getattr(genai_types, "ThinkingLevel", None)
            level_value = (
                getattr(level_enum, level_name, None)
                if level_enum is not None
                else None
            )
            if level_value is None and level_enum is not None:
                level_value = getattr(level_enum, "LOW", None)
            if level_value is None:
                level_value = level_name
            try:
                cfg.thinking_config = genai_types.ThinkingConfig(thinking_level=level_value)
                return True
            except Exception:
                pass
        tc = getattr(cfg, "thinking_config", None)
        if tc is not None and hasattr(tc, "thinking_level"):
            try:
                tc.thinking_level = level_name
                if hasattr(tc, "thinking_budget"):
                    tc.thinking_budget = None
                return True
            except Exception:
                pass

    if genai_types is not None:
        try:
            cfg.thinking_config = genai_types.ThinkingConfig(thinking_budget=budget)
            return True
        except Exception:
            pass
    tc = getattr(cfg, "thinking_config", None)
    if tc is not None and hasattr(tc, "thinking_budget"):
        tc.thinking_budget = budget
        return True
    return False


def tier_label_zh(tier: str) -> str:
    return TIER_LABELS_ZH.get(str(tier or "").strip(), str(tier or "待探测"))


class StructuredOutputError(ValueError):
    """Base error raised by the structured JSON invocation layer."""

    def __init__(
        self,
        message: str,
        *,
        raw_text: str = "",
        tier: str = "",
        finish_reason: str = "",
        refusal: str = "",
        provider_id: str = "",
    ) -> None:
        super().__init__(message)
        self.raw_text = str(raw_text or "")[:8000]
        self.tier = str(tier or "")
        self.finish_reason = str(finish_reason or "")
        self.refusal = str(refusal or "")[:1000]
        self.provider_id = str(provider_id or "")


class StructuredTruncationError(StructuredOutputError):
    """Raised when the provider stopped due to token budget truncation before completion."""


class StructuredRefusalError(StructuredOutputError):
    """Raised when the provider explicitly refused the structured JSON request."""


class StructuredParseError(StructuredOutputError):
    """Raised when a non-truncated, non-refused completion did not contain a JSON object."""


@dataclass(slots=True)
class StructuredJsonResult:
    data: dict[str, Any]
    raw_text: str
    response: Any
    tier: str
    dialect: str
    downgraded: bool = False
    attempts: int = 1
    elapsed_ms: int = 0
    finish_reason: str = ""


def parse_json_object_text(
    text: str,
    *,
    max_chars: int = 0,
    expected_keys: Any = None,
) -> dict[str, Any] | None:
    """Decode a JSON object reliably using fence-aware ``JSONDecoder.raw_decode``.

    Resistant to:
      - Preamble brace hijacking (e.g. prose quoting ``{"outcome": "no_memory"}``
        before the real JSON payload).
      - Embedded triple-backtick code fences inside JSON string values.
      - Leaked ``<think>...</think>`` reasoning blocks.
    """
    raw = str(text or "")
    if max_chars > 0:
        raw = clean_text(raw, max_chars)
    else:
        raw = raw.strip()
    if not raw:
        return None

    # Strip leaked thinking tags before scanning for JSON objects.
    cleaned = _THINK_BLOCK_RE.sub("", raw).strip()
    if not cleaned:
        cleaned = raw

    expected_key_set: frozenset[str] = (
        frozenset(str(k) for k in expected_keys if str(k))
        if expected_keys is not None
        else frozenset()
    )
    decoder = json.JSONDecoder()
    # Map (start_idx, end_idx) -> (obj, from_fence)
    found: dict[tuple[int, int], tuple[dict[str, Any], bool]] = {}

    # 1) Direct raw_decode right after opening markdown code fences.
    # Avoids non-greedy regex truncation when JSON string values contain ```.
    text_len = len(cleaned)
    for match in _FENCE_OPEN_RE.finditer(cleaned):
        pos = match.end()
        while pos < text_len and cleaned[pos].isspace():
            pos += 1
        if pos >= text_len or cleaned[pos] != "{":
            continue
        try:
            parsed, end = decoder.raw_decode(cleaned, pos)
        except Exception:
            continue
        if isinstance(parsed, dict):
            found[(pos, end)] = (parsed, True)

    # 2) Scan all top-level JSON objects across the entire cleaned text,
    # jumping past each decoded outer object so nested dicts do not compete.
    idx = 0
    while idx < text_len:
        if cleaned[idx] != "{":
            idx += 1
            continue
        try:
            parsed, end = decoder.raw_decode(cleaned, idx)
        except Exception:
            idx += 1
            continue
        if isinstance(parsed, dict):
            if (idx, end) not in found:
                found[(idx, end)] = (parsed, False)
            idx = end
        else:
            idx += 1

    if not found:
        return None
    if len(found) == 1:
        return next(iter(found.values()))[0]

    def _score(item: tuple[tuple[int, int], tuple[dict[str, Any], bool]]) -> tuple[int, int, int, int, int]:
        (start_idx, end_idx), (obj, from_fence) = item
        key_hits = sum(1 for k in expected_key_set if k in obj) if expected_key_set else 0
        return (
            key_hits,
            1 if from_fence else 0,
            len(obj),
            start_idx,
            end_idx - start_idx,
        )

    best_item = max(found.items(), key=_score)
    return best_item[1][0]


def parse_boolean_json_text(text: str, key: str) -> bool | None:
    """Extract a boolean value for ``key`` from structured JSON or bare literal fallback."""
    payload = parse_json_object_text(text, max_chars=2000)
    if isinstance(payload, Mapping) and key in payload:
        val = payload[key]
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            lowered = val.strip().lower()
            if lowered in {"true", "yes", "1"}:
                return True
            if lowered in {"false", "no", "0"}:
                return False
    lowered_raw = _THINK_BLOCK_RE.sub("", str(text or "")).strip().lower()
    if lowered_raw in {"true", "yes", "是"}:
        return True
    if lowered_raw in {"false", "no", "否"}:
        return False
    return None


def _enum_or_str(value: Any) -> str:
    if value is None:
        return ""
    name = getattr(value, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip().lower()
    raw = str(value).strip()
    if "." in raw and raw.split(".", 1)[0].lower() in {"finishreason", "stopreason"}:
        raw = raw.rsplit(".", 1)[-1]
    return raw.lower()


def inspect_response_stop_and_refusal(resp: Any) -> tuple[str, str]:
    """Inspect finish/stop reason and explicit refusal across all provider formats.

    Returns ``(finish_reason, refusal_text)`` with normalized lowercase
    ``finish_reason`` (e.g. ``"length"``, ``"max_output_tokens"``, ``"stop"``).
    """
    if resp is None:
        return "", ""

    finish_reason = ""
    refusal_text = ""

    def _inspect_obj(obj: Any) -> None:
        nonlocal finish_reason, refusal_text
        if obj is None:
            return

        # Direct refusal attribute or dict key
        if not refusal_text:
            direct_refusal = (
                obj.get("refusal") if isinstance(obj, Mapping) else getattr(obj, "refusal", None)
            )
            if isinstance(direct_refusal, str) and direct_refusal.strip():
                refusal_text = direct_refusal.strip()

        # Direct finish_reason / stop_reason
        if not finish_reason:
            for attr in ("finish_reason", "stop_reason"):
                val = obj.get(attr) if isinstance(obj, Mapping) else getattr(obj, attr, None)
                norm = _enum_or_str(val)
                if norm:
                    finish_reason = norm
                    break

        # OpenAI Responses incomplete_details / output refusal items
        incomplete = (
            obj.get("incomplete_details")
            if isinstance(obj, Mapping)
            else getattr(obj, "incomplete_details", None)
        )
        if incomplete is not None and not finish_reason:
            inc_reason = (
                incomplete.get("reason")
                if isinstance(incomplete, Mapping)
                else getattr(incomplete, "reason", None)
            )
            norm = _enum_or_str(inc_reason)
            if norm:
                finish_reason = norm
        status = (
            obj.get("status") if isinstance(obj, Mapping) else getattr(obj, "status", None)
        )
        if _enum_or_str(status) == "incomplete" and not finish_reason:
            finish_reason = "max_output_tokens"

        output_items = (
            obj.get("output") if isinstance(obj, Mapping) else getattr(obj, "output", None)
        )
        if isinstance(output_items, list) and not refusal_text:
            for out_item in output_items:
                contents = (
                    out_item.get("content")
                    if isinstance(out_item, Mapping)
                    else getattr(out_item, "content", None)
                )
                if not isinstance(contents, list):
                    continue
                for part in contents:
                    ptype = (
                        part.get("type")
                        if isinstance(part, Mapping)
                        else getattr(part, "type", None)
                    )
                    if str(ptype or "").lower() == "refusal":
                        rtxt = (
                            part.get("refusal") or part.get("text")
                            if isinstance(part, Mapping)
                            else (getattr(part, "refusal", None) or getattr(part, "text", None))
                        )
                        refusal_text = str(rtxt or "model_refusal").strip()
                        break

        # OpenAI ChatCompletion choices
        choices = obj.get("choices") if isinstance(obj, Mapping) else getattr(obj, "choices", None)
        if isinstance(choices, list) and choices:
            first = choices[0]
            if not finish_reason:
                fr = (
                    first.get("finish_reason")
                    if isinstance(first, Mapping)
                    else getattr(first, "finish_reason", None)
                )
                norm = _enum_or_str(fr)
                if norm:
                    finish_reason = norm
            message = (
                first.get("message")
                if isinstance(first, Mapping)
                else getattr(first, "message", None)
            )
            if message is not None and not refusal_text:
                msg_refusal = (
                    message.get("refusal")
                    if isinstance(message, Mapping)
                    else getattr(message, "refusal", None)
                )
                if isinstance(msg_refusal, str) and msg_refusal.strip():
                    refusal_text = msg_refusal.strip()

        # Gemini candidates
        candidates = (
            obj.get("candidates")
            if isinstance(obj, Mapping)
            else getattr(obj, "candidates", None)
        )
        if isinstance(candidates, list) and candidates:
            cand = candidates[0]
            if not finish_reason:
                fr = (
                    cand.get("finish_reason")
                    if isinstance(cand, Mapping)
                    else getattr(cand, "finish_reason", None)
                )
                norm = _enum_or_str(fr)
                if norm:
                    finish_reason = norm
            if not refusal_text and finish_reason in _REFUSAL_REASONS:
                refusal_text = f"gemini_{finish_reason}"

    _inspect_obj(resp)
    raw_completion = getattr(resp, "raw_completion", None)
    if raw_completion is not None and raw_completion is not resp:
        _inspect_obj(raw_completion)

    if not refusal_text and finish_reason in _REFUSAL_REASONS:
        refusal_text = finish_reason
    return finish_reason, refusal_text


def _is_truncated_finish_reason(finish_reason: str) -> bool:
    return str(finish_reason or "").strip().lower() in _TRUNCATION_REASONS


def detect_provider_dialect(provider: Any) -> str:
    """Detect provider wire dialect without importing optional vendor SDKs."""
    if provider is None:
        return "compat"

    meta_type = ""
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
            meta_type = str(getattr(meta, "type", "") or "").lower()
        except Exception:
            meta_type = ""
    cfg = getattr(provider, "provider_config", None)
    cfg_type = str(cfg.get("type") or "").lower() if isinstance(cfg, Mapping) else ""
    cls = type(provider)
    cls_hint = f"{cls.__module__}.{cls.__name__}".lower()

    def _match(text: str) -> str:
        if not text:
            return ""
        if "openai_responses" in text or "responses_source" in text or "provideropenairesponses" in text:
            return "openai_responses"
        if "gemini" in text or "google_genai" in text or "googlegenai" in text:
            return "gemini"
        if "anthropic" in text or "claude" in text:
            return "anthropic"
        if any(
            token in text
            for token in (
                "openai",
                "deepseek",
                "groq",
                "openrouter",
                "xai",
                "zhipu",
                "xiaomi",
                "minimax",
                "kimi",
                "longcat",
                "aihubmix",
                "mirarouter",
                "ssycloud",
                "vllm",
                "ollama",
                "siliconflow",
            )
        ):
            return "openai"
        return ""

    # Prefer authoritative declared provider type over class/module heuristics.
    for source in (cfg_type, meta_type, cls_hint):
        matched = _match(source)
        if matched:
            return matched

    if callable(getattr(provider, "_prepare_chat_payload", None)) and callable(
        getattr(provider, "_query", None)
    ):
        return "openai"
    return "compat"


def _provider_model_name(provider: Any) -> str:
    if provider is None:
        return ""
    getter = getattr(provider, "get_model", None)
    if callable(getter):
        try:
            val = clean_text(getter(), 160)
            if val:
                return val
        except Exception:
            pass
    for attr in ("model_name", "model"):
        val = clean_text(getattr(provider, attr, ""), 160)
        if val:
            return val
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        for key in ("model", "model_name"):
            val = clean_text(cfg.get(key), 160)
            if val:
                return val
        mc = cfg.get("model_config")
        if isinstance(mc, Mapping):
            val = clean_text(mc.get("model"), 160)
            if val:
                return val
    return ""


def _provider_id_value(provider: Any, explicit_provider_id: str = "") -> str:
    explicit = clean_text(explicit_provider_id, 160)
    if explicit:
        return explicit
    if provider is None:
        return "unknown"
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
            pid = clean_text(getattr(meta, "id", ""), 160)
            if pid:
                return pid
        except Exception:
            pass
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        pid = clean_text(cfg.get("id"), 160)
        if pid:
            return pid
    for attr in ("id", "provider_id"):
        pid = clean_text(getattr(provider, attr, ""), 160)
        if pid:
            return pid
    return type(provider).__name__


def compute_provider_capability_key(
    provider: Any,
    provider_id: str = "",
) -> tuple[str, str, str]:
    """Build secret-free ``(provider_id, model, config_hash)`` cache key.

    Config drift (changing model, base URL, provider type, or adapter class)
    automatically produces a new ``config_hash``, invalidating stale downgrades.
    """
    pid = _provider_id_value(provider, provider_id)
    model = _provider_model_name(provider)
    cfg = getattr(provider, "provider_config", None)
    safe_cfg: dict[str, str] = {
        "cls": f"{type(provider).__module__}.{type(provider).__qualname__}" if provider is not None else "",
        "model": model,
    }
    if isinstance(cfg, Mapping):
        for field in (
            "type",
            "provider",
            "api_base",
            "base_url",
            "api_type",
            "provider_source_id",
        ):
            val = cfg.get(field)
            if val is not None:
                safe_cfg[field] = clean_text(val, 240)
    raw_sig = json.dumps(safe_cfg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    cfg_hash = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:16]
    return pid, model, cfg_hash


def _extract_status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "status", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    msg = str(exc)
    m = re.search(r"\b(?:HTTP|status(?:\s+code)?|Error\s+code)[:=\s]+([45]\d{2})\b", msg, re.IGNORECASE)
    if m:
        try:
            return int(m.group(1))
        except Exception:
            return None
    return None


def is_capability_unsupported_error(exc: BaseException) -> bool:
    """Return True only when an error indicates the provider rejected the structured tier.

    Requires an explicit structured-output protocol keyword (or an
    ``unexpected keyword argument`` ``TypeError``) and excludes prompt-length,
    moderation, auth, rate-limit, timeout, and 5xx failures so transient or
    payload-specific errors cannot poison the 30-minute negative cache or cause
    3x retry amplification.
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return False
    status_code = _extract_status_code(exc)
    if status_code in _TRANSIENT_OR_AUTH_STATUS_CODES:
        return False
    msg = str(exc or "").lower()
    if isinstance(exc, TypeError):
        return "unexpected keyword argument" in msg or (
            "keyword" in msg
            and any(
                kw in msg
                for kw in (
                    "response_format",
                    "response_schema",
                    "response_mime_type",
                    "tool_choice",
                    "json_schema",
                )
            )
        )
    if any(tok in msg for tok in _NON_CAPABILITY_ERROR_HINTS):
        return False
    if not any(kw in msg for kw in _PROTOCOL_CAPABILITY_KEYWORDS):
        return False
    return any(hint in msg for hint in _CAPABILITY_REJECTION_HINTS)


def _is_thinking_param_error(exc: BaseException) -> bool:
    status_code = _extract_status_code(exc)
    if status_code in _TRANSIENT_OR_AUTH_STATUS_CODES:
        return False
    msg = str(exc or "").lower()
    return any(hint in msg for hint in _THINKING_UNSUPPORTED_HINTS)


class StructuredCapabilityCache:
    """Thread-safe 30-min TTL negative-capability and live resolved-tier cache."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_CAPABILITY_CACHE_TTL_SECONDS,
        max_entries: int = 256,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds or DEFAULT_CAPABILITY_CACHE_TTL_SECONDS))
        self.max_entries = max(16, int(max_entries or 256))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _now(self) -> float:
        return float(self._clock())

    def _prune_entry_locked(self, entry: dict[str, Any], now: float) -> None:
        blocked: dict[str, float] = entry.get("blocked_tiers") or {}
        expired = [tier for tier, exp in blocked.items() if exp <= now]
        for tier in expired:
            blocked.pop(tier, None)

    def _evict_if_needed_locked(self, now: float) -> None:
        if len(self._entries) <= self.max_entries:
            return
        # Drop oldest updated entries first.
        ordered = sorted(
            self._entries.items(),
            key=lambda kv: float(kv[1].get("updated_monotonic") or 0.0),
        )
        while len(self._entries) > self.max_entries and ordered:
            key, _ = ordered.pop(0)
            self._entries.pop(key, None)

    def is_tier_blocked(
        self,
        key: tuple[str, str, str],
        tier: str,
        *,
        now: float | None = None,
    ) -> bool:
        ts = self._now() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return False
            self._prune_entry_locked(entry, ts)
            blocked: dict[str, float] = entry.get("blocked_tiers") or {}
            return float(blocked.get(tier) or 0.0) > ts

    def mark_tier_unsupported(
        self,
        key: tuple[str, str, str],
        tier: str,
        *,
        dialect: str = "",
        reason: str = "",
        now: float | None = None,
    ) -> None:
        ts = self._now() if now is None else float(now)
        pid, model, cfg_hash = key
        with self._lock:
            entry = self._entries.setdefault(
                key,
                {
                    "provider_id": pid,
                    "model": model,
                    "config_hash": cfg_hash,
                    "dialect": dialect or "compat",
                    "blocked_tiers": {},
                    "resolved_tier": "",
                    "downgraded": False,
                    "last_error": "",
                    "updated_monotonic": ts,
                    "updated_at": time.time(),
                },
            )
            self._prune_entry_locked(entry, ts)
            entry["blocked_tiers"][tier] = ts + self.ttl_seconds
            if dialect:
                entry["dialect"] = dialect
            entry["last_error"] = clean_text(reason, 240)
            entry["updated_monotonic"] = ts
            entry["updated_at"] = time.time()
            self._evict_if_needed_locked(ts)

    def mark_tier_success(
        self,
        key: tuple[str, str, str],
        tier: str,
        *,
        dialect: str = "",
        downgraded: bool = False,
        now: float | None = None,
    ) -> None:
        ts = self._now() if now is None else float(now)
        pid, model, cfg_hash = key
        with self._lock:
            entry = self._entries.setdefault(
                key,
                {
                    "provider_id": pid,
                    "model": model,
                    "config_hash": cfg_hash,
                    "dialect": dialect or "compat",
                    "blocked_tiers": {},
                    "resolved_tier": "",
                    "downgraded": False,
                    "last_error": "",
                    "updated_monotonic": ts,
                    "updated_at": time.time(),
                },
            )
            self._prune_entry_locked(entry, ts)
            if dialect:
                entry["dialect"] = dialect
            entry["resolved_tier"] = tier
            entry["downgraded"] = bool(downgraded or bool(entry.get("blocked_tiers")))
            entry["updated_monotonic"] = ts
            entry["updated_at"] = time.time()
            self._evict_if_needed_locked(ts)

    def clear(self, provider_id: str | None = None) -> None:
        with self._lock:
            if not provider_id:
                self._entries.clear()
                return
            pid = clean_text(provider_id, 160)
            for key in [k for k in self._entries if k[0] == pid]:
                self._entries.pop(key, None)

    def snapshot(self, *, now: float | None = None) -> list[dict[str, Any]]:
        ts = self._now() if now is None else float(now)
        rows: list[dict[str, Any]] = []
        with self._lock:
            for entry in self._entries.values():
                self._prune_entry_locked(entry, ts)
                blocked_list = sorted((entry.get("blocked_tiers") or {}).keys())
                resolved = str(entry.get("resolved_tier") or "") or "pending"
                rows.append(
                    {
                        "provider_id": str(entry.get("provider_id") or ""),
                        "model": str(entry.get("model") or ""),
                        "dialect": str(entry.get("dialect") or "compat"),
                        "resolved_tier": resolved,
                        "tier_label": tier_label_zh(resolved),
                        "downgraded": bool(entry.get("downgraded") or blocked_list),
                        "downgraded_tiers": blocked_list,
                        "last_error": str(entry.get("last_error") or ""),
                        "updated_at": float(entry.get("updated_at") or 0.0),
                    }
                )
        rows.sort(key=lambda item: (-item["updated_at"], item["provider_id"]))
        return rows


DEFAULT_CAPABILITY_CACHE = StructuredCapabilityCache()


def _tier_ladder(mode: str, dialect: str) -> list[str]:
    mode = normalize_structured_output_mode(mode)
    if mode == "off":
        return [TIER_L3_PROMPT_ONLY]
    if mode == "json_object":
        if dialect == "gemini":
            return [TIER_L2_GEMINI_JSON, TIER_L3_PROMPT_ONLY]
        if dialect == "anthropic":
            return [TIER_L2_ANTHROPIC_TOOL, TIER_L3_PROMPT_ONLY]
        return [TIER_L2_JSON_OBJECT, TIER_L3_PROMPT_ONLY]
    # "auto" or "json_schema"
    if dialect == "gemini":
        return [TIER_L1_JSON_SCHEMA, TIER_L2_GEMINI_JSON, TIER_L3_PROMPT_ONLY]
    if dialect == "anthropic":
        return [TIER_L1_JSON_SCHEMA, TIER_L2_ANTHROPIC_TOOL, TIER_L3_PROMPT_ONLY]
    return [TIER_L1_JSON_SCHEMA, TIER_L2_JSON_OBJECT, TIER_L3_PROMPT_ONLY]


def _text_chat_param_info(provider: Any) -> tuple[set[str], bool]:
    fn = getattr(provider, "text_chat", None)
    if not callable(fn):
        return set(), False
    try:
        sig = inspect.signature(fn)
    except Exception:
        return set(), True
    names: set[str] = set()
    has_var_kw = False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            has_var_kw = True
        elif param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            names.add(param.name)
    return names, has_var_kw


def _text_chat_declares_response_format(provider: Any) -> bool:
    names, _ = _text_chat_param_info(provider)
    return "response_format" in names


def _has_native_query(provider: Any, dialect: str) -> bool:
    if dialect not in {"openai", "openai_responses", "gemini", "anthropic"}:
        return False
    return callable(getattr(provider, "_query", None))


def _provider_has_multi_api_keys(provider: Any) -> bool:
    """Return True when the provider holds multiple API keys for ``text_chat()`` failover."""
    keys = getattr(provider, "api_keys", None)
    if isinstance(keys, (list, tuple)) and len(keys) > 1:
        return True
    getter = getattr(provider, "get_keys", None)
    if callable(getter):
        try:
            resolved = getter()
            if isinstance(resolved, (list, tuple)) and len(resolved) > 1:
                return True
        except Exception:
            pass
    return False


def _positive_int_value(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _extract_provider_output_limit_and_budget(provider: Any) -> tuple[int | None, int]:
    """Return ``(provider_output_limit, explicit_thinking_budget)`` from provider config."""
    provider_limit: int | None = None
    for attr in ("maximum_output_tokens", "max_output_tokens"):
        val = _positive_int_value(getattr(provider, attr, None))
        if val is not None:
            provider_limit = val
            break
    cfg = getattr(provider, "provider_config", None)
    model_cfg = getattr(provider, "model_config", None)
    if provider_limit is None:
        for src in (
            model_cfg,
            cfg.get("model_config") if isinstance(cfg, Mapping) else None,
            cfg,
        ):
            if not isinstance(src, Mapping):
                continue
            for key in ("maximum_output_tokens", "max_output_tokens", "max_tokens"):
                val = _positive_int_value(src.get(key))
                if val is not None:
                    provider_limit = val
                    break
            if provider_limit is not None:
                break

    thinking_budget = 0
    budget_sources: list[Any] = []
    if isinstance(cfg, Mapping):
        budget_sources.append(cfg.get("gm_thinking_config"))
        budget_sources.append(cfg.get("anth_thinking_config"))
        extra = cfg.get("custom_extra_body")
        if isinstance(extra, Mapping):
            budget_sources.append(extra)
            budget_sources.append(extra.get("thinking"))
            budget_sources.append(extra.get("thinking_config"))
    budget_sources.append(getattr(provider, "thinking_config", None))
    for src in budget_sources:
        if not isinstance(src, Mapping):
            continue
        for key in ("thinking_budget", "budget_tokens", "budget"):
            val = _positive_int_value(src.get(key))
            if val is not None:
                thinking_budget = max(thinking_budget, val)
    return provider_limit, thinking_budget


def _is_thinking_active_or_non_disableable(
    provider: Any,
    *,
    model_name: str,
    effective_thinking_mode: str,
    thinking_override_failed: bool,
    anthropic_forced_tool: bool = False,
) -> bool:
    """Return True when thinking remains active or cannot be disabled on the target model."""
    if anthropic_forced_tool:
        return False
    clean_model = str(model_name or "").strip()
    if clean_model and _NON_DISABLEABLE_THINKING_MODEL_RE.search(clean_model):
        return True
    if effective_thinking_mode == THINKING_MODE_OFF and not thinking_override_failed:
        return False

    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        if cfg.get("ollama_disable_thinking") is True:
            return False
        effort = str(cfg.get("reasoning_effort") or "").strip().lower()
        if effort:
            return effort not in _THINKING_OFF_EFFORT_VALUES
        gm_thinking = cfg.get("gm_thinking_config")
        if isinstance(gm_thinking, Mapping):
            lvl = str(gm_thinking.get("thinking_level") or gm_thinking.get("level") or "").strip().lower()
            if lvl:
                return lvl not in _THINKING_OFF_EFFORT_VALUES
            for key in ("thinking_budget", "budget"):
                if key in gm_thinking and gm_thinking[key] not in (None, ""):
                    return _positive_int_value(gm_thinking[key]) is not None
        anth_thinking = cfg.get("anth_thinking_config")
        if isinstance(anth_thinking, Mapping):
            anth_type = str(anth_thinking.get("type") or "").strip().lower()
            if anth_type in ("enabled", "adaptive"):
                return True
            if anth_type == "disabled":
                return False
            if _positive_int_value(anth_thinking.get("budget_tokens")) is not None:
                return True
        extra = cfg.get("custom_extra_body")
        if isinstance(extra, Mapping):
            extra_effort = str(extra.get("reasoning_effort") or "").strip().lower()
            if extra_effort:
                return extra_effort not in _THINKING_OFF_EFFORT_VALUES
            if extra.get("enable_thinking") is True:
                return True
            if extra.get("enable_thinking") is False:
                return False
            if _positive_int_value(extra.get("thinking_budget")) is not None:
                return True
            thinking_cfg = extra.get("thinking")
            if isinstance(thinking_cfg, Mapping):
                t_type = str(thinking_cfg.get("type") or "").strip().lower()
                if t_type in ("enabled", "adaptive"):
                    return True
                if t_type == "disabled":
                    return False
                if _positive_int_value(thinking_cfg.get("budget_tokens")) is not None:
                    return True
        if cfg.get("reasoning") is True:
            return True

    attr_thinking = getattr(provider, "thinking_config", None)
    if isinstance(attr_thinking, Mapping):
        t_type = str(attr_thinking.get("type") or "").strip().lower()
        if t_type in ("enabled", "adaptive"):
            return True
        if t_type == "disabled":
            return False
        if _positive_int_value(attr_thinking.get("budget_tokens")) is not None:
            return True

    return bool(clean_model and _THINKING_MODEL_FAMILY_RE.search(clean_model))


def is_thinking_model_active(
    provider: Any,
    *,
    model_name: str = "",
    effective_thinking_mode: str = THINKING_MODE_INHERIT,
) -> bool:
    """Public check whether thinking/reasoning is active on ``provider`` under the resolved mode."""
    resolved_model = str(model_name or _provider_model_name(provider) or "")
    return _is_thinking_active_or_non_disableable(
        provider,
        model_name=resolved_model,
        effective_thinking_mode=effective_thinking_mode,
        thinking_override_failed=False,
    )


_ANTHROPIC_THINKING_MODE_BUDGETS: dict[str, int] = {
    THINKING_MODE_MINIMAL: 1024,
    THINKING_MODE_LOW: 1024,
    THINKING_MODE_MEDIUM: 4096,
    THINKING_MODE_HIGH: 10240,
}


def _anthropic_effective_thinking_budget(
    provider: Any,
    *,
    effective_thinking_mode: str,
    thinking_override_failed: bool,
    anthropic_forced_tool: bool = False,
) -> int:
    """Return the effective Anthropic ``budget_tokens`` that will be sent on this call."""
    if anthropic_forced_tool:
        return 0
    _, provider_budget = _extract_provider_output_limit_and_budget(provider)
    if thinking_override_failed or effective_thinking_mode == THINKING_MODE_INHERIT:
        return provider_budget
    if effective_thinking_mode == THINKING_MODE_OFF:
        return 0
    target_budget = _ANTHROPIC_THINKING_MODE_BUDGETS.get(effective_thinking_mode, 0)
    if target_budget <= 0:
        return provider_budget
    orig = getattr(provider, "thinking_config", None)
    if isinstance(orig, Mapping) and orig.get("type") == "adaptive":
        return 0
    if isinstance(orig, Mapping) and (
        orig.get("type") == "enabled"
        or orig.get("budget_tokens")
        or orig.get("budget")
    ):
        existing_budget = _positive_int_value(orig.get("budget_tokens") or orig.get("budget")) or target_budget
        if effective_thinking_mode in {THINKING_MODE_LOW, THINKING_MODE_MINIMAL}:
            return max(1024, min(existing_budget, target_budget))
        return max(1024, target_budget)
    if effective_thinking_mode in {THINKING_MODE_MEDIUM, THINKING_MODE_HIGH}:
        return target_budget
    return provider_budget


def _guard_native_max_tokens(
    max_tokens: int | None,
    *,
    provider: Any,
    model_name: str,
    dialect: str,
    effective_thinking_mode: str,
    thinking_override_failed: bool,
    anthropic_forced_tool: bool = False,
    enforce_max_tokens: bool = False,
) -> int | None:
    """Prevent tiny ``max_tokens`` caps from starving thinking-active models mid-thought.

    When ``enforce_max_tokens=True`` (explicit summary/consolidation output-token
    budget), preserves the caller's configured cap instead of dropping it to
    unbounded ``None`` on thinking-capable models.
    """
    if max_tokens is None:
        return None
    requested = max(1, int(max_tokens))
    if enforce_max_tokens:
        provider_limit, thinking_budget = _extract_provider_output_limit_and_budget(provider)
        capped = min(requested, provider_limit) if provider_limit is not None else requested
        if dialect == "anthropic" and not anthropic_forced_tool:
            effective_budget = _anthropic_effective_thinking_budget(
                provider,
                effective_thinking_mode=effective_thinking_mode,
                thinking_override_failed=thinking_override_failed,
                anthropic_forced_tool=anthropic_forced_tool,
            )
            if effective_budget > 0 and capped <= effective_budget:
                min_valid = effective_budget + 1024
                if provider_limit is not None and provider_limit > effective_budget:
                    return min(min_valid, provider_limit)
                return min_valid
        return capped
    if not _is_thinking_active_or_non_disableable(
        provider,
        model_name=model_name,
        effective_thinking_mode=effective_thinking_mode,
        thinking_override_failed=thinking_override_failed,
        anthropic_forced_tool=anthropic_forced_tool,
    ):
        return requested

    provider_limit, thinking_budget = _extract_provider_output_limit_and_budget(provider)
    safe_floor = max(
        DEFAULT_THINKING_OUTPUT_FALLBACK_CAP,
        thinking_budget + max(requested, 1024) if thinking_budget > 0 else requested,
    )
    if provider_limit is not None:
        safe_floor = min(provider_limit, safe_floor)
    if requested >= safe_floor:
        return min(requested, provider_limit) if provider_limit is not None else requested

    if dialect == "anthropic":
        if provider_limit is not None:
            return max(requested, provider_limit)
        return max(
            DEFAULT_THINKING_OUTPUT_FALLBACK_CAP,
            thinking_budget + max(requested, 1024),
        )
    # For OpenAI / Responses / Gemini, omit the artificial low cap so the model
    # uses its native output ceiling (or provider-level limit) without truncation.
    return None


def _resolve_anthropic_max_tokens(provider: Any, explicit_max_tokens: int | None) -> int | None:
    """Respect explicit caller budget or provider ``model_config.max_tokens``; never hardcode 4096."""
    if explicit_max_tokens is not None:
        return int(explicit_max_tokens)
    sources: list[Any] = [getattr(provider, "model_config", None)]
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        sources.append(cfg.get("model_config"))
        sources.append(cfg)
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        raw = src.get("max_tokens")
        if raw is None or isinstance(raw, bool):
            continue
        try:
            val = int(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val
    return None


async def _call_text_chat_filtered(
    provider: Any,
    *,
    prompt: str,
    system_prompt: str,
    request_max_retries: int,
    response_format: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    max_tokens_param: str = "max_tokens",
    temperature: float | None = None,
    reasoning_effort: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: dict[str, Any] | str | None = None,
) -> Any:
    names, has_var_kw = _text_chat_param_info(provider)
    kwargs: dict[str, Any] = {
        "prompt": prompt,
        "system_prompt": system_prompt,
    }
    if "request_max_retries" in names or has_var_kw:
        kwargs["request_max_retries"] = request_max_retries
    if response_format is not None and ("response_format" in names or has_var_kw):
        kwargs["response_format"] = response_format
    if max_tokens is not None:
        if max_tokens_param in names or has_var_kw:
            kwargs[max_tokens_param] = int(max_tokens)
        elif "max_tokens" in names:
            kwargs["max_tokens"] = int(max_tokens)
        elif "max_completion_tokens" in names:
            kwargs["max_completion_tokens"] = int(max_tokens)
    if temperature is not None and ("temperature" in names or has_var_kw):
        kwargs["temperature"] = float(temperature)
    if reasoning_effort is not None and "reasoning_effort" in names:
        kwargs["reasoning_effort"] = str(reasoning_effort)
    if tools is not None and ("tools" in names or has_var_kw):
        kwargs["tools"] = tools
    if tool_choice is not None and ("tool_choice" in names or has_var_kw):
        kwargs["tool_choice"] = tool_choice
    return await provider.text_chat(**kwargs)


async def _dispatch_native_query(
    provider: Any,
    *,
    dialect: str,
    tier: str,
    schema_name: str,
    schema: Mapping[str, Any],
    system_prompt: str,
    prompt: str,
    request_max_retries: int,
    max_tokens: int | None,
    temperature: float | None,
    disable_thinking: bool = False,
    thinking_mode: str = "",
    provider_source: str = "",
    strict: bool,
    enforce_max_tokens: bool = False,
) -> tuple[Any, bool, dict[str, Any]]:
    """Dispatch via a shallow copy of AstrBot's native provider on unpatched hosts.

    When the provider holds multiple API keys (``len(api_keys) > 1``), wraps
    ``native._query`` on the shallow copy and dispatches through
    ``native.text_chat(...)`` so AstrBot's native multi-key rotation and
    failover loop stays intact.

    Returns ``(response, used_native, dispatch_meta)``.
    """
    dispatch_meta: dict[str, Any] = {
        "effective_tier": tier,
        "downgraded_reason": "",
    }
    try:
        native = copy.copy(provider)
    except Exception:
        return None, False, dispatch_meta

    model = _provider_model_name(native)
    native_tools: Any = None
    effective_thinking_mode = resolve_thinking_mode(
        thinking_mode,
        disable_thinking=disable_thinking,
        provider=provider,
        provider_source=provider_source,
    )
    thinking_override_active = effective_thinking_mode in _ACTIVE_OVERRIDE_THINKING_MODES
    thinking_override_failed = False
    applied_thinking_override = False
    openai_max_tokens_field: str | None = (
        _openai_max_tokens_field(model) if dialect == "openai" else None
    )
    tried_max_tokens_fields: set[str] = set()
    applied_max_tokens_field: str | None = None
    orig_anthropic_thinking = getattr(native, "thinking_config", None) if dialect == "anthropic" else None
    gemini_schema = (
        normalize_schema_for_gemini(schema)
        if dialect == "gemini" and tier == TIER_L1_JSON_SCHEMA
        else None
    )
    use_gemini_json_mime = (
        dialect == "gemini" and tier in {TIER_L1_JSON_SCHEMA, TIER_L2_GEMINI_JSON}
    )
    orig_prepare_cfg = getattr(native, "_prepare_query_config", None) if dialect == "gemini" else None

    def _apply_payload_overrides(base_payloads: dict[str, Any]) -> dict[str, Any]:
        nonlocal applied_thinking_override, applied_max_tokens_field
        req = dict(base_payloads)
        applied_max_tokens_field = None
        if dialect == "openai":
            if tier == TIER_L1_JSON_SCHEMA:
                req["response_format"] = to_openai_response_format(
                    schema_name, schema, strict=strict
                )
            elif tier == TIER_L2_JSON_OBJECT:
                req["response_format"] = {"type": "json_object"}
            safe_max_tokens = _guard_native_max_tokens(
                max_tokens,
                provider=native,
                model_name=model,
                dialect=dialect,
                effective_thinking_mode=effective_thinking_mode,
                thinking_override_failed=thinking_override_failed,
                enforce_max_tokens=enforce_max_tokens,
            )
            if safe_max_tokens is not None and openai_max_tokens_field is not None:
                req.pop("max_tokens", None)
                req.pop("max_completion_tokens", None)
                req[openai_max_tokens_field] = safe_max_tokens
                applied_max_tokens_field = openai_max_tokens_field
            elif max_tokens is not None:
                req.pop("max_tokens", None)
                req.pop("max_completion_tokens", None)
            if temperature is not None:
                req["temperature"] = float(temperature)
            if thinking_override_active:
                effort = _reasoning_effort_for_mode(dialect, model, effective_thinking_mode)
                if effort is not None:
                    req["reasoning_effort"] = effort
                    applied_thinking_override = True
            elif thinking_override_failed:
                req.pop("reasoning_effort", None)

        elif dialect == "openai_responses":
            if tier == TIER_L1_JSON_SCHEMA:
                req["text"] = to_openai_responses_text_format(
                    schema_name, schema, mode="json_schema", strict=strict
                )
            elif tier == TIER_L2_JSON_OBJECT:
                req["text"] = to_openai_responses_text_format(
                    schema_name, schema, mode="json_object", strict=strict
                )
            safe_max_tokens = _guard_native_max_tokens(
                max_tokens,
                provider=native,
                model_name=model,
                dialect=dialect,
                effective_thinking_mode=effective_thinking_mode,
                thinking_override_failed=thinking_override_failed,
                enforce_max_tokens=enforce_max_tokens,
            )
            if safe_max_tokens is not None:
                req["max_output_tokens"] = safe_max_tokens
                applied_max_tokens_field = "max_output_tokens"
            elif max_tokens is not None:
                req.pop("max_output_tokens", None)
            if temperature is not None:
                req["temperature"] = float(temperature)
            if thinking_override_active:
                effort = _reasoning_effort_for_mode(dialect, model, effective_thinking_mode)
                if effort is not None:
                    req["reasoning"] = {"effort": effort}
                    applied_thinking_override = True
            elif thinking_override_failed:
                req.pop("reasoning", None)

        elif dialect == "gemini":
            safe_max_tokens = _guard_native_max_tokens(
                max_tokens,
                provider=native,
                model_name=model,
                dialect=dialect,
                effective_thinking_mode=effective_thinking_mode,
                thinking_override_failed=thinking_override_failed,
                enforce_max_tokens=enforce_max_tokens,
            )
            if safe_max_tokens is not None:
                req["max_output_tokens"] = safe_max_tokens
                applied_max_tokens_field = "max_output_tokens"
            elif max_tokens is not None:
                req.pop("max_output_tokens", None)
            if temperature is not None:
                req["temperature"] = float(temperature)
            if not callable(orig_prepare_cfg):
                if use_gemini_json_mime:
                    req["response_mime_type"] = "application/json"
                if gemini_schema is not None:
                    req["response_schema"] = gemini_schema
                if thinking_override_active:
                    if _is_gemini_3_or_newer(model):
                        level_name = _gemini_thinking_level_name(model, effective_thinking_mode)
                        req["thinking_level"] = level_name
                        req["reasoning_effort"] = level_name.lower()
                        req.pop("thinking_budget", None)
                    else:
                        req["thinking_budget"] = _gemini_25_thinking_budget(
                            effective_thinking_mode
                        )
                    applied_thinking_override = True
                elif thinking_override_failed:
                    req.pop("thinking_budget", None)
                    req.pop("thinking_level", None)
                    req.pop("reasoning_effort", None)

        elif dialect == "anthropic":
            anthropic_forced_tool = tier in {TIER_L1_JSON_SCHEMA, TIER_L2_ANTHROPIC_TOOL}
            guarded_max = _guard_native_max_tokens(
                max_tokens,
                provider=native,
                model_name=model,
                dialect=dialect,
                effective_thinking_mode=effective_thinking_mode,
                thinking_override_failed=thinking_override_failed,
                anthropic_forced_tool=anthropic_forced_tool,
                enforce_max_tokens=enforce_max_tokens,
            )
            resolved_max = _resolve_anthropic_max_tokens(native, guarded_max)
            if resolved_max is not None:
                req["max_tokens"] = resolved_max
            if temperature is not None:
                req["temperature"] = float(temperature)
            if anthropic_forced_tool:
                tool_def = to_anthropic_tool_definition(_ANTHROPIC_EMIT_TOOL_NAME, schema)
                req["tools"] = [tool_def]
                req["tool_choice"] = {"type": "tool", "name": _ANTHROPIC_EMIT_TOOL_NAME}
                if hasattr(native, "thinking_config"):
                    native.thinking_config = {}
                req.pop("thinking", None)
            elif thinking_override_active:
                if effective_thinking_mode == THINKING_MODE_OFF:
                    if hasattr(native, "thinking_config"):
                        native.thinking_config = {}
                    req.pop("thinking", None)
                    applied_thinking_override = True
                elif effective_thinking_mode in {
                    THINKING_MODE_LOW,
                    THINKING_MODE_MINIMAL,
                    THINKING_MODE_MEDIUM,
                    THINKING_MODE_HIGH,
                }:
                    target_effort = (
                        "low"
                        if effective_thinking_mode in {THINKING_MODE_LOW, THINKING_MODE_MINIMAL}
                        else effective_thinking_mode
                    )
                    target_budget = {
                        THINKING_MODE_MINIMAL: 1024,
                        THINKING_MODE_LOW: 1024,
                        THINKING_MODE_MEDIUM: 4096,
                        THINKING_MODE_HIGH: 10240,
                    }[effective_thinking_mode]
                    if (
                        isinstance(orig_anthropic_thinking, Mapping)
                        and orig_anthropic_thinking.get("type") == "adaptive"
                    ):
                        native.thinking_config = {
                            **dict(orig_anthropic_thinking),
                            "effort": target_effort,
                        }
                        applied_thinking_override = True
                    elif isinstance(orig_anthropic_thinking, Mapping) and (
                        orig_anthropic_thinking.get("type") == "enabled"
                        or orig_anthropic_thinking.get("budget_tokens")
                        or orig_anthropic_thinking.get("budget")
                    ):
                        try:
                            existing_budget = int(
                                orig_anthropic_thinking.get("budget_tokens")
                                or orig_anthropic_thinking.get("budget")
                                or target_budget
                            )
                        except (TypeError, ValueError):
                            existing_budget = target_budget
                        budget_value = (
                            max(1024, min(existing_budget, target_budget))
                            if effective_thinking_mode in {THINKING_MODE_LOW, THINKING_MODE_MINIMAL}
                            else max(1024, target_budget)
                        )
                        native.thinking_config = {
                            **dict(orig_anthropic_thinking),
                            "type": "enabled",
                            "budget_tokens": budget_value,
                        }
                        applied_thinking_override = True
                    elif effective_thinking_mode in {THINKING_MODE_MEDIUM, THINKING_MODE_HIGH}:
                        native.thinking_config = {
                            "type": "enabled",
                            "budget_tokens": target_budget,
                        }
                        applied_thinking_override = True
            elif thinking_override_failed and hasattr(native, "thinking_config"):
                native.thinking_config = orig_anthropic_thinking
            # Ensure Anthropic ``max_tokens`` always strictly exceeds active ``budget_tokens``.
            if not anthropic_forced_tool and isinstance(req.get("max_tokens"), int):
                active_thinking_cfg = getattr(native, "thinking_config", None)
                active_budget = 0
                if isinstance(active_thinking_cfg, Mapping) and (
                    active_thinking_cfg.get("type") == "enabled"
                    or active_thinking_cfg.get("budget_tokens")
                    or active_thinking_cfg.get("budget")
                ):
                    active_budget = (
                        _positive_int_value(
                            active_thinking_cfg.get("budget_tokens")
                            or active_thinking_cfg.get("budget")
                        )
                        or 0
                    )
                if active_budget > 0 and req["max_tokens"] <= active_budget:
                    provider_limit, _ = _extract_provider_output_limit_and_budget(native)
                    min_valid = active_budget + 1024
                    req["max_tokens"] = (
                        min(min_valid, provider_limit)
                        if (provider_limit is not None and provider_limit > active_budget)
                        else min_valid
                    )
        return req

    try:
        if dialect == "gemini" and callable(orig_prepare_cfg):
            async def _wrapped_prepare_query_config(
                *args: Any, _orig=orig_prepare_cfg, **kwargs: Any
            ) -> Any:
                nonlocal applied_thinking_override
                cfg = _orig(*args, **kwargs)
                if inspect.isawaitable(cfg):
                    cfg = await cfg
                if cfg is not None:
                    has_tools = bool(getattr(cfg, "tools", None))
                    if has_tools:
                        if use_gemini_json_mime:
                            dispatch_meta["effective_tier"] = TIER_L3_PROMPT_ONLY
                            dispatch_meta["downgraded_reason"] = "gemini_tools_present"
                    else:
                        if use_gemini_json_mime and hasattr(cfg, "response_mime_type"):
                            cfg.response_mime_type = "application/json"
                        if gemini_schema is not None and hasattr(cfg, "response_schema"):
                            cfg.response_schema = gemini_schema
                    if thinking_override_active and _apply_gemini_thinking_config(
                        cfg,
                        model_name=model,
                        thinking_mode=effective_thinking_mode,
                    ):
                        applied_thinking_override = True
                    safe_gem_max = _guard_native_max_tokens(
                        max_tokens,
                        provider=native,
                        model_name=model,
                        dialect=dialect,
                        effective_thinking_mode=effective_thinking_mode,
                        thinking_override_failed=thinking_override_failed,
                        enforce_max_tokens=enforce_max_tokens,
                    )
                    if safe_gem_max is not None and hasattr(cfg, "max_output_tokens"):
                        cfg.max_output_tokens = safe_gem_max
                return cfg

            native._prepare_query_config = _wrapped_prepare_query_config
        elif dialect not in {"openai", "openai_responses", "gemini", "anthropic"}:
            return None, False, dispatch_meta
    except Exception:
        return None, False, dispatch_meta

    def _advance_openai_max_tokens_fallback(exc: BaseException) -> bool:
        nonlocal openai_max_tokens_field
        if (
            dialect != "openai"
            or applied_max_tokens_field is None
            or not _is_max_tokens_param_error(exc)
        ):
            return False
        tried_max_tokens_fields.add(applied_max_tokens_field)
        alt = _alternate_max_tokens_field(applied_max_tokens_field)
        if alt not in tried_max_tokens_fields:
            openai_max_tokens_field = alt
        else:
            openai_max_tokens_field = None
        return True

    # Preserve AstrBot text_chat() multi-API-key rotation / failover whenever
    # multiple keys are configured on the provider.
    if _provider_has_multi_api_keys(native) and callable(getattr(native, "text_chat", None)):
        orig_query = native._query
        wrapped_query_called = False

        async def _wrapped_query(
            req_payloads: dict[str, Any],
            req_tools: Any = None,
            *q_args: Any,
            **q_kwargs: Any,
        ) -> Any:
            nonlocal wrapped_query_called, thinking_override_active, thinking_override_failed, applied_thinking_override
            wrapped_query_called = True
            base_req = req_payloads if isinstance(req_payloads, dict) else {}
            for _ in range(4):
                injected = _apply_payload_overrides(base_req)
                try:
                    return await orig_query(injected, req_tools, *q_args, **q_kwargs)
                except Exception as exc:
                    if applied_thinking_override and _is_thinking_param_error(exc):
                        thinking_override_active = False
                        thinking_override_failed = True
                        applied_thinking_override = False
                        continue
                    if _advance_openai_max_tokens_fallback(exc):
                        continue
                    raise
            raise RuntimeError("native wrapped query exhausted parameter fallbacks")

        native._query = _wrapped_query
        resp = await _call_text_chat_filtered(
            native,
            prompt=prompt,
            system_prompt=system_prompt,
            request_max_retries=request_max_retries,
        )
        if not wrapped_query_called and tier != TIER_L3_PROMPT_ONLY:
            dispatch_meta["effective_tier"] = TIER_L3_PROMPT_ONLY
            dispatch_meta["downgraded_reason"] = "text_chat_bypassed_native_query"
        return resp, True, dispatch_meta

    payloads: dict[str, Any] = {}
    try:
        if dialect == "openai":
            prep = getattr(native, "_prepare_chat_payload", None)
            if callable(prep):
                prepared = await prep(prompt=prompt, system_prompt=system_prompt)
                if isinstance(prepared, tuple) and prepared and isinstance(prepared[0], dict):
                    payloads = dict(prepared[0])
            if not payloads:
                msgs: list[dict[str, Any]] = []
                if system_prompt:
                    msgs.append({"role": "system", "content": system_prompt})
                msgs.append({"role": "user", "content": prompt})
                payloads = {"model": model, "messages": msgs}

        elif dialect == "openai_responses":
            prep = getattr(native, "_prepare_chat_payload", None)
            if callable(prep):
                prepared = await prep(prompt=prompt, system_prompt=system_prompt)
                if isinstance(prepared, tuple) and prepared and isinstance(prepared[0], dict):
                    payloads = dict(prepared[0])
            if not payloads:
                payloads = {
                    "model": model,
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
                    "store": False,
                }
                if system_prompt:
                    payloads["instructions"] = system_prompt

        elif dialect == "gemini":
            msgs = []
            if system_prompt:
                msgs.append({"role": "system", "content": system_prompt})
            msgs.append({"role": "user", "content": prompt})
            payloads = {"model": model, "messages": msgs}

        elif dialect == "anthropic":
            payloads = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system_prompt:
                payloads["system"] = system_prompt
        payloads = _apply_payload_overrides(payloads)
    except Exception:
        return None, False, dispatch_meta

    async def _invoke_query(req_payloads: dict[str, Any]) -> Any:
        q = native._query
        q_params = set()
        q_has_var_kw = False
        try:
            sig = inspect.signature(q)
            for p in sig.parameters.values():
                if p.kind == inspect.Parameter.VAR_KEYWORD:
                    q_has_var_kw = True
                elif p.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                ):
                    q_params.add(p.name)
        except Exception:
            q_has_var_kw = True
        if "request_max_retries" in q_params or q_has_var_kw:
            return await q(req_payloads, native_tools, request_max_retries=request_max_retries)
        return await q(req_payloads, native_tools)

    base_payloads = dict(payloads)
    for _ in range(4):
        try:
            resp = await _invoke_query(payloads)
            return resp, True, dispatch_meta
        except Exception as exc:
            if applied_thinking_override and _is_thinking_param_error(exc):
                thinking_override_active = False
                thinking_override_failed = True
                applied_thinking_override = False
                base_payloads.pop("reasoning_effort", None)
                base_payloads.pop("reasoning", None)
                base_payloads.pop("thinking_budget", None)
                base_payloads.pop("thinking_level", None)
                if dialect == "anthropic" and hasattr(native, "thinking_config"):
                    native.thinking_config = orig_anthropic_thinking
                payloads = _apply_payload_overrides(base_payloads)
                continue
            if _advance_openai_max_tokens_fallback(exc):
                payloads = _apply_payload_overrides(base_payloads)
                continue
            raise
    raise RuntimeError("native query exhausted parameter fallbacks")


def _extract_tool_call_dict(resp: Any) -> dict[str, Any] | None:
    """Extract structured dict from Anthropic / OpenAI forced tool call response."""
    if resp is None:
        return None
    tool_args = getattr(resp, "tools_call_args", None)
    tool_names = getattr(resp, "tools_call_name", None)
    if isinstance(tool_args, list) and tool_args:
        for idx, args in enumerate(tool_args):
            name = (
                str(tool_names[idx] or "").strip()
                if isinstance(tool_names, list) and idx < len(tool_names)
                else ""
            )
            if name and name != _ANTHROPIC_EMIT_TOOL_NAME and len(tool_args) > 1:
                continue
            if isinstance(args, Mapping):
                return dict(args)
            if isinstance(args, str):
                parsed = parse_json_object_text(args)
                if parsed is not None:
                    return parsed
    return None


async def call_structured_json(
    provider: Any,
    *,
    task: str,
    schema_name: str,
    schema: Mapping[str, Any],
    system_prompt: str,
    prompt: str,
    provider_id: str = "",
    mode: str = DEFAULT_STRUCTURED_OUTPUT_MODE,
    timeout_seconds: float = 0.0,
    request_max_retries: int = 1,
    max_tokens: int | None = None,
    enforce_max_tokens: bool = False,
    temperature: float | None = None,
    disable_thinking: bool = False,
    thinking_mode: str = "",
    provider_source: str = "",
    max_response_chars: int = 0,
    usage_recorder: Callable[..., Any] | None = None,
    capability_cache: StructuredCapabilityCache | None = None,
    strict: bool = True,
    timeout_message: str = "",
) -> StructuredJsonResult:
    """Invoke ``provider`` with cross-vendor structured JSON enforcement & graceful downgrade."""
    effective_mode = normalize_structured_output_mode(mode)
    effective_thinking_mode = resolve_thinking_mode(
        thinking_mode,
        disable_thinking=disable_thinking,
        provider=provider,
        provider_source=provider_source,
    )
    thinking_override_requested = effective_thinking_mode in _ACTIVE_OVERRIDE_THINKING_MODES
    dialect = detect_provider_dialect(provider)
    model_name = _provider_model_name(provider)
    desired_reasoning_effort = _reasoning_effort_for_mode(
        dialect, model_name, effective_thinking_mode
    )
    cap_key = compute_provider_capability_key(provider, provider_id)
    effective_provider_id = cap_key[0]
    cache = capability_cache if capability_cache is not None else DEFAULT_CAPABILITY_CACHE

    ladder = _tier_ladder(effective_mode, dialect)
    patched_text_chat = _text_chat_declares_response_format(provider)
    has_native = _has_native_query(provider, dialect)
    tc_names, tc_var_kw = _text_chat_param_info(provider)
    text_chat_accepts_reasoning = "reasoning_effort" in tc_names
    preferred_max_tokens_param = (
        _openai_max_tokens_field(model_name)
        if dialect == "openai"
        else "max_tokens"
    )
    text_chat_declares_any_max_tokens = (
        "max_tokens" in tc_names or "max_completion_tokens" in tc_names
    )
    if dialect == "openai":
        text_chat_accepts_max_tokens = (
            preferred_max_tokens_param in tc_names
            or (text_chat_declares_any_max_tokens and tc_var_kw)
        )
    else:
        text_chat_accepts_max_tokens = text_chat_declares_any_max_tokens
    needs_native_for_max_tokens = bool(
        max_tokens is not None
        and enforce_max_tokens
        and has_native
        and not text_chat_accepts_max_tokens
    )

    # On unpatched Anthropic native providers, L1 OpenAI json_schema isn't a native
    # Anthropic field — go straight to L2 Anthropic typed tool so we never waste a 400.
    supports_text_chat_tools = ("tools" in tc_names and "tool_choice" in tc_names) or tc_var_kw
    if dialect == "anthropic":
        if not patched_text_chat and has_native:
            ladder = [t for t in ladder if t != TIER_L1_JSON_SCHEMA]
        elif patched_text_chat and not has_native and not supports_text_chat_tools:
            # Cannot send Anthropic forced tool payload without _query or tools/tool_choice;
            # never replay an identical OpenAI json_schema response_format as L2.
            ladder = [t for t in ladder if t != TIER_L2_ANTHROPIC_TOOL]
    # On non-native compat providers whose text_chat does NOT explicitly declare
    # response_format (e.g. generic custom adapters or test doubles accepting **kwargs
    # that ignore response_format), go straight to L3 prompt-only + raw_decode so we
    # never send ignored kwargs or trigger spurious downgrade retries on generic errors.
    if not patched_text_chat and not has_native:
        ladder = [TIER_L3_PROMPT_ONLY]

    # Filter out tiers currently blocked in the 30-minute TTL negative-capability cache.
    active_ladder = [
        tier
        for tier in ladder
        if tier == TIER_L3_PROMPT_ONLY or not cache.is_tier_blocked(cap_key, tier)
    ]
    if not active_ladder:
        active_ladder = [TIER_L3_PROMPT_ONLY]

    initial_tier = ladder[0] if ladder else TIER_L3_PROMPT_ONLY
    started = time.monotonic()
    total_timeout = float(timeout_seconds or 0.0)
    deadline = (started + total_timeout) if total_timeout > 0 else None
    schema_props = schema.get("properties") if isinstance(schema, Mapping) else None
    expected_keys = list(schema_props.keys()) if isinstance(schema_props, Mapping) else None
    attempts = 0
    last_exc: Exception | None = None

    def _record_usage(*, completion: str, resp: Any, success: bool, error: str) -> None:
        if not callable(usage_recorder):
            return
        try:
            usage_recorder(
                task=task,
                provider_id=effective_provider_id,
                prompt=prompt,
                completion=completion,
                resp=resp,
                success=success,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error=error,
            )
        except Exception:
            pass

    for tier in active_ladder:
        attempts += 1
        eff_system_prompt = system_prompt
        eff_prompt = prompt
        if tier == TIER_L2_JSON_OBJECT:
            eff_system_prompt, eff_prompt = ensure_json_prompt_anchor(system_prompt, prompt)

        dispatch_meta: dict[str, Any] = {
            "effective_tier": tier,
            "downgraded_reason": "",
        }

        async def _dispatch_once() -> Any:
            nonlocal dispatch_meta

            async def _call_text_chat_with_thinking(
                *,
                response_format: dict[str, Any] | None,
                max_tok: int | None,
                tools: list[dict[str, Any]] | None = None,
                tool_choice: dict[str, Any] | str | None = None,
            ) -> Any:
                eff_effort = desired_reasoning_effort if text_chat_accepts_reasoning else None
                safe_max_tok = _guard_native_max_tokens(
                    max_tok,
                    provider=provider,
                    model_name=model_name,
                    dialect=dialect,
                    effective_thinking_mode=effective_thinking_mode,
                    thinking_override_failed=False,
                    anthropic_forced_tool=bool(dialect == "anthropic" and tools and tool_choice),
                    enforce_max_tokens=enforce_max_tokens,
                )
                def _resolve_tc_max_tokens_param(requested: str) -> str | None:
                    if requested in tc_names or tc_var_kw:
                        return requested
                    if "max_tokens" in tc_names:
                        return "max_tokens"
                    if "max_completion_tokens" in tc_names:
                        return "max_completion_tokens"
                    return None

                preferred_param = (
                    _openai_max_tokens_field(model_name)
                    if dialect == "openai"
                    else "max_tokens"
                )
                tried_params: set[str] = set()
                cur_max_tok = safe_max_tok
                cur_param = _resolve_tc_max_tokens_param(preferred_param)
                if cur_param is None:
                    cur_max_tok = None
                for _ in range(4):
                    try:
                        return await _call_text_chat_filtered(
                            provider,
                            prompt=eff_prompt,
                            system_prompt=eff_system_prompt,
                            request_max_retries=request_max_retries,
                            response_format=response_format,
                            max_tokens=cur_max_tok,
                            max_tokens_param=cur_param or preferred_param,
                            temperature=temperature,
                            reasoning_effort=eff_effort,
                            tools=tools,
                            tool_choice=tool_choice,
                        )
                    except Exception as exc:
                        if eff_effort is not None and _is_thinking_param_error(exc):
                            eff_effort = None
                            cur_max_tok = _guard_native_max_tokens(
                                max_tok,
                                provider=provider,
                                model_name=model_name,
                                dialect=dialect,
                                effective_thinking_mode=effective_thinking_mode,
                                thinking_override_failed=True,
                                anthropic_forced_tool=bool(dialect == "anthropic" and tools and tool_choice),
                                enforce_max_tokens=enforce_max_tokens,
                            )
                            if cur_param is None:
                                cur_max_tok = None
                            continue
                        if cur_max_tok is not None and cur_param is not None and _is_max_tokens_param_error(exc):
                            tried_params.add(cur_param)
                            alt_param = _alternate_max_tokens_field(cur_param)
                            if (
                                dialect == "openai"
                                and alt_param not in tried_params
                                and (alt_param in tc_names or tc_var_kw)
                            ):
                                cur_param = alt_param
                            else:
                                cur_max_tok = None
                                cur_param = None
                            continue
                        raise
                raise RuntimeError("text_chat exhausted parameter fallbacks")

            if tier == TIER_L3_PROMPT_ONLY:
                if (
                    (
                        thinking_override_requested
                        and has_native
                        and not (patched_text_chat and text_chat_accepts_reasoning)
                    )
                    or needs_native_for_max_tokens
                ):
                    native_resp, used_native, meta = await _dispatch_native_query(
                        provider,
                        dialect=dialect,
                        tier=tier,
                        schema_name=schema_name,
                        schema=schema,
                        system_prompt=eff_system_prompt,
                        prompt=eff_prompt,
                        request_max_retries=request_max_retries,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        thinking_mode=effective_thinking_mode,
                        provider_source=provider_source,
                        strict=strict,
                        enforce_max_tokens=enforce_max_tokens,
                    )
                    if used_native:
                        dispatch_meta = meta
                        return native_resp
                return await _call_text_chat_with_thinking(
                    response_format=None,
                    max_tok=max_tokens,
                )

            # L1 or L2
            # Special case: Anthropic L2 MUST send native Anthropic forced tool
            # payload (tools + tool_choice), NEVER duplicate OpenAI json_schema.
            if tier == TIER_L2_ANTHROPIC_TOOL:
                if has_native:
                    native_resp, used_native, meta = await _dispatch_native_query(
                        provider,
                        dialect=dialect,
                        tier=tier,
                        schema_name=schema_name,
                        schema=schema,
                        system_prompt=eff_system_prompt,
                        prompt=eff_prompt,
                        request_max_retries=request_max_retries,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        thinking_mode=effective_thinking_mode,
                        provider_source=provider_source,
                        strict=strict,
                        enforce_max_tokens=enforce_max_tokens,
                    )
                    if used_native:
                        dispatch_meta = meta
                        return native_resp
                tool_def = to_anthropic_tool_definition(_ANTHROPIC_EMIT_TOOL_NAME, schema)
                return await _call_text_chat_with_thinking(
                    response_format=None,
                    max_tok=_resolve_anthropic_max_tokens(provider, max_tokens),
                    tools=[tool_def],
                    tool_choice={"type": "tool", "name": _ANTHROPIC_EMIT_TOOL_NAME},
                )

            # 1) Patched AstrBot host: text_chat declares response_format explicitly
            # (preserves AstrBot multi-API-key rotation & failover natively).
            if (
                patched_text_chat
                and not (thinking_override_requested and has_native and not text_chat_accepts_reasoning)
                and not needs_native_for_max_tokens
            ):
                if tier == TIER_L1_JSON_SCHEMA:
                    rf = to_openai_response_format(schema_name, schema, strict=strict)
                else:
                    rf = {"type": "json_object"}
                return await _call_text_chat_with_thinking(
                    response_format=rf,
                    max_tok=max_tokens,
                )

            # 2) Unpatched AstrBot native provider (or thinking/max_tokens override on native provider).
            if has_native:
                native_resp, used_native, meta = await _dispatch_native_query(
                    provider,
                    dialect=dialect,
                    tier=tier,
                    schema_name=schema_name,
                    schema=schema,
                    system_prompt=eff_system_prompt,
                    prompt=eff_prompt,
                    request_max_retries=request_max_retries,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    thinking_mode=effective_thinking_mode,
                    provider_source=provider_source,
                    strict=strict,
                    enforce_max_tokens=enforce_max_tokens,
                )
                if used_native:
                    dispatch_meta = meta
                    return native_resp

            # 3) Generic / compat provider supporting response_format or **kwargs.
            rf = (
                to_openai_response_format(schema_name, schema, strict=strict)
                if tier == TIER_L1_JSON_SCHEMA
                else {"type": "json_object"}
            )
            return await _call_text_chat_with_thinking(
                response_format=rf,
                max_tok=max_tokens,
            )

        try:
            coro = _dispatch_once()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    coro.close()
                    msg = timeout_message or f"结构化模型调用在 {total_timeout:g} 秒内未返回"
                    _record_usage(completion="", resp=None, success=False, error=msg)
                    raise TimeoutError(msg)
                try:
                    resp = await asyncio.wait_for(coro, timeout=remaining)
                except TimeoutError as exc:
                    msg = timeout_message or f"结构化模型调用在 {total_timeout:g} 秒内未返回"
                    _record_usage(completion="", resp=None, success=False, error=msg)
                    raise TimeoutError(msg) from exc
            else:
                resp = await coro
        except TimeoutError:
            raise
        except Exception as exc:
            last_exc = exc
            if tier != TIER_L3_PROMPT_ONLY and is_capability_unsupported_error(exc):
                cache.mark_tier_unsupported(
                    cap_key,
                    tier,
                    dialect=dialect,
                    reason=str(exc),
                )
                logger.info(
                    "[MemoryCompanion] 结构化输出自动降级 provider=%s model=%s dialect=%s failed_tier=%s reason=%s",
                    effective_provider_id,
                    cap_key[1],
                    dialect,
                    tier,
                    clean_text(exc, 160),
                )
                continue
            _record_usage(completion="", resp=None, success=False, error=str(exc))
            raise

        effective_tier = str(dispatch_meta.get("effective_tier") or tier)
        # --- Truncation & Refusal Guard BEFORE JSON parsing ---
        finish_reason, refusal = inspect_response_stop_and_refusal(resp)
        raw_completion_text = str(getattr(resp, "completion_text", "") or "")
        bounded_text = (
            clean_text(raw_completion_text, max_response_chars)
            if max_response_chars > 0
            else raw_completion_text.strip()
        )

        if refusal:
            err_msg = f"模型拒绝返回结构化 JSON（refusal={clean_text(refusal, 160)}）"
            _record_usage(completion=bounded_text, resp=resp, success=False, error=err_msg)
            raise StructuredRefusalError(
                err_msg,
                raw_text=bounded_text,
                tier=effective_tier,
                finish_reason=finish_reason,
                refusal=refusal,
                provider_id=effective_provider_id,
            )

        if _is_truncated_finish_reason(finish_reason):
            err_msg = f"模型输出因长度上限截断（finish_reason={finish_reason}）"
            _record_usage(completion=bounded_text, resp=resp, success=False, error=err_msg)
            raise StructuredTruncationError(
                err_msg,
                raw_text=bounded_text,
                tier=effective_tier,
                finish_reason=finish_reason,
                provider_id=effective_provider_id,
            )

        # Extract JSON dict (forced tool_use first, then unified raw_decode parser).
        parsed = _extract_tool_call_dict(resp)
        if parsed is not None and not bounded_text:
            bounded_text = json.dumps(parsed, ensure_ascii=False)
        if parsed is None:
            parsed = parse_json_object_text(
                bounded_text,
                max_chars=max_response_chars,
                expected_keys=expected_keys,
            )

        if parsed is None:
            _record_usage(
                completion=bounded_text,
                resp=resp,
                success=False,
                error="structured_parse_error",
            )
            raise StructuredParseError(
                "模型返回内容中未解析到有效 JSON 对象",
                raw_text=bounded_text,
                tier=effective_tier,
                finish_reason=finish_reason,
                provider_id=effective_provider_id,
            )

        downgraded = (effective_tier != initial_tier) or bool(dispatch_meta.get("downgraded_reason"))
        cache.mark_tier_success(
            cap_key,
            effective_tier,
            dialect=dialect,
            downgraded=downgraded,
        )
        _record_usage(completion=bounded_text, resp=resp, success=True, error="")
        return StructuredJsonResult(
            data=parsed,
            raw_text=bounded_text,
            response=resp,
            tier=effective_tier,
            dialect=dialect,
            downgraded=downgraded,
            attempts=attempts,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            finish_reason=finish_reason,
        )

    if last_exc is not None:
        _record_usage(completion="", resp=None, success=False, error=str(last_exc))
        raise last_exc
    raise RuntimeError("structured JSON invocation exhausted all tiers without response")


async def call_boolean_gate_json(
    provider: Any,
    *,
    task: str,
    json_key: str,
    system_prompt: str,
    prompt: str,
    provider_id: str = "",
    mode: str = DEFAULT_STRUCTURED_OUTPUT_MODE,
    timeout_seconds: float = 1.5,
    max_tokens: int | None = None,
    temperature: float = 0.0,
    disable_thinking: bool = False,
    thinking_mode: str = THINKING_MODE_INHERIT,
    usage_recorder: Callable[..., Any] | None = None,
    capability_cache: StructuredCapabilityCache | None = None,
) -> bool | None:
    """Fast hot-path structured boolean classifier helper (compatible with ``recall_gate``).

    Inherits the user's provider thinking setting (``thinking_mode='inherit'``)
    and omits artificial ``max_tokens`` truncation by default so thinking-capable
    models never starve mid-thought; callers may explicitly pass ``thinking_mode``
    or ``max_tokens`` when targeting non-thinking fast classifiers.
    """
    schema = get_boolean_gate_schema(json_key)
    try:
        result = await call_structured_json(
            provider,
            task=task,
            schema_name=f"{task}_{json_key}",
            schema=schema,
            system_prompt=system_prompt,
            prompt=prompt,
            provider_id=provider_id,
            mode=mode,
            timeout_seconds=timeout_seconds,
            request_max_retries=1,
            max_tokens=max_tokens,
            temperature=temperature,
            disable_thinking=disable_thinking,
            thinking_mode=thinking_mode,
            max_response_chars=1200,
            usage_recorder=usage_recorder,
            capability_cache=capability_cache,
        )
    except StructuredParseError as exc:
        return parse_boolean_json_text(exc.raw_text, json_key)
    except Exception:
        return None
    val = result.data.get(json_key)
    if isinstance(val, bool):
        return val
    return parse_boolean_json_text(result.raw_text, json_key)


async def call_structured_json_with_truncation_recovery(
    provider: Any,
    *,
    task: str,
    schema_name: str,
    schema: Mapping[str, Any],
    system_prompt: str,
    prompt: str,
    provider_id: str = "",
    mode: str = DEFAULT_STRUCTURED_OUTPUT_MODE,
    timeout_seconds: float = 0.0,
    request_max_retries: int = 1,
    max_tokens: int | None = None,
    enforce_max_tokens: bool = False,
    thinking_mode: str = THINKING_MODE_INHERIT,
    provider_source: str | None = None,
    max_response_chars: int = 0,
    usage_recorder: Callable[..., Any] | None = None,
    timeout_message: str = "",
    caller: Callable[..., Any] | None = None,
    task_label: str = "结构化任务",
) -> StructuredJsonResult:
    """Invoke ``call_structured_json`` with a single-shot ``inherit -> low`` retry on truncation.

    Only triggers when an explicitly enforced output-token budget truncates a
    thinking-active model under ``thinking_mode="inherit"``; explicit thinking
    modes and non-thinking models propagate ``StructuredTruncationError``
    unchanged without looping.
    """
    invoke = caller if callable(caller) else call_structured_json
    effective_thinking_mode = resolve_thinking_mode(
        thinking_mode,
        provider=provider,
        provider_source=(provider_source or ""),
    )
    call_kwargs: dict[str, Any] = {
        "task": task,
        "schema_name": schema_name,
        "schema": schema,
        "system_prompt": system_prompt,
        "prompt": prompt,
        "provider_id": provider_id,
        "mode": mode,
        "timeout_seconds": timeout_seconds,
        "request_max_retries": request_max_retries,
        "max_tokens": max_tokens,
        "enforce_max_tokens": enforce_max_tokens,
        "thinking_mode": effective_thinking_mode,
        "max_response_chars": max_response_chars,
        "usage_recorder": usage_recorder,
        "timeout_message": timeout_message,
    }
    if provider_source is not None:
        call_kwargs["provider_source"] = provider_source
    try:
        return await invoke(provider, **call_kwargs)
    except StructuredTruncationError:
        if (
            enforce_max_tokens
            and effective_thinking_mode == THINKING_MODE_INHERIT
            and max_tokens is not None
            and is_thinking_model_active(
                provider, effective_thinking_mode=effective_thinking_mode
            )
        ):
            logger.warning(
                "[MemoryCompanion] %s模型在 inherit 思考模式下触及输出上限 (%d tokens) 截断，"
                "本次自动降为 low 思考重试一次: provider=%s",
                task_label,
                int(max_tokens),
                provider_id or "default",
            )
            retry_kwargs = {
                **call_kwargs,
                "request_max_retries": 1,
                "enforce_max_tokens": True,
                "thinking_mode": THINKING_MODE_LOW,
            }
            return await invoke(provider, **retry_kwargs)
        raise


__all__ = [
    "DEDICATED_SUMMARY_PROVIDER_SOURCES",
    "DEFAULT_CAPABILITY_CACHE",
    "DEFAULT_CAPABILITY_CACHE_TTL_SECONDS",
    "DEFAULT_STRUCTURED_OUTPUT_MODE",
    "DEFAULT_SUMMARY_MAX_OUTPUT_TOKENS",
    "DEFAULT_SUMMARY_THINKING_MODE",
    "MAX_SUMMARY_MAX_OUTPUT_TOKENS",
    "MIN_SUMMARY_MAX_OUTPUT_TOKENS",
    "STRUCTURED_OUTPUT_MODES",
    "THINKING_MODES",
    "THINKING_MODE_INHERIT",
    "THINKING_MODE_LOW",
    "THINKING_MODE_MINIMAL",
    "THINKING_MODE_OFF",
    "THINKING_MODE_SMART",
    "StructuredCapabilityCache",
    "StructuredJsonResult",
    "StructuredOutputError",
    "StructuredParseError",
    "StructuredRefusalError",
    "StructuredTruncationError",
    "TIER_L1_JSON_SCHEMA",
    "TIER_L2_ANTHROPIC_TOOL",
    "TIER_L2_GEMINI_JSON",
    "TIER_L2_JSON_OBJECT",
    "TIER_L3_PROMPT_ONLY",
    "TIER_LABELS_ZH",
    "call_boolean_gate_json",
    "call_structured_json",
    "call_structured_json_with_truncation_recovery",
    "compute_provider_capability_key",
    "detect_provider_dialect",
    "inspect_response_stop_and_refusal",
    "is_capability_unsupported_error",
    "is_thinking_model_active",
    "normalize_structured_output_mode",
    "normalize_summary_max_output_tokens",
    "normalize_thinking_mode",
    "parse_boolean_json_text",
    "parse_json_object_text",
    "provider_has_explicit_thinking_config",
    "resolve_smart_thinking_mode",
    "resolve_thinking_mode",
    "tier_label_zh",
]

"""Hybrid semantic recall gate with cross-plugin Laya decision bus reuse.

Evaluates whether a short casual turn requires heavy long-term memory recall
using a strict 4-tier priority chain with zero hard dependency on external
companion plugins and guaranteed fail-open safety:

1. Reuse an already-computed ``TurnIntentBundle`` on the event (0ms, zero HTTP).
2. Delegate to a shared ``LayaDecisionPort`` published on the AstrBot host
   context (reusing its connection pool, circuit breaker, and ledger).
3. Call AstrBot's standalone ``DecisionService`` / ``SystemOneDecisionProvider``
   with criteria folded into ``DecisionBooleanQuestion(instructions)`` (never
   passing an unsupported ``criteria=`` keyword) and float32 probability
   tolerance for stock AstrBot ``<= v4.29.4``.
4. Fall back to 0ms deterministic local rules for unmistakable phatic turns
   (greetings, acknowledgements, laughter, farewells), failing open on any
   ambiguous message, timeout, circuit-open state, or exception.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import inspect
import json
import math
import numbers
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .laya_turn_bundle import (
    is_authoritative_laya_bundle as _is_authoritative_laya_bundle_shared,
    normalize_laya_turn_bundle as _normalize_laya_turn_bundle_shared,
)
from .models import clean_text

try:
    from .latency import exclude_model_call_wait
except ImportError:  # pragma: no cover - direct script execution fallback
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def exclude_model_call_wait() -> Any:  # type: ignore[misc]
        yield


RECALL_GATE_MODE_KEY = "recall_gate.mode"
RECALL_GATE_TIMEOUT_KEY = "recall_gate.timeout_seconds"

DEFAULT_RECALL_GATE_MODE = "auto"
VALID_RECALL_GATE_MODES = frozenset({"auto", "laya_only", "rules_only", "off"})

DEFAULT_RECALL_GATE_TIMEOUT_SECONDS = 1.2
MIN_RECALL_GATE_TIMEOUT_SECONDS = 0.3
MAX_RECALL_GATE_TIMEOUT_SECONDS = 5.0
SHORT_CASUAL_MAX_CHARS = 20

TURN_INTENT_BUNDLE_EXTRA = "_companion_v2_laya_turn_bundle"
CORE_REPLY_CONTEXT_EXTRA = "_companion_v2_core_reply_context"
LAYA_DECISION_PORT_ATTR = "_companion_v2_laya_decision_port"
LAYA_LANE_FOREGROUND_REALTIME = "foreground_realtime"
LAYA_LANE_BACKGROUND_MEMORY_WRITE = "background_memory_write"

_VALID_RECALL_NEEDS = frozenset({"none", "light", "deep"})
_SYSTEM_ONE_ERROR_PREFIX = "system one endpoint returned an invalid "
_SYSTEM_ONE_PROVIDER_TYPES = frozenset({"system_one_decision", "systemone", "system_one"})
_BLOCKED_PAID_DECISION_PROVIDER_TYPES = frozenset({
    "openai_decision",
    "openai_decisions",
    "openai",
})
_ASTRBOT_BREAKER_DEFAULT_THRESHOLD = 3
_ASTRBOT_BREAKER_DEFAULT_COOLDOWN_SECONDS = 60.0
_MIN_CASCADE_REMAINING_TIMEOUT_SECONDS = 0.05
_FLOAT32_PROB_REL_TOL = 1e-3
_FLOAT32_PROB_ABS_TOL = 1e-3
_MAX_HTTP_RESPONSE_BYTES = 512 * 1024

_QUESTION_NAME = "needs_long_term_recall"
_TRUE_CRITERIA = (
    "需要检索长期记忆：提及往事、约定、长期偏好、具体人物、延续先前话题，"
    "或需要个人背景记忆才能准确自然地回应。"
)
_FALSE_CRITERIA = (
    "无需检索长期记忆：纯寒暄、附和、感叹、表情应声或礼貌道别"
    "（如嗯嗯、哈哈、晚安、好的、早安），仅凭当前句与近端对话即可自然回应。"
)
_PORT_INSTRUCTIONS = (
    "判断用户本轮简短消息是否需要检索长期历史记忆，避免纯寒暄触发重型记忆检索。"
)
_FOLDED_BOOLEAN_INSTRUCTIONS = (
    "判断当前用户的简短发言是否需要检索历史长期记忆才能自然回应。"
    f"回答为真（需要检索）：{_TRUE_CRITERIA}"
    f"回答为假（无需检索）：{_FALSE_CRITERIA}"
)

_INTERROGATIVE_CHARS = ("?", "？")
_ASCII_PHATIC_PATTERNS = (
    re.compile(
        r"^(?:[hw]{2,10}|23{2,8}|6{2,6}|ok|okay|kk|okok|yes|yep|yeah|yup|hi|hey|hello|bye|byebye|goodnight|gn|morning|lol|lmao|xd|thanks|thx|ty)$",
        re.IGNORECASE,
    ),
)

_TRAILING_PUNCT_RE = re.compile(r"^[\s,，。.!！~～…、:：;；\"'“”‘’()（）\[\]【】<>《》·\-_=+]+|[\s,，。.!！~～…、:：;；\"'“”‘’()（）\[\]【】<>《》·\-_=+]+$")
_PURE_PUNCT_RE = re.compile(r"^[\s,，。.!！~～…、:：;；\"'“”‘’()（）\[\]【】<>《》·\-_=+]+$")

_PORT_DISABLED_REASONS = frozenset({
    "laya_disabled",
    "laya_unconfigured",
    "laya_not_ready",
    "laya_unavailable",
    "laya_custom_questions_unsupported",
    "laya_client_unsupported",
    "laya_initializing",
    "laya_gpu_unavailable",
    "disabled",
    "unconfigured",
    "not_ready",
    "unavailable",
})
_PORT_TRANSIENT_SKIP_MARKERS = ("circuit", "rate_limit", "budget", "cooldown", "busy")


@dataclass(frozen=True, slots=True)
class RecallGateDecision:
    """Structured semantic recall gate verdict and diagnostic trace."""

    needs_recall: bool = True
    recall_depth: str = "normal"
    source: str = "fail_open"
    reason: str = ""
    mode: str = DEFAULT_RECALL_GATE_MODE
    timeout_seconds: float = DEFAULT_RECALL_GATE_TIMEOUT_SECONDS
    elapsed_ms: int = 0
    confidence: float | None = None
    fallback_reason: str = ""
    backend_mode: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "needs_recall": bool(self.needs_recall),
            "recall_depth": self.recall_depth,
            "source": self.source,
            "reason": self.reason,
            "mode": self.mode,
            "timeout_seconds": round(float(self.timeout_seconds), 3),
            "elapsed_ms": max(0, int(self.elapsed_ms)),
        }
        if self.confidence is not None:
            payload["confidence"] = round(float(self.confidence), 4)
        if self.fallback_reason:
            payload["fallback_reason"] = self.fallback_reason
        if self.backend_mode:
            payload["backend_mode"] = self.backend_mode
        return payload


@dataclass(frozen=True, slots=True)
class _FallbackDecisionBooleanQuestion:
    """Minimal compatible stand-in when AstrBot runtime is absent (bare Python)."""

    instructions: str


def _config_get(config: Any, dotted: str, default: Any = None) -> Any:
    if config is None:
        return default
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(dotted, default)
            if value is not default and value is not None:
                return value
        except TypeError:
            pass
    if isinstance(config, Mapping):
        cur: Any = config
        for part in dotted.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur
    return default


def resolve_recall_gate_mode(config: Any) -> str:
    """Read and validate ``recall_gate.mode`` from plugin configuration."""
    raw = _config_get(config, RECALL_GATE_MODE_KEY, DEFAULT_RECALL_GATE_MODE)
    normalized = str(raw or "").strip().lower()
    if normalized in VALID_RECALL_GATE_MODES:
        return normalized
    return DEFAULT_RECALL_GATE_MODE


def resolve_recall_gate_timeout(config: Any) -> float:
    """Read and clamp ``recall_gate.timeout_seconds`` (default 1.2s, range 0.3–5.0s)."""
    raw = _config_get(config, RECALL_GATE_TIMEOUT_KEY, DEFAULT_RECALL_GATE_TIMEOUT_SECONDS)
    if isinstance(raw, bool):
        return DEFAULT_RECALL_GATE_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_RECALL_GATE_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0.0:
        return DEFAULT_RECALL_GATE_TIMEOUT_SECONDS
    return max(MIN_RECALL_GATE_TIMEOUT_SECONDS, min(MAX_RECALL_GATE_TIMEOUT_SECONDS, value))


def _compact_message_text(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip()


def _has_explicit_recall_cue(text: Any) -> bool:
    """Delegate structural explicit recall checks to ``core/laya_turn_bundle.py`` (zero duplication)."""
    from .laya_turn_bundle import has_explicit_recall_cue

    return has_explicit_recall_cue(text)


def is_obvious_phatic_turn(text: Any, *, max_chars: int = SHORT_CASUAL_MAX_CHARS) -> bool:
    """Return True strictly for structurally unmistakable zero-semantic inputs (0ms, zero CJK wordlists).

    Semantic greeting/small-talk classification is handled by Tier 1–3 Laya/JEV
    intent bundles, embedding prototypes, and downstream Gumbel EVT statistical
    gating; this 0ms structural filter only intercepts empty text, pure
    punctuation, single-character repetitions (e.g. ``嗯嗯``, ``哈哈哈``, ``666``),
    and minimal ASCII acknowledgements — strictly fail-open for everything else.
    """
    raw = str(text or "").strip()
    compact = _compact_message_text(raw)
    if not compact:
        return True
    if len(compact) > max_chars:
        return False
    if _has_explicit_recall_cue(compact):
        return False
    if any(ch in raw for ch in _INTERROGATIVE_CHARS):
        return False
    if _PURE_PUNCT_RE.match(compact):
        return True
    stripped = _TRAILING_PUNCT_RE.sub("", compact).lower()
    if not stripped:
        return True
    if len(stripped) <= 10 and len(set(stripped)) == 1:
        return True
    return any(pattern.match(stripped) for pattern in _ASCII_PHATIC_PATTERNS)


def _read_event_extra(event: Any, key: str) -> Any:
    if event is None:
        return None
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            value = getter(key)
            if value is not None:
                return value
        except Exception:
            pass
    extra = getattr(event, "extra", None)
    if isinstance(extra, Mapping) and key in extra:
        return extra.get(key)
    return getattr(event, key, None)


def extract_turn_intent_recall_need(event: Any) -> str | None:
    """Extract validated ``memory_recall_need`` from an attached TurnIntentBundle.

    Reads ``_companion_v2_laya_turn_bundle`` first, then falls back to
    ``_companion_v2_core_reply_context["prepared"]["laya_turn_bundle"]`` (or
    top-level ``laya_turn_bundle``). Returns ``"none"`` / ``"light"`` /
    ``"deep"`` strictly when the bundle came from Laya (not a fallback stub).
    """
    candidates: list[Any] = []
    direct = _read_event_extra(event, TURN_INTENT_BUNDLE_EXTRA)
    if direct is not None:
        candidates.append(direct)
    core_ctx = _read_event_extra(event, CORE_REPLY_CONTEXT_EXTRA)
    if isinstance(core_ctx, Mapping):
        prepared = core_ctx.get("prepared")
        if isinstance(prepared, Mapping) and prepared.get("laya_turn_bundle") is not None:
            candidates.append(prepared.get("laya_turn_bundle"))
        if core_ctx.get("laya_turn_bundle") is not None:
            candidates.append(core_ctx.get("laya_turn_bundle"))

    for bundle in candidates:
        need = _validate_bundle_recall_need(bundle)
        if need is not None:
            return need
    return None


def validate_authoritative_laya_bundle(bundle: Any) -> bool:
    """Return True strictly when ``bundle`` is an authoritative Laya turn bundle.

    Delegates to the single shared ``core/laya_turn_bundle.py`` contract with
    strict explicit-source verification so ``#196`` / ``#197`` / ``#192-lite``
    never diverge.
    """
    return _is_authoritative_laya_bundle_shared(bundle, require_explicit_source=True)


def _validate_bundle_recall_need(bundle: Any) -> str | None:
    normalized = _normalize_laya_turn_bundle_shared(bundle, require_explicit_source=True)
    if normalized is None or not normalized.has_recall_decision:
        return None
    return normalized.memory_recall_need


def resolve_laya_decision_port(context: Any = None, event: Any = None) -> Any | None:
    """Resolve an optional cross-plugin ``LayaDecisionPort`` without hard imports."""
    if context is not None:
        port = getattr(context, LAYA_DECISION_PORT_ATTR, None)
        if port is not None:
            return port
    if event is not None:
        port = _read_event_extra(event, LAYA_DECISION_PORT_ATTR)
        if port is not None:
            return port
    # Soft lookup in already-loaded modules only — never triggers imports or warnings.
    port_mod = sys.modules.get("companion_v2.decision.port")
    if port_mod is not None:
        getter = getattr(port_mod, "get_registered_laya_decision_port", None)
        if callable(getter):
            try:
                port = getter()
                if port is not None:
                    return port
            except Exception:
                return None
    return None


def _resolve_decision_boolean_question_cls() -> type:
    try:
        from astrbot.api.provider import DecisionBooleanQuestion

        return DecisionBooleanQuestion
    except Exception:
        pass
    try:
        from astrbot.core.provider.entities import DecisionBooleanQuestion

        return DecisionBooleanQuestion
    except Exception:
        return _FallbackDecisionBooleanQuestion


def is_paid_decision_provider(provider: Any) -> bool:
    """Return True for paid LLM decision adapters (e.g. ``OpenAIDecisionProvider``).

    Hot-path recall gating in ``mode="auto"`` / ``"laya_only"`` must NEVER
    silently invoke paid OpenAI decision models on every short casual turn.
    """
    if provider is None:
        return False
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        for key in ("type", "provider", "provider_type"):
            raw = cfg.get(key)
            if isinstance(raw, str):
                norm = raw.strip().lower()
                if norm in _BLOCKED_PAID_DECISION_PROVIDER_TYPES or "openai_decision" in norm:
                    return True
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
            for attr in ("type", "provider"):
                raw = getattr(meta, attr, None)
                if isinstance(raw, str):
                    norm = raw.strip().lower()
                    if norm in _BLOCKED_PAID_DECISION_PROVIDER_TYPES or "openai_decision" in norm:
                        return True
        except Exception:
            pass
    cls_name = type(provider).__name__
    mod_name = getattr(type(provider), "__module__", "") or ""
    if (
        cls_name == "OpenAIDecisionProvider"
        or "openai_decision" in cls_name.lower()
        or "openai_decision" in mod_name.lower()
    ):
        return True
    for nested_attr in ("provider", "_provider"):
        nested = getattr(provider, nested_attr, None)
        if nested is not None and nested is not provider and is_paid_decision_provider(nested):
            return True
    return False


def _resolve_astrbot_decision_target(context: Any) -> tuple[Any | None, Any | None]:
    """Return ``(decision_service_or_provider, provider_inst)`` without triggering warnings.

    Strictly excludes paid ``OpenAIDecisionProvider`` (``openai_decision``) so
    short casual turns never silently incur paid LLM calls.
    """
    if context is None:
        return None, None
    decision_service = getattr(context, "decision", None)
    pm = getattr(context, "provider_manager", None)
    if pm is None and decision_service is not None:
        pm = getattr(decision_service, "provider_manager", None) or getattr(
            decision_service, "_provider_manager", None
        )
    provider_inst: Any | None = None
    used_alt_provider = False
    if pm is not None:
        try:
            insts = list(getattr(pm, "decision_provider_insts", None) or ())
        except Exception:
            insts = []
        provider_inst = getattr(pm, "curr_decision_provider_inst", None)
        if provider_inst is None:
            curr_id = str(getattr(pm, "curr_decision_provider_id", "") or "").strip()
            if curr_id:
                for inst in insts:
                    if _provider_id_of(inst) == curr_id:
                        provider_inst = inst
                        break
            if provider_inst is None and insts:
                provider_inst = insts[0]
        if provider_inst is None:
            # ProviderManager exists and explicitly has no decision provider configured.
            return None, None
        if is_paid_decision_provider(provider_inst):
            # Strictly block paid OpenAIDecisionProvider. Only fall back to an
            # explicitly registered non-paid decision provider (e.g. SystemOne)
            # invoked directly so context.decision never routes back to a paid
            # default provider.
            alt_inst: Any | None = None
            for inst in insts:
                if inst is not provider_inst and not is_paid_decision_provider(inst):
                    if callable(getattr(inst, "ask", None)):
                        alt_inst = inst
                        break
            if alt_inst is None:
                return None, None
            provider_inst = alt_inst
            used_alt_provider = True
    if used_alt_provider:
        return provider_inst, provider_inst
    if decision_service is not None and callable(getattr(decision_service, "ask", None)):
        if is_paid_decision_provider(decision_service):
            return None, None
        return decision_service, provider_inst
    if provider_inst is not None and callable(getattr(provider_inst, "ask", None)):
        return provider_inst, provider_inst
    return None, None


resolve_astrbot_decision_target = _resolve_astrbot_decision_target


def _provider_id_of(inst: Any) -> str:
    if inst is None:
        return ""
    meta_fn = getattr(inst, "meta", None)
    if callable(meta_fn):
        try:
            ident = getattr(meta_fn(), "id", "")
            if isinstance(ident, str) and ident.strip():
                return ident.strip()
        except Exception:
            pass
    for attr in ("id", "provider_id"):
        val = getattr(inst, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    cfg = getattr(inst, "provider_config", None)
    if isinstance(cfg, Mapping):
        ident = cfg.get("id")
        if isinstance(ident, str) and ident.strip():
            return ident.strip()
    return ""


def _tolerant_unit_probability(
    value: Any,
    *,
    tol: float = _FLOAT32_PROB_ABS_TOL,
) -> float | None:
    """Validate a probability with float32 tolerance, clamping minor rounding drift."""
    if isinstance(value, bool) or not isinstance(value, (int, float, numbers.Real)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    if -tol <= fval <= 1.0 + tol:
        return min(1.0, max(0.0, fval))
    return None


def _extract_boolean_probability(answer: Any) -> float | None:
    if answer is None:
        return None
    if isinstance(answer, bool):
        return 1.0 if answer else 0.0
    if isinstance(answer, Mapping):
        for key in ("probability", "noul"):
            if key in answer:
                prob = _tolerant_unit_probability(answer.get(key))
                if prob is not None:
                    return prob
        probs = answer.get("probabilities")
        choice = answer.get("choice")
        if isinstance(probs, Mapping) and isinstance(choice, str):
            return _extract_choice_boolean_probability(choice, probs)
        return None
    prob_attr = getattr(answer, "probability", None)
    if prob_attr is not None:
        return _tolerant_unit_probability(prob_attr)
    choice_attr = getattr(answer, "choice", None)
    probs_attr = getattr(answer, "probabilities", None)
    if isinstance(choice_attr, str) and isinstance(probs_attr, Mapping):
        return _extract_choice_boolean_probability(choice_attr, probs_attr)
    return None


def _extract_choice_boolean_probability(choice: str, probs: Mapping[str, Any]) -> float | None:
    parsed: dict[str, float] = {}
    for k, v in probs.items():
        pv = _tolerant_unit_probability(v)
        if pv is None:
            return None
        parsed[str(k)] = pv
    if not parsed or choice not in parsed:
        return None
    total = sum(parsed.values())
    if not math.isclose(total, 1.0, rel_tol=_FLOAT32_PROB_REL_TOL, abs_tol=_FLOAT32_PROB_ABS_TOL):
        return None
    if not math.isclose(
        parsed[choice],
        max(parsed.values()),
        rel_tol=_FLOAT32_PROB_REL_TOL,
        abs_tol=_FLOAT32_PROB_ABS_TOL,
    ):
        return None
    lowered = choice.strip().lower()
    if lowered in {"true", "yes", "1", "recall", "needed", "light", "deep"}:
        return parsed[choice]
    if lowered in {"false", "no", "0", "none", "skip"}:
        return max(0.0, 1.0 - parsed[choice])
    return None


def _extract_embedded_json_answer(message: str) -> tuple[dict[str, Any] | None, bool]:
    brace_idx = message.find("{")
    if brace_idx < 0:
        return None, False
    candidate = message[brace_idx:].strip()
    if candidate.endswith("..."):
        return None, True
    try:
        parsed = json.loads(candidate)
    except (TypeError, ValueError):
        return None, False
    return (parsed if isinstance(parsed, dict) else None), False


def _recover_float32_error_probability(error: BaseException) -> tuple[float | None, bool]:
    """Try recovering a float32-drifted System-One probability from AstrBot's error text.

    Returns ``(probability_or_none, needs_tolerant_http_retry)``.
    """
    message = str(error or "")
    lowered = message.lower()
    if _SYSTEM_ONE_ERROR_PREFIX not in lowered:
        return None, False
    if not any(
        marker in lowered
        for marker in ("invalid boolean answer", "invalid choice answer", "invalid score answer")
    ):
        return None, False
    embedded, truncated = _extract_embedded_json_answer(message)
    if embedded is None:
        return None, bool(truncated and ('"noul"' in message or '"probabilities"' in message))
    prob = _extract_boolean_probability(embedded)
    return prob, False


def _normalize_system_one_base_url(raw_url: str) -> str:
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    exact_endpoint = raw.endswith("/")
    base_url = raw.rstrip("/")
    if not base_url:
        return ""
    try:
        parsed = urlsplit(base_url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    if exact_endpoint or base_url.endswith("/systemone"):
        return base_url
    return f"{base_url}/systemone"


def _is_system_one_provider(provider: Any) -> bool:
    if provider is None:
        return False
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, Mapping):
        ptype = str(cfg.get("type") or cfg.get("provider") or "").strip().lower()
        if ptype:
            return ptype in _SYSTEM_ONE_PROVIDER_TYPES
    cls_name = type(provider).__name__
    mod_name = getattr(type(provider), "__module__", "") or ""
    return cls_name == "SystemOneDecisionProvider" or "system_one_decision" in mod_name


async def _ask_system_one_boolean_tolerant(
    provider: Any,
    *,
    question_name: str,
    instructions: str,
    state: Any,
    timeout_seconds: float,
) -> float | None:
    """Direct float32-tolerant System-One fallback when stock AstrBot rejects rounding drift."""
    if not _is_system_one_provider(provider):
        return None
    cfg = getattr(provider, "provider_config", None)
    cfg_map = cfg if isinstance(cfg, Mapping) else {}
    raw_url = str(cfg_map.get("api_base") or getattr(provider, "base_url", "") or "").strip()
    base_url = _normalize_system_one_base_url(raw_url)
    if not base_url:
        return None
    model = str(cfg_map.get("model") or getattr(provider, "model", "") or "jev-latest").strip()
    api_key = cfg_map.get("key") or cfg_map.get("api_key") or getattr(provider, "api_key", "")
    proxy = cfg_map.get("proxy") if isinstance(cfg_map.get("proxy"), str) else getattr(provider, "proxy", None)
    proxy = proxy.strip() if isinstance(proxy, str) and proxy.strip() else None
    headers: dict[str, str] = {}
    req_headers = getattr(provider, "request_headers", None)
    if isinstance(req_headers, Mapping):
        for k, v in req_headers.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip():
                headers[k.strip()] = v
    if isinstance(api_key, str) and api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "state": {} if state is None else state,
        "questions": {
            question_name: {
                "type": "noul",
                "instructions": instructions,
            }
        },
    }

    client = getattr(provider, "client", None)
    can_reuse = (
        client is not None
        and callable(getattr(client, "post", None))
        and not getattr(client, "is_closed", False)
    )

    async def _post() -> Any:
        if can_reuse:
            resp = await client.post(base_url, json=payload, timeout=timeout_seconds)
        else:
            import httpx

            async with httpx.AsyncClient(
                timeout=timeout_seconds,
                proxy=proxy,
                headers=headers,
            ) as temp_client:
                resp = await temp_client.post(base_url, json=payload)
        resp.raise_for_status()
        content = getattr(resp, "content", b"")
        if isinstance(content, (bytes, bytearray)) and len(content) > _MAX_HTTP_RESPONSE_BYTES:
            return None
        return resp.json()

    body = await asyncio.wait_for(_post(), timeout=timeout_seconds)
    raw_answers = body.get("answers") if isinstance(body, Mapping) else None
    if not isinstance(raw_answers, Mapping):
        return None
    return _extract_boolean_probability(raw_answers.get(question_name))


def _build_gate_state(
    text: str,
    *,
    scope: str = "private",
    recent_messages: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "current_message": str(text or "")[:400],
        "scope": str(scope or "private")[:32],
    }
    if recent_messages:
        trimmed = [str(item).strip()[:160] for item in recent_messages[-3:] if str(item or "").strip()]
        if trimmed:
            state["recent_messages"] = trimmed
    return state


def _call_laya_port_lane_probe(fn: Any, *, lane: str | None = None) -> Any:
    norm_lane = clean_text(lane, 48) if lane else ""
    if norm_lane:
        try:
            params = inspect.signature(fn).parameters
            if "lane" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return fn(lane=norm_lane)
        except (TypeError, ValueError):
            pass
    return fn()


def _filter_laya_port_kwargs(
    fn: Any,
    optional_kwargs: Mapping[str, Any],
    *,
    lane: str | None = None,
    mutate_breaker: bool | None = None,
) -> dict[str, Any]:
    """Filter optional LayaDecisionPort kwargs by callable signature for cross-version safety."""
    merged = dict(optional_kwargs)
    norm_lane = clean_text(lane, 48) if lane else ""
    try:
        params = inspect.signature(fn).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        if norm_lane:
            merged["lane"] = norm_lane
        if mutate_breaker is not None:
            merged["mutate_breaker"] = bool(mutate_breaker)
        return merged

    if norm_lane and (accepts_var_kw or "lane" in params):
        merged["lane"] = norm_lane
    if mutate_breaker is not None:
        if accepts_var_kw or "mutate_breaker" in params:
            merged["mutate_breaker"] = bool(mutate_breaker)
    elif norm_lane.startswith("background_") and "mutate_breaker" in params and "lane" not in params:
        # Single-breaker ports exposing mutate_breaker without lane isolation must not let
        # background memory gates trip the shared foreground circuit breaker.
        merged["mutate_breaker"] = False

    if accepts_var_kw:
        return merged
    return {k: v for k, v in merged.items() if k in params}


def is_laya_port_breaker_open(port: Any, *, lane: str | None = None) -> bool:
    """Return True when a cross-plugin ``LayaDecisionPort`` reports an open circuit breaker."""
    if port is None:
        return False
    breaker_fn = getattr(port, "breaker_state", None)
    if not callable(breaker_fn):
        return False
    try:
        state = _call_laya_port_lane_probe(breaker_fn, lane=lane)
    except Exception:
        return False
    return isinstance(state, Mapping) and str(state.get("state") or "").strip().lower() == "open"


def is_laya_port_ready(port: Any, *, lane: str | None = None) -> bool:
    """Return whether ``LayaDecisionPort.is_ready`` reports ready (lane-aware when supported)."""
    if port is None:
        return False
    is_ready_fn = getattr(port, "is_ready", None)
    if not callable(is_ready_fn):
        return True
    return bool(_call_laya_port_lane_probe(is_ready_fn, lane=lane))


def invoke_laya_port_classify_questions(
    port: Any,
    *,
    state_text: str,
    questions: Mapping[str, Mapping[str, Any]],
    logical_source: str,
    timeout_seconds: float | None = None,
    lane: str | None = None,
    mutate_breaker: bool | None = None,
) -> Any:
    """Invoke ``LayaDecisionPort.classify_questions`` with signature-aware optional kwargs."""
    classify_fn = getattr(port, "classify_questions", None)
    if not callable(classify_fn):
        raise AttributeError("LayaDecisionPort missing classify_questions")
    optional_kwargs: dict[str, Any] = {
        "logical_source": str(logical_source or "memory_companion")[:64],
    }
    if timeout_seconds is not None:
        optional_kwargs["timeout_seconds"] = float(timeout_seconds)
    kwargs = _filter_laya_port_kwargs(
        classify_fn,
        optional_kwargs,
        lane=lane,
        mutate_breaker=mutate_breaker,
    )
    return classify_fn(state_text, dict(questions), **kwargs)


def _config_bool(config: Any, dotted: str, default: bool) -> bool:
    if config is None:
        return bool(default)
    bool_getter = getattr(config, "bool", None)
    if callable(bool_getter):
        try:
            return bool(bool_getter(dotted, default))
        except Exception:
            pass
    raw = _config_get(config, dotted, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in {"1", "true", "yes", "on"}:
            return True
        if norm in {"0", "false", "no", "off"}:
            return False
    return bool(default)


def build_laya_gate_status_snapshot(
    config: Any,
    *,
    context: Any = None,
    write_gates: Any = None,
) -> dict[str, Any]:
    """Build a strictly read-only, secret-free Laya gate configuration & readiness snapshot.

    Designed for low-coupling cross-plugin status inspection (e.g. companion control
    center) with zero disk I/O, zero config mutation, and guaranteed no-throw behavior.
    """
    from .write_gates import (
        DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS,
        DEFAULT_WRITE_GATE_ENGINE,
        normalize_write_gate_engine,
        resolve_write_gate_async_timeout_seconds,
    )

    try:
        recall_mode = resolve_recall_gate_mode(config)
    except Exception:
        recall_mode = DEFAULT_RECALL_GATE_MODE
    try:
        recall_timeout = round(float(resolve_recall_gate_timeout(config)), 3)
    except Exception:
        recall_timeout = DEFAULT_RECALL_GATE_TIMEOUT_SECONDS
    try:
        raw_write_engine = _config_get(
            config,
            "memory_capture.write_gate_engine",
            DEFAULT_WRITE_GATE_ENGINE,
        )
        write_engine = normalize_write_gate_engine(raw_write_engine)
    except Exception:
        write_engine = DEFAULT_WRITE_GATE_ENGINE
    try:
        write_async_timeout = round(float(resolve_write_gate_async_timeout_seconds(config)), 3)
    except Exception:
        write_async_timeout = DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS
    try:
        p5_recall_gate = _config_bool(
            config,
            "private_companion_bridge.enable_p5_b1_recall_gate",
            False,
        )
    except Exception:
        p5_recall_gate = False
    try:
        worthiness_enabled = _config_bool(
            config,
            "memory_summary.worthiness_gate_enabled",
            True,
        )
    except Exception:
        worthiness_enabled = True
    try:
        p5_bridge_gate = _config_bool(
            config,
            "private_companion_bridge.enable_p5_b1_bridge_gate",
            False,
        )
    except Exception:
        p5_bridge_gate = False
    try:
        temporal_llm_fallback = _config_bool(
            config,
            "retrieval.temporal_llm_fallback_enabled",
            False,
        )
    except Exception:
        temporal_llm_fallback = False

    port = resolve_laya_decision_port(context=context) if context is not None else None
    port_attached = port is not None
    port_ready = False
    bg_write_port_ready = False
    if port is not None:
        if not is_laya_port_breaker_open(port, lane=LAYA_LANE_FOREGROUND_REALTIME):
            try:
                port_ready = is_laya_port_ready(port, lane=LAYA_LANE_FOREGROUND_REALTIME)
            except Exception:
                port_ready = False
        if not is_laya_port_breaker_open(port, lane=LAYA_LANE_BACKGROUND_MEMORY_WRITE):
            try:
                bg_write_port_ready = is_laya_port_ready(port, lane=LAYA_LANE_BACKGROUND_MEMORY_WRITE)
            except Exception:
                bg_write_port_ready = False

    write_circuit_open = False
    if write_gates is not None:
        cb_fn = getattr(write_gates, "_is_circuit_open", None)
        if callable(cb_fn):
            try:
                write_circuit_open = bool(cb_fn())
            except Exception:
                write_circuit_open = False

    return {
        "recall_gate_mode": recall_mode,
        "recall_gate_timeout_seconds": recall_timeout,
        "write_gate_engine": write_engine,
        "write_gate_async_timeout_seconds": write_async_timeout,
        "enable_p5_b1_recall_gate": p5_recall_gate,
        "enable_p5_b1_bridge_gate": p5_bridge_gate,
        "summary_worthiness_gate_enabled": worthiness_enabled,
        "temporal_llm_fallback_enabled": temporal_llm_fallback,
        "laya_port_attached": port_attached,
        "laya_port_ready": port_ready,
        "laya_background_write_port_ready": bg_write_port_ready,
        "write_gate_circuit_open": write_circuit_open,
    }


def _invoke_port_ask_boolean(
    port: Any,
    *,
    question_name: str,
    instructions: str,
    state_text: str,
    timeout_seconds: float,
    lane: str | None = LAYA_LANE_FOREGROUND_REALTIME,
    mutate_breaker: bool | None = None,
) -> Any:
    ask_fn = getattr(port, "ask_boolean", None)
    if not callable(ask_fn):
        raise AttributeError("LayaDecisionPort missing ask_boolean")
    optional_kwargs = {
        "logical_source": "memory_companion.recall_gate",
        "timeout_seconds": timeout_seconds,
        "true_criteria": _TRUE_CRITERIA,
        "false_criteria": _FALSE_CRITERIA,
    }
    kwargs = _filter_laya_port_kwargs(
        ask_fn,
        optional_kwargs,
        lane=lane,
        mutate_breaker=mutate_breaker,
    )
    return ask_fn(question_name, instructions, state_text, **kwargs)


@dataclass(slots=True)
class _AstrBotBreakerEntry:
    consecutive_failures: int = 0
    open_until: float = 0.0
    half_open_in_flight: bool = False


class _AstrBotDecisionCircuitBreaker:
    """Lightweight thread-safe circuit breaker for standalone Priority 3 calls."""

    def __init__(
        self,
        *,
        failure_threshold: int = _ASTRBOT_BREAKER_DEFAULT_THRESHOLD,
        cooldown_seconds: float = _ASTRBOT_BREAKER_DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self.failure_threshold = max(0, int(failure_threshold))
        self.cooldown_seconds = (
            float(cooldown_seconds)
            if math.isfinite(float(cooldown_seconds)) and float(cooldown_seconds) > 0.0
            else 0.0
        )
        self._entries: dict[str, _AstrBotBreakerEntry] = {}

    def allow_request(self, key: str, *, now: float | None = None) -> tuple[bool, bool]:
        if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
            return True, False
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.open_until <= 0.0:
                return True, False
            if current < entry.open_until:
                return False, False
            if entry.half_open_in_flight:
                return False, False
            entry.half_open_in_flight = True
            return True, True

    def record_success(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def record_failure(
        self,
        key: str,
        *,
        is_probe: bool = False,
        now: float | None = None,
    ) -> None:
        if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
            return
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _AstrBotBreakerEntry()
                self._entries[key] = entry
            entry.half_open_in_flight = False
            entry.consecutive_failures += 1
            if is_probe or entry.consecutive_failures >= self.failure_threshold:
                entry.open_until = current + self.cooldown_seconds

    def release_probe(self, key: str) -> None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.half_open_in_flight = False

    def state(self, key: str, *, now: float | None = None) -> dict[str, Any]:
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.open_until <= 0.0:
                return {
                    "state": "closed",
                    "consecutive_failures": 0 if entry is None else entry.consecutive_failures,
                    "cooldown_remaining_seconds": 0.0,
                }
            if current < entry.open_until:
                return {
                    "state": "open",
                    "consecutive_failures": entry.consecutive_failures,
                    "cooldown_remaining_seconds": round(entry.open_until - current, 3),
                }
            return {
                "state": "half_open",
                "consecutive_failures": entry.consecutive_failures,
                "cooldown_remaining_seconds": 0.0,
            }


class HybridRecallGate:
    """Four-tier fail-open semantic recall gate for short casual turns."""

    def __init__(
        self,
        config: Any = None,
        *,
        context: Any = None,
        short_turn_max_chars: int = SHORT_CASUAL_MAX_CHARS,
        astrbot_breaker_threshold: int = _ASTRBOT_BREAKER_DEFAULT_THRESHOLD,
        astrbot_breaker_cooldown_seconds: float = _ASTRBOT_BREAKER_DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        self.config = config
        self.context = context
        self.short_turn_max_chars = max(1, int(short_turn_max_chars))
        self._astrbot_breaker = _AstrBotDecisionCircuitBreaker(
            failure_threshold=astrbot_breaker_threshold,
            cooldown_seconds=astrbot_breaker_cooldown_seconds,
        )

    def astrbot_breaker_state(self, provider_key: str) -> dict[str, Any]:
        return self._astrbot_breaker.state(provider_key)

    def mode(self) -> str:
        return resolve_recall_gate_mode(self.config)

    def timeout_seconds(self) -> float:
        return resolve_recall_gate_timeout(self.config)

    async def evaluate(
        self,
        text: str,
        *,
        event: Any = None,
        context: Any = None,
        scope: str = "private",
        explicit_recall: bool = False,
        recent_messages: list[str] | tuple[str, ...] | None = None,
        mode_override: str | None = None,
        timeout_override: float | None = None,
    ) -> RecallGateDecision:
        started = time.perf_counter()
        active_mode = (
            mode_override.strip().lower()
            if isinstance(mode_override, str) and mode_override.strip().lower() in VALID_RECALL_GATE_MODES
            else self.mode()
        )
        timeout = self.timeout_seconds()
        if timeout_override is not None and not isinstance(timeout_override, bool):
            try:
                parsed_override = float(timeout_override)
            except (TypeError, ValueError):
                parsed_override = 0.0
            if math.isfinite(parsed_override) and parsed_override > 0.0:
                timeout = max(
                    MIN_RECALL_GATE_TIMEOUT_SECONDS,
                    min(MAX_RECALL_GATE_TIMEOUT_SECONDS, parsed_override),
                )
        host_context = context if context is not None else self.context

        def _elapsed_ms() -> int:
            return max(0, int(round((time.perf_counter() - started) * 1000)))

        if active_mode == "off":
            return RecallGateDecision(
                needs_recall=True,
                recall_depth="normal",
                source="disabled",
                reason="recall_gate_off",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=_elapsed_ms(),
            )

        has_explicit = bool(explicit_recall) or _has_explicit_recall_cue(text)

        # Priority 1: Zero-HTTP TurnIntentBundle reuse (0ms).
        if active_mode in {"auto", "laya_only"}:
            bundle_need = extract_turn_intent_recall_need(event)
            if bundle_need is not None:
                if has_explicit:
                    return RecallGateDecision(
                        needs_recall=True,
                        recall_depth="deep" if bundle_need == "deep" else "normal",
                        source="explicit_recall_bypass",
                        reason=f"explicit_recall_overrides_bundle:{bundle_need}",
                        mode=active_mode,
                        timeout_seconds=timeout,
                        elapsed_ms=_elapsed_ms(),
                    )
                if bundle_need == "none":
                    return RecallGateDecision(
                        needs_recall=False,
                        recall_depth="none",
                        source="turn_intent_bundle",
                        reason="bundle_memory_recall_none",
                        mode=active_mode,
                        timeout_seconds=timeout,
                        elapsed_ms=_elapsed_ms(),
                    )
                return RecallGateDecision(
                    needs_recall=True,
                    recall_depth=bundle_need,
                    source="turn_intent_bundle",
                    reason=f"bundle_memory_recall_{bundle_need}",
                    mode=active_mode,
                    timeout_seconds=timeout,
                    elapsed_ms=_elapsed_ms(),
                )

        if has_explicit:
            return RecallGateDecision(
                needs_recall=True,
                recall_depth="normal",
                source="explicit_recall_bypass",
                reason="explicit_recall_signal",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=_elapsed_ms(),
            )

        compact = _compact_message_text(text)
        if not compact:
            if active_mode == "laya_only":
                return RecallGateDecision(
                    needs_recall=True,
                    recall_depth="normal",
                    source="laya_only_fallback",
                    reason="empty_message_laya_only",
                    mode=active_mode,
                    timeout_seconds=timeout,
                    elapsed_ms=_elapsed_ms(),
                    fallback_reason="empty_message",
                )
            return RecallGateDecision(
                needs_recall=False,
                recall_depth="none",
                source="local_rules",
                reason="empty_message",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=_elapsed_ms(),
            )

        if len(compact) > self.short_turn_max_chars:
            return RecallGateDecision(
                needs_recall=True,
                recall_depth="normal",
                source="length_bypass",
                reason="turn_exceeds_short_casual_limit",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=_elapsed_ms(),
            )

        state_dict = _build_gate_state(text, scope=scope, recent_messages=recent_messages)
        state_json = json.dumps(state_dict, ensure_ascii=False, separators=(",", ":"))
        deadline = started + timeout

        # Priority 2: Cross-plugin shared LayaDecisionPort bus (zero duplicate config).
        if active_mode in {"auto", "laya_only"}:
            port_verdict = await self._try_shared_laya_port(
                host_context=host_context,
                event=event,
                text=text,
                state_json=state_json,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=_elapsed_ms,
            )
            if port_verdict is not None:
                return port_verdict

        # Priority 3: Standalone AstrBot DecisionProvider (folded instructions + float32 compat).
        # Propagate strictly the remaining timeout budget so cascading from Tier 2
        # never multiplies total turn latency.
        if active_mode in {"auto", "laya_only"}:
            remaining_timeout = max(0.0, deadline - time.perf_counter())
            astrbot_verdict = await self._try_astrbot_decision_provider(
                host_context=host_context,
                text=text,
                state_dict=state_dict,
                active_mode=active_mode,
                timeout=timeout,
                call_timeout=remaining_timeout,
                elapsed_ms_fn=_elapsed_ms,
            )
            if astrbot_verdict is not None:
                return astrbot_verdict

        if active_mode == "laya_only":
            return RecallGateDecision(
                needs_recall=True,
                recall_depth="normal",
                source="laya_only_fallback",
                reason="decision_backend_unavailable",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=_elapsed_ms(),
                fallback_reason="decision_backend_unavailable",
            )

        # Priority 4: 0ms deterministic local rules fallback (strict fail-open).
        if is_obvious_phatic_turn(text, max_chars=self.short_turn_max_chars):
            return RecallGateDecision(
                needs_recall=False,
                recall_depth="none",
                source="local_rules",
                reason="phatic_short_turn",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=_elapsed_ms(),
            )
        return RecallGateDecision(
            needs_recall=True,
            recall_depth="normal",
            source="local_rules",
            reason="local_rules_fail_open",
            mode=active_mode,
            timeout_seconds=timeout,
            elapsed_ms=_elapsed_ms(),
        )

    def _fallback_decision(
        self,
        *,
        text: str,
        active_mode: str,
        timeout: float,
        elapsed_ms_fn: Any,
        source: str,
        reason: str,
        backend_mode: str = "",
    ) -> RecallGateDecision:
        """Build a remote fallback verdict.

        In ``auto`` mode, unmistakable short phatic turns still drop into the
        0ms deterministic local rule so an open breaker or transient timeout
        does not force heavy vector/FTS recall on "哈哈"/"晚安"; every
        substantive or ambiguous message strictly fails open (``needs_recall=True``).
        In ``laya_only`` mode, local rules are never consulted and every fallback
        fails open.
        """
        if active_mode == "auto" and is_obvious_phatic_turn(
            text, max_chars=self.short_turn_max_chars
        ):
            return RecallGateDecision(
                needs_recall=False,
                recall_depth="none",
                source="local_rules",
                reason="phatic_short_turn",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=elapsed_ms_fn(),
                fallback_reason=f"{reason}_local_phatic",
                backend_mode=backend_mode,
            )
        return RecallGateDecision(
            needs_recall=True,
            recall_depth="normal",
            source=source,
            reason=reason,
            mode=active_mode,
            timeout_seconds=timeout,
            elapsed_ms=elapsed_ms_fn(),
            fallback_reason=reason,
            backend_mode=backend_mode,
        )

    async def _try_shared_laya_port(
        self,
        *,
        host_context: Any,
        event: Any,
        text: str,
        state_json: str,
        active_mode: str,
        timeout: float,
        elapsed_ms_fn: Any,
    ) -> RecallGateDecision | None:
        port = resolve_laya_decision_port(context=host_context, event=event)
        if port is None:
            return None

        if self._port_breaker_is_open(port, lane=LAYA_LANE_FOREGROUND_REALTIME):
            return self._fallback_decision(
                text=text,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=elapsed_ms_fn,
                source="laya_decision_port_fallback",
                reason="laya_circuit_open",
            )

        is_ready_fn = getattr(port, "is_ready", None)
        if callable(is_ready_fn):
            try:
                ready = is_laya_port_ready(port, lane=LAYA_LANE_FOREGROUND_REALTIME)
            except Exception as exc:
                return self._fallback_decision(
                    text=text,
                    active_mode=active_mode,
                    timeout=timeout,
                    elapsed_ms_fn=elapsed_ms_fn,
                    source="laya_decision_port_fallback",
                    reason=f"laya_port_ready_error:{type(exc).__name__}",
                )
            if not ready:
                if self._port_breaker_is_open(port, lane=LAYA_LANE_FOREGROUND_REALTIME):
                    return self._fallback_decision(
                        text=text,
                        active_mode=active_mode,
                        timeout=timeout,
                        elapsed_ms_fn=elapsed_ms_fn,
                        source="laya_decision_port_fallback",
                        reason="laya_circuit_open",
                    )
                # Port exists but Laya is disabled/unconfigured: cascade cleanly.
                return None

        # Keep inner port timeout strictly shorter than outer watchdog timeout so
        # the shared port observes TimeoutError and reliably increments its
        # circuit breaker instead of receiving an outer CancelledError first.
        inner_timeout = max(0.2, round(timeout - 0.15, 3))
        outer_timeout = round(timeout + 0.05, 3)
        try:
            call_res = _invoke_port_ask_boolean(
                port,
                question_name=_QUESTION_NAME,
                instructions=_PORT_INSTRUCTIONS,
                state_text=state_json,
                timeout_seconds=inner_timeout,
                lane=LAYA_LANE_FOREGROUND_REALTIME,
            )
            if inspect.isawaitable(call_res):
                async with exclude_model_call_wait():
                    result = await asyncio.wait_for(call_res, timeout=outer_timeout)
            else:
                result = call_res
        except asyncio.TimeoutError:
            return self._fallback_decision(
                text=text,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=elapsed_ms_fn,
                source="laya_decision_port_fallback",
                reason="laya_port_timeout",
            )
        except Exception as exc:
            return self._fallback_decision(
                text=text,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=elapsed_ms_fn,
                source="laya_decision_port_fallback",
                reason=f"laya_port_error:{type(exc).__name__}",
            )

        if isinstance(result, bool):
            return RecallGateDecision(
                needs_recall=result,
                recall_depth="light" if result else "none",
                source="laya_decision_port",
                reason="port_recall_needed" if result else "port_skip_heavy_recall",
                mode=active_mode,
                timeout_seconds=timeout,
                elapsed_ms=elapsed_ms_fn(),
            )

        if isinstance(result, Mapping):
            status = str(result.get("status") or "").strip().lower()
            backend_mode = str(result.get("mode") or "").strip()
            conf = _tolerant_unit_probability(result.get("confidence"))
            if status == "ok" and isinstance(result.get("answer"), bool):
                needs = bool(result["answer"])
                return RecallGateDecision(
                    needs_recall=needs,
                    recall_depth="light" if needs else "none",
                    source="laya_decision_port",
                    reason="port_recall_needed" if needs else "port_skip_heavy_recall",
                    mode=active_mode,
                    timeout_seconds=timeout,
                    elapsed_ms=elapsed_ms_fn(),
                    confidence=conf,
                    backend_mode=backend_mode,
                )
            reason = str(result.get("reason") or "").strip()
            lowered_reason = reason.lower()
            if status == "skipped":
                if any(marker in lowered_reason for marker in _PORT_TRANSIENT_SKIP_MARKERS):
                    return self._fallback_decision(
                        text=text,
                        active_mode=active_mode,
                        timeout=timeout,
                        elapsed_ms_fn=elapsed_ms_fn,
                        source="laya_decision_port_fallback",
                        reason=reason or "laya_circuit_open",
                        backend_mode=backend_mode,
                    )
                if lowered_reason in _PORT_DISABLED_REASONS or active_mode == "auto":
                    return None
                return self._fallback_decision(
                    text=text,
                    active_mode=active_mode,
                    timeout=timeout,
                    elapsed_ms_fn=elapsed_ms_fn,
                    source="laya_decision_port_fallback",
                    reason=reason or "laya_port_skipped",
                    backend_mode=backend_mode,
                )
            return self._fallback_decision(
                text=text,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=elapsed_ms_fn,
                source="laya_decision_port_fallback",
                reason=reason or "laya_port_failed",
                backend_mode=backend_mode,
            )

        return self._fallback_decision(
            text=text,
            active_mode=active_mode,
            timeout=timeout,
            elapsed_ms_fn=elapsed_ms_fn,
            source="laya_decision_port_fallback",
            reason="laya_port_invalid_result",
        )

    @staticmethod
    def _port_breaker_is_open(port: Any, *, lane: str | None = None) -> bool:
        return is_laya_port_breaker_open(port, lane=lane)

    async def _try_astrbot_decision_provider(
        self,
        *,
        host_context: Any,
        text: str,
        state_dict: dict[str, Any],
        active_mode: str,
        timeout: float,
        call_timeout: float | None = None,
        elapsed_ms_fn: Any,
    ) -> RecallGateDecision | None:
        caller, provider_inst = _resolve_astrbot_decision_target(host_context)
        if caller is None:
            return None

        breaker_key = (
            _provider_id_of(provider_inst)
            or _provider_id_of(caller)
            or f"astrbot:{id(provider_inst or caller)}"
        )
        allowed, is_probe = self._astrbot_breaker.allow_request(breaker_key)
        if not allowed:
            return self._fallback_decision(
                text=text,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=elapsed_ms_fn,
                source="astrbot_decision_fallback",
                reason="astrbot_circuit_open",
            )

        effective_timeout = timeout if call_timeout is None else max(0.0, float(call_timeout))
        if effective_timeout < _MIN_CASCADE_REMAINING_TIMEOUT_SECONDS:
            if is_probe:
                self._astrbot_breaker.release_probe(breaker_key)
            return self._fallback_decision(
                text=text,
                active_mode=active_mode,
                timeout=timeout,
                elapsed_ms_fn=elapsed_ms_fn,
                source="astrbot_decision_fallback",
                reason="recall_gate_budget_exhausted",
            )

        question_cls = _resolve_decision_boolean_question_cls()
        # Fold criteria into instructions and NEVER pass unsupported criteria= kwarg.
        question = question_cls(_FOLDED_BOOLEAN_INSTRUCTIONS)
        questions_map = {_QUESTION_NAME: question}

        started = time.perf_counter()
        probability: float | None = None
        compat_used = False
        probe_settled = False

        try:
            try:
                async with exclude_model_call_wait():
                    answers = await asyncio.wait_for(
                        caller.ask(questions_map, state_dict),
                        timeout=effective_timeout,
                    )
                if isinstance(answers, Mapping):
                    probability = _extract_boolean_probability(answers.get(_QUESTION_NAME))
            except asyncio.TimeoutError:
                self._astrbot_breaker.record_failure(breaker_key, is_probe=is_probe)
                probe_settled = True
                return self._fallback_decision(
                    text=text,
                    active_mode=active_mode,
                    timeout=timeout,
                    elapsed_ms_fn=elapsed_ms_fn,
                    source="astrbot_decision_fallback",
                    reason="astrbot_decision_timeout",
                )
            except Exception as exc:
                recovered, needs_http_retry = _recover_float32_error_probability(exc)
                if recovered is not None:
                    probability = recovered
                    compat_used = True
                elif needs_http_retry and provider_inst is not None:
                    remaining = max(0.05, effective_timeout - (time.perf_counter() - started))
                    try:
                        async with exclude_model_call_wait():
                            probability = await _ask_system_one_boolean_tolerant(
                                provider_inst,
                                question_name=_QUESTION_NAME,
                                instructions=_FOLDED_BOOLEAN_INSTRUCTIONS,
                                state=state_dict,
                                timeout_seconds=remaining,
                            )
                        compat_used = probability is not None
                    except asyncio.TimeoutError:
                        self._astrbot_breaker.record_failure(breaker_key, is_probe=is_probe)
                        probe_settled = True
                        return self._fallback_decision(
                            text=text,
                            active_mode=active_mode,
                            timeout=timeout,
                            elapsed_ms_fn=elapsed_ms_fn,
                            source="astrbot_decision_fallback",
                            reason="astrbot_decision_timeout",
                        )
                    except Exception as retry_exc:
                        self._astrbot_breaker.record_failure(breaker_key, is_probe=is_probe)
                        probe_settled = True
                        return self._fallback_decision(
                            text=text,
                            active_mode=active_mode,
                            timeout=timeout,
                            elapsed_ms_fn=elapsed_ms_fn,
                            source="astrbot_decision_fallback",
                            reason=f"astrbot_decision_error:{type(retry_exc).__name__}",
                        )
                else:
                    # If context.decision had no configured provider at all, cascade cleanly.
                    lowered = str(exc or "").lower()
                    if "is not configured" in lowered:
                        return None
                    self._astrbot_breaker.record_failure(breaker_key, is_probe=is_probe)
                    probe_settled = True
                    return self._fallback_decision(
                        text=text,
                        active_mode=active_mode,
                        timeout=timeout,
                        elapsed_ms_fn=elapsed_ms_fn,
                        source="astrbot_decision_fallback",
                        reason=f"astrbot_decision_error:{type(exc).__name__}",
                    )

            if probability is None:
                self._astrbot_breaker.record_failure(breaker_key, is_probe=is_probe)
                probe_settled = True
                return self._fallback_decision(
                    text=text,
                    active_mode=active_mode,
                    timeout=timeout,
                    elapsed_ms_fn=elapsed_ms_fn,
                    source="astrbot_decision_fallback",
                    reason="astrbot_decision_invalid_answer",
                )

            self._astrbot_breaker.record_success(breaker_key)
            probe_settled = True
        finally:
            if is_probe and not probe_settled:
                self._astrbot_breaker.release_probe(breaker_key)

        needs = probability >= 0.5
        reason = "astrbot_recall_needed" if needs else "astrbot_skip_heavy_recall"
        if compat_used:
            reason = f"{reason}_float32_compat"
        return RecallGateDecision(
            needs_recall=needs,
            recall_depth="light" if needs else "none",
            source="astrbot_decision_provider",
            reason=reason,
            mode=active_mode,
            timeout_seconds=timeout,
            elapsed_ms=elapsed_ms_fn(),
            confidence=probability if needs else (1.0 - probability),
            backend_mode="astrbot_float32_compat" if compat_used else "astrbot",
        )


# ---------------------------------------------------------------------------
# Shared Contract A: zero-vocab Laya temporal_recall_scope classification
# ---------------------------------------------------------------------------

TEMPORAL_RECALL_SCOPE_INSTRUCTIONS = (
    "判断用户本轮消息是否在回顾或追问某个具体过去时间段内发生过的事（记忆召回时间范围）。"
    "普通对话、长期习惯偏好（如「我平时早上喝美式」）、以及未来计划/安排（如「今晚打算吃啥」）一律选 none。"
)

TEMPORAL_RECALL_SCOPE_CRITERIA: dict[str, str] = {
    "none": "普通对话、长期习惯偏好（如我平时早上喝美式）或未来计划安排（如今晚打算吃啥）。",
    "recent_moments": "刚才、刚刚或几十分钟至两小时内刚聊过或刚发生的事。",
    "today_morning": "今天早上、早晨或上午发生过的往事（05:00-12:00）。",
    "today_noon": "今天中午发生过的往事（11:00-14:30）。",
    "today_afternoon": "今天下午发生过的往事（12:30-18:30）。",
    "today_evening": "今天傍晚或晚上发生过的往事（若当前早于17:00且追问过去则指昨晚）。",
    "today_all": "回顾今天全天发生过的事情。",
    "yesterday": "回顾昨天或昨晚发生过的事情。",
    "recent_days": "回顾前天、这几天或最近一周发生过的事情。",
    "specific_past": "明确指代更早的某天、上周或具体日期发生过的往事。",
}


@dataclass(frozen=True, slots=True)
class _FallbackDecisionChoiceQuestion:
    """Minimal compatible stand-in when AstrBot runtime is absent."""

    instructions: str
    criteria: Mapping[str, str]


def _resolve_decision_choice_question_cls() -> type:
    try:
        from astrbot.api.provider import DecisionChoiceQuestion

        return DecisionChoiceQuestion
    except Exception:
        pass
    try:
        from astrbot.core.provider.entities import DecisionChoiceQuestion

        return DecisionChoiceQuestion
    except Exception:
        return _FallbackDecisionChoiceQuestion


def _extract_temporal_choice_value(answer: Any) -> str | None:
    from .time_intent import VALID_TEMPORAL_RECALL_SCOPES

    if answer is None:
        return None
    if isinstance(answer, str):
        norm = clean_text(answer, 40).lower()
        return norm if norm in VALID_TEMPORAL_RECALL_SCOPES else None
    if isinstance(answer, Mapping):
        answers_map = answer.get("answers")
        if isinstance(answers_map, Mapping) and "temporal_recall_scope" in answers_map:
            nested = _extract_temporal_choice_value(answers_map.get("temporal_recall_scope"))
            if nested is not None:
                return nested
        summary_map = answer.get("summary")
        if isinstance(summary_map, Mapping) and "temporal_recall_scope" in summary_map:
            nested = _extract_temporal_choice_value(summary_map.get("temporal_recall_scope"))
            if nested is not None:
                return nested
        for key in ("choice", "temporal_recall_scope", "value", "label"):
            val = answer.get(key)
            if isinstance(val, str):
                norm = clean_text(val, 40).lower()
                if norm in VALID_TEMPORAL_RECALL_SCOPES:
                    return norm
        return None
    for attr in ("choice", "temporal_recall_scope", "value", "label"):
        val = getattr(answer, attr, None)
        if isinstance(val, str):
            norm = clean_text(val, 40).lower()
            if norm in VALID_TEMPORAL_RECALL_SCOPES:
                return norm
    return None


def _build_temporal_state_text(text: str, now: Any = None) -> str:
    from datetime import datetime
    from .local_time import local_tz

    current = now or datetime.now(local_tz())
    if current.tzinfo is None:
        current = current.replace(tzinfo=local_tz())
    current = current.astimezone(local_tz())
    return (
        f"当前本地时间：{current.strftime('%Y-%m-%d %H:%M')}\n"
        f"用户消息：{clean_text(text, 600)}"
    )


async def classify_temporal_recall_scope_via_laya(
    text: str,
    *,
    event: Any = None,
    req: Any = None,
    context: Any = None,
    now: Any = None,
    timeout_seconds: float = 1.2,
) -> tuple[str | None, str]:
    """Classify Contract A ``temporal_recall_scope`` via Laya (0 semantic word lists).

    Returns ``(scope_or_none, decision_source)``.
    """
    from .laya_turn_bundle import extract_temporal_recall_scope
    from .time_intent import TEMPORAL_RECALL_SCOPE_CHOICES

    # Tier 1: Zero-latency reuse of an attached authoritative TurnIntentBundle
    bundle_scope, _bundle = extract_temporal_recall_scope(event, req)
    if bundle_scope is not None:
        return bundle_scope, "laya_bundle"

    clean_msg = clean_text(text, 600)
    if not clean_msg:
        return None, ""

    state_text = _build_temporal_state_text(clean_msg, now=now)
    eff_timeout = max(0.2, float(timeout_seconds))
    port_question_spec = {
        "type": "choice",
        "instructions": TEMPORAL_RECALL_SCOPE_INSTRUCTIONS,
        "criteria": dict(TEMPORAL_RECALL_SCOPE_CRITERIA),
    }
    legacy_question_spec = {
        **port_question_spec,
        "choices": list(TEMPORAL_RECALL_SCOPE_CHOICES),
    }

    # Tier 2: Shared cross-plugin LayaDecisionPort
    # Real LayaDecisionPort exposes ``classify_questions(state, questions, ...)``;
    # keep legacy choice-method fallback strictly for custom/future adapters when
    # ``classify_questions`` is absent or unsupported.
    port = resolve_laya_decision_port(context=context, event=event)
    if port is not None:
        if is_laya_port_breaker_open(port, lane=LAYA_LANE_FOREGROUND_REALTIME):
            return None, ""
        port_ready = True
        is_ready_fn = getattr(port, "is_ready", None)
        if callable(is_ready_fn):
            try:
                port_ready = is_laya_port_ready(port, lane=LAYA_LANE_FOREGROUND_REALTIME)
            except Exception:
                port_ready = False

        if port_ready:
            allow_legacy_choice_probe = True
            if callable(getattr(port, "classify_questions", None)):
                allow_legacy_choice_probe = False
                inner_timeout = max(0.2, round(eff_timeout - 0.15, 3)) if eff_timeout > 0.35 else eff_timeout
                outer_timeout = round(eff_timeout + 0.05, 3)
                try:
                    call_coro = invoke_laya_port_classify_questions(
                        port,
                        state_text=state_text,
                        questions={"temporal_recall_scope": port_question_spec},
                        logical_source="memory_companion.temporal_recall_scope",
                        timeout_seconds=inner_timeout,
                        lane=LAYA_LANE_FOREGROUND_REALTIME,
                    )
                    if inspect.isawaitable(call_coro):
                        async with exclude_model_call_wait():
                            raw = await asyncio.wait_for(call_coro, timeout=outer_timeout)
                    else:
                        raw = call_coro
                    if isinstance(raw, Mapping):
                        status = str(raw.get("status") or "").strip().lower()
                        reason = str(raw.get("reason") or "").strip().lower()
                        if status == "ok" or not status:
                            choice = _extract_temporal_choice_value(raw)
                            if choice is not None:
                                return choice, "laya_standalone"
                        elif status == "skipped":
                            if any(marker in reason for marker in _PORT_TRANSIENT_SKIP_MARKERS):
                                return None, ""
                            if reason == "laya_custom_questions_unsupported":
                                allow_legacy_choice_probe = True
                        else:
                            return None, ""
                    else:
                        choice = _extract_temporal_choice_value(raw)
                        if choice is not None:
                            return choice, "laya_standalone"
                except Exception:
                    return None, ""

            if allow_legacy_choice_probe:
                for method_name in ("classify_choice", "decide_choice", "ask_choice"):
                    fn = getattr(port, method_name, None)
                    if not callable(fn):
                        continue
                    try:
                        sig = inspect.signature(fn)
                        if "head" in sig.parameters:
                            call_coro = fn(
                                "temporal_recall_scope",
                                legacy_question_spec,
                                state_text,
                            )
                        elif "criteria" in sig.parameters:
                            call_coro = fn(
                                instructions=TEMPORAL_RECALL_SCOPE_INSTRUCTIONS,
                                criteria=dict(TEMPORAL_RECALL_SCOPE_CRITERIA),
                                state=state_text,
                            )
                        else:
                            call_coro = fn(legacy_question_spec, state_text)
                        if inspect.isawaitable(call_coro):
                            async with exclude_model_call_wait():
                                raw = await asyncio.wait_for(call_coro, timeout=eff_timeout)
                        else:
                            raw = call_coro
                        choice = _extract_temporal_choice_value(raw)
                        if choice is not None:
                            return choice, "laya_standalone"
                    except Exception:
                        break

    # Tier 3: Standalone AstrBot DecisionService / SystemOneDecisionProvider
    # Strictly blocks paid OpenAIDecisionProvider via _resolve_astrbot_decision_target.
    target, provider_inst = _resolve_astrbot_decision_target(context)
    if target is not None and not is_paid_decision_provider(target) and not is_paid_decision_provider(provider_inst):
        ask_fn = getattr(target, "ask", None)
        if callable(ask_fn):
            question_cls = _resolve_decision_choice_question_cls()
            question = question_cls(
                instructions=TEMPORAL_RECALL_SCOPE_INSTRUCTIONS,
                criteria=dict(TEMPORAL_RECALL_SCOPE_CRITERIA),
            )
            try:
                res = ask_fn(question, state_text)
                if inspect.isawaitable(res):
                    res = await asyncio.wait_for(res, timeout=max(0.2, float(timeout_seconds)))
                choice = _extract_temporal_choice_value(res)
                if choice is not None:
                    return choice, "laya_standalone"
            except Exception:
                pass

    return None, ""

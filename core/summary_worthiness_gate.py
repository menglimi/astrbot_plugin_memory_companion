"""Summary-batch worthiness pre-screening gate (lightweight, decoupled).

Screens multi-turn summary batches BEFORE invoking the Summarizer LLM to skip
unmistakable pure phatic/media chatter while guaranteeing brief high-value life
events (such as "我阳了", "买房了", "确诊了", "改名了") are NEVER false-dropped.

Reuses #197's ``core/recall_gate.py`` shared decision bus (``LayaDecisionPort``
and non-paid standalone AstrBot ``DecisionProvider``) without modifying hot-path
recall gating or introducing duplicate KV prefix caches.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import inspect
import json
import logging
import re
import time
from typing import Any

from .forward_extractor import timeline_row_has_forward
from .models import clean_text, json_loads
from .recall_gate import (
    LAYA_LANE_BACKGROUND_MEMORY_WRITE,
    _AstrBotDecisionCircuitBreaker,
    _ask_system_one_boolean_tolerant,
    _extract_boolean_probability,
    _filter_laya_port_kwargs,
    _provider_id_of,
    _recover_float32_error_probability,
    _resolve_decision_boolean_question_cls,
    _tolerant_unit_probability,
    exclude_model_call_wait,
    is_laya_port_breaker_open,
    is_laya_port_ready,
    is_obvious_phatic_turn,
    is_paid_decision_provider,
    resolve_astrbot_decision_target,
    resolve_laya_decision_port,
    resolve_recall_gate_mode,
)
from .turn_signal import _compact_message, analyze_turn_signal

logger = logging.getLogger("astrbot")

DEFAULT_SUMMARY_WORTHINESS_TIMEOUT_SECONDS = 2.0
DEFAULT_SUMMARY_WORTHINESS_THRESHOLD = 0.45
_MIN_CASCADE_REMAINING_TIMEOUT_SECONDS = 0.05

_BOT_EVENT_TYPES = frozenset({"bot_response", "proactive_message"})
_EXPLICIT_CHATTER_SIGNAL_KINDS = frozenset({"empty", "reaction", "affection"})

# lexicon-guard: allow(A_PROTOCOL, reason="OneBot/IM protocol media bracket placeholders")
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"(?:\[(?:图片|图像|照片|表情|动画表情|语音|视频|文件|卡片|小程序|音乐|位置|戳一戳|红包|"
    r"image|img|photo|sticker|emoji|face|audio|voice|video|file|record|poke)(?:[:：][^\]]{0,80})?\])",
    re.IGNORECASE,
)
# Pure structural numeric/date/time anchor (zero Chinese semantic keyword enumeration).
# lexicon-guard: allow(A_CALENDAR, reason="Numeric ISO/date/clock/quantity anchor")
_STRUCTURAL_FACT_ANCHOR_RE = re.compile(
    r"(?:20\d{2}[-/年]\d{1,2}|\d{1,2}月\d{1,2}[日号]|\d{1,2}:\d{2}|\d{1,2}点\d{0,2}分?|\d+(?:\.\d+)?)",
)

_SUMMARY_QUESTION_NAME = "batch_memory_worthy"
_SUMMARY_TRUE_CRITERIA = (
    "值得总结：包含个人事实、偏好、约定、计划、健康/工作/生活变化、重要事件、"
    "人物关系或真实情绪转折（即使表述很简短）。"
)
_SUMMARY_FALSE_CRITERIA = (
    "无需总结：仅包含纯寒暄、表情应声、随口附和、道早晚安或无实质内容的过渡闲聊。"
)
_SUMMARY_PORT_INSTRUCTIONS = "判断这段待总结的聊天批次是否包含值得沉淀为长期记忆的信息。"
_SUMMARY_FOLDED_INSTRUCTIONS = (
    "判断下面这段聊天批次是否包含值得沉淀为长期记忆的信息。"
    f"回答为真（值得总结）：{_SUMMARY_TRUE_CRITERIA}"
    f"回答为假（无需总结）：{_SUMMARY_FALSE_CRITERIA}"
)
_PORT_DISABLED_REASONS = frozenset({
    "laya_disabled", "laya_unconfigured", "laya_not_ready", "laya_unavailable",
    "laya_custom_questions_unsupported", "laya_client_unsupported",
    "laya_initializing", "laya_gpu_unavailable",
    "disabled", "unconfigured", "not_ready", "unavailable",
})
_PORT_TRANSIENT_SKIP_MARKERS = ("circuit", "rate_limit", "budget", "cooldown", "busy")


@dataclass(slots=True)
class SummaryBatchAssessment:
    """0ms lexical worthiness assessment for a pending summary batch."""

    tier: str  # "skip_chatter" | "borderline" | "worthy"
    reason: str
    total_rows: int = 0
    user_rows: int = 0
    substantive_user_rows: int = 0
    substantive_total_rows: int = 0
    substantive_chars: int = 0
    unique_terms: int = 0
    has_fact_cue: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier, "reason": self.reason, "total_rows": self.total_rows,
            "user_rows": self.user_rows, "substantive_user_rows": self.substantive_user_rows,
            "substantive_total_rows": self.substantive_total_rows,
            "substantive_chars": self.substantive_chars, "unique_terms": self.unique_terms,
            "has_fact_cue": self.has_fact_cue,
        }


@dataclass(frozen=True, slots=True)
class SummaryWorthinessDecision:
    """Structured verdict from Tier 2 semantic batch-worthiness screening."""

    allow: bool = True
    source: str = "fallback"
    reason: str = ""
    provider_id: str = ""
    probability: float | None = None
    elapsed_ms: int = 0
    backend_mode: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "allow": bool(self.allow), "source": self.source, "reason": self.reason,
            "provider_id": self.provider_id, "elapsed_ms": max(0, int(self.elapsed_ms)),
        }
        if self.probability is not None:
            payload["probability"] = round(float(self.probability), 4)
        if self.backend_mode:
            payload["backend_mode"] = self.backend_mode
        return payload


def _is_bot_row(row: Mapping[str, Any]) -> bool:
    event_type = clean_text(row.get("event_type"), 40).lower()
    subject_id = clean_text(row.get("subject_id"), 120).lower()
    return event_type in _BOT_EVENT_TYPES or subject_id == "self"


def _strip_media_and_compact(text: str) -> tuple[str, str]:
    stripped = _MEDIA_PLACEHOLDER_RE.sub(" ", clean_text(text, 1200)).strip()
    return stripped, _compact_message(stripped)


def _is_explicit_pure_chatter(stripped: str, compact: str, signal: Any) -> bool:
    """Return True ONLY for explicit empty/media/phatic whitelist turns.

    Brief non-phatic utterances ("我阳了", "买房了", "确诊了", "改名了") and
    memory corrections ("你记错了") return False so they are never false-dropped.
    """
    if not compact:
        return True
    sig_kind = clean_text(getattr(signal, "kind", ""), 32).lower()
    if bool(getattr(signal, "low_information", False)) and sig_kind in _EXPLICIT_CHATTER_SIGNAL_KINDS:
        return True
    return bool(is_obvious_phatic_turn(stripped))


def assess_summary_batch_worthiness(rows: Sequence[Mapping[str, Any]]) -> SummaryBatchAssessment:
    """0ms lexical pre-screen: ``skip_chatter`` | ``borderline`` | ``worthy``."""
    items = [row for row in (rows or ()) if isinstance(row, Mapping)]
    total_rows = len(items)
    if total_rows == 0:
        return SummaryBatchAssessment(tier="skip_chatter", reason="empty_batch", total_rows=0)
    if total_rows < 2:
        return SummaryBatchAssessment(tier="worthy", reason="single_row_passthrough", total_rows=total_rows)

    user_rows = substantive_user_rows = non_phatic_user_rows = non_phatic_total_rows = 0
    substantive_total_rows = substantive_chars = max_substantive_user_chars = 0
    bot_has_substantive_fact = has_fact_cue = False
    fact_cue_reason = ""
    terms_seen: set[str] = set()

    for row in items:
        raw_meta = row.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else (json_loads(raw_meta, {}) or {})
        if not isinstance(meta, dict):
            meta = {}
        if timeline_row_has_forward(dict(row), meta):
            has_fact_cue, fact_cue_reason = True, "forwarded_chat_log"

        is_bot = _is_bot_row(row)
        if not is_bot:
            user_rows += 1
        stripped, compact = _strip_media_and_compact(clean_text(row.get("content"), 1200))
        compact_len = len(compact)
        signal = analyze_turn_signal(stripped)
        row_has_cue = bool(compact and _STRUCTURAL_FACT_ANCHOR_RE.search(compact))
        if not row_has_cue and signal.emotional_tone in {"vulnerable", "distressed", "nostalgic", "serious"}:
            if not signal.low_information and compact_len >= 6:
                row_has_cue = True
        if row_has_cue:
            has_fact_cue = True
            fact_cue_reason = fact_cue_reason or "structural_date_or_quantity_anchor"

        if not row_has_cue and _is_explicit_pure_chatter(stripped, compact, signal):
            continue

        non_phatic_total_rows += 1
        if not is_bot:
            non_phatic_user_rows += 1
        if not (row_has_cue or compact_len >= 4):
            terms_seen.update((signal.terms or [])[:8])
            continue

        substantive_total_rows += 1
        if is_bot:
            if row_has_cue or compact_len >= 40:
                bot_has_substantive_fact = True
                substantive_chars += compact_len
                terms_seen.update((signal.terms or [])[:12])
        else:
            substantive_user_rows += 1
            substantive_chars += compact_len
            max_substantive_user_chars = max(max_substantive_user_chars, compact_len)
            terms_seen.update((signal.terms or [])[:12])

    unique_terms = len(terms_seen)
    stats = dict(
        total_rows=total_rows,
        user_rows=user_rows,
        substantive_user_rows=substantive_user_rows,
        substantive_total_rows=substantive_total_rows,
        substantive_chars=substantive_chars,
        unique_terms=unique_terms,
        has_fact_cue=has_fact_cue,
    )
    if has_fact_cue:
        return SummaryBatchAssessment(tier="worthy", reason=fact_cue_reason or "explicit_memory_or_fact_cue", **stats)
    if non_phatic_total_rows == 0:
        return SummaryBatchAssessment(tier="skip_chatter", reason="all_rows_explicit_phatic_or_media", **stats)
    if user_rows > 0 and non_phatic_user_rows == 0 and not bot_has_substantive_fact:
        return SummaryBatchAssessment(tier="skip_chatter", reason="all_user_turns_explicit_phatic", **stats)
    if (
        substantive_user_rows >= 3
        or max_substantive_user_chars >= 36
        or (substantive_total_rows >= 4 and substantive_chars >= 64 and unique_terms >= 8)
        or (total_rows <= 3 and substantive_chars >= 12)
    ):
        return SummaryBatchAssessment(tier="worthy", reason="high_lexical_density", **stats)
    reason = "brief_non_phatic_user_turn" if non_phatic_user_rows > substantive_user_rows else "low_lexical_density_borderline"
    return SummaryBatchAssessment(tier="borderline", reason=reason, **stats)


def _format_compact_transcript(rows: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for row in list(rows or ())[:24]:
        speaker = "Bot" if _is_bot_row(row) else "User"
        snippet = clean_text(row.get("content"), 140)
        if snippet:
            lines.append(f"{speaker}: {snippet}")
    return "\n".join(lines)[:1600]


def _invoke_port_ask_boolean_safe(
    port: Any,
    *,
    question_name: str,
    instructions: str,
    state_text: str,
    timeout_seconds: float,
    lane: str | None = LAYA_LANE_BACKGROUND_MEMORY_WRITE,
    mutate_breaker: bool | None = None,
) -> Any:
    ask_fn = getattr(port, "ask_boolean", None)
    if not callable(ask_fn):
        raise AttributeError("LayaDecisionPort missing ask_boolean")
    optional_kwargs = {
        "logical_source": "memory_companion.summary_worthiness_gate",
        "timeout_seconds": timeout_seconds,
        "true_criteria": _SUMMARY_TRUE_CRITERIA,
        "false_criteria": _SUMMARY_FALSE_CRITERIA,
    }
    kwargs = _filter_laya_port_kwargs(
        ask_fn,
        optional_kwargs,
        lane=lane,
        mutate_breaker=mutate_breaker,
    )
    return ask_fn(question_name, instructions, state_text, **kwargs)


class SummaryWorthinessGate:
    """Tier 2 semantic batch-worthiness gate reusing #197's shared decision bus."""

    def __init__(self, *, astrbot_breaker_threshold: int = 3, astrbot_breaker_cooldown_seconds: float = 60.0) -> None:
        self._astrbot_breaker = _AstrBotDecisionCircuitBreaker(
            failure_threshold=astrbot_breaker_threshold, cooldown_seconds=astrbot_breaker_cooldown_seconds
        )

    @staticmethod
    def _port_breaker_is_open(port: Any, *, lane: str | None = LAYA_LANE_BACKGROUND_MEMORY_WRITE) -> bool:
        return is_laya_port_breaker_open(port, lane=lane)

    @staticmethod
    def _fallback(reason: str, elapsed_ms_fn: Any, *, provider_id: str = "", backend_mode: str = "") -> SummaryWorthinessDecision:
        return SummaryWorthinessDecision(
            allow=True, source="fallback", reason=reason, provider_id=provider_id,
            elapsed_ms=elapsed_ms_fn(), backend_mode=backend_mode,
        )

    async def judge_summary_batch_worthy(
        self,
        *,
        context: Any,
        rows: Sequence[Mapping[str, Any]],
        session_label: str = "",
        config: Any = None,
        mode: str = "",
        timeout_seconds: float | None = None,
        threshold: float = DEFAULT_SUMMARY_WORTHINESS_THRESHOLD,
    ) -> SummaryWorthinessDecision:
        """Evaluate a ``borderline`` summary batch via shared Laya port or AstrBot Decision."""
        active_mode = (mode or resolve_recall_gate_mode(config)).strip().lower()
        if active_mode == "off":
            return SummaryWorthinessDecision(allow=True, source="off", reason="gate_mode_off")
        if active_mode == "rules_only":
            return SummaryWorthinessDecision(allow=True, source="rules_only", reason="rules_only_fail_open")
        compact_transcript = _format_compact_transcript(rows)
        if not compact_transcript:
            return SummaryWorthinessDecision(allow=False, source="rules_only", reason="empty_transcript")

        if timeout_seconds is not None:
            resolved_timeout = float(timeout_seconds)
        elif config is not None:
            from .write_gates import resolve_write_gate_async_timeout_seconds

            resolved_timeout = float(resolve_write_gate_async_timeout_seconds(config))
        else:
            resolved_timeout = DEFAULT_SUMMARY_WORTHINESS_TIMEOUT_SECONDS
        timeout = max(0.2, resolved_timeout)
        started = time.perf_counter()
        state_dict = {"session": clean_text(session_label, 80), "transcript": compact_transcript}
        state_json = json.dumps(state_dict, ensure_ascii=False)
        elapsed_ms_fn = lambda: int((time.perf_counter() - started) * 1000)

        port_verdict = await self._try_shared_laya_port(context=context, state_json=state_json, timeout=timeout, elapsed_ms_fn=elapsed_ms_fn)
        if port_verdict is not None:
            return port_verdict

        remaining = max(0.0, timeout - (time.perf_counter() - started))
        astrbot_verdict = await self._try_astrbot_decision_provider(
            context=context, state_dict=state_dict, call_timeout=remaining, threshold=threshold, elapsed_ms_fn=elapsed_ms_fn
        )
        return astrbot_verdict if astrbot_verdict is not None else self._fallback("decision_provider_unavailable", elapsed_ms_fn)

    async def _try_shared_laya_port(
        self, *, context: Any, state_json: str, timeout: float, elapsed_ms_fn: Any
    ) -> SummaryWorthinessDecision | None:
        port = resolve_laya_decision_port(context=context)
        if port is None:
            return None
        if self._port_breaker_is_open(port, lane=LAYA_LANE_BACKGROUND_MEMORY_WRITE):
            return self._fallback("laya_circuit_open", elapsed_ms_fn)
        is_ready_fn = getattr(port, "is_ready", None)
        if callable(is_ready_fn):
            try:
                ready = is_laya_port_ready(port, lane=LAYA_LANE_BACKGROUND_MEMORY_WRITE)
            except Exception as exc:
                return self._fallback(f"laya_port_ready_error:{type(exc).__name__}", elapsed_ms_fn)
            if not ready:
                return (
                    self._fallback("laya_circuit_open", elapsed_ms_fn)
                    if self._port_breaker_is_open(port, lane=LAYA_LANE_BACKGROUND_MEMORY_WRITE)
                    else None
                )

        inner_timeout, outer_timeout = max(0.2, round(timeout - 0.15, 3)), round(max(0.2, round(timeout - 0.15, 3)) + 0.35, 3)
        try:
            call_res = _invoke_port_ask_boolean_safe(
                port,
                question_name=_SUMMARY_QUESTION_NAME,
                instructions=_SUMMARY_PORT_INSTRUCTIONS,
                state_text=state_json,
                timeout_seconds=inner_timeout,
                lane=LAYA_LANE_BACKGROUND_MEMORY_WRITE,
            )
            if inspect.isawaitable(call_res):
                async with exclude_model_call_wait():
                    result = await asyncio.wait_for(call_res, timeout=outer_timeout)
            else:
                result = call_res
        except asyncio.TimeoutError:
            return self._fallback("laya_port_timeout", elapsed_ms_fn)
        except Exception as exc:
            return self._fallback(f"laya_port_error:{type(exc).__name__}", elapsed_ms_fn)

        if isinstance(result, bool):
            return SummaryWorthinessDecision(
                allow=result, source="laya_decision_port",
                reason="port_batch_worthy" if result else "port_batch_not_worthy", elapsed_ms=elapsed_ms_fn(),
            )
        if isinstance(result, Mapping):
            status = str(result.get("status") or "").strip().lower()
            backend_mode = str(result.get("mode") or "").strip()
            conf = _tolerant_unit_probability(result.get("confidence"))
            if status == "ok" and isinstance(result.get("answer"), bool):
                worthy = bool(result["answer"])
                return SummaryWorthinessDecision(
                    allow=worthy, source="laya_decision_port",
                    reason="port_batch_worthy" if worthy else "port_batch_not_worthy",
                    probability=conf, elapsed_ms=elapsed_ms_fn(), backend_mode=backend_mode,
                )
            reason = str(result.get("reason") or "").strip()
            lowered_reason = reason.lower()
            if status == "skipped":
                if any(marker in lowered_reason for marker in _PORT_TRANSIENT_SKIP_MARKERS):
                    return self._fallback(reason or "laya_circuit_open", elapsed_ms_fn, backend_mode=backend_mode)
                if lowered_reason in _PORT_DISABLED_REASONS:
                    return None
            return self._fallback(reason or "laya_port_failed", elapsed_ms_fn, backend_mode=backend_mode)
        return self._fallback("laya_port_invalid_result", elapsed_ms_fn)

    async def _try_astrbot_decision_provider(
        self, *, context: Any, state_dict: dict[str, Any], call_timeout: float, threshold: float, elapsed_ms_fn: Any
    ) -> SummaryWorthinessDecision | None:
        caller, provider_inst = resolve_astrbot_decision_target(context)
        if caller is None or is_paid_decision_provider(caller) or is_paid_decision_provider(provider_inst):
            return None

        provider_id = _provider_id_of(provider_inst) or _provider_id_of(caller)
        breaker_key = provider_id or f"astrbot:{id(provider_inst or caller)}"
        allowed, is_probe = self._astrbot_breaker.allow_request(breaker_key)
        if not allowed:
            return self._fallback("astrbot_circuit_open", elapsed_ms_fn, provider_id=provider_id)
        if call_timeout < _MIN_CASCADE_REMAINING_TIMEOUT_SECONDS:
            if is_probe:
                self._astrbot_breaker.release_probe(breaker_key)
            return self._fallback("worthiness_gate_budget_exhausted", elapsed_ms_fn, provider_id=provider_id)

        # Fold criteria into instructions; NEVER pass criteria= (AstrBot <= v4.29.4 compat).
        question = _resolve_decision_boolean_question_cls()(_SUMMARY_FOLDED_INSTRUCTIONS)
        questions_map = {_SUMMARY_QUESTION_NAME: question}
        started = time.perf_counter()
        probability: float | None = None
        compat_used = probe_settled = False

        def _fail(reason: str) -> SummaryWorthinessDecision:
            nonlocal probe_settled
            self._astrbot_breaker.record_failure(breaker_key, is_probe=is_probe)
            probe_settled = True
            return self._fallback(reason, elapsed_ms_fn, provider_id=provider_id)

        try:
            try:
                async with exclude_model_call_wait():
                    answers = await asyncio.wait_for(caller.ask(questions_map, state_dict), timeout=call_timeout)
                ans_map = answers if isinstance(answers, Mapping) else getattr(answers, "answers", None)
                if isinstance(ans_map, Mapping):
                    probability = _extract_boolean_probability(ans_map.get(_SUMMARY_QUESTION_NAME))
            except asyncio.TimeoutError:
                return _fail("astrbot_decision_timeout")
            except Exception as exc:
                recovered, needs_http_retry = _recover_float32_error_probability(exc)
                if recovered is not None:
                    probability, compat_used = recovered, True
                elif needs_http_retry and provider_inst is not None:
                    remaining = max(0.05, call_timeout - (time.perf_counter() - started))
                    try:
                        async with exclude_model_call_wait():
                            probability = await _ask_system_one_boolean_tolerant(
                                provider_inst, question_name=_SUMMARY_QUESTION_NAME,
                                instructions=_SUMMARY_FOLDED_INSTRUCTIONS, state=state_dict, timeout_seconds=remaining,
                            )
                        compat_used = probability is not None
                    except Exception as retry_exc:
                        return _fail(f"astrbot_decision_error:{type(retry_exc).__name__}")
                else:
                    if "is not configured" in str(exc or "").lower():
                        return None
                    return _fail(f"astrbot_decision_error:{type(exc).__name__}")

            if probability is None:
                return _fail("astrbot_decision_invalid_answer")
            self._astrbot_breaker.record_success(breaker_key)
            probe_settled = True
        finally:
            if is_probe and not probe_settled:
                self._astrbot_breaker.release_probe(breaker_key)

        worthy = probability >= float(threshold)
        reason = ("astrbot_batch_worthy" if worthy else "astrbot_batch_not_worthy") + ("_float32_compat" if compat_used else "")
        return SummaryWorthinessDecision(
            allow=worthy, source="astrbot_decision_provider", reason=reason, provider_id=provider_id,
            probability=probability, elapsed_ms=elapsed_ms_fn(),
            backend_mode="astrbot_float32_compat" if compat_used else "astrbot",
        )


__all__ = [
    "DEFAULT_SUMMARY_WORTHINESS_THRESHOLD",
    "DEFAULT_SUMMARY_WORTHINESS_TIMEOUT_SECONDS",
    "SummaryBatchAssessment",
    "SummaryWorthinessDecision",
    "SummaryWorthinessGate",
    "assess_summary_batch_worthiness",
]

"""Optional Laya / JEV / Gemini Decision micro-gates for MemoryCompanion.

Provides four fast, fail-open, zero-paid-LLM semantic micro-checks powered by
AstrBot's fast Decision providers (``SystemOneDecisionProvider`` / Laya JEV and
``gemini-decision-1`` via ``context.decision.ask``):
  1. Write-time salience gating (``judge_write_salience``) for ``_p5_gate`` /
     derived write screening & ``profile_quality`` integration.
  2. Memory confirmation / correction / emotional reaction classification
     (``classify_memory_reaction``) refining ``_classify_memory_reaction``.
  3. Scar / trauma scene sensitivity gating (``judge_scar_scene_sensitivity``)
     monotonically tightening ``_apply_scar_scene_gate`` when warranted.
  4. Summary diegetic / fourth-wall narrative-frame gating
     (``judge_summary_narrative_frame``) detecting out-of-character meta
     framing drift against the raw transcript with zero keyword lexicons.

When ``write_gate_engine == "rules_only"``, when no fast decision provider is
configured, or when only a paid ``OpenAIDecisionProvider`` is present, every
gate returns in 0ms and falls back silently to existing deterministic logic.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import inspect
import json
import logging
import math
import time
from typing import Any

from .models import clean_text
from .recall_gate import (
    LAYA_LANE_BACKGROUND_MEMORY_WRITE,
    invoke_laya_port_classify_questions,
    is_laya_port_breaker_open,
    is_laya_port_ready,
    resolve_laya_decision_port,
)

try:
    from .latency import exclude_model_call_wait
except ImportError:  # pragma: no cover - direct script execution fallback
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def exclude_model_call_wait() -> Any:  # type: ignore[misc]
        yield


logger = logging.getLogger("astrbot")

WRITE_GATE_ENGINES = frozenset({"auto_jev", "rules_only"})
DEFAULT_WRITE_GATE_ENGINE = "auto_jev"

MEMORY_REACTION_CHOICES: tuple[str, ...] = (
    "none",
    "corrected",
    "denied",
    "awkward",
    "touched",
    "comforted",
    "nostalgic",
    "accepted",
)

SCAR_SCENE_POLICY_CHOICES: tuple[str, ...] = (
    "allow",
    "tone_only",
    "avoid_unless_asked",
)

NARRATIVE_FRAME_CHOICES: tuple[str, ...] = (
    "diegetic",
    "meta_ooc",
    "user_discussed_meta",
)

_SCAR_POLICY_RANK: dict[str, int] = {
    "": 0,
    "allow": 0,
    "direct": 0,
    "soft_echo": 1,
    "tone_only": 2,
    "avoid_unless_asked": 3,
}

_FLOAT32_TOL = 1e-3
DEFAULT_ONLINE_WRITE_GATE_TIMEOUT_SECONDS = 1.5
DEFAULT_WRITE_GATE_TIMEOUT_SECONDS = DEFAULT_ONLINE_WRITE_GATE_TIMEOUT_SECONDS
DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS = 4.5
MIN_WRITE_GATE_ASYNC_TIMEOUT_SECONDS = 1.0
MAX_WRITE_GATE_ASYNC_TIMEOUT_SECONDS = 15.0
WRITE_GATE_ASYNC_TIMEOUT_KEY = "memory_capture.write_gate_async_timeout_seconds"
WRITE_GATE_ASYNC_TIMEOUT_ALIAS_KEY = "capture.write_gate_async_timeout_seconds"
WRITE_GATE_LANE = LAYA_LANE_BACKGROUND_MEMORY_WRITE
SUMMARY_NARRATIVE_FRAME_MAX_STATE_CHARS = 1100
WRITE_GATE_LOGICAL_SOURCE = "memory_companion.write_gate"
_PORT_TRANSIENT_SKIP_MARKERS = ("circuit", "rate_limit", "budget", "cooldown", "busy")
_SELF_REPORTED_META_STANCES: frozenset[str] = frozenset({
    "out_of_character_meta",
    "meta_ooc",
    "ooc_meta",
})


def normalize_write_gate_engine(value: Any) -> str:
    raw = clean_text(value, 32).lower()
    if raw in WRITE_GATE_ENGINES:
        return raw
    return DEFAULT_WRITE_GATE_ENGINE


def normalize_write_gate_async_timeout_seconds(
    value: Any,
    *,
    default: float = DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS,
) -> float:
    """Validate and clamp the async summary write-gate timeout (default 4.5s, range 1.0–15.0s)."""
    if value is None or isinstance(value, bool):
        return float(default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(parsed) or parsed <= 0.0:
        return float(default)
    clamped = max(MIN_WRITE_GATE_ASYNC_TIMEOUT_SECONDS, min(MAX_WRITE_GATE_ASYNC_TIMEOUT_SECONDS, parsed))
    return round(clamped, 3)


def resolve_write_gate_async_timeout_seconds(config: Any) -> float:
    """Read ``memory_capture.write_gate_async_timeout_seconds`` (with legacy ``capture.*`` alias)."""
    if config is None:
        return DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS
    getter = getattr(config, "get", None)
    marker = object()
    raw: Any = marker
    if callable(getter):
        for key in (
            WRITE_GATE_ASYNC_TIMEOUT_KEY,
            WRITE_GATE_ASYNC_TIMEOUT_ALIAS_KEY,
            "write_gate_async_timeout_seconds",
        ):
            try:
                candidate = getter(key, marker)
            except TypeError:
                candidate = marker
            if candidate is not marker and candidate is not None:
                raw = candidate
                break
    if raw is marker and isinstance(config, Mapping):
        for section in ("memory_capture", "capture"):
            sub = config.get(section)
            if isinstance(sub, Mapping) and sub.get("write_gate_async_timeout_seconds") is not None:
                raw = sub.get("write_gate_async_timeout_seconds")
                break
        if raw is marker and config.get("write_gate_async_timeout_seconds") is not None:
            raw = config.get("write_gate_async_timeout_seconds")
    if raw is marker:
        return DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS
    return normalize_write_gate_async_timeout_seconds(raw)


def _trim_head_tail(text: str, max_chars: int, *, sep: str = " … ") -> str:
    """Losslessly preserve both opening and closing anchors when trimming long prose."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(sep) + 4:
        return text[:max_chars]
    avail = max_chars - len(sep)
    head_len = max(1, int(avail * 0.58))
    tail_len = max(1, avail - head_len)
    return f"{text[:head_len].rstrip()}{sep}{text[-tail_len:].lstrip()}"


def _is_redundant_canonical_summary(summary: str, canonical: str) -> bool:
    """Return True when ``canonical`` duplicates ``summary`` without new narrative framing."""
    norm_s = "".join(ch for ch in summary.lower() if ch.isalnum())
    norm_c = "".join(ch for ch in canonical.lower() if ch.isalnum())
    if not norm_c:
        return True
    if norm_c in norm_s:
        return True
    if len(norm_c) < 4 or len(norm_s) < 4:
        return norm_c == norm_s
    bigrams_c = {norm_c[i : i + 2] for i in range(len(norm_c) - 1)}
    bigrams_s = {norm_s[i : i + 2] for i in range(len(norm_s) - 1)}
    if not bigrams_c:
        return True
    overlap = len(bigrams_c & bigrams_s) / len(bigrams_c)
    return overlap >= 0.60


def _compact_transcript_head_tail(transcript: str, max_chars: int) -> str:
    """Keep opening and closing turns (preserving user-initiated meta anchors) within ``max_chars``."""
    if max_chars <= 0:
        return ""
    if len(transcript) <= max_chars:
        return transcript
    raw_lines = [clean_text(line, 110) for line in transcript.splitlines()]
    lines = [line for line in raw_lines if line]
    if len(lines) <= 1:
        return _trim_head_tail(lines[0] if lines else transcript, max_chars)

    joined = "\n".join(lines)
    if len(joined) <= max_chars:
        return joined

    marker = "..."
    head_lines: list[str] = []
    tail_lines: list[str] = []
    used = len(marker) + 2  # newlines around marker
    hi_max = min(3, len(lines))
    ti_max = min(4, len(lines))
    left = 0
    right = len(lines) - 1

    # Prioritize 1 opening turn + 1 closing turn first, then expand head (up to 3) & tail (up to 4).
    while left <= right and (len(head_lines) < hi_max or len(tail_lines) < ti_max):
        progressed = False
        if len(head_lines) < hi_max and left <= right:
            cand = lines[left]
            add = len(cand) + (1 if head_lines else 0)
            if used + add <= max_chars:
                head_lines.append(cand)
                used += add
                left += 1
                progressed = True
        if len(tail_lines) < ti_max and left <= right:
            cand = lines[right]
            add = len(cand) + (1 if tail_lines else 0)
            if used + add <= max_chars:
                tail_lines.append(cand)
                used += add
                right -= 1
                progressed = True
        if not progressed:
            break

    if not head_lines and not tail_lines:
        return _trim_head_tail(joined, max_chars)

    tail_ordered = list(reversed(tail_lines))
    if left <= right:
        assembled = "\n".join([*head_lines, marker, *tail_ordered])
    else:
        assembled = "\n".join([*head_lines, *tail_ordered])
    return _trim_head_tail(assembled, max_chars) if len(assembled) > max_chars else assembled


def compact_narrative_frame_state(
    *,
    transcript_excerpt: str,
    summary: str,
    canonical_summary: str = "",
    summary_epistemic_stance: str = "",
    max_state_chars: int = SUMMARY_NARRATIVE_FRAME_MAX_STATE_CHARS,
) -> dict[str, str]:
    """Build a compact narrative-frame state whose serialized JSON stays strictly <= ``max_state_chars``."""
    budget = max(240, int(max_state_chars))
    raw_summary = clean_text(summary, 4000)
    raw_canonical = clean_text(canonical_summary, 2000)
    raw_stance = clean_text(summary_epistemic_stance, 40)
    raw_transcript = str(transcript_excerpt or "").strip()

    include_canonical = bool(
        raw_canonical and not _is_redundant_canonical_summary(raw_summary, raw_canonical)
    )
    summary_cap = 360 if include_canonical else 440
    compact_summary = _trim_head_tail(raw_summary, summary_cap)
    compact_canonical = _trim_head_tail(raw_canonical, 160) if include_canonical else ""

    state: dict[str, str] = {
        "transcript_excerpt": "",
        "summary": compact_summary,
    }
    if compact_canonical:
        state["canonical_summary"] = compact_canonical
    if raw_stance:
        state["summary_epistemic_stance"] = raw_stance

    def _encoded_len(payload: Mapping[str, str]) -> int:
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    overhead = _encoded_len(state)
    # Leave headroom for JSON escaping (newlines/quotes) before final exact trim.
    transcript_budget = max(80, budget - overhead)
    state["transcript_excerpt"] = _compact_transcript_head_tail(raw_transcript, transcript_budget)

    # Guarantee exact serialized JSON length <= budget even under heavy escaping.
    while _encoded_len(state) > budget:
        excess = _encoded_len(state) - budget
        cur_t = state["transcript_excerpt"]
        if len(cur_t) > 80:
            next_len = max(60, len(cur_t) - max(excess, 16))
            state["transcript_excerpt"] = _trim_head_tail(cur_t, next_len)
            continue
        if "canonical_summary" in state:
            state.pop("canonical_summary", None)
            continue
        cur_s = state["summary"]
        if len(cur_s) > 80:
            next_len = max(60, len(cur_s) - max(excess, 16))
            state["summary"] = _trim_head_tail(cur_s, next_len)
            continue
        break
    return state


@dataclass(slots=True)
class WriteSalienceDecision:
    allow: bool
    score: float | None
    engine: str
    source: str  # "jev" | "rules_only" | "fallback"
    reason: str
    provider_id: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow": self.allow,
            "score": self.score,
            "engine": self.engine,
            "source": self.source,
            "reason": self.reason,
            "provider_id": self.provider_id,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass(slots=True)
class ReactionGateDecision:
    reaction: str
    confidence: float | None
    engine: str
    source: str  # "jev" | "rules_only" | "fallback"
    reason: str
    provider_id: str = ""
    elapsed_ms: int = 0


@dataclass(slots=True)
class ScarGateDecision:
    policy: str
    tightened: bool
    confidence: float | None
    engine: str
    source: str  # "jev" | "rules_only" | "fallback"
    reason: str
    provider_id: str = ""
    elapsed_ms: int = 0


@dataclass(slots=True)
class NarrativeFrameDecision:
    frame: str  # "diegetic" | "meta_ooc" | "user_discussed_meta"
    needs_repair: bool
    confidence: float | None
    engine: str
    source: str  # "jev" | "self_stance" | "rules_only" | "fallback"
    reason: str
    provider_id: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame,
            "needs_repair": self.needs_repair,
            "confidence": self.confidence,
            "engine": self.engine,
            "source": self.source,
            "reason": self.reason,
            "provider_id": self.provider_id,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass(frozen=True, slots=True)
class _CompatDecisionScoreQuestion:
    instructions: str
    criteria: tuple[str, ...] = ("low", "high")


@dataclass(frozen=True, slots=True)
class _CompatDecisionChoiceQuestion:
    instructions: str
    criteria: Mapping[str, str]
    choices: tuple[str, ...] = ()


def _normalize_score_criteria(
    criteria: Sequence[str] | Mapping[str, str] | None,
) -> list[str]:
    """Normalize score criteria into 2-10 ordered non-empty level descriptions (lowest -> highest)."""
    levels: list[str] = []
    if isinstance(criteria, Mapping):
        if "low" in criteria and "high" in criteria:
            ordered_vals = [criteria["low"], criteria["high"]]
        else:
            ordered_vals = list(criteria.values())
        levels = [str(v).strip() for v in ordered_vals if str(v).strip()]
    elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
        levels = [str(item).strip() for item in criteria if str(item).strip()]
    if len(levels) > 10:
        levels = levels[:10]
    if len(levels) < 2:
        levels = ["low", "high"]
    return levels


def _build_score_question(
    instructions: str,
    *,
    criteria: Sequence[str] | Mapping[str, str] | None = None,
) -> Any:
    criteria_list = _normalize_score_criteria(criteria)
    try:
        from astrbot.core.provider.entities import DecisionScoreQuestion

        return DecisionScoreQuestion(instructions=instructions, criteria=criteria_list)
    except Exception:
        return _CompatDecisionScoreQuestion(
            instructions=instructions,
            criteria=tuple(criteria_list),
        )


def _build_choice_question(
    instructions: str,
    choices: Sequence[str],
    *,
    criteria: Mapping[str, str] | None = None,
) -> Any:
    choice_list = [str(c).strip() for c in choices if str(c).strip()]
    if criteria:
        criteria_map: dict[str, str] = {}
        for c in choice_list:
            desc = str(criteria.get(c) or "").strip()
            criteria_map[c] = desc or c
        for k, v in criteria.items():
            key = str(k).strip()
            if key and key not in criteria_map:
                criteria_map[key] = str(v).strip() or key
    else:
        criteria_map = {c: c for c in choice_list}
    try:
        from astrbot.core.provider.entities import DecisionChoiceQuestion

        return DecisionChoiceQuestion(
            instructions=instructions,
            criteria=criteria_map,
        )
    except Exception:
        return _CompatDecisionChoiceQuestion(
            instructions=instructions,
            criteria=criteria_map,
            choices=tuple(choice_list),
        )


def _provider_identity_tokens(obj: Any) -> str:
    if obj is None:
        return ""
    cls = type(obj)
    parts = [f"{cls.__module__}.{cls.__qualname__}"]
    meta_fn = getattr(obj, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
            parts.append(str(getattr(meta, "type", "") or ""))
            parts.append(str(getattr(meta, "id", "") or ""))
        except Exception:
            pass
    cfg = getattr(obj, "provider_config", None)
    if isinstance(cfg, Mapping):
        for k in ("type", "provider", "id", "model"):
            if cfg.get(k):
                parts.append(str(cfg.get(k)))
    for attr in ("provider_type", "model_name", "model", "id"):
        val = getattr(obj, attr, None)
        if val:
            parts.append(str(val))
    return " ".join(parts).lower()


def _provider_id_label(obj: Any) -> str:
    if obj is None:
        return ""
    meta_fn = getattr(obj, "meta", None)
    if callable(meta_fn):
        try:
            pid = clean_text(getattr(meta_fn(), "id", ""), 120)
            if pid:
                return pid
        except Exception:
            pass
    cfg = getattr(obj, "provider_config", None)
    if isinstance(cfg, Mapping):
        pid = clean_text(cfg.get("id"), 120)
        if pid:
            return pid
    for attr in ("id", "provider_id"):
        pid = clean_text(getattr(obj, attr, ""), 120)
        if pid:
            return pid
    return type(obj).__name__


def _is_paid_openai_decision_provider(obj: Any) -> bool:
    if obj is None:
        return False
    tokens = _provider_identity_tokens(obj)
    return "openai_decision" in tokens or "openaidecision" in tokens


def _is_fast_decision_provider(obj: Any) -> bool:
    """Allow SystemOne / Laya JEV and Gemini Decision (gemini-decision-1) ONLY."""
    if obj is None or _is_paid_openai_decision_provider(obj):
        return False
    if not callable(getattr(obj, "ask", None)):
        return False
    tokens = _provider_identity_tokens(obj)
    return any(
        marker in tokens
        for marker in (
            "system_one",
            "systemone",
            "laya",
            "jev",
            "gemini_decision",
            "geminidecision",
            "gemini-decision",
        )
    )


def _coerce_float32_unit(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if -_FLOAT32_TOL <= num <= 1.0 + _FLOAT32_TOL:
        return max(0.0, min(1.0, num))
    if 1.0 < num <= 100.0:
        # Handle 0..100 score scales smoothly.
        return max(0.0, min(1.0, num / 100.0))
    return None


def _normalize_score_value(
    value: Any,
    *,
    legend: Mapping[Any, Any] | None = None,
    num_levels: int | None = None,
) -> float | None:
    """Normalize a 0-indexed score into ``[0.0, 1.0]`` using legend/level bounds."""
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if isinstance(legend, Mapping) and len(legend) >= 2:
        max_level = float(len(legend) - 1)
        if -_FLOAT32_TOL <= num <= max_level + _FLOAT32_TOL:
            return max(0.0, min(1.0, num / max_level))
        return None
    if isinstance(num_levels, int) and num_levels > 2:
        max_level = float(num_levels - 1)
        if -_FLOAT32_TOL <= num <= max_level + _FLOAT32_TOL:
            return max(0.0, min(1.0, num / max_level))
        return None
    return _coerce_float32_unit(num)


def _unwrap_head_answer(raw: Any, head: str) -> Any:
    if raw is None:
        return None
    answers = getattr(raw, "answers", None)
    if isinstance(answers, Mapping) and head in answers:
        return answers[head]
    if isinstance(raw, Mapping):
        if head in raw:
            return raw[head]
        sub = raw.get("answers")
        if isinstance(sub, Mapping) and head in sub:
            return sub[head]
    return raw


def _extract_score_value(
    raw: Any,
    head: str,
    *,
    num_levels: int | None = None,
) -> float | None:
    ans = _unwrap_head_answer(raw, head)
    if ans is None:
        return None
    legend: Mapping[Any, Any] | None = None
    if isinstance(ans, Mapping):
        cand_legend = ans.get("legend")
        if isinstance(cand_legend, Mapping):
            legend = cand_legend
        for key in ("score", "value"):
            if key in ans:
                return _normalize_score_value(ans[key], legend=legend, num_levels=num_levels)
        for key in ("probability", "prob", "noul"):
            if key in ans:
                return _coerce_float32_unit(ans[key])
        return None
    cand_legend = getattr(ans, "legend", None)
    if isinstance(cand_legend, Mapping):
        legend = cand_legend
    for attr in ("score", "value"):
        val = getattr(ans, attr, None)
        if val is not None:
            parsed = _normalize_score_value(val, legend=legend, num_levels=num_levels)
            if parsed is not None:
                return parsed
    for attr in ("probability", "prob"):
        val = getattr(ans, attr, None)
        if val is not None:
            parsed = _coerce_float32_unit(val)
            if parsed is not None:
                return parsed
    return _normalize_score_value(ans, legend=legend, num_levels=num_levels)


def _extract_choice_value(
    raw: Any,
    head: str,
    allowed: Sequence[str],
) -> tuple[str, float] | None:
    ans = _unwrap_head_answer(raw, head)
    if ans is None:
        return None
    allowed_set = set(allowed)

    # 1) Probability map across choices (with float32 sum tolerance).
    probs_map: Mapping[str, Any] | None = None
    if isinstance(ans, Mapping):
        for key in ("probabilities", "probs", "scores", "distribution"):
            if isinstance(ans.get(key), Mapping):
                probs_map = ans[key]
                break
        if probs_map is None and any(k in allowed_set for k in ans):
            probs_map = ans
    else:
        for attr in ("probabilities", "probs", "scores", "distribution"):
            cand = getattr(ans, attr, None)
            if isinstance(cand, Mapping):
                probs_map = cand
                break

    if probs_map is not None:
        best_label = ""
        best_prob = -1.0
        total_prob = 0.0
        valid_count = 0
        for label, raw_p in probs_map.items():
            key = str(label or "").strip()
            if key not in allowed_set:
                continue
            p = _coerce_float32_unit(raw_p)
            if p is None:
                continue
            valid_count += 1
            total_prob += p
            if p > best_prob:
                best_prob = p
                best_label = key
        if valid_count > 0 and best_label:
            if total_prob > 1.0 + _FLOAT32_TOL:
                best_prob = min(1.0, best_prob / total_prob)
            return best_label, max(0.0, min(1.0, best_prob))

    # 2) Direct selected label + optional confidence.
    label_val = ""
    conf_val = 1.0
    if isinstance(ans, Mapping):
        for key in ("choice", "label", "value", "selected", "answer"):
            if key in ans and isinstance(ans[key], str):
                label_val = ans[key].strip()
                break
        for ckey in ("answer_confidence", "confidence", "probability", "prob", "score"):
            if ckey in ans:
                parsed_c = _coerce_float32_unit(ans[ckey])
                if parsed_c is not None:
                    conf_val = parsed_c
                    break
    elif isinstance(ans, str):
        label_val = ans.strip()
    else:
        for attr in ("choice", "label", "value", "selected", "answer"):
            val = getattr(ans, attr, None)
            if isinstance(val, str) and val.strip():
                label_val = val.strip()
                break
        for attr in ("answer_confidence", "confidence", "probability", "prob", "score"):
            val = getattr(ans, attr, None)
            if val is not None:
                parsed_c = _coerce_float32_unit(val)
                if parsed_c is not None:
                    conf_val = parsed_c
                    break

    if label_val in allowed_set:
        return label_val, conf_val
    return None


def _extract_embedded_json_dict(text: str) -> dict[str, Any] | None:
    """Recover an embedded JSON payload from AstrBot ``DecisionError`` text (float32 drift)."""
    raw = str(text or "")
    if "{" not in raw:
        return None
    decoder = json.JSONDecoder()
    idx = 0
    best: dict[str, Any] | None = None
    while idx < len(raw):
        if raw[idx] != "{":
            idx += 1
            continue
        try:
            parsed, end = decoder.raw_decode(raw, idx)
        except Exception:
            idx += 1
            continue
        if isinstance(parsed, dict):
            best = parsed
            idx = end
        else:
            idx += 1
    return best


class MemoryWriteGates:
    """Fast optional Laya / JEV / Gemini Decision micro-gates with 0ms fallback."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
    ) -> None:
        self._cb_failure_threshold = max(1, int(failure_threshold))
        self._cb_cooldown_seconds = max(1.0, float(cooldown_seconds))
        self._cb_consecutive_failures: int = 0
        self._cb_open_until: float = 0.0

    def _is_circuit_open(self) -> bool:
        return self._cb_open_until > time.monotonic()

    def _record_success(self) -> None:
        self._cb_consecutive_failures = 0
        self._cb_open_until = 0.0

    def _record_failure(self) -> None:
        self._cb_consecutive_failures += 1
        if self._cb_consecutive_failures >= self._cb_failure_threshold:
            self._cb_open_until = time.monotonic() + self._cb_cooldown_seconds

    @staticmethod
    def _resolve_laya_port_state(
        context: Any,
        *,
        lane: str | None = WRITE_GATE_LANE,
    ) -> tuple[str, Any | None]:
        """Resolve an optional cross-plugin ``LayaDecisionPort`` supporting ``classify_questions``."""
        if context is None:
            return "unavailable", None
        port = resolve_laya_decision_port(context=context)
        if port is None or not callable(getattr(port, "classify_questions", None)):
            return "unavailable", None
        if is_laya_port_breaker_open(port, lane=lane):
            return "circuit_open", port
        is_ready_fn = getattr(port, "is_ready", None)
        if callable(is_ready_fn):
            try:
                ready = is_laya_port_ready(port, lane=lane)
            except Exception:
                return "unavailable", None
            if not ready:
                if is_laya_port_breaker_open(port, lane=lane):
                    return "circuit_open", port
                return "unavailable", None
        return "ready", port

    async def has_fast_decision_provider(self, context: Any) -> bool:
        if self._is_circuit_open():
            return False
        port_state, _port = self._resolve_laya_port_state(context)
        if port_state == "ready":
            return True
        if port_state == "circuit_open":
            return False
        return (await self._resolve_target(context)) is not None

    async def _invoke_gate_decision(
        self,
        *,
        context: Any,
        head: str,
        port_question_spec: Mapping[str, Any],
        astrbot_question: Any,
        state: Mapping[str, Any],
        timeout_seconds: float,
        extractor: Callable[[Any], Any],
        debug_label: str,
        logical_source: str = WRITE_GATE_LOGICAL_SOURCE,
        lane: str = WRITE_GATE_LANE,
        mutate_breaker: bool | None = None,
    ) -> tuple[str, Any, str, str, int]:
        """Dispatch one write micro-gate to shared ``LayaDecisionPort`` first, then AstrBot Decision.

        Returns ``(status, extracted_value, provider_id, reason, elapsed_ms)`` where
        ``status`` is one of ``"ok"``, ``"unparseable"``, ``"failed"``, or ``"unavailable"``.
        """
        from .latency import effective_model_call_timeout_seconds

        started = time.monotonic()
        # Explicit write-gate child timeout is never silently clamped by the outer hook ceiling.
        eff_timeout = max(
            0.05,
            effective_model_call_timeout_seconds(
                float(timeout_seconds),
                honor_explicit_child_timeout=True,
            ),
        )

        # Tier 1: Shared cross-plugin LayaDecisionPort (local/remote/jev/workers_ai/gemini_decision/astrbot).
        port_state, port = self._resolve_laya_port_state(context, lane=lane)
        if port_state == "circuit_open":
            return "failed", None, "laya_decision_port", "laya_circuit_open", 0
        if port_state == "ready" and port is not None:
            state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
            inner_timeout = max(0.05, round(eff_timeout - 0.05, 3)) if eff_timeout > 0.2 else eff_timeout
            # Align outer wait buffer (> post-timeout ledger flush) so the decision port returns cleanly.
            outer_timeout = round(inner_timeout + 0.35, 3)
            provider_id = "laya_decision_port"
            cascade_to_astrbot = False
            try:
                call_coro = invoke_laya_port_classify_questions(
                    port,
                    state_text=state_json,
                    questions={head: dict(port_question_spec)},
                    logical_source=logical_source,
                    timeout_seconds=inner_timeout,
                    lane=lane,
                    mutate_breaker=mutate_breaker,
                )
                if inspect.isawaitable(call_coro):
                    async with exclude_model_call_wait():
                        raw = await asyncio.wait_for(call_coro, timeout=outer_timeout)
                else:
                    raw = call_coro
                if isinstance(raw, Mapping):
                    mode = clean_text(raw.get("mode"), 40)
                    if mode:
                        provider_id = f"laya_decision_port:{mode}"
                    status = str(raw.get("status") or "").strip().lower()
                    if status == "skipped":
                        reason = clean_text(raw.get("reason"), 80) or "laya_port_skipped"
                        lowered_reason = reason.lower()
                        if any(marker in lowered_reason for marker in _PORT_TRANSIENT_SKIP_MARKERS):
                            return (
                                "failed",
                                None,
                                provider_id,
                                reason,
                                int((time.monotonic() - started) * 1000),
                            )
                        cascade_to_astrbot = True
                    elif status and status != "ok":
                        reason = clean_text(raw.get("reason"), 80) or "decision_call_failed"
                        self._record_failure()
                        return (
                            "failed",
                            None,
                            provider_id,
                            reason,
                            int((time.monotonic() - started) * 1000),
                        )
                    else:
                        extracted = extractor(raw)
                        self._record_success()
                        elapsed = int((time.monotonic() - started) * 1000)
                        if extracted is None:
                            return "unparseable", None, provider_id, "", elapsed
                        return "ok", extracted, provider_id, "", elapsed
                else:
                    extracted = extractor(raw)
                    self._record_success()
                    elapsed = int((time.monotonic() - started) * 1000)
                    if extracted is None:
                        return "unparseable", None, provider_id, "", elapsed
                    return "ok", extracted, provider_id, "", elapsed
            except Exception as exc:
                recovered = _extract_embedded_json_dict(str(exc))
                extracted = extractor(recovered) if recovered is not None else None
                if extracted is not None:
                    self._record_success()
                    return (
                        "ok",
                        extracted,
                        provider_id,
                        "",
                        int((time.monotonic() - started) * 1000),
                    )
                self._record_failure()
                logger.debug("[MemoryCompanion] %s经 LayaDecisionPort 回退本地逻辑: %s", debug_label, exc)
                return (
                    "failed",
                    None,
                    provider_id,
                    "decision_call_failed",
                    int((time.monotonic() - started) * 1000),
                )
            if not cascade_to_astrbot:
                return (
                    "failed",
                    None,
                    provider_id,
                    "decision_call_failed",
                    int((time.monotonic() - started) * 1000),
                )

        # Tier 2: Standalone AstrBot fast DecisionProvider (strictly excludes paid OpenAIDecisionProvider).
        resolved = await self._resolve_target(context)
        if resolved is None:
            return "unavailable", None, "", "decision_provider_unavailable", 0
        target, provider_id = resolved
        try:
            async with exclude_model_call_wait():
                raw = await asyncio.wait_for(
                    target.ask({head: astrbot_question}, state),
                    timeout=eff_timeout,
                )
            extracted = extractor(raw)
            self._record_success()
        except Exception as exc:
            recovered = _extract_embedded_json_dict(str(exc))
            extracted = extractor(recovered) if recovered is not None else None
            if extracted is not None:
                self._record_success()
            else:
                self._record_failure()
                logger.debug("[MemoryCompanion] %s快速决策回退本地逻辑: %s", debug_label, exc)
                return (
                    "failed",
                    None,
                    provider_id,
                    "decision_call_failed",
                    int((time.monotonic() - started) * 1000),
                )
        elapsed = int((time.monotonic() - started) * 1000)
        if extracted is None:
            return "unparseable", None, provider_id, "", elapsed
        return "ok", extracted, provider_id, "", elapsed

    async def _resolve_target(self, context: Any) -> tuple[Any, str] | None:
        if context is None:
            return None

        decision_service = getattr(context, "decision", None)
        provider_manager = getattr(context, "provider_manager", None) or getattr(
            decision_service, "provider_manager", None
        )
        if provider_manager is not None:
            candidates: list[Any] = []
            curr = getattr(provider_manager, "curr_decision_provider_inst", None)
            if curr is not None:
                candidates.append(curr)
            insts = getattr(provider_manager, "decision_provider_insts", None)
            if isinstance(insts, Sequence):
                candidates.extend(insts)
            if not candidates:
                provider_type: Any = "decision"
                try:
                    from astrbot.core.provider.entities import ProviderType

                    provider_type = ProviderType.DECISION
                except Exception:
                    provider_type = "decision"
                get_async = getattr(provider_manager, "get_using_provider_async", None)
                get_sync = getattr(provider_manager, "get_using_provider", None)
                if callable(get_async):
                    try:
                        resolved = await get_async(provider_type)
                        if resolved is not None:
                            candidates.append(resolved)
                    except Exception:
                        pass
                elif callable(get_sync):
                    try:
                        resolved = get_sync(provider_type)
                        if resolved is not None:
                            candidates.append(resolved)
                    except Exception:
                        pass
            for provider in candidates:
                if _is_fast_decision_provider(provider):
                    return provider, _provider_id_label(provider)
            # ProviderManager exists with no fast Decision provider:
            # NEVER silently fall back to paid OpenAIDecisionProvider.
            return None

        # Direct context.decision.ask facade (e.g. lightweight host or test double).
        if (
            decision_service is not None
            and not _is_paid_openai_decision_provider(decision_service)
            and callable(getattr(decision_service, "ask", None))
        ):
            return decision_service, _provider_id_label(decision_service)

        for getter_name in ("get_decision_provider", "get_using_decision_provider"):
            getter = getattr(context, getter_name, None)
            if not callable(getter):
                continue
            try:
                provider = getter()
                if asyncio.iscoroutine(provider):
                    provider = await provider
            except Exception:
                continue
            if _is_fast_decision_provider(provider):
                return provider, _provider_id_label(provider)
        return None

    async def judge_write_salience(
        self,
        *,
        context: Any,
        engine: str,
        content: str,
        memory_type: str = "",
        sink: str = "memory_write",
        subject_id: str = "",
        scope: str = "private",
        timeout_seconds: float = DEFAULT_WRITE_GATE_TIMEOUT_SECONDS,
        low_salience_threshold: float = 0.30,
    ) -> WriteSalienceDecision:
        """Score whether a candidate memory write carries genuine long-term salience."""
        eff_engine = normalize_write_gate_engine(engine)
        text = clean_text(content, 600)
        if not text:
            return WriteSalienceDecision(
                allow=True,
                score=None,
                engine=eff_engine,
                source="rules_only",
                reason="empty_content_passthrough",
            )
        if eff_engine == "rules_only":
            return WriteSalienceDecision(
                allow=True,
                score=None,
                engine=eff_engine,
                source="rules_only",
                reason="rules_only_mode",
            )
        if self._is_circuit_open():
            return WriteSalienceDecision(
                allow=True,
                score=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_circuit_open",
            )
        score_criteria = [
            "低显著性：无意义寒暄、纯粹玩梗反讽、临时一次性随口吐槽、缺少真实信息量的噪音",
            "高显著性：明确的个人偏好、身份/生活事实、重要约定、健康/边界、显著情感或关系里程碑",
        ]
        instructions = "评估这条待写入记忆的长期留存显著性（0=纯水话/玩笑/临时噪音，1=重要事实/稳定偏好/明确承诺/关键关系事件）。"
        question = _build_score_question(
            instructions,
            criteria=score_criteria,
        )
        port_question_spec = {
            "type": "score",
            "instructions": instructions,
            "criteria": list(score_criteria),
        }
        state = {
            "sink": clean_text(sink, 60),
            "scope": clean_text(scope, 24),
            "memory_type": clean_text(memory_type, 48),
            "subject_id": clean_text(subject_id, 80),
            "content": text,
        }
        status, score, provider_id, fail_reason, elapsed_ms = await self._invoke_gate_decision(
            context=context,
            head="write_salience",
            port_question_spec=port_question_spec,
            astrbot_question=question,
            state=state,
            timeout_seconds=timeout_seconds,
            extractor=lambda raw: _extract_score_value(
                raw,
                "write_salience",
                num_levels=len(score_criteria),
            ),
            debug_label="写入显著性",
        )
        if status == "unavailable":
            return WriteSalienceDecision(
                allow=True,
                score=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_provider_unavailable",
            )
        if status == "failed":
            return WriteSalienceDecision(
                allow=True,
                score=None,
                engine=eff_engine,
                source="fallback",
                reason=fail_reason or "decision_call_failed",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        if status != "ok" or score is None:
            return WriteSalienceDecision(
                allow=True,
                score=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_score_unparseable",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        allow = score >= float(low_salience_threshold)
        return WriteSalienceDecision(
            allow=allow,
            score=round(score, 4),
            engine=eff_engine,
            source="jev",
            reason="salience_passed" if allow else "low_write_salience",
            provider_id=provider_id,
            elapsed_ms=elapsed_ms,
        )

    async def classify_memory_reaction(
        self,
        *,
        context: Any,
        engine: str,
        text: str,
        local_reaction: str = "",
        recalled_snippets: Sequence[str] = (),
        timeout_seconds: float = DEFAULT_WRITE_GATE_TIMEOUT_SECONDS,
        min_confidence: float = 0.62,
    ) -> ReactionGateDecision:
        """Refine user memory confirmation/correction/emotion reaction via fast Decision."""
        eff_engine = normalize_write_gate_engine(engine)
        cleaned_text = clean_text(text, 600)
        if not cleaned_text or eff_engine == "rules_only":
            return ReactionGateDecision(
                reaction=local_reaction,
                confidence=None,
                engine=eff_engine,
                source="rules_only",
                reason="rules_only_mode" if eff_engine == "rules_only" else "empty_text",
            )
        if self._is_circuit_open():
            return ReactionGateDecision(
                reaction=local_reaction,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_circuit_open",
            )
        instructions = "判断用户这句话对上一轮 Bot 提及的历史记忆的态度反馈类别；若并非回应旧记忆或只是无关闲聊则选 none。"
        criteria_map = {
            "corrected": "明确纠正 Bot 记错的细节或事实",
            "denied": "明确否认该事发生过或自己说过",
            "awkward": "表示尴尬、不想提或要求别翻旧账",
            "touched": "因对方还记得而感动、惊喜或温暖（含「不是吧你居然还记得」这类反问惊喜）",
            "comforted": "感到被安慰、安心或被理解",
            "nostalgic": "表达怀念旧时光",
            "accepted": "简短确认/认同 Bot 记得没错",
            "none": "与旧记忆无关、普通新话题或无法确定",
        }
        question = _build_choice_question(
            instructions,
            MEMORY_REACTION_CHOICES,
            criteria=criteria_map,
        )
        port_question_spec = {
            "type": "choice",
            "instructions": instructions,
            "criteria": dict(criteria_map),
        }
        state = {
            "user_message": cleaned_text,
            "local_hint": clean_text(local_reaction, 32),
            "recalled_memories": [clean_text(s, 180) for s in recalled_snippets[:3] if clean_text(s, 180)],
        }
        status, picked, provider_id, fail_reason, elapsed_ms = await self._invoke_gate_decision(
            context=context,
            head="memory_reaction",
            port_question_spec=port_question_spec,
            astrbot_question=question,
            state=state,
            timeout_seconds=timeout_seconds,
            extractor=lambda raw: _extract_choice_value(raw, "memory_reaction", MEMORY_REACTION_CHOICES),
            debug_label="记忆反应分类",
        )
        if status == "unavailable":
            return ReactionGateDecision(
                reaction=local_reaction,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_provider_unavailable",
            )
        if status == "failed":
            return ReactionGateDecision(
                reaction=local_reaction,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason=fail_reason or "decision_call_failed",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        if status != "ok" or picked is None:
            return ReactionGateDecision(
                reaction=local_reaction,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_choice_unparseable",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        label, conf = picked
        if conf < float(min_confidence):
            return ReactionGateDecision(
                reaction=local_reaction,
                confidence=round(conf, 4),
                engine=eff_engine,
                source="fallback",
                reason="below_confidence_threshold",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        resolved_reaction = "" if label == "none" else label
        return ReactionGateDecision(
            reaction=resolved_reaction,
            confidence=round(conf, 4),
            engine=eff_engine,
            source="jev",
            reason=f"jev_classified:{label}",
            provider_id=provider_id,
            elapsed_ms=elapsed_ms,
        )

    async def judge_scar_scene_sensitivity(
        self,
        *,
        context: Any,
        engine: str,
        memory_content: str,
        user_message: str,
        scar_weight: float,
        time_of_day: str = "",
        bot_energy: float = 0.0,
        current_policy: str = "",
        timeout_seconds: float = DEFAULT_WRITE_GATE_TIMEOUT_SECONDS,
        min_confidence: float = 0.60,
    ) -> ScarGateDecision:
        """Monotonically evaluate scar/trauma mention sensitivity for the current scene."""
        eff_engine = normalize_write_gate_engine(engine)
        cur_policy = clean_text(current_policy, 40).lower()
        if cur_policy == "avoid_unless_asked" or eff_engine == "rules_only":
            return ScarGateDecision(
                policy=cur_policy,
                tightened=False,
                confidence=None,
                engine=eff_engine,
                source="rules_only",
                reason="already_strictest" if cur_policy == "avoid_unless_asked" else "rules_only_mode",
            )
        if self._is_circuit_open():
            return ScarGateDecision(
                policy=cur_policy,
                tightened=False,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_circuit_open",
            )
        instructions = "判断在当前对话场景下提及这段敏感/伤痕记忆是否妥当，选择最稳妥的提及策略。"
        criteria_map = {
            "allow": "用户正在主动讨论该话题或当下氛围平和，可按既有策略自然回应",
            "tone_only": "当前时机或情绪较脆弱，仅可保留温柔同理语气，不要主动复述伤痛细节",
            "avoid_unless_asked": "当前为轻松话题、低能量或创伤高度敏感，除非用户明确追问否则避免提及",
        }
        question = _build_choice_question(
            instructions,
            SCAR_SCENE_POLICY_CHOICES,
            criteria=criteria_map,
        )
        port_question_spec = {
            "type": "choice",
            "instructions": instructions,
            "criteria": dict(criteria_map),
        }
        state = {
            "user_message": clean_text(user_message, 400),
            "scar_memory": clean_text(memory_content, 400),
            "scar_weight": round(float(scar_weight or 0.0), 3),
            "time_of_day": clean_text(time_of_day, 32),
            "bot_energy": round(float(bot_energy or 0.0), 1),
            "current_policy": cur_policy or "soft_echo",
        }
        status, picked, provider_id, fail_reason, elapsed_ms = await self._invoke_gate_decision(
            context=context,
            head="scar_scene_policy",
            port_question_spec=port_question_spec,
            astrbot_question=question,
            state=state,
            timeout_seconds=timeout_seconds,
            extractor=lambda raw: _extract_choice_value(raw, "scar_scene_policy", SCAR_SCENE_POLICY_CHOICES),
            debug_label="伤痕场景门控",
        )
        if status == "unavailable":
            return ScarGateDecision(
                policy=cur_policy,
                tightened=False,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_provider_unavailable",
            )
        if status == "failed":
            return ScarGateDecision(
                policy=cur_policy,
                tightened=False,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason=fail_reason or "decision_call_failed",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        if status != "ok" or picked is None:
            return ScarGateDecision(
                policy=cur_policy,
                tightened=False,
                confidence=None,
                engine=eff_engine,
                source="fallback",
                reason="decision_choice_unparseable",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        chosen, conf = picked
        if conf < float(min_confidence):
            return ScarGateDecision(
                policy=cur_policy,
                tightened=False,
                confidence=round(conf, 4),
                engine=eff_engine,
                source="fallback",
                reason="below_confidence_threshold",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        # Monotonic tightening only: never weaken an existing stricter mention_policy.
        cur_rank = _SCAR_POLICY_RANK.get(cur_policy, 0)
        chosen_rank = _SCAR_POLICY_RANK.get(chosen, 0)
        if chosen in {"tone_only", "avoid_unless_asked"} and chosen_rank > cur_rank:
            return ScarGateDecision(
                policy=chosen,
                tightened=True,
                confidence=round(conf, 4),
                engine=eff_engine,
                source="jev",
                reason=f"jev_tightened:{chosen}",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        return ScarGateDecision(
            policy=cur_policy,
            tightened=False,
            confidence=round(conf, 4),
            engine=eff_engine,
            source="jev",
            reason=f"jev_kept:{chosen}",
            provider_id=provider_id,
            elapsed_ms=elapsed_ms,
        )

    async def judge_summary_narrative_frame(
        self,
        *,
        context: Any,
        engine: str,
        summary: str,
        transcript_excerpt: str,
        canonical_summary: str = "",
        summary_epistemic_stance: str = "",
        timeout_seconds: float = DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS,
        min_confidence: float = 0.65,
    ) -> NarrativeFrameDecision:
        """Independently check whether a generated summary stays diegetic vs breaks the fourth wall.

        Powered solely by AstrBot's fast Decision provider (Laya JEV /
        ``gemini-decision-1``) with zero hardcoded keyword lists and zero paid
        LLM fallback. Comparing ``summary`` against ``transcript_excerpt``
        ensures legitimate user-initiated meta discussions
        (``user_discussed_meta``) are never falsely flagged.
        """
        eff_engine = normalize_write_gate_engine(engine)
        cleaned_summary = clean_text(summary, 4000)
        cleaned_transcript = str(transcript_excerpt or "").strip()
        norm_stance = (
            clean_text(summary_epistemic_stance, 40)
            .lower()
            .replace("-", "_")
            .replace(" ", "_")
        )
        if not cleaned_summary or not cleaned_transcript:
            return NarrativeFrameDecision(
                frame="diegetic",
                needs_repair=False,
                confidence=None,
                engine=eff_engine,
                source="rules_only" if eff_engine == "rules_only" else "fallback",
                reason="empty_input",
            )

        def _fallback_or_self_stance(
            *,
            default_source: str,
            default_reason: str,
            confidence: float | None = None,
            provider_id: str = "",
            elapsed_ms: int = 0,
        ) -> NarrativeFrameDecision:
            if norm_stance in _SELF_REPORTED_META_STANCES:
                return NarrativeFrameDecision(
                    frame="meta_ooc",
                    needs_repair=True,
                    confidence=1.0,
                    engine=eff_engine,
                    source="self_stance",
                    reason=f"self_reported_stance:{norm_stance}",
                    provider_id=provider_id,
                    elapsed_ms=elapsed_ms,
                )
            return NarrativeFrameDecision(
                frame="diegetic",
                needs_repair=False,
                confidence=confidence,
                engine=eff_engine,
                source=default_source,
                reason=default_reason,
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )

        if eff_engine == "rules_only":
            return _fallback_or_self_stance(
                default_source="rules_only",
                default_reason="rules_only_mode",
            )
        if self._is_circuit_open():
            return _fallback_or_self_stance(
                default_source="fallback",
                default_reason="decision_circuit_open",
            )
        instructions = (
            "对比原始对话记录与生成的长期记忆摘要，判断摘要是否保持了与对话原文一致的亲历者第一人称生活回忆视角，"
            "还是在原文只是正常日常陪伴相处时擅自切换成抽离的虚构设定点评视角。"
        )
        criteria_map = {
            "diegetic": "摘要站在亲历者第一人称视角如实记录彼此的日常相处与心意，或原文明确在玩即兴小剧场且摘要如实记述",
            "meta_ooc": "原文是正常的日常陪伴或生活交流，但摘要擅自用抽离的外部观察口吻把真实相处定性为虚构演绎、预设剧本或角色设定执行",
            "user_discussed_meta": "原始对话中对方本人明确主动聊起了系统机制、提示词设定或故事创作框架，摘要只是忠实记录了对方聊到的话题",
        }
        question = _build_choice_question(
            instructions,
            NARRATIVE_FRAME_CHOICES,
            criteria=criteria_map,
        )
        port_question_spec = {
            "type": "choice",
            "instructions": instructions,
            "criteria": dict(criteria_map),
        }
        state = compact_narrative_frame_state(
            transcript_excerpt=cleaned_transcript,
            summary=cleaned_summary,
            canonical_summary=canonical_summary,
            summary_epistemic_stance=summary_epistemic_stance,
        )
        status, picked, provider_id, fail_reason, elapsed_ms = await self._invoke_gate_decision(
            context=context,
            head="summary_narrative_frame",
            port_question_spec=port_question_spec,
            astrbot_question=question,
            state=state,
            timeout_seconds=timeout_seconds,
            extractor=lambda raw: _extract_choice_value(
                raw, "summary_narrative_frame", NARRATIVE_FRAME_CHOICES
            ),
            debug_label="摘要亲历视角",
        )
        if status == "unavailable":
            return _fallback_or_self_stance(
                default_source="fallback",
                default_reason="decision_provider_unavailable",
            )
        if status == "failed":
            return _fallback_or_self_stance(
                default_source="fallback",
                default_reason=fail_reason or "decision_call_failed",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        if status != "ok" or picked is None:
            return _fallback_or_self_stance(
                default_source="fallback",
                default_reason="decision_choice_unparseable",
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        chosen, conf = picked
        if conf < float(min_confidence):
            return _fallback_or_self_stance(
                default_source="fallback",
                default_reason="below_confidence_threshold",
                confidence=round(conf, 4),
                provider_id=provider_id,
                elapsed_ms=elapsed_ms,
            )
        return NarrativeFrameDecision(
            frame=chosen,
            needs_repair=(chosen == "meta_ooc"),
            confidence=round(conf, 4),
            engine=eff_engine,
            source="jev",
            reason=f"jev_classified:{chosen}",
            provider_id=provider_id,
            elapsed_ms=elapsed_ms,
        )


__all__ = [
    "DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS",
    "DEFAULT_ONLINE_WRITE_GATE_TIMEOUT_SECONDS",
    "DEFAULT_WRITE_GATE_ENGINE",
    "DEFAULT_WRITE_GATE_TIMEOUT_SECONDS",
    "MAX_WRITE_GATE_ASYNC_TIMEOUT_SECONDS",
    "MEMORY_REACTION_CHOICES",
    "MIN_WRITE_GATE_ASYNC_TIMEOUT_SECONDS",
    "MemoryWriteGates",
    "NARRATIVE_FRAME_CHOICES",
    "NarrativeFrameDecision",
    "ReactionGateDecision",
    "SCAR_SCENE_POLICY_CHOICES",
    "SUMMARY_NARRATIVE_FRAME_MAX_STATE_CHARS",
    "WRITE_GATE_ASYNC_TIMEOUT_ALIAS_KEY",
    "WRITE_GATE_ASYNC_TIMEOUT_KEY",
    "WRITE_GATE_ENGINES",
    "WRITE_GATE_LANE",
    "WRITE_GATE_LOGICAL_SOURCE",
    "ScarGateDecision",
    "WriteSalienceDecision",
    "compact_narrative_frame_state",
    "normalize_write_gate_async_timeout_seconds",
    "normalize_write_gate_engine",
    "resolve_write_gate_async_timeout_seconds",
]

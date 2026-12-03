"""Shared host turn-intent bundle contract and recall-gate evaluation.

Allows a host plugin (such as ``private_companion`` running a single-pass
Laya/JEV pre-reply classifier) to pass its already-evaluated turn semantics
(``memory_recall_need``, ``turn_tone``, ``turn_posture``) across the bridge so
Memory Companion can:

1. Honor ``memory_recall_need`` (``"none" | "light" | "deep"``) directly without
   issuing a duplicate JEV/Laya recall-gate HTTP request;
2. Use ``turn_tone`` and ``turn_posture`` authoritatively so sarcasm, playful
   teasing, and third-party quotes do not trigger keyword bag-of-words false
   positives in ``core/turn_signal.py``;
3. Fall back 100% transparently to standalone local rules / standalone recall
   gate whenever no authoritative bundle is supplied.

This module is pure Python with zero external plugin imports so it works both
standalone on ``main`` and as a drop-in hook for optional semantic recall gates.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .models import clean_text

VALID_MEMORY_RECALL_NEEDS = frozenset({"none", "light", "deep"})
VALID_BUNDLE_TURN_TONES = frozenset(
    {
        # Canonical host Laya pre-reply bundle values
        "warm",
        "neutral",
        "playful",
        "stressed",
        "upset",
        "distant",
        # Memory Companion native emotional_tone values (accepted cleanly)
        "vulnerable",
        "distressed",
        "nostalgic",
        "serious",
    }
)
VALID_BUNDLE_TURN_POSTURES = frozenset(
    {
        "casual",
        "playful",
        "serious",
        "distressed",
        "hostile",
    }
)
NON_AUTHORITATIVE_SOURCES = frozenset(
    {
        "fallback",
        "rules_only",
        "heuristic",
        "invalid",
        "none",
        "disabled",
        "degraded",
    }
)

_BUNDLE_CONTAINER_KEYS = (
    "laya_turn_bundle",
    "turn_intent_bundle",
    "private_companion_turn_bundle",
)
_BUNDLE_NESTED_KEYS = (
    "prepared",
    "extra",
    "extras",
    "context",
    "metadata",
)


@dataclass(frozen=True, slots=True)
class SharedTurnIntentBundle:
    """Validated, authoritative turn-intent semantics shared by a host caller."""

    memory_recall_need: str = ""
    turn_tone: str = ""
    turn_posture: str = ""
    source: str = "laya_bundle"
    authoritative: bool = True

    @property
    def has_recall_decision(self) -> bool:
        return self.authoritative and self.memory_recall_need in VALID_MEMORY_RECALL_NEEDS

    @property
    def has_tone_or_posture(self) -> bool:
        return self.authoritative and bool(self.turn_tone or self.turn_posture)

    @property
    def needs_recall(self) -> bool | None:
        if not self.has_recall_decision:
            return None
        return self.memory_recall_need != "none"

    @property
    def top_k_multiplier(self) -> float:
        if self.memory_recall_need == "none":
            return 0.0
        if self.memory_recall_need == "light":
            return 0.75
        if self.memory_recall_need == "deep":
            return 1.35
        return 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_recall_need": self.memory_recall_need,
            "turn_tone": self.turn_tone,
            "turn_posture": self.turn_posture,
            "source": self.source,
            "authoritative": self.authoritative,
        }


@dataclass(slots=True)
class RecallBundleEvaluation:
    """Normalized outcome of evaluating a shared turn-intent bundle."""

    handled: bool
    allow: bool
    recall_need: str = ""
    source: str = ""
    reason: str = ""
    skip_model_call: bool = False
    top_k_multiplier: float = 1.0
    bundle: SharedTurnIntentBundle | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "handled": self.handled,
            "allow": self.allow,
            "recall_need": self.recall_need,
            "source": self.source,
            "reason": self.reason,
            "skip_model_call": self.skip_model_call,
            "top_k_multiplier": self.top_k_multiplier,
            "bundle": self.bundle.to_dict() if self.bundle is not None else None,
        }


def _read_field(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    value = getattr(obj, key, None)
    if value is not None:
        return value
    getter = getattr(obj, "get_extra", None)
    if callable(getter):
        try:
            extra_val = getter(key)
            if extra_val is not None:
                return extra_val
        except TypeError:
            try:
                extra_val = getter(key, None)
                if extra_val is not None:
                    return extra_val
            except Exception:
                return None
        except Exception:
            return None
    return None


def _unwrap_bundle_candidate(raw: Any, *, _depth: int = 0) -> Any:
    if raw is None or _depth > 3:
        return None
    if isinstance(raw, SharedTurnIntentBundle):
        return raw
    if isinstance(raw, (str, bytes, int, float, bool, list, tuple, set)):
        return None
    for key in _BUNDLE_CONTAINER_KEYS:
        nested = _read_field(raw, key)
        if nested is not None and nested is not raw:
            found = _unwrap_bundle_candidate(nested, _depth=_depth + 1)
            if found is not None:
                return found
    has_direct = any(
        _read_field(raw, field) is not None
        for field in ("memory_recall_need", "turn_tone", "turn_posture")
    )
    if has_direct:
        return raw
    for container_key in _BUNDLE_NESTED_KEYS:
        container = _read_field(raw, container_key)
        if container is None or container is raw:
            continue
        if isinstance(container, (str, bytes, int, float, bool, list, tuple, set)):
            continue
        for key in _BUNDLE_CONTAINER_KEYS:
            nested = _read_field(container, key)
            if nested is not None and nested is not raw:
                found = _unwrap_bundle_candidate(nested, _depth=_depth + 1)
                if found is not None:
                    return found
    return None


def normalize_laya_turn_bundle(bundle: Any) -> SharedTurnIntentBundle | None:
    """Validate and normalize an optional shared ``laya_turn_bundle``.

    Returns ``None`` when the input is absent, malformed, explicitly marked
    non-authoritative (e.g. ``source="fallback"`` or ``source="rules_only"``),
    or carries no valid semantic head.
    """
    if bundle is None:
        return None
    if isinstance(bundle, SharedTurnIntentBundle):
        if not bundle.authoritative:
            return None
        if not bundle.has_recall_decision and not bundle.has_tone_or_posture:
            return None
        return bundle

    candidate = _unwrap_bundle_candidate(bundle)
    if candidate is None:
        return None
    if isinstance(candidate, SharedTurnIntentBundle):
        return normalize_laya_turn_bundle(candidate)

    authoritative_flag = _read_field(candidate, "authoritative")
    if authoritative_flag is False:
        return None

    raw_source = _read_field(candidate, "source")
    source = clean_text(raw_source, 40).lower() if isinstance(raw_source, str) else ""
    if source in NON_AUTHORITATIVE_SOURCES:
        return None
    resolved_source = source or "laya_bundle"

    raw_recall = _read_field(candidate, "memory_recall_need")
    recall_need = (
        clean_text(raw_recall, 24).lower() if isinstance(raw_recall, str) else ""
    )
    if recall_need not in VALID_MEMORY_RECALL_NEEDS:
        recall_need = ""

    raw_tone = _read_field(candidate, "turn_tone")
    turn_tone = clean_text(raw_tone, 24).lower() if isinstance(raw_tone, str) else ""
    if turn_tone not in VALID_BUNDLE_TURN_TONES:
        turn_tone = ""

    raw_posture = _read_field(candidate, "turn_posture")
    turn_posture = (
        clean_text(raw_posture, 24).lower() if isinstance(raw_posture, str) else ""
    )
    if turn_posture not in VALID_BUNDLE_TURN_POSTURES:
        turn_posture = ""

    if not recall_need and not turn_tone and not turn_posture:
        return None

    return SharedTurnIntentBundle(
        memory_recall_need=recall_need,
        turn_tone=turn_tone,
        turn_posture=turn_posture,
        source=resolved_source,
        authoritative=True,
    )


def extract_laya_turn_bundle(*sources: Any) -> SharedTurnIntentBundle | None:
    """Return the first valid shared turn-intent bundle across candidate sources."""
    for source in sources:
        if source is None:
            continue
        normalized = normalize_laya_turn_bundle(source)
        if normalized is not None:
            return normalized
    return None


def map_bundle_tone_and_intimacy(
    bundle: SharedTurnIntentBundle,
) -> tuple[str, float]:
    """Map authoritative bundle ``turn_tone``/``turn_posture`` to turn-signal tone & intimacy.

    Avoids bag-of-words leakage from third-party quotes or ironic wording by
    deriving both ``emotional_tone`` and ``intimacy_level`` purely from the
    contextual bundle labels.
    """
    tone = bundle.turn_tone
    posture = bundle.turn_posture

    if tone == "warm":
        if posture == "hostile":
            return "neutral", 0.1
        return "warm", 0.48 if posture == "distressed" else 0.45
    if tone == "playful":
        if posture == "hostile":
            return "distressed", 0.05
        return "playful", 0.25 if posture in ("", "playful", "casual") else 0.15
    if tone == "stressed":
        if posture == "hostile":
            return "distressed", 0.15
        return "vulnerable", 0.4
    if tone == "upset":
        if posture == "hostile":
            return "distressed", 0.15
        return "vulnerable", 0.45
    if tone == "distant":
        return ("serious" if posture == "serious" else "neutral"), 0.0
    if tone == "vulnerable":
        return "vulnerable", 0.45
    if tone == "distressed":
        return "distressed", 0.2
    if tone == "nostalgic":
        return "nostalgic", 0.4
    if tone == "serious":
        return "serious", 0.1
    if tone == "neutral":
        if posture == "distressed":
            return "vulnerable", 0.35
        if posture == "serious":
            return "serious", 0.1
        if posture == "hostile":
            return "distressed", 0.0
        if posture == "playful":
            return "playful", 0.15
        return "neutral", 0.0

    # Tone omitted: derive safely from posture alone.
    if posture == "playful":
        return "playful", 0.2
    if posture == "serious":
        return "serious", 0.1
    if posture == "distressed":
        return "vulnerable", 0.4
    if posture == "hostile":
        return "distressed", 0.0
    return "neutral", 0.0


def evaluate_shared_recall_bundle(
    *,
    laya_turn_bundle: Any = None,
    turn_intent_bundle: Any = None,
    sources: tuple[Any, ...] = (),
) -> RecallBundleEvaluation:
    """Evaluate a shared host bundle for recall gating without calling any model.

    Drop-in helper for both ``core/service.py`` and optional semantic recall
    gates (such as ``core/recall_gate.py``): when ``handled=True``, callers MUST
    honor ``allow`` / ``recall_need`` directly and skip any duplicate JEV/Laya
    HTTP call.
    """
    bundle = extract_laya_turn_bundle(laya_turn_bundle, turn_intent_bundle, *sources)
    if bundle is None or not bundle.has_recall_decision:
        return RecallBundleEvaluation(
            handled=False,
            allow=True,
            recall_need="",
            source="",
            reason="no_shared_bundle",
            skip_model_call=False,
            top_k_multiplier=1.0,
            bundle=bundle,
        )
    need = bundle.memory_recall_need
    return RecallBundleEvaluation(
        handled=True,
        allow=need != "none",
        recall_need=need,
        source=bundle.source,
        reason=f"laya_bundle:memory_recall_need={need}",
        skip_model_call=True,
        top_k_multiplier=bundle.top_k_multiplier,
        bundle=bundle,
    )


async def evaluate_recall_gate_with_bundle(
    *,
    laya_turn_bundle: Any = None,
    turn_intent_bundle: Any = None,
    sources: tuple[Any, ...] = (),
    fallback_gate: Callable[[], Awaitable[Any]] | Callable[[], Any] | None = None,
) -> RecallBundleEvaluation:
    """Honor an authoritative shared bundle first; call ``fallback_gate`` only when absent."""
    evaluation = evaluate_shared_recall_bundle(
        laya_turn_bundle=laya_turn_bundle,
        turn_intent_bundle=turn_intent_bundle,
        sources=sources,
    )
    if evaluation.handled:
        return evaluation
    if not callable(fallback_gate):
        return evaluation
    raw = fallback_gate()
    if inspect.isawaitable(raw):
        raw = await raw
    if isinstance(raw, RecallBundleEvaluation):
        return raw
    if isinstance(raw, bool):
        return RecallBundleEvaluation(
            handled=True,
            allow=raw,
            recall_need="light" if raw else "none",
            source="standalone_gate",
            reason="standalone_gate_allow" if raw else "standalone_gate_skip",
            skip_model_call=False,
            top_k_multiplier=1.0 if raw else 0.0,
            bundle=evaluation.bundle,
        )
    if raw is not None and hasattr(raw, "allow"):
        allow = bool(getattr(raw, "allow", True))
        src = clean_text(getattr(raw, "source", ""), 40) or "standalone_gate"
        reason = clean_text(getattr(raw, "reason", ""), 120) or (
            "standalone_gate_allow" if allow else "standalone_gate_skip"
        )
        return RecallBundleEvaluation(
            handled=True,
            allow=allow,
            recall_need="light" if allow else "none",
            source=src,
            reason=reason,
            skip_model_call=False,
            top_k_multiplier=1.0 if allow else 0.0,
            bundle=evaluation.bundle,
        )
    return evaluation


__all__ = [
    "NON_AUTHORITATIVE_SOURCES",
    "RecallBundleEvaluation",
    "SharedTurnIntentBundle",
    "VALID_BUNDLE_TURN_POSTURES",
    "VALID_BUNDLE_TURN_TONES",
    "VALID_MEMORY_RECALL_NEEDS",
    "evaluate_recall_gate_with_bundle",
    "evaluate_shared_recall_bundle",
    "extract_laya_turn_bundle",
    "map_bundle_tone_and_intimacy",
    "normalize_laya_turn_bundle",
]

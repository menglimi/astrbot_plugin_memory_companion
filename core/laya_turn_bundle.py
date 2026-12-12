"""Unified shared host turn-intent bundle contract (Single Source of Truth).

Consolidates Laya turn-bundle validation, tone/intimacy mapping, and recall-gate
compatibility across ``core/turn_signal.py`` (#196), ``core/recall_gate.py``
(#197), ``core/service.py``, ``core/bridge.py``, and ``core/companion_linkage.py``.

Key guarantees:
  - Strictly rejects non-authoritative sources (``"rules_only"``, ``"fallback"``,
    ``"heuristic"``, ``"degraded"``, ``is_laya_bundle=False``, ``authoritative=False``)
    and verifies ``evaluated_heads`` / ``has_head("memory_recall_need")``.
  - Preserves ``stressed``, ``upset``, and ``distant`` tones verbatim so #196's
    three atmosphere hints in ``core/injection.py`` stay 100% active.
  - Respects #197's ``recall_gate.mode == "off"`` and explicit recall question
    bypass, natively consumes ``RecallGateDecision.needs_recall`` /
    ``.recall_depth``, and never passes ``SessionContext`` as ``text``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import inspect
import re
from typing import Any

from .models import clean_text
from .time_intent import (
    TEMPORAL_RECALL_SCOPE_CHOICES,
    VALID_TEMPORAL_RECALL_SCOPES,
)

VALID_MEMORY_RECALL_NEEDS = frozenset({"none", "light", "deep"})
VALID_BUNDLE_TURN_TONES = frozenset(
    {
        "warm",
        "neutral",
        "playful",
        "stressed",
        "upset",
        "distant",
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
        "practical",
        "task",
        "tool_request",
        "followup",
        "correction",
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

TONE_DEFAULT_INTIMACY: dict[str, float] = {
    "vulnerable": 0.65,
    "warm": 0.55,
    "nostalgic": 0.45,
    "playful": 0.35,
    "distressed": 0.3,
    "upset": 0.3,
    "stressed": 0.25,
    "serious": 0.15,
    "distant": 0.0,
    "neutral": 0.0,
}

_BUNDLE_CONTAINER_KEYS = (
    "_companion_v2_laya_turn_bundle",
    "laya_turn_bundle",
    "private_companion_laya_turn_bundle",
    "private_companion_turn_intent_bundle",
    "private_companion_turn_bundle",
    "turn_intent_bundle",
)
_BUNDLE_NESTED_KEYS = (
    "_companion_v2_core_reply_context",
    "prepared",
    "extra",
    "extras",
    "context",
    "metadata",
)

# Pure structural explicit recall anchors (ISO/numeric dates or explicit memory IDs;
# zero hardcoded Chinese NLP semantic keyword lists — semantic recall intent is owned
# by Laya/JEV memory_recall_need and explicit tool invocations).
# lexicon-guard: allow(A_CALENDAR, reason="Pure numeric date format anchor")
_STRUCTURAL_EXPLICIT_DATE_RE = re.compile(
    r"(?:20\d{2}[-/年]\d{1,2}(?:[-/月]\d{1,2}[日号]?)?|\b\d{1,2}月\d{1,2}[日号]|\b#?mem_[a-z0-9_-]{4,})",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SharedTurnIntentBundle:
    """Validated, authoritative turn-intent semantics shared by a host caller."""

    memory_recall_need: str = ""
    turn_tone: str = ""
    turn_posture: str = ""
    intimacy_level: float | None = None
    temporal_recall_scope: str = "none"
    temporal_scope_evaluated: bool = False
    temporal_focus_query: str = ""
    context_dependent: bool | None = None
    standalone_request: bool | None = None
    source: str = "laya_bundle"
    authoritative: bool = True

    @property
    def is_laya_bundle(self) -> bool:
        return self.authoritative and self.source == "laya_bundle"

    @property
    def has_recall_decision(self) -> bool:
        return self.authoritative and self.memory_recall_need in VALID_MEMORY_RECALL_NEEDS

    @property
    def has_tone_or_posture(self) -> bool:
        return self.authoritative and bool(self.turn_tone or self.turn_posture)

    @property
    def has_temporal_scope(self) -> bool:
        return (
            self.authoritative
            and self.temporal_scope_evaluated
            and self.temporal_recall_scope in VALID_TEMPORAL_RECALL_SCOPES
        )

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
            return 0.6
        if self.memory_recall_need == "deep":
            return 1.25
        return 1.0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "memory_recall_need": self.memory_recall_need,
            "turn_tone": self.turn_tone,
            "turn_posture": self.turn_posture,
            "source": self.source,
            "authoritative": self.authoritative,
            "is_laya_bundle": self.is_laya_bundle,
        }
        if self.intimacy_level is not None:
            payload["intimacy_level"] = self.intimacy_level
        if self.has_temporal_scope:
            payload["temporal_recall_scope"] = self.temporal_recall_scope
            payload["temporal_scope_evaluated"] = True
            if self.temporal_focus_query:
                payload["temporal_focus_query"] = self.temporal_focus_query
        return payload


@dataclass(slots=True)
class RecallBundleEvaluation:
    """Normalized outcome of evaluating a shared turn-intent bundle or recall gate."""

    handled: bool
    allow: bool
    recall_need: str = ""
    source: str = ""
    reason: str = ""
    skip_model_call: bool = False
    top_k_multiplier: float = 1.0
    bundle: SharedTurnIntentBundle | None = None

    @property
    def needs_recall(self) -> bool:
        return bool(self.allow)

    @property
    def recall_depth(self) -> str:
        if not self.allow:
            return "none"
        if self.recall_need in {"light", "deep", "normal"}:
            return self.recall_need
        return "normal"

    def to_dict(self) -> dict[str, Any]:
        return {
            "handled": self.handled,
            "allow": self.allow,
            "needs_recall": self.allow,
            "recall_need": self.recall_need,
            "recall_depth": self.recall_depth,
            "source": self.source,
            "reason": self.reason,
            "skip_model_call": self.skip_model_call,
            "top_k_multiplier": self.top_k_multiplier,
            "bundle": self.bundle.to_dict() if self.bundle is not None else None,
        }


def _read_field(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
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
                pass
        except Exception:
            pass
    value = getattr(obj, key, None)
    if value is not None:
        return value
    return None


def _iter_bundle_candidates(
    raw: Any,
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
):
    if raw is None or _depth > 4:
        return
    if isinstance(raw, (str, bytes, int, float, bool, list, tuple, set)):
        return
    if _seen is None:
        _seen = set()
    obj_id = id(raw)
    if obj_id in _seen:
        return
    _seen.add(obj_id)
    if isinstance(raw, SharedTurnIntentBundle):
        yield raw
        return
    for key in _BUNDLE_CONTAINER_KEYS:
        nested = _read_field(raw, key)
        if nested is not None and nested is not raw:
            yield from _iter_bundle_candidates(nested, _depth=_depth + 1, _seen=_seen)
    has_direct = any(
        _read_field(raw, field) is not None
        for field in (
            "memory_recall_need",
            "turn_tone",
            "emotional_tone",
            "turn_posture",
            "temporal_recall_scope",
        )
    )
    if has_direct:
        yield raw
    for container_key in _BUNDLE_NESTED_KEYS:
        container = _read_field(raw, container_key)
        if container is None or container is raw:
            continue
        if isinstance(container, (str, bytes, int, float, bool, list, tuple, set)):
            continue
        yield from _iter_bundle_candidates(container, _depth=_depth + 1, _seen=_seen)


def _normalize_single_candidate(
    candidate: Any,
    *,
    require_explicit_source: bool = False,
) -> SharedTurnIntentBundle | None:
    if isinstance(candidate, SharedTurnIntentBundle):
        if not candidate.authoritative or candidate.source != "laya_bundle":
            return None
        if (
            not candidate.has_recall_decision
            and not candidate.has_tone_or_posture
            and not candidate.has_temporal_scope
        ):
            return None
        return candidate
    if not is_authoritative_laya_bundle(
        candidate, require_explicit_source=require_explicit_source
    ):
        return None

    raw_recall = _read_field(candidate, "memory_recall_need")
    recall_need = clean_text(raw_recall, 24).lower() if isinstance(raw_recall, str) else ""
    if recall_need not in VALID_MEMORY_RECALL_NEEDS:
        recall_need = ""
    if recall_need and not _head_is_evaluated(candidate, "memory_recall_need"):
        recall_need = ""

    raw_tone = _read_field(candidate, "turn_tone")
    if not (isinstance(raw_tone, str) and raw_tone.strip()):
        raw_tone = _read_field(candidate, "emotional_tone")
    turn_tone = clean_text(raw_tone, 24).lower() if isinstance(raw_tone, str) else ""
    if turn_tone not in VALID_BUNDLE_TURN_TONES:
        turn_tone = ""

    raw_posture = _read_field(candidate, "turn_posture")
    turn_posture = clean_text(raw_posture, 32).lower() if isinstance(raw_posture, str) else ""
    if turn_posture not in VALID_BUNDLE_TURN_POSTURES:
        turn_posture = ""

    raw_temporal = _read_field(candidate, "temporal_recall_scope")
    temporal_scope = clean_text(raw_temporal, 32).lower() if isinstance(raw_temporal, str) else ""
    temporal_scope_evaluated = False
    if temporal_scope in VALID_TEMPORAL_RECALL_SCOPES and _head_is_evaluated(
        candidate, "temporal_recall_scope"
    ):
        temporal_scope_evaluated = True
    else:
        temporal_scope = "none"

    raw_focus = _read_field(candidate, "temporal_focus_query")
    if not (isinstance(raw_focus, str) and raw_focus.strip()):
        raw_focus = _read_field(candidate, "focus_query")
    temporal_focus_query = clean_text(raw_focus, 160) if isinstance(raw_focus, str) else ""

    if not recall_need and not turn_tone and not turn_posture and not temporal_scope_evaluated:
        return None

    raw_intimacy = _read_field(candidate, "intimacy_level")
    intimacy: float | None = None
    if raw_intimacy is not None and not isinstance(raw_intimacy, bool):
        try:
            intimacy = max(0.0, min(1.0, float(raw_intimacy)))
        except (TypeError, ValueError):
            intimacy = None

    raw_ctx_dep = _read_field(candidate, "context_dependent")
    raw_standalone = _read_field(candidate, "standalone_request")
    return SharedTurnIntentBundle(
        memory_recall_need=recall_need,
        turn_tone=turn_tone,
        turn_posture=turn_posture,
        intimacy_level=intimacy,
        temporal_recall_scope=temporal_scope,
        temporal_scope_evaluated=temporal_scope_evaluated,
        temporal_focus_query=temporal_focus_query,
        context_dependent=raw_ctx_dep if isinstance(raw_ctx_dep, bool) else None,
        standalone_request=raw_standalone if isinstance(raw_standalone, bool) else None,
        source="laya_bundle",
        authoritative=True,
    )


def is_authoritative_laya_bundle(
    bundle: Any,
    *,
    require_explicit_source: bool = False,
) -> bool:
    """Return True strictly when ``bundle`` is an authoritative Laya turn bundle.

    Always rejects ``source="rules_only"``, ``"fallback"``, ``"heuristic"``,
    ``"degraded"``, any non-empty source other than ``"laya_bundle"``,
    ``is_laya_bundle=False``, and ``authoritative=False``.
    """
    if bundle is None:
        return False
    if isinstance(bundle, SharedTurnIntentBundle):
        return bool(bundle.authoritative and bundle.source == "laya_bundle")
    if isinstance(bundle, Mapping):
        if bundle.get("is_laya_bundle") is False or bundle.get("authoritative") is False:
            return False
        raw_source = bundle.get("source")
        if raw_source is None:
            return not require_explicit_source
        if not isinstance(raw_source, str):
            return False
        norm = raw_source.strip().lower()
        if not norm:
            return not require_explicit_source
        return norm == "laya_bundle"

    is_laya_attr = getattr(bundle, "is_laya_bundle", None)
    if is_laya_attr is not None and not bool(is_laya_attr):
        return False
    if getattr(bundle, "authoritative", None) is False:
        return False
    raw_source = getattr(bundle, "source", None)
    if raw_source is not None:
        if not isinstance(raw_source, str):
            return False
        norm = raw_source.strip().lower()
        if norm:
            return norm == "laya_bundle"
    if require_explicit_source:
        return bool(is_laya_attr)
    return True


def _head_is_evaluated(candidate: Any, head_name: str) -> bool:
    if not isinstance(candidate, Mapping):
        has_head = getattr(candidate, "has_head", None)
        if callable(has_head):
            try:
                return bool(has_head(head_name))
            except Exception:
                return False
    raw_heads = (
        candidate.get("evaluated_heads")
        if isinstance(candidate, Mapping)
        else getattr(candidate, "evaluated_heads", None)
    )
    if isinstance(raw_heads, (list, tuple, set, frozenset)) and raw_heads:
        return head_name in raw_heads
    return True


def extract_raw_laya_turn_bundle(
    *sources: Any,
    require_explicit_source: bool = False,
) -> Any:
    """Return the first raw authoritative bundle object across candidate sources.

    Skips non-authoritative stubs (such as ``source="fallback"`` or
    ``is_laya_bundle=False``) so a valid nested core bundle still wins while
    preserving exact object identity for downstream callers.
    """
    for source in sources:
        if source is None:
            continue
        for candidate in _iter_bundle_candidates(source):
            if (
                _normalize_single_candidate(
                    candidate, require_explicit_source=require_explicit_source
                )
                is not None
            ):
                return candidate
    return None


def normalize_laya_turn_bundle(
    bundle: Any,
    *,
    require_explicit_source: bool = False,
) -> SharedTurnIntentBundle | None:
    """Validate and normalize an optional shared ``laya_turn_bundle``."""
    if bundle is None:
        return None
    for candidate in _iter_bundle_candidates(bundle):
        normalized = _normalize_single_candidate(
            candidate, require_explicit_source=require_explicit_source
        )
        if normalized is not None:
            return normalized
    return None


def extract_laya_turn_bundle(
    *sources: Any,
    require_explicit_source: bool = False,
) -> SharedTurnIntentBundle | None:
    """Return the first valid shared turn-intent bundle across candidate sources."""
    for source in sources:
        if source is None:
            continue
        normalized = normalize_laya_turn_bundle(
            source, require_explicit_source=require_explicit_source
        )
        if normalized is not None:
            return normalized
    return None


def extract_temporal_recall_scope(
    *sources: Any,
    require_explicit_source: bool = False,
) -> tuple[str | None, SharedTurnIntentBundle | None]:
    """Extract Contract A ``temporal_recall_scope`` from authoritative host turn bundles."""
    for source in sources:
        if source is None:
            continue
        bundle = normalize_laya_turn_bundle(
            source, require_explicit_source=require_explicit_source
        )
        if bundle is not None and bundle.has_temporal_scope:
            return bundle.temporal_recall_scope, bundle
    return None, None


def map_bundle_tone_and_intimacy(
    bundle: SharedTurnIntentBundle,
) -> tuple[str, float]:
    """Map authoritative bundle ``turn_tone``/``turn_posture`` without flattening #196 tones.

    Explicitly preserves ``stressed``, ``upset``, and ``distant`` verbatim so
    ``core/injection.py`` emits its three dedicated atmosphere hints.
    """
    tone = bundle.turn_tone
    posture = bundle.turn_posture
    explicit_intimacy = bundle.intimacy_level

    if tone in {"stressed", "upset", "distant"}:
        if posture == "hostile" and tone != "distant":
            return "distressed", (explicit_intimacy if explicit_intimacy is not None else 0.15)
        return tone, (
            explicit_intimacy
            if explicit_intimacy is not None
            else TONE_DEFAULT_INTIMACY[tone]
        )

    if tone == "warm":
        if posture == "hostile":
            return "neutral", (explicit_intimacy if explicit_intimacy is not None else 0.1)
        return "warm", (explicit_intimacy if explicit_intimacy is not None else TONE_DEFAULT_INTIMACY["warm"])
    if tone == "playful":
        if posture == "hostile":
            return "distressed", (explicit_intimacy if explicit_intimacy is not None else 0.05)
        return "playful", (explicit_intimacy if explicit_intimacy is not None else TONE_DEFAULT_INTIMACY["playful"])
    if tone in {"vulnerable", "distressed", "nostalgic", "serious"}:
        return tone, (
            explicit_intimacy if explicit_intimacy is not None else TONE_DEFAULT_INTIMACY[tone]
        )
    if tone == "neutral":
        if posture == "distressed":
            return "vulnerable", (explicit_intimacy if explicit_intimacy is not None else 0.35)
        if posture == "serious":
            return "serious", (explicit_intimacy if explicit_intimacy is not None else 0.15)
        if posture == "hostile":
            return "distressed", (explicit_intimacy if explicit_intimacy is not None else 0.0)
        if posture == "playful":
            return "playful", (explicit_intimacy if explicit_intimacy is not None else 0.2)
        return "neutral", (explicit_intimacy if explicit_intimacy is not None else 0.0)

    if posture == "playful":
        return "playful", (explicit_intimacy if explicit_intimacy is not None else 0.2)
    if posture == "serious":
        return "serious", (explicit_intimacy if explicit_intimacy is not None else 0.15)
    if posture == "distressed":
        return "vulnerable", (explicit_intimacy if explicit_intimacy is not None else 0.4)
    if posture == "hostile":
        return "distressed", (explicit_intimacy if explicit_intimacy is not None else 0.0)
    return "neutral", (explicit_intimacy if explicit_intimacy is not None else 0.0)


def has_explicit_recall_cue(text: Any) -> bool:
    """Return True only for structural explicit date/memory-ID recall references (zero NLP wordlists)."""
    compact = re.sub(r"\s+", "", str(text or "")).strip()
    if not compact:
        return False
    return bool(_STRUCTURAL_EXPLICIT_DATE_RE.search(compact))


def _resolve_gate_mode(recall_gate_mode: str = "", config: Any = None) -> str:
    raw = str(recall_gate_mode or "").strip().lower()
    if raw:
        return raw
    if config is None:
        return ""
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            val = getter("recall_gate.mode", "")
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        except Exception:
            pass
    if isinstance(config, Mapping):
        rg = config.get("recall_gate")
        if isinstance(rg, Mapping):
            val = rg.get("mode")
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
    return ""


def evaluate_shared_recall_bundle(
    *,
    laya_turn_bundle: Any = None,
    turn_intent_bundle: Any = None,
    sources: tuple[Any, ...] = (),
    text: str = "",
    recall_gate_mode: str = "",
    config: Any = None,
    require_explicit_source: bool = False,
) -> RecallBundleEvaluation:
    """Evaluate a shared host bundle for recall gating without calling any model.

    Strictly honors ``recall_gate.mode == "off"`` and explicit recall question
    bypass so a misclassified ``memory_recall_need == "none"`` bundle can NEVER
    defeat user opt-out or explicit memory questions.
    """
    bundle = extract_laya_turn_bundle(
        laya_turn_bundle,
        turn_intent_bundle,
        *sources,
        require_explicit_source=require_explicit_source,
    )
    active_mode = _resolve_gate_mode(recall_gate_mode, config)
    if active_mode == "off":
        return RecallBundleEvaluation(
            handled=True,
            allow=True,
            recall_need="normal",
            source="recall_gate_off",
            reason="recall_gate_off",
            skip_model_call=True,
            top_k_multiplier=1.0,
            bundle=bundle,
        )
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
    if need == "none" and text and has_explicit_recall_cue(text):
        return RecallBundleEvaluation(
            handled=True,
            allow=True,
            recall_need="normal",
            source="explicit_recall_bypass",
            reason="explicit_recall_overrides_bundle",
            skip_model_call=True,
            top_k_multiplier=1.0,
            bundle=bundle,
        )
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


def _depth_to_multiplier(depth: str, allow: bool) -> float:
    if not allow or depth == "none":
        return 0.0
    if depth == "light":
        return 0.6
    if depth == "deep":
        return 1.25
    return 1.0


async def evaluate_recall_gate_with_bundle(
    *,
    laya_turn_bundle: Any = None,
    turn_intent_bundle: Any = None,
    sources: tuple[Any, ...] = (),
    text: str = "",
    recall_gate_mode: str = "",
    config: Any = None,
    fallback_gate: Callable[[], Awaitable[Any]] | Callable[[], Any] | None = None,
) -> RecallBundleEvaluation:
    """Honor an authoritative shared bundle first; delegate cleanly to #197 gate when absent.

    Natively recognizes ``RecallGateDecision.needs_recall`` / ``.recall_depth``
    (from #197 ``HybridRecallGate``) as well as legacy ``.allow`` verdicts.
    """
    evaluation = evaluate_shared_recall_bundle(
        laya_turn_bundle=laya_turn_bundle,
        turn_intent_bundle=turn_intent_bundle,
        sources=sources,
        text=text,
        recall_gate_mode=recall_gate_mode,
        config=config,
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
            recall_need="normal" if raw else "none",
            source="standalone_gate",
            reason="standalone_gate_allow" if raw else "standalone_gate_skip",
            skip_model_call=False,
            top_k_multiplier=1.0 if raw else 0.0,
            bundle=evaluation.bundle,
        )
    if raw is not None and hasattr(raw, "needs_recall"):
        allow = bool(getattr(raw, "needs_recall", True))
        depth = clean_text(getattr(raw, "recall_depth", ""), 24).lower()
        if not depth:
            depth = "normal" if allow else "none"
        src = clean_text(getattr(raw, "source", ""), 48) or "recall_gate"
        reason = clean_text(getattr(raw, "reason", ""), 120) or (
            "recall_gate_allow" if allow else "recall_gate_skip"
        )
        return RecallBundleEvaluation(
            handled=True,
            allow=allow,
            recall_need=depth if allow else "none",
            source=src,
            reason=reason,
            skip_model_call=False,
            top_k_multiplier=_depth_to_multiplier(depth, allow),
            bundle=evaluation.bundle,
        )
    if raw is not None and hasattr(raw, "allow"):
        allow = bool(getattr(raw, "allow", True))
        src = clean_text(getattr(raw, "source", ""), 48) or "standalone_gate"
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


async def invoke_hybrid_recall_gate_safely(
    gate: Any,
    *,
    text: str,
    event: Any = None,
    context: Any = None,
    scope: str = "private",
    explicit_recall: bool = False,
    recent_messages: list[str] | tuple[str, ...] | None = None,
    mode_override: str | None = None,
    timeout_override: float | None = None,
) -> Any:
    """Invoke #197 ``HybridRecallGate.evaluate(text, ...)`` with a guaranteed ``str`` text.

    Prevents the reflection bug that mistakenly passed a ``SessionContext``
    instance as the first positional ``text`` argument.
    """
    evaluate_fn = getattr(gate, "evaluate", None) if gate is not None else None
    if not callable(evaluate_fn):
        return None
    if not isinstance(text, str):
        raise TypeError("invoke_hybrid_recall_gate_safely requires 'text' to be a str, never SessionContext")
    kwargs: dict[str, Any] = {
        "event": event,
        "context": context,
        "scope": scope,
        "explicit_recall": explicit_recall,
        "recent_messages": recent_messages,
        "mode_override": mode_override,
        "timeout_override": timeout_override,
    }
    try:
        sig = inspect.signature(evaluate_fn)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not has_var_kw:
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    res = evaluate_fn(text, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


__all__ = [
    "NON_AUTHORITATIVE_SOURCES",
    "RecallBundleEvaluation",
    "SharedTurnIntentBundle",
    "TONE_DEFAULT_INTIMACY",
    "VALID_BUNDLE_TURN_POSTURES",
    "VALID_BUNDLE_TURN_TONES",
    "VALID_MEMORY_RECALL_NEEDS",
    "evaluate_recall_gate_with_bundle",
    "evaluate_shared_recall_bundle",
    "extract_laya_turn_bundle",
    "extract_raw_laya_turn_bundle",
    "has_explicit_recall_cue",
    "invoke_hybrid_recall_gate_safely",
    "is_authoritative_laya_bundle",
    "map_bundle_tone_and_intimacy",
    "normalize_laya_turn_bundle",
]

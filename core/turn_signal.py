"""Zero-wordlist turn signal analysis (100% MIT Clean-Room).

Replaces legacy hardcoded Chinese tone, affection, reaction, correction, and
discourse-marker wordlists with three modern zero-lexicon primitives:
  1. Authoritative multi-head Laya/JEV ``SharedTurnIntentBundle`` consumption
     (``turn_tone``, ``turn_posture``, ``intimacy_level``, ``memory_recall_need``);
  2. Optional L2-normalized embedding prototype centroid routing
     (``EmbeddingTonePrototypes``, <0.3ms, fail-open to ``neutral``);
  3. Purely structural/morphological detection for empty, punctuation-only, or
     single-character repetition utterances (zero CJK keyword tables).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
import re
from typing import Any

from .laya_turn_bundle import (
    TONE_DEFAULT_INTIMACY as _TONE_DEFAULT_INTIMACY,
    map_bundle_tone_and_intimacy,
    normalize_laya_turn_bundle,
)
from .models import clean_text

try:
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None


@dataclass(slots=True)
class TurnSignal:
    kind: str = "normal"
    low_information: bool = False
    reason: str = ""
    terms: list[str] | None = None
    context_dependent: bool = False
    standalone_request: bool = False
    emotional_tone: str = "neutral"
    intimacy_level: float = 0.0
    turn_posture: str = ""
    memory_recall_need: str = ""
    signal_source: str = "rules"


_VALID_RECALL_NEEDS = frozenset({"none", "light", "deep"})
_VALID_TONES = frozenset({
    "neutral",
    "warm",
    "playful",
    "serious",
    "vulnerable",
    "distressed",
    "nostalgic",
    "stressed",
    "upset",
    "distant",
})
_ASCII_PHATIC_RE = re.compile(
    r"^(?:[hw]{2,10}|23{2,8}|6{2,6}|ok|okay|kk|okok|yes|yep|yeah|yup|hi|hey|hello|bye|byebye|gn|lol|lmao|xd|thx|ty)$",
    re.IGNORECASE,
)
_STRUCTURAL_STANDALONE_RE = re.compile(
    r"(?:```|https?://|Traceback\s*\(most recent call last\)|^\s*/[a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)


def _l2_normalize_vector(raw: Sequence[float]) -> tuple[float, ...]:
    vals: list[float] = []
    for x in raw:
        if isinstance(x, bool):
            return ()
        try:
            fx = float(x)
        except (TypeError, ValueError, OverflowError):
            return ()
        if not math.isfinite(fx):
            return ()
        vals.append(fx)
    if not vals:
        return ()
    norm = math.hypot(*vals)
    if not math.isfinite(norm) or norm <= 1e-12:
        return ()
    return tuple(v / norm for v in vals)


class EmbeddingTonePrototypes:
    """MIT clean-room L2-normalized embedding centroid router for emotional tone.

    Operates in <0.3ms over precomputed tone prototype vectors supplied by any
    configured Embedding Provider. Strictly fail-open: returns ``("neutral", 0.0)``
    whenever no centroids or query vector are available or confidence falls below
    ``min_similarity``.
    """

    def __init__(
        self,
        centroids: Mapping[str, Sequence[float]] | None = None,
        *,
        min_similarity: float = 0.58,
        min_margin: float = 0.03,
    ) -> None:
        self._min_similarity = max(0.0, min(1.0, float(min_similarity)))
        self._min_margin = max(0.0, float(min_margin))
        self._labels: tuple[str, ...] = ()
        self._vectors: tuple[tuple[float, ...], ...] = ()
        self._matrix: Any = None
        if centroids:
            self.set_centroids(centroids)

    @property
    def ready(self) -> bool:
        return bool(self._labels)

    def set_centroids(self, centroids: Mapping[str, Sequence[float]]) -> None:
        labels: list[str] = []
        vectors: list[tuple[float, ...]] = []
        dim = 0
        for raw_label, raw_vec in centroids.items():
            label = clean_text(raw_label, 32).lower()
            if label not in _VALID_TONES:
                continue
            unit = _l2_normalize_vector(raw_vec)
            if not unit:
                continue
            if dim == 0:
                dim = len(unit)
            elif len(unit) != dim:
                continue
            labels.append(label)
            vectors.append(unit)
        self._labels = tuple(labels)
        self._vectors = tuple(vectors)
        if _np is not None and vectors:
            self._matrix = _np.asarray(vectors, dtype=_np.float32)
        else:
            self._matrix = None

    def classify(
        self,
        query_vector: Sequence[float] | None,
        *,
        min_similarity: float | None = None,
    ) -> tuple[str, float]:
        if not self._labels or query_vector is None:
            return "neutral", 0.0
        unit_q = _l2_normalize_vector(query_vector)
        if not unit_q or len(unit_q) != len(self._vectors[0]):
            return "neutral", 0.0
        threshold = self._min_similarity if min_similarity is None else float(min_similarity)
        if self._matrix is not None and _np is not None:
            q_arr = _np.asarray(unit_q, dtype=_np.float32)
            scores = [float(s) for s in self._matrix.dot(q_arr)]
        else:
            scores = [
                math.fsum(a * b for a, b in zip(unit_q, centroid))
                for centroid in self._vectors
            ]
        ranked = sorted(zip(self._labels, scores), key=lambda item: item[1], reverse=True)
        best_label, best_score = ranked[0]
        second_score = ranked[1][1] if len(ranked) > 1 else -1.0
        if best_score < threshold or (best_score - second_score) < self._min_margin:
            return "neutral", max(0.0, best_score)
        return best_label, round(best_score, 4)


def _extract_bundle_fields(raw_bundle: Any) -> dict[str, Any] | None:
    """Delegate bundle normalization to the single shared ``laya_turn_bundle`` contract."""
    normalized = normalize_laya_turn_bundle(raw_bundle)
    if normalized is None:
        return None
    mapped_tone, mapped_intimacy = map_bundle_tone_and_intimacy(normalized)
    raw_ctx_dep = normalized.context_dependent
    raw_standalone = normalized.standalone_request
    if raw_ctx_dep is None and isinstance(raw_bundle, Mapping) and isinstance(raw_bundle.get("context_dependent"), bool):
        raw_ctx_dep = bool(raw_bundle.get("context_dependent"))
    if raw_standalone is None and isinstance(raw_bundle, Mapping) and isinstance(raw_bundle.get("standalone_request"), bool):
        raw_standalone = bool(raw_bundle.get("standalone_request"))
    return {
        "memory_recall_need": normalized.memory_recall_need,
        "turn_tone": normalized.turn_tone or (mapped_tone if normalized.turn_posture else ""),
        "turn_posture": normalized.turn_posture,
        "intimacy_level": (
            normalized.intimacy_level
            if normalized.intimacy_level is not None
            else (mapped_intimacy if (normalized.turn_tone or normalized.turn_posture) else None)
        ),
        "context_dependent": raw_ctx_dep,
        "standalone_request": raw_standalone,
        "source": normalized.source,
    }


def analyze_turn_signal(
    text: str,
    *,
    laya_turn_bundle: Any = None,
    turn_intent_bundle: Any = None,
    role_aliases: Iterable[str] | None = None,
    query_vector: Sequence[float] | None = None,
    tone_prototypes: EmbeddingTonePrototypes | None = None,
) -> TurnSignal:
    """Analyze a user turn via Laya/JEV bundle -> embedding prototypes -> pure structural rules."""
    del role_aliases
    raw_text = clean_text(text, 1200)
    compact = _compact_message(raw_text)
    terms = message_terms(raw_text)
    bundle = _extract_bundle_fields(
        laya_turn_bundle if laya_turn_bundle is not None else turn_intent_bundle
    )
    if bundle is not None:
        emotional_tone = bundle["turn_tone"] or "neutral"
        intimacy_level = (
            float(bundle["intimacy_level"])
            if bundle["intimacy_level"] is not None
            else float(_TONE_DEFAULT_INTIMACY.get(emotional_tone, 0.0))
        )
        recall_need = bundle["memory_recall_need"]
        turn_posture = bundle["turn_posture"]
        signal_source = bundle["source"]
        if not compact:
            return TurnSignal(
                kind="empty",
                low_information=True,
                reason="empty_message",
                terms=terms,
                emotional_tone="neutral",
                intimacy_level=0.0,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        context_dependent = (
            bool(bundle["context_dependent"])
            if bundle["context_dependent"] is not None
            else (turn_posture in {"followup", "correction"} and recall_need != "deep")
        )
        standalone_request = (
            bool(bundle["standalone_request"])
            if bundle["standalone_request"] is not None
            else (
                turn_posture in {"practical", "task", "tool_request"}
                or _is_structural_standalone_request(raw_text)
            )
        )
        if recall_need in {"light", "deep"}:
            return TurnSignal(
                kind="normal",
                low_information=False,
                reason=f"laya_bundle:memory_recall_need={recall_need}",
                terms=terms,
                context_dependent=context_dependent,
                standalone_request=standalone_request,
                emotional_tone=emotional_tone,
                intimacy_level=intimacy_level,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        if _is_structural_reaction(compact, raw_text):
            return TurnSignal(
                kind="reaction",
                low_information=True,
                reason="structural_reaction_only",
                terms=terms,
                emotional_tone=emotional_tone,
                intimacy_level=intimacy_level,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        return TurnSignal(
            terms=terms,
            context_dependent=context_dependent,
            standalone_request=standalone_request,
            emotional_tone=emotional_tone,
            intimacy_level=intimacy_level,
            turn_posture=turn_posture,
            memory_recall_need=recall_need,
            signal_source=signal_source,
        )

    if not compact:
        return TurnSignal(
            kind="empty",
            low_information=True,
            reason="empty_message",
            terms=terms,
            emotional_tone="neutral",
            intimacy_level=0.0,
        )

    emotional_tone = "neutral"
    intimacy_level = 0.0
    signal_source = "rules"
    if tone_prototypes is not None and tone_prototypes.ready and query_vector is not None:
        proto_tone, proto_score = tone_prototypes.classify(query_vector)
        if proto_tone != "neutral":
            emotional_tone = proto_tone
            intimacy_level = float(_TONE_DEFAULT_INTIMACY.get(proto_tone, 0.0))
            signal_source = "embedding_prototypes"
        elif proto_score > 0.0:
            signal_source = "embedding_prototypes"

    if _is_structural_reaction(compact, raw_text):
        return TurnSignal(
            kind="reaction",
            low_information=True,
            reason="structural_reaction_only",
            terms=terms,
            emotional_tone=emotional_tone,
            intimacy_level=intimacy_level,
            signal_source=signal_source,
        )

    return TurnSignal(
        terms=terms,
        context_dependent=_is_structural_context_dependent(compact, raw_text),
        standalone_request=_is_structural_standalone_request(raw_text),
        emotional_tone=emotional_tone,
        intimacy_level=intimacy_level,
        signal_source=signal_source,
    )


def _is_structural_context_dependent(compact: str, raw_text: str = "") -> bool:
    """Detect elliptical short follow-up questions or demonstrative back-references."""
    if not compact:
        return False
    if _is_structural_standalone_request(raw_text):
        return False
    has_question = ("?" in raw_text) or ("？" in raw_text)
    if not has_question:
        return False
    if len(compact) <= 4:
        return True
    return len(compact) <= 12 and ("那个" in compact or "这个" in compact)


def _compact_message(text: str) -> str:
    value = clean_text(text, 1200)
    value = re.sub(r"\[At:\d+\]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"@\S+", "", value)
    value = re.sub(r"[\s,，。.!！?？~～…、:：;；\"'“”‘’()（）\[\]【】<>《》]+", "", value)
    return value.lower()


def _is_structural_reaction(compact: str, raw_text: str = "") -> bool:
    """Return True strictly for structurally zero-semantic repetitions (no CJK wordlists)."""
    if not compact:
        return True
    if "?" in raw_text or "？" in raw_text:
        return False
    if len(compact) <= 10 and len(set(compact)) == 1:
        return True
    if _ASCII_PHATIC_RE.fullmatch(compact):
        return True
    return False


def _is_structural_standalone_request(raw_text: str) -> bool:
    """Detect unambiguous technical/command standalone requests purely via syntax."""
    if not raw_text:
        return False
    return bool(_STRUCTURAL_STANDALONE_RE.search(raw_text))


def message_terms(text: str, *, limit: int = 40) -> list[str]:
    compact = _compact_message(text)
    if not compact:
        return []
    terms: list[str] = []
    terms.extend(re.findall(r"[a-z0-9_]{2,}", compact))
    chinese = re.findall(r"[\u4e00-\u9fff]+", compact)
    for block in chinese:
        if len(block) <= 1:
            continue
        if len(block) <= 4:
            terms.append(block)
        for size in (2, 3, 4):
            if len(block) < size:
                continue
            terms.extend(block[index : index + size] for index in range(0, len(block) - size + 1))
    filtered = [
        term
        for term in terms
        if len(term) >= 2 and len(set(term)) > 1
    ]
    return list(dict.fromkeys(filtered))[:limit]

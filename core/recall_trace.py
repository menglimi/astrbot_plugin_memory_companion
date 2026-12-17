from __future__ import annotations

"""Pure recall-trace helpers: zero-wordlist adaptive weighting, EVT small-talk gate, and waterfall.

All helpers are 100% clean-room statistical/vector primitives designed for negligible
(<0.2 ms) hot-path overhead with zero hardcoded natural-language wordlists, zero LLM
calls, and zero storage or I/O dependencies.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any


@dataclass(frozen=True, slots=True)
class IntentChannelWeights:
    bm25: float = 1.0
    vector: float = 1.0
    graph: float = 1.0
    time: float = 1.0

    def as_dict(self) -> dict[str, float]:
        return {
            "bm25": round(self.bm25, 3),
            "vector": round(self.vector, 3),
            "graph": round(self.graph, 3),
            "time": round(self.time, 3),
        }


@dataclass(frozen=True, slots=True)
class QueryIntentProfile:
    kind: str
    label_zh: str
    weights: IntentChannelWeights

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label_zh,
            "weights": self.weights.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class EvtGateDecision:
    """Zero-LLM statistical score-gap & Gumbel EVT small-talk gate decision."""

    allow: bool
    reason: str
    top_score: float
    evt_threshold: float
    p_value: float
    score_gap: float
    z_score: float
    null_mean: float
    null_std: float
    effective_n: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "allow": bool(self.allow),
            "reason": self.reason,
            "top_score": round(float(self.top_score), 4),
            "evt_threshold": round(float(self.evt_threshold), 4),
            "p_value": round(float(self.p_value), 4),
            "score_gap": round(float(self.score_gap), 4),
            "z_score": round(float(self.z_score), 4),
            "null_mean": round(float(self.null_mean), 4),
            "null_std": round(float(self.null_std), 4),
            "effective_n": int(self.effective_n),
        }


_INTENT_PROFILES: dict[str, QueryIntentProfile] = {
    "person_relation": QueryIntentProfile(
        kind="person_relation",
        label_zh="人物与关系（图谱加权）",
        weights=IntentChannelWeights(bm25=1.0, vector=1.0, graph=1.35, time=0.95),
    ),
    "time_event": QueryIntentProfile(
        kind="time_event",
        label_zh="时间与事件（时效加权）",
        weights=IntentChannelWeights(bm25=1.05, vector=1.0, graph=0.95, time=1.40),
    ),
    "conceptual": QueryIntentProfile(
        kind="conceptual",
        label_zh="概念与偏好（向量与词面加权）",
        weights=IntentChannelWeights(bm25=1.15, vector=1.30, graph=0.95, time=0.95),
    ),
    "balanced": QueryIntentProfile(
        kind="balanced",
        label_zh="综合均衡",
        weights=IntentChannelWeights(bm25=1.0, vector=1.0, graph=1.0, time=1.0),
    ),
}

_STRUCTURED_FOCUS_MAP: dict[str, str] = {
    "person": "person_relation",
    "people": "person_relation",
    "relationship": "person_relation",
    "person_relation": "person_relation",
    "social": "person_relation",
    "time": "time_event",
    "temporal": "time_event",
    "event": "time_event",
    "timeline": "time_event",
    "time_event": "time_event",
    "episodic": "time_event",
    "concept": "conceptual",
    "conceptual": "conceptual",
    "preference": "conceptual",
    "topic": "conceptual",
    "semantic": "conceptual",
    "balanced": "balanced",
}

_CORE_AGREEMENT_CHANNELS = frozenset({"bm25", "vector", "graph"})
_MIN_NULL_STD = 0.02
_MAD_TO_SIGMA = 1.4826


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float | None:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return None
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a_raw, b_raw in zip(vec_a, vec_b):
        try:
            a = float(a_raw)
            b = float(b_raw)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(a) and math.isfinite(b)):
            return None
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return None
    return dot / math.sqrt(norm_a * norm_b)


def _median(sorted_values: Sequence[float]) -> float:
    n = len(sorted_values)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2 == 1:
        return float(sorted_values[mid])
    return 0.5 * (float(sorted_values[mid - 1]) + float(sorted_values[mid]))


def _sorted_quantile(sorted_values: Sequence[float], p: float) -> float:
    n = len(sorted_values)
    if n == 0:
        return 0.0
    pos = max(0.0, min(float(n - 1), float(p) * (n - 1)))
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(sorted_values[lo]) * (1.0 - frac) + float(sorted_values[hi]) * frac


def _robust_location_scale(
    values: Sequence[float],
    *,
    min_std: float = _MIN_NULL_STD,
    excluded_top_count: int = 0,
) -> tuple[float, float]:
    """Compute robust (median, MAD-anchored sigma) resistant to outliers and right-truncation bias."""
    clean = sorted(float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)))
    if not clean:
        return 0.0, max(_MIN_NULL_STD, float(min_std))
    loc = _median(clean)
    if len(clean) == 1:
        return loc, max(_MIN_NULL_STD, float(min_std))
    abs_devs = sorted(abs(v - loc) for v in clean)
    mad_sigma = _MAD_TO_SIGMA * _median(abs_devs)
    mean = sum(clean) / len(clean)
    var = sum((v - mean) ** 2 for v in clean) / max(1, len(clean) - 1)
    sample_std = math.sqrt(max(0.0, var))
    if mad_sigma > 1e-6:
        scale = max(mad_sigma, min(sample_std, 1.35 * mad_sigma))
    else:
        scale = sample_std
    # When Top candidates were excluded from the background probe sample, correct
    # upper-tail censoring under H0 via the untruncated lower half (p50, p50 - p16).
    k_excl = max(0, int(excluded_top_count or 0))
    m = len(clean)
    if k_excl > 0 and m >= 12:
        total = m + k_excl
        p50 = min(0.65, 0.5 * total / m)
        p16 = min(0.45, 0.158655 * total / m)
        loc_corr = _sorted_quantile(clean, p50)
        sigma_lower = max(0.0, loc_corr - _sorted_quantile(clean, p16))
        loc = max(loc, loc_corr)
        scale = max(scale, sigma_lower)
    return loc, max(float(min_std), scale)


def _probe_cosine_similarities(
    query_embedding: Sequence[float] | None,
    probe_vectors: Any,
) -> list[float]:
    if query_embedding is None or probe_vectors is None:
        return []
    q_len = len(query_embedding)
    if q_len == 0 or len(probe_vectors) == 0:
        return []
    if hasattr(probe_vectors, "ndim") and getattr(probe_vectors, "ndim", 0) == 2:
        try:
            import numpy as np

            mat = np.asarray(probe_vectors, dtype=np.float32)
            if mat.ndim == 2 and mat.shape[1] == q_len and mat.shape[0] > 0:
                q = np.asarray(query_embedding, dtype=np.float32)
                q_norm = float(np.linalg.norm(q))
                if math.isfinite(q_norm) and q_norm > 0.0:
                    q_unit = q / q_norm
                    row_norms = np.linalg.norm(mat, axis=1)
                    valid = np.isfinite(row_norms) & (row_norms > 0.0)
                    if bool(np.any(valid)):
                        sims = (mat[valid] @ q_unit) / row_norms[valid]
                        return [float(s) for s in sims if math.isfinite(float(s))]
                return []
        except Exception:
            pass
    return [
        sim
        for probe in probe_vectors
        if (sim := _cosine_similarity(query_embedding, probe)) is not None
    ]


def estimate_null_distribution(
    *,
    query_embedding: Sequence[float] | None = None,
    probe_vectors: Any = None,
    background_scores: Sequence[float] | None = None,
    min_std: float = _MIN_NULL_STD,
    excluded_top_count: int = 0,
) -> tuple[float, float]:
    """Estimate null similarity (mean, std) from random/background probes or score bulk."""
    if query_embedding is not None and probe_vectors is not None and len(query_embedding) > 0 and len(probe_vectors) > 0:
        probe_sims = _probe_cosine_similarities(query_embedding, probe_vectors)
        if len(probe_sims) >= 4:
            return _robust_location_scale(
                probe_sims,
                min_std=min_std,
                excluded_top_count=excluded_top_count,
            )
    if background_scores:
        return _robust_location_scale(background_scores, min_std=min_std)
    return 0.0, max(_MIN_NULL_STD, float(min_std))


def gumbel_evt_threshold(
    null_mean: float,
    null_std: float,
    effective_n: int,
    *,
    alpha: float = 0.032,
    sample_size: int = 0,
) -> tuple[float, float, float]:
    """Compute Gumbel extreme-value threshold (tau_evt, a_n, b_n) for max of N draws.

    Uses standard Fisher-Tippett-Gnedenko normal-domain normalizing constants so
    unrelated small-talk queries are rejected at false-alarm rate ``alpha`` with
    zero LLM calls and zero wordlists. When ``sample_size > 0`` indicates the null
    parameters were empirically estimated from ``sample_size`` background draws,
    applies a finite-sample predictive tail inflation factor ``sqrt(1 + 4/m)``.
    """
    n = max(2, int(effective_n or 2))
    safe_alpha = max(1e-5, min(0.5, float(alpha)))
    safe_std = max(_MIN_NULL_STD, float(null_std))
    ln_n = math.log(float(n))
    b_n = math.sqrt(max(1e-9, 2.0 * ln_n))
    ln_ln_n = math.log(max(1.0001, ln_n)) if ln_n > 1.0 else 0.0
    a_n = b_n - (ln_ln_n + math.log(4.0 * math.pi)) / (2.0 * b_n)
    q_alpha = -math.log(-math.log(1.0 - safe_alpha))
    z_crit = a_n + q_alpha / b_n
    if sample_size > 0:
        z_crit *= math.sqrt(1.0 + 4.0 / max(2.0, float(sample_size)))
    tau_evt = float(null_mean) + safe_std * z_crit
    return tau_evt, a_n, b_n


def evaluate_evt_small_talk_gate(
    candidate_scores: Sequence[float],
    *,
    effective_n: int = 0,
    query_embedding: Sequence[float] | None = None,
    probe_vectors: Any = None,
    alpha: float = 0.032,
    min_confidence: float = 0.36,
    min_score_gap: float = 0.05,
    strong_lexical_evidence: bool = False,
    bypass_reason: str = "",
    corpus_size: int | None = None,
    min_corpus_size: int = 32,
    require_probes: bool = False,
    excluded_top_count: int = 0,
) -> EvtGateDecision:
    """Zero-LLM statistical score-gap + Gumbel EVT + embedding confidence gate.

    Rejects flat, low-confidence noise typical of small talk while preserving
    genuine semantic hits and bypassing cleanly when lexical/temporal/entity
    anchors already establish recall relevance.

    When ``require_probes=True`` (used by ``RetrievalEngine``) or when
    ``corpus_size < min_corpus_size`` (default 32), only the ``min_confidence``
    floor is enforced and ``score_gap_too_narrow`` is never falsely triggered
    against an unrepresentative candidate cluster.
    """
    clean_scores = sorted(
        (
            float(s)
            for s in (candidate_scores or ())
            if isinstance(s, (int, float)) and not isinstance(s, bool) and math.isfinite(float(s))
        ),
        reverse=True,
    )
    top_score = clean_scores[0] if clean_scores else 0.0
    eff_n = max(2, int(effective_n or len(clean_scores) or 2))

    if bypass_reason or strong_lexical_evidence:
        return EvtGateDecision(
            allow=True,
            reason=bypass_reason or "lexical_or_structured_anchor",
            top_score=top_score,
            evt_threshold=0.0,
            p_value=0.0,
            score_gap=top_score,
            z_score=0.0,
            null_mean=0.0,
            null_std=_MIN_NULL_STD,
            effective_n=eff_n,
        )

    if not clean_scores:
        return EvtGateDecision(
            allow=False,
            reason="evt_empty_scores",
            top_score=0.0,
            evt_threshold=min_confidence,
            p_value=1.0,
            score_gap=0.0,
            z_score=0.0,
            null_mean=0.0,
            null_std=_MIN_NULL_STD,
            effective_n=eff_n,
        )

    min_probe_count = 8 if require_probes else 4
    probe_count = len(probe_vectors) if probe_vectors is not None else 0
    has_probes = bool(
        query_embedding is not None
        and len(query_embedding) > 0
        and probe_count >= min_probe_count
    )
    corpus_too_small = (
        corpus_size is not None and int(corpus_size) < max(1, int(min_corpus_size))
    )
    if corpus_too_small or (require_probes and not has_probes) or (not has_probes and len(clean_scores) < 4):
        # Small-corpus or unready-probe safeguard: retain strictly the
        # min_confidence floor and never misclassify a familiar multi-hit
        # topic cluster as score_gap_too_narrow.
        allow = top_score >= float(min_confidence)
        return EvtGateDecision(
            allow=allow,
            reason="embedding_confidence_accepted" if allow else "embedding_confidence_below_floor",
            top_score=top_score,
            evt_threshold=float(min_confidence),
            p_value=0.0 if allow else 1.0,
            score_gap=top_score - float(min_confidence),
            z_score=0.0,
            null_mean=0.0,
            null_std=_MIN_NULL_STD,
            effective_n=eff_n,
        )

    bg_slice = clean_scores[1:] if len(clean_scores) >= 5 else clean_scores
    null_mean, null_std = estimate_null_distribution(
        query_embedding=query_embedding if has_probes else None,
        probe_vectors=probe_vectors if has_probes else None,
        background_scores=None if has_probes else bg_slice,
        excluded_top_count=excluded_top_count if has_probes else 0,
    )
    bg_sample_size = probe_count if has_probes else len(bg_slice)
    tau_evt, a_n, b_n = gumbel_evt_threshold(
        null_mean,
        null_std,
        eff_n,
        alpha=alpha,
        sample_size=bg_sample_size,
    )
    score_gap = top_score - null_mean
    z_score = score_gap / max(_MIN_NULL_STD, null_std)
    exponent = max(-60.0, min(60.0, -b_n * (z_score - a_n)))
    p_value = 1.0 - math.exp(-math.exp(exponent))

    if top_score < float(min_confidence):
        return EvtGateDecision(
            allow=False,
            reason="embedding_confidence_below_floor",
            top_score=top_score,
            evt_threshold=tau_evt,
            p_value=p_value,
            score_gap=score_gap,
            z_score=z_score,
            null_mean=null_mean,
            null_std=null_std,
            effective_n=eff_n,
        )
    high_conf_floor = max(float(min_confidence) + 0.22, 0.68)
    if top_score >= high_conf_floor:
        return EvtGateDecision(
            allow=True,
            reason="embedding_high_confidence",
            top_score=top_score,
            evt_threshold=tau_evt,
            p_value=p_value,
            score_gap=score_gap,
            z_score=z_score,
            null_mean=null_mean,
            null_std=null_std,
            effective_n=eff_n,
        )
    if score_gap < float(min_score_gap):
        return EvtGateDecision(
            allow=False,
            reason="score_gap_too_narrow",
            top_score=top_score,
            evt_threshold=tau_evt,
            p_value=p_value,
            score_gap=score_gap,
            z_score=z_score,
            null_mean=null_mean,
            null_std=null_std,
            effective_n=eff_n,
        )
    if top_score >= tau_evt:
        return EvtGateDecision(
            allow=True,
            reason="evt_signal_accepted",
            top_score=top_score,
            evt_threshold=tau_evt,
            p_value=p_value,
            score_gap=score_gap,
            z_score=z_score,
            null_mean=null_mean,
            null_std=null_std,
            effective_n=eff_n,
        )
    return EvtGateDecision(
        allow=False,
        reason="evt_small_talk_rejected",
        top_score=top_score,
        evt_threshold=tau_evt,
        p_value=p_value,
        score_gap=score_gap,
        z_score=z_score,
        null_mean=null_mean,
        null_std=null_std,
        effective_n=eff_n,
    )


def _select_intent_from_embedding_centroids(
    query_embedding: Sequence[float] | None,
    intent_centroids: Mapping[str, Sequence[float]] | None,
    *,
    min_similarity: float,
    min_margin: float,
) -> QueryIntentProfile | None:
    if not query_embedding or not isinstance(intent_centroids, Mapping):
        return None
    scored: list[tuple[float, str]] = []
    for intent_key, centroid in intent_centroids.items():
        profile_key = _STRUCTURED_FOCUS_MAP.get(str(intent_key or "").strip().lower(), "")
        if not profile_key or profile_key == "balanced" or profile_key not in _INTENT_PROFILES:
            continue
        sim = _cosine_similarity(query_embedding, centroid)
        if sim is not None:
            scored.append((sim, profile_key))
    if not scored:
        return None
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    top_sim, top_key = scored[0]
    runner_up_sim = scored[1][0] if len(scored) > 1 else 0.0
    if top_sim >= float(min_similarity) and (top_sim - runner_up_sim) >= float(min_margin):
        return _INTENT_PROFILES[top_key]
    return None


def _select_intent_from_channel_evidence(
    channel_evidence: Mapping[str, float] | None,
    *,
    gap_threshold: float,
) -> QueryIntentProfile | None:
    """Adapt channel weights from statistical score-gap evidence without any wordlists."""
    if not isinstance(channel_evidence, Mapping) or not channel_evidence:
        return None

    def _val(key: str) -> float:
        raw = channel_evidence.get(key, 0.0)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 0.0
        val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else 0.0

    graph_s = _val("graph")
    time_s = _val("time")
    vector_s = _val("vector")
    bm25_s = _val("bm25")
    gap = max(0.0, float(gap_threshold))

    if time_s >= 0.25 and (time_s - max(graph_s, vector_s, bm25_s)) >= gap:
        return _INTENT_PROFILES["time_event"]
    if graph_s >= 0.25 and (graph_s - max(vector_s, bm25_s)) >= gap:
        return _INTENT_PROFILES["person_relation"]
    if vector_s >= 0.35 and (vector_s - graph_s) >= gap:
        return _INTENT_PROFILES["conceptual"]
    return None


def detect_query_intent(
    query: str = "",
    *,
    time_intent_active: bool = False,
    temporal_aggregate: bool = False,
    contextual_recall: bool = False,
    target_person_active: bool = False,
    memory_query_focus: str = "",
    query_embedding: Sequence[float] | None = None,
    intent_centroids: Mapping[str, Sequence[float]] | None = None,
    channel_evidence: Mapping[str, float] | None = None,
    embedding_min_similarity: float = 0.52,
    embedding_min_margin: float = 0.04,
    channel_gap_threshold: float = 0.15,
) -> QueryIntentProfile:
    """Select an adaptive channel-weighting profile via zero-wordlist signals.

    Resolution hierarchy:
      1. Explicit temporal / structured focus signals (``time_intent_active``,
         ``temporal_aggregate``, upstream ``memory_query_focus``, ``target_person_active``).
      2. Embedding prototype confidence gating (cosine similarity + top-2 margin).
      3. Statistical channel-evidence score-gap dominance.
      4. Contextual recall fallback, else balanced ``(1.0, 1.0, 1.0, 1.0)``.
    """
    if time_intent_active or temporal_aggregate:
        return _INTENT_PROFILES["time_event"]

    focus_key = _STRUCTURED_FOCUS_MAP.get(str(memory_query_focus or "").strip().lower(), "")
    if focus_key and focus_key in _INTENT_PROFILES:
        return _INTENT_PROFILES[focus_key]

    if target_person_active:
        return _INTENT_PROFILES["person_relation"]

    embedded_profile = _select_intent_from_embedding_centroids(
        query_embedding,
        intent_centroids,
        min_similarity=embedding_min_similarity,
        min_margin=embedding_min_margin,
    )
    if embedded_profile is not None:
        return embedded_profile

    evidence_profile = _select_intent_from_channel_evidence(
        channel_evidence,
        gap_threshold=channel_gap_threshold,
    )
    if evidence_profile is not None:
        return evidence_profile

    if contextual_recall:
        return _INTENT_PROFILES["time_event"]
    return _INTENT_PROFILES["balanced"]


def compute_channel_agreement_bonus(matched_channels: frozenset[str] | set[str]) -> float:
    """Bounded multi-channel convergence bonus when >=2 independent channels agree."""
    if not matched_channels:
        return 0.0
    core = len(set(matched_channels) & _CORE_AGREEMENT_CHANNELS)
    if core >= 3:
        return 0.15
    if core == 2:
        return 0.08
    # Fallback when 1 core channel converges with explicit time-window recall.
    if core == 1 and "time" in matched_channels:
        return 0.05
    return 0.0


def build_score_breakdown(
    *,
    bm25: float,
    vector: float,
    graph: float,
    rerank: float,
    time_decay: float,
    agreement_bonus: float,
    intent_boost: float,
    final_score: float,
    channels: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    intent: str = "balanced",
    decay_factor: float = 1.0,
    base_prior: float = 0.0,
) -> dict[str, Any]:
    """Construct a clean, JSON-serializable per-hit channel score breakdown."""
    return {
        "bm25": round(max(0.0, float(bm25 or 0.0)), 4),
        "vector": round(max(0.0, float(vector or 0.0)), 4),
        "graph": round(max(0.0, float(graph or 0.0)), 4),
        "rerank": round(max(0.0, float(rerank or 0.0)), 4),
        "time_decay": round(max(0.0, float(time_decay or 0.0)), 4),
        "agreement_bonus": round(max(0.0, float(agreement_bonus or 0.0)), 4),
        "intent_boost": round(float(intent_boost or 0.0), 4),
        "base_prior": round(max(0.0, float(base_prior or 0.0)), 4),
        "final_score": round(max(0.0, float(final_score or 0.0)), 4),
        "decay_factor": round(max(0.0, min(1.0, float(decay_factor if decay_factor is not None else 1.0))), 4),
        "channels": sorted(str(ch) for ch in (channels or ()) if ch),
        "intent": str(intent or "balanced"),
    }


def apply_rerank_to_breakdown(
    existing: dict[str, Any] | None,
    *,
    rerank_contribution: float,
    rerank_raw: float,
    final_score: float,
) -> dict[str, Any]:
    """Return an updated copy of score_breakdown incorporating rerank fusion."""
    base = dict(existing) if isinstance(existing, dict) else build_score_breakdown(
        bm25=0.0,
        vector=0.0,
        graph=0.0,
        rerank=0.0,
        time_decay=0.0,
        agreement_bonus=0.0,
        intent_boost=0.0,
        final_score=final_score,
    )
    base["rerank"] = round(max(0.0, float(rerank_contribution or 0.0)), 4)
    base["rerank_raw"] = round(float(rerank_raw or 0.0), 4)
    base["final_score"] = round(max(0.0, float(final_score or 0.0)), 4)
    channels = list(base.get("channels") or [])
    if "rerank" not in channels:
        channels.append("rerank")
        channels.sort()
    base["channels"] = channels
    return base


def build_stage_timings(
    *,
    prefilter_ms: float = 0.0,
    fts_ms: float = 0.0,
    vector_ms: float = 0.0,
    graph_ms: float = 0.0,
    rerank_ms: float = 0.0,
    budget_ms: float = 0.0,
    total_ms: float = 0.0,
) -> dict[str, float]:
    """Build normalized per-stage latency waterfall timings in milliseconds."""
    values = {
        "prefilter_ms": round(max(0.0, float(prefilter_ms or 0.0)), 2),
        "fts_ms": round(max(0.0, float(fts_ms or 0.0)), 2),
        "vector_ms": round(max(0.0, float(vector_ms or 0.0)), 2),
        "graph_ms": round(max(0.0, float(graph_ms or 0.0)), 2),
        "rerank_ms": round(max(0.0, float(rerank_ms or 0.0)), 2),
        "budget_ms": round(max(0.0, float(budget_ms or 0.0)), 2),
    }
    computed_floor = max(
        values["prefilter_ms"] + values["graph_ms"] + values["rerank_ms"] + values["budget_ms"] + max(values["fts_ms"], values["vector_ms"]),
        0.0,
    )
    values["total_ms"] = round(max(computed_floor, float(total_ms or 0.0)), 2)
    return values


__all__ = [
    "EvtGateDecision",
    "IntentChannelWeights",
    "QueryIntentProfile",
    "apply_rerank_to_breakdown",
    "build_score_breakdown",
    "build_stage_timings",
    "compute_channel_agreement_bonus",
    "detect_query_intent",
    "estimate_null_distribution",
    "evaluate_evt_small_talk_gate",
    "gumbel_evt_threshold",
]

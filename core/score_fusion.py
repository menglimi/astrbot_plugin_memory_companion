"""Scale-invariant multi-channel score calibration & weighted RRF fusion (MIT Clean-Room).

Solves cross-channel score incommensurability between lexical BM25, cosine
vector similarity, temporal priors, and graph diffusion scores using pure
statistics (zero external dependencies):
  - ``robust_sigmoid_normalize``: median + scaled MAD (1.4826 * MAD) z-score
    passed through a bounded logistic sigmoid in ``(0, 1)``.
  - ``rank_percentile_normalize``: tie-aware ordinal percentile in ``(0, 1]``.
  - ``weighted_rrf_fuse``: Weighted Reciprocal Rank Fusion optionally blended
    with MAD-calibrated robust sigmoid magnitude so both multi-channel rank
    agreement and high-confidence score peaks are preserved.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from statistics import median
from typing import Any

MAD_GAUSSIAN_SCALE = 1.4826
DEFAULT_RRF_K = 60


def _finite_scores(scores: Mapping[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, raw in (scores or {}).items():
        if not key or isinstance(raw, bool):
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(val):
            out[str(key)] = val
    return out


def _sigmoid(z: float) -> float:
    if z >= 30.0:
        return 1.0
    if z <= -30.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


def robust_sigmoid_normalize(
    scores: Mapping[str, float],
    *,
    scale_factor: float = MAD_GAUSSIAN_SCALE,
    eps: float = 1e-6,
) -> dict[str, float]:
    """Normalize per-query channel scores into ``(0, 1)`` via Median + MAD sigmoid.

    Resilient against extreme outliers (unlike min-max scaling) and invariant
    to positive affine rescaling of any retrieval channel.
    """
    clean = _finite_scores(scores)
    if not clean:
        return {}
    if len(clean) == 1:
        only_key, only_val = next(iter(clean.items()))
        return {only_key: _sigmoid(1.0) if only_val > 0.0 else 0.5}

    values = list(clean.values())
    med = float(median(values))
    abs_devs = [abs(v - med) for v in values]
    mad = float(median(abs_devs))
    scale = float(scale_factor) * mad

    if scale < eps:
        # Fallback to standard deviation when >50% of values tie at the median.
        mean_v = math.fsum(values) / len(values)
        var = math.fsum((v - mean_v) ** 2 for v in values) / len(values)
        std = math.sqrt(max(0.0, var))
        if std >= eps:
            scale = std
        else:
            span = max(values) - min(values)
            if span >= eps:
                scale = span / 2.0
            else:
                return {k: 0.5 for k in clean}

    return {k: round(_sigmoid((v - med) / scale), 6) for k, v in clean.items()}


def rank_percentile_normalize(scores: Mapping[str, float]) -> dict[str, float]:
    """Map scores to tie-aware rank percentiles in ``(0, 1]`` (best -> 1.0)."""
    clean = _finite_scores(scores)
    n = len(clean)
    if n == 0:
        return {}
    if n == 1:
        only_key = next(iter(clean))
        return {only_key: 1.0}

    ordered = sorted(clean.items(), key=lambda item: (-item[1], item[0]))
    result: dict[str, float] = {}
    idx = 0
    while idx < n:
        end = idx + 1
        while end < n and math.isclose(ordered[end][1], ordered[idx][1], rel_tol=1e-9, abs_tol=1e-12):
            end += 1
        # Average rank for tied items (1-indexed from best=1 to worst=n)
        avg_rank = (idx + 1 + end) / 2.0
        pct = max(0.0, min(1.0, (n - avg_rank + 1.0) / float(n)))
        for pos in range(idx, end):
            result[ordered[pos][0]] = round(pct, 6)
        idx = end
    return result


def weighted_rrf_fuse(
    channel_maps: Mapping[str, Mapping[str, float]],
    weights: Mapping[str, float] | None = None,
    *,
    k: int = DEFAULT_RRF_K,
    blend_robust_sigmoid: float = 0.35,
) -> dict[str, float]:
    """Fuse multiple heterogeneous channels via Weighted RRF + optional MAD-sigmoid blend.

    Args:
        channel_maps: Mapping of ``channel_name -> {item_id: raw_score}``.
        weights: Optional per-channel positive weights (defaults to ``1.0``).
        k: RRF rank damping constant (default ``60``).
        blend_robust_sigmoid: Mixing weight ``alpha in [0, 1]`` combining
            rank-based Weighted RRF ``(1 - alpha)`` with MAD-calibrated
            robust-sigmoid magnitude ``alpha``.
    """
    fused, _ = fuse_channel_scores(
        channel_maps,
        weights=weights,
        k=k,
        blend_robust_sigmoid=blend_robust_sigmoid,
    )
    return fused


def fuse_channel_scores(
    channel_maps: Mapping[str, Mapping[str, float]],
    weights: Mapping[str, float] | None = None,
    *,
    k: int = DEFAULT_RRF_K,
    blend_robust_sigmoid: float = 0.35,
) -> tuple[dict[str, float], dict[str, dict[str, Any]]]:
    """Fuse channels and return ``(fused_scores, per_item_calibration_diagnostics)``."""
    rank_k = max(1, int(k or DEFAULT_RRF_K))
    alpha = max(0.0, min(1.0, float(blend_robust_sigmoid)))
    weight_map = dict(weights or {})

    normalized_channels: dict[str, dict[str, float]] = {}
    ranked_channels: dict[str, dict[str, int]] = {}
    active_weights: dict[str, float] = {}

    for channel_name, raw_scores in (channel_maps or {}).items():
        clean = _finite_scores(raw_scores)
        if not clean:
            continue
        w = float(weight_map.get(channel_name, 1.0))
        if not math.isfinite(w) or w <= 0.0:
            continue
        active_weights[channel_name] = w
        normalized_channels[channel_name] = robust_sigmoid_normalize(clean)
        ordered = sorted(clean.items(), key=lambda item: (-item[1], item[0]))
        ranked_channels[channel_name] = {item_id: rank for rank, (item_id, _val) in enumerate(ordered, start=1)}

    if not active_weights:
        return {}, {}

    total_weight = math.fsum(active_weights.values())
    max_possible_rrf = total_weight / float(rank_k + 1)

    all_ids: set[str] = set()
    for cmap in normalized_channels.values():
        all_ids.update(cmap.keys())

    fused: dict[str, float] = {}
    diagnostics: dict[str, dict[str, Any]] = {}
    for item_id in sorted(all_ids):
        rrf_raw = 0.0
        sig_weighted = 0.0
        channel_details: dict[str, dict[str, float | int]] = {}
        for channel_name, w in active_weights.items():
            rank = ranked_channels[channel_name].get(item_id)
            if rank is None:
                continue
            rrf_part = w / float(rank_k + rank)
            sig_val = normalized_channels[channel_name].get(item_id, 0.0)
            rrf_raw += rrf_part
            sig_weighted += w * sig_val
            channel_details[channel_name] = {
                "rank": rank,
                "rrf": round(rrf_part, 6),
                "robust_sigmoid": round(sig_val, 4),
            }
        rrf_norm = (rrf_raw / max_possible_rrf) if max_possible_rrf > 0.0 else 0.0
        sig_norm = (sig_weighted / total_weight) if total_weight > 0.0 else 0.0
        score = (1.0 - alpha) * rrf_norm + alpha * sig_norm
        fused[item_id] = round(score, 6)
        diagnostics[item_id] = {
            "fused_score": fused[item_id],
            "rrf_norm": round(rrf_norm, 6),
            "robust_sigmoid_norm": round(sig_norm, 6),
            "channels": channel_details,
        }

    return fused, diagnostics

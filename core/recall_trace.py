from __future__ import annotations

"""Pure recall-trace helpers: intent-adaptive weighting, channel agreement, and timing waterfall.

Designed for negligible (<0.05 ms) hot-path overhead with zero storage or I/O dependencies.
"""

from dataclasses import dataclass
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


_PERSON_RELATION_MARKERS = (
    "是谁",
    "跟谁",
    "和谁",
    "关系",
    "朋友",
    "好友",
    "认识",
    "称呼",
    "性格",
    "画像",
    "印象",
    "同事",
    "同学",
    "家人",
    "恋人",
    "喜欢谁",
    "讨厌谁",
    "谁喜欢",
    "谁说过",
    "who is",
    "relationship",
    "friend",
    "personality",
)

_TIME_EVENT_MARKERS = (
    "什么时候",
    "哪天",
    "那天",
    "昨天",
    "前天",
    "上周",
    "上个月",
    "去年",
    "上次",
    "那次",
    "最近发生",
    "发生了什么",
    "经过",
    "经历",
    "约好",
    "约定",
    "几点",
    "日程",
    "when ",
    "yesterday",
    "last week",
    "timeline",
    "schedule",
)

_CONCEPTUAL_MARKERS = (
    "什么意思",
    "为什么",
    "怎么看",
    "怎么样",
    "原理",
    "概念",
    "解释",
    "推荐",
    "看法",
    "观点",
    "偏好",
    "喜欢什么",
    "讨厌什么",
    "习惯",
    "风格",
    "方案",
    "计划",
    "想法",
    "why ",
    "how ",
    "explain",
    "concept",
    "opinion",
    "preference",
)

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

_CORE_AGREEMENT_CHANNELS = frozenset({"bm25", "vector", "graph"})


def detect_query_intent(
    query: str,
    *,
    time_intent_active: bool = False,
    temporal_aggregate: bool = False,
    contextual_recall: bool = False,
) -> QueryIntentProfile:
    """Classify a recall query into an adaptive channel-weighting profile."""
    text = " ".join(str(query or "").strip().lower().split())
    if not text:
        return _INTENT_PROFILES["balanced"]

    if time_intent_active or temporal_aggregate:
        return _INTENT_PROFILES["time_event"]

    person_hits = sum(1 for marker in _PERSON_RELATION_MARKERS if marker in text)
    time_hits = sum(1 for marker in _TIME_EVENT_MARKERS if marker in text)
    concept_hits = sum(1 for marker in _CONCEPTUAL_MARKERS if marker in text)

    if person_hits > 0 and person_hits >= time_hits and person_hits >= concept_hits:
        return _INTENT_PROFILES["person_relation"]
    if time_hits > 0 and time_hits >= concept_hits:
        return _INTENT_PROFILES["time_event"]
    if concept_hits > 0:
        return _INTENT_PROFILES["conceptual"]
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
    "IntentChannelWeights",
    "QueryIntentProfile",
    "apply_rerank_to_breakdown",
    "build_score_breakdown",
    "build_stage_timings",
    "compute_channel_agreement_bonus",
    "detect_query_intent",
]

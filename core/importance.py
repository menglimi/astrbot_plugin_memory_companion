from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .models import MemoryRecord, clean_text


class ImportanceEvaluator:
    """Schema-first memory importance & persona dimension evaluator.

    Consumes structured LLM summarizer outputs (``importance``, ``signals``,
    ``open_loops``, ``memory_type``, ``sentiment``) as the authoritative source
    of semantic weight, with deterministic numeric floors/ceilings and zero
    bundled Chinese keyword lexicons.
    """

    version = "persona_dimensions_v7_schema_first"

    def __init__(
        self,
        mention_policy_relax: bool = False,
        *,
        lexicon: dict[str, Any] | None = None,
    ) -> None:
        self.mention_policy_relax = mention_policy_relax
        # Optional caller-supplied numeric weight overrides only; no bundled wordlist is loaded.
        self.lexicon: dict[str, Any] = dict(lexicon) if isinstance(lexicon, dict) else {}
        self._semantic_base = self._scoring_value("semantic_base", 0.30)
        self._neutral_score = self._scoring_value("neutral_score", 0.12)
        self._marker_ceiling = self._scoring_value("marker_bonus_ceiling", 0.30)
        self._base_mix = self._evaluate_weight("base_mix", 0.52)
        self._semantic_mix = self._evaluate_weight("semantic_mix", 0.48)

    def _scoring_value(self, key: str, default: float) -> float:
        scoring = self.lexicon.get("scoring")
        value = scoring.get(key) if isinstance(scoring, dict) else None
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    def _evaluate_weight(self, key: str, default: float) -> float:
        weights = self.lexicon.get("evaluate_weights")
        value = weights.get(key) if isinstance(weights, dict) else None
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    @classmethod
    def _has_authoritative_llm_output(cls, metadata: dict[str, Any]) -> bool:
        """Whether this record carries explicit authoritative LLM summarizer output."""
        if metadata.get("llm_structured_authoritative") is True:
            return True
        if metadata.get("llm_importance_authoritative") is True:
            return True
        raw_imp = metadata.get("llm_importance")
        return raw_imp is not None and not isinstance(raw_imp, bool)

    @staticmethod
    def _authoritative_ceiling(record: MemoryRecord) -> float:
        if record.lifecycle == "raw_event":
            return 0.56
        if record.memory_type == "memory_decay_summary":
            return 0.82
        return 0.95

    @classmethod
    def _has_authoritative_llm_output(
        cls,
        metadata: dict[str, Any],
    ) -> bool:
        """Whether this record carries explicit authoritative LLM summarizer output."""
        if metadata.get("llm_structured_authoritative") is True:
            return True
        if metadata.get("llm_importance_authoritative") is True:
            return True
        raw_imp = metadata.get("llm_importance")
        return raw_imp is not None and not isinstance(raw_imp, bool)

    @staticmethod
    def _authoritative_ceiling(record: MemoryRecord) -> float:
        if record.lifecycle == "raw_event":
            return 0.56
        if record.memory_type == "memory_decay_summary":
            return 0.82
        return 0.95

    def calibrate(self, record: MemoryRecord, *, source: str = "") -> MemoryRecord:
        base = self._base_importance(record.importance)
        dimensions = self.persona_dimensions(record)
        text = self._memory_text(record)
        compact = re.sub(r"\s+", "", text.lower())
        features = self._semantic_features(record, compact, text, dimensions)
        score = self.evaluate(record, base=base, dimensions=dimensions)
        record.importance = score
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        llm_authoritative = self._has_authoritative_llm_output(metadata)
        metadata.setdefault("base_importance", round(base, 3))
        metadata["importance_evaluator"] = self.version
        metadata["importance_authority"] = (
            "llm_authoritative" if llm_authoritative else "schema_neutral"
        )
        metadata["persona_importance"] = dimensions["persona_importance"]
        metadata["relationship_weight"] = dimensions["relationship_weight"]
        metadata["emotional_weight"] = dimensions["emotional_weight"]
        metadata["promise_weight"] = dimensions["promise_weight"]
        metadata["open_loop_weight"] = dimensions["open_loop_weight"]
        metadata["creative_weight"] = dimensions["creative_weight"]
        metadata["preference_weight"] = dimensions["preference_weight"]
        metadata["self_continuity_weight"] = dimensions["self_continuity_weight"]
        metadata["freshness_weight"] = dimensions["freshness_weight"]
        metadata["scar_weight"] = dimensions["scar_weight"]
        metadata["emotional_debt_weight"] = dimensions["emotional_debt_weight"]
        metadata["last_emotional_touch_at"] = dimensions["last_emotional_touch_at"]
        metadata["relationship_phase"] = dimensions["relationship_phase"]
        metadata["decay_mode"] = dimensions["decay_mode"]
        metadata.setdefault("mention_policy", dimensions["mention_policy"])
        metadata.setdefault("mentionability_score", dimensions["mentionability_score"])
        metadata.setdefault("mention_policy_source", self.version)
        metadata["memory_reason"] = dimensions["memory_reason"]
        metadata["persona_dimensions"] = dimensions["active_dimensions"]
        metadata["importance_features"] = {
            key: round(value, 4) for key, value in features.items()
        }
        metadata["intimacy_weight"] = dimensions["intimacy_weight"]
        metadata["vulnerability_weight"] = dimensions["vulnerability_weight"]
        if source:
            metadata["importance_source"] = clean_text(source, 80)
        record.metadata = metadata
        return record

    def evaluate(
        self,
        record: MemoryRecord,
        *,
        base: float | None = None,
        dimensions: dict[str, Any] | None = None,
    ) -> float:
        base_score = self._base_importance(record.importance if base is None else base)
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        if self._has_authoritative_llm_output(metadata):
            raw_llm_imp = metadata.get("llm_importance")
            if raw_llm_imp is not None and not isinstance(raw_llm_imp, bool):
                llm_score = self._base_importance(raw_llm_imp)
            else:
                llm_score = base_score
            ceiling = self._authoritative_ceiling(record)
            return round(max(0.0, min(ceiling, llm_score)), 3)

        text = self._memory_text(record)
        compact = re.sub(r"\s+", "", text.lower())
        dimensions = dimensions or self.persona_dimensions(record)
        features = self._semantic_features(record, compact, text, dimensions)
        semantic = self._semantic_base + sum(features.values())

        final = base_score * self._base_mix + semantic * self._semantic_mix
        final = max(final, self._source_preserved_floor(record, base_score))
        final = max(self._min_floor(record), min(self._max_ceiling(record), final))
        return round(max(0.0, min(1.0, final)), 3)

    def _semantic_features(
        self,
        record: MemoryRecord,
        compact: str,
        text: str,
        dimensions: dict[str, Any],
    ) -> dict[str, float]:
        def dimension_weight(name: str) -> float:
            return float(dimensions.get(name, 0.0) or 0.0)

        return {
            "memory_type": self._memory_type_bonus(record),
            "lifecycle": self._lifecycle_bonus(record),
            "markers": 0.0,
            "metadata": self._metadata_bonus(record),
            "persona": dimension_weight("persona_importance") * self._evaluate_weight("persona", 0.18),
            "freshness": dimension_weight("freshness_weight") * self._evaluate_weight("freshness", 0.05),
            "scar": dimension_weight("scar_weight") * self._evaluate_weight("scar", 0.06),
            "intimacy": dimension_weight("intimacy_weight") * self._evaluate_weight("intimacy", 0.04),
            "vulnerability": dimension_weight("vulnerability_weight") * self._evaluate_weight("vulnerability", 0.05),
            "length": self._length_bonus(text),
            "confidence": self._confidence_bonus(record),
            "low_value": -self._low_value_penalty(compact, record),
        }

    def explain(self, record: MemoryRecord) -> dict[str, Any]:
        base = self._base_importance(record.importance)
        dimensions = self.persona_dimensions(record)
        text = self._memory_text(record)
        compact = re.sub(r"\s+", "", text.lower())
        features = self._semantic_features(record, compact, text, dimensions)
        semantic = self._semantic_base + sum(features.values())
        return {
            "version": self.version,
            "base_importance": round(base, 3),
            "semantic_base": round(self._semantic_base, 3),
            "features": {key: round(value, 4) for key, value in features.items()},
            "semantic_score": round(semantic, 3),
            "dimensions": dimensions,
            "final": self.evaluate(record, base=base, dimensions=dimensions),
        }

    _SIGNAL_DIMENSIONS = (
        "preference",
        "relationship",
        "promise",
        "open_loop",
        "creative",
        "emotional",
        "self_continuity",
        "intimacy",
        "vulnerability",
    )
    _SIGNAL_PHASES = frozenset({
        "neutral",
        "closeness",
        "comfort",
        "conflict",
        "repair",
        "boundary",
        "promise",
        "sensitive",
    })
    _SIGNAL_MENTION_HINTS = frozenset({
        "direct",
        "soft_echo",
        "tone_only",
        "avoid_unless_asked",
    })

    @classmethod
    def _structured_signals(cls, metadata: dict[str, Any]) -> dict[str, Any]:
        """Parse optional structured LLM signals from memory metadata without trusting raw types."""
        raw = metadata.get("signals")
        if not isinstance(raw, dict):
            return {}
        parsed: dict[str, Any] = {}
        polarity = cls._normalize_emotional_polarity(raw.get("emotional_polarity"))
        if polarity:
            parsed["emotional_polarity"] = polarity
        hurt = cls._normalize_optional_bool(raw.get("unresolved_hurt"))
        if hurt is not None:
            parsed["unresolved_hurt"] = hurt
        phase = clean_text(raw.get("relationship_phase"), 40).lower()
        if phase in cls._SIGNAL_PHASES:
            parsed["relationship_phase"] = phase
        raw_dims = raw.get("dimensions")
        if isinstance(raw_dims, list):
            valid_set = set(cls._SIGNAL_DIMENSIONS)
            dims: list[str] = []
            for item in raw_dims[:12]:
                name = clean_text(item, 40).lower()
                if name in valid_set and name not in dims:
                    dims.append(name)
            parsed["dimensions"] = dims
        mention_hint = clean_text(raw.get("mention_hint"), 40).lower()
        if mention_hint in cls._SIGNAL_MENTION_HINTS:
            parsed["mention_hint"] = mention_hint
        return parsed

    def persona_dimensions(self, record: MemoryRecord) -> dict[str, Any]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        memory_type = clean_text(record.memory_type, 120).lower()
        tags = {clean_text(tag, 80).lower() for tag in record.tags or []}
        occurred_at = self._event_time(record)
        signals = self._structured_signals(metadata)
        active_signal_dims = set(signals["dimensions"]) if isinstance(signals.get("dimensions"), list) else set()

        base_neutral = self._neutral_score
        dim_values = {
            dim: (0.64 if dim in active_signal_dims else base_neutral)
            for dim in self._SIGNAL_DIMENSIONS
        }
        preference = dim_values["preference"]
        relationship = dim_values["relationship"]
        promise = dim_values["promise"]
        open_loop = dim_values["open_loop"]
        creative = dim_values["creative"]
        emotional = dim_values["emotional"]
        self_continuity = dim_values["self_continuity"]
        intimacy = dim_values["intimacy"]
        vulnerability = dim_values["vulnerability"]

        if memory_type in {"user_profile", "user_preference", "user_habit"}:
            preference = max(preference, 0.72)
        if memory_type in {"creative_work"} or "creative_work" in tags:
            creative = max(creative, 0.74)
        if memory_type in {"schedule_fragment", "persona_life", "proactive_message"}:
            self_continuity = max(self_continuity, 0.55)
        if memory_type == "schedule_fragment":
            promise = max(promise, 0.45)
        if memory_type in {"open_loop", "todo_memory", "emotional_debt"}:
            open_loop = max(open_loop, 0.72)
        if memory_type in {"promise", "promise_memory"}:
            promise = max(promise, 0.72)
        if memory_type in {"manual_memory", "tool_memory", "explicit_memory"}:
            promise = max(promise, 0.42)
        if memory_type.endswith("graph:relationship") or "relationship" in tags:
            relationship = max(relationship, 0.70)
        if memory_type in {"conversation_summary"}:
            relationship = max(relationship, 0.20)

        sentiment = clean_text(metadata.get("sentiment"), 40).lower()
        emotional_polarity = signals.get("emotional_polarity") or self._normalize_emotional_polarity(
            metadata.get("emotional_polarity")
        )
        unresolved_hurt = (
            signals["unresolved_hurt"]
            if "unresolved_hurt" in signals
            else self._normalize_optional_bool(metadata.get("unresolved_hurt"))
        )
        if sentiment in {"positive", "negative"} or emotional_polarity in {"positive", "negative", "mixed"}:
            emotional = max(emotional, 0.46)
        open_loops_structured = metadata.get("open_loops_structured") is True
        resolved_status = clean_text(
            metadata.get("open_loop_status") or metadata.get("status"), 40
        ).lower()
        open_loop_already_closed = bool(
            clean_text(metadata.get("resolved_at"), 80)
            or clean_text(metadata.get("superseded_by"), 120)
            or resolved_status in {"resolved", "closed", "completed", "cancelled", "retired", "superseded", "faded"}
            or (
                isinstance(metadata.get("soft_miss_count"), int)
                and not isinstance(metadata.get("soft_miss_count"), bool)
                and metadata.get("soft_miss_count", 0) >= 2
            )
        )
        if open_loops_structured or open_loop_already_closed:
            open_loop = self._neutral_score
            if open_loops_structured and not (
                isinstance(metadata.get("open_loops"), list) and metadata.get("open_loops")
            ):
                promise = min(promise, self._neutral_score)
        structured_emotional_debt = False
        for key, target in (
            ("open_loops", "open_loop"),
            ("relationship_notes", "relationship"),
            ("emotional_turning_points", "emotional"),
            ("creative_threads", "creative"),
            ("routine_check_notes", "open_loop"),
        ):
            value = metadata.get(key)
            if isinstance(value, list) and value:
                if target == "open_loop":
                    if open_loop_already_closed and key == "open_loops":
                        continue
                    open_loop = max(open_loop, 0.62 if key == "routine_check_notes" else 0.74)
                    if key == "open_loops":
                        for item in value:
                            if not isinstance(item, dict):
                                continue
                            kind = clean_text(item.get("kind"), 32).lower()
                            if kind == "promise":
                                promise = max(promise, 0.72)
                            elif kind == "emotional_debt":
                                structured_emotional_debt = True
                    if key == "routine_check_notes":
                        self_continuity = max(self_continuity, 0.42)
                elif target == "relationship":
                    relationship = max(relationship, 0.62)
                elif target == "emotional":
                    emotional = max(emotional, 0.62)
                elif target == "creative":
                    creative = max(creative, 0.62)

        is_group_summary = memory_type == "conversation_summary" and (
            record.scope == "group" or clean_text(record.visibility, 80).lower() == "group_public"
        )
        if is_group_summary:
            promise = min(promise, 0.25)
            open_loop = min(open_loop, 0.25)
            self_continuity = min(self_continuity, 0.20)

        weights = {
            "preference_weight": preference,
            "relationship_weight": relationship,
            "promise_weight": promise,
            "open_loop_weight": open_loop,
            "creative_weight": creative,
            "emotional_weight": emotional,
            "self_continuity_weight": self_continuity,
            "intimacy_weight": intimacy,
            "vulnerability_weight": vulnerability,
        }
        persona_importance = max(weights.values())
        if relationship >= 0.45 and emotional >= 0.35:
            persona_importance = max(persona_importance, min(0.95, (relationship + emotional) / 2 + 0.12))
        if promise >= 0.45 and open_loop >= 0.45:
            persona_importance = max(persona_importance, min(0.95, (promise + open_loop) / 2 + 0.14))
        if intimacy >= 0.45 and vulnerability >= 0.35:
            persona_importance = max(persona_importance, min(0.95, (intimacy + vulnerability) / 2 + 0.10))

        structured_phase = clean_text(signals.get("relationship_phase"), 40).lower()
        phase = structured_phase or self._relationship_phase(relationship, emotional, promise, sentiment=sentiment)
        scar = self._scar_weight(
            relationship,
            emotional,
            phase,
            sentiment=sentiment,
            emotional_polarity=emotional_polarity,
            unresolved_hurt=unresolved_hurt,
        )
        emotional_debt = self._emotional_debt_weight(emotional, relationship, open_loop, promise, phase)
        if signals and unresolved_hurt is False and phase not in {"conflict", "boundary"}:
            emotional_debt = min(0.28, max(open_loop, promise) * 0.25)
        if structured_emotional_debt and not is_group_summary and not open_loop_already_closed:
            emotional_debt = max(emotional_debt, 0.65)
        freshness = self._freshness_weight(occurred_at, emotional, relationship, open_loop, promise)
        decay_weights = dict(weights)
        decay_weights["emotional_weight"] = emotional
        decay_weights["emotional_debt_weight"] = emotional_debt
        decay_mode = self._decay_mode(record, decay_weights, scar, phase)

        active = [
            name.removesuffix("_weight")
            for name, value in weights.items()
            if float(value or 0.0) >= 0.35
        ]
        rounded = {key: round(max(0.0, min(1.0, value)), 3) for key, value in weights.items()}
        rounded["persona_importance"] = round(max(0.0, min(1.0, persona_importance)), 3)
        rounded["freshness_weight"] = round(max(0.0, min(1.0, freshness)), 3)
        rounded["scar_weight"] = round(max(0.0, min(1.0, scar)), 3)
        rounded["emotional_debt_weight"] = round(max(0.0, min(1.0, emotional_debt)), 3)
        rounded["intimacy_weight"] = round(max(0.0, min(1.0, intimacy)), 3)
        rounded["vulnerability_weight"] = round(max(0.0, min(1.0, vulnerability)), 3)
        rounded["last_emotional_touch_at"] = occurred_at if max(emotional, relationship, promise, open_loop, scar, emotional_debt) >= 0.35 else ""
        rounded["relationship_phase"] = phase
        rounded["decay_mode"] = decay_mode
        mention_policy, mentionability = self._mention_policy(
            record,
            rounded,
            mention_hint=clean_text(signals.get("mention_hint"), 40).lower(),
        )
        rounded["mention_policy"] = mention_policy
        rounded["mentionability_score"] = mentionability
        rounded["active_dimensions"] = active
        rounded["memory_reason"] = self._memory_reason(active, rounded)
        return rounded

    def _mention_policy(
        self,
        record: MemoryRecord,
        weights: dict[str, Any],
        *,
        mention_hint: str = "",
    ) -> tuple[str, float]:
        memory_type = clean_text(record.memory_type, 120).lower()
        visibility = clean_text(record.visibility, 80).lower()
        reality = clean_text(record.reality_level, 80).lower()
        phase = clean_text(weights.get("relationship_phase"), 80).lower()
        decay_mode = clean_text(weights.get("decay_mode"), 80).lower()
        tags = {clean_text(tag, 80).lower() for tag in record.tags or []}

        def weight(key: str) -> float:
            try:
                return max(0.0, min(1.0, float(weights.get(key) or 0.0)))
            except Exception:
                return 0.0

        scar = weight("scar_weight")
        emotional_debt = weight("emotional_debt_weight")
        emotional = weight("emotional_weight")
        relationship = weight("relationship_weight")
        open_loop = weight("open_loop_weight")
        promise = weight("promise_weight")
        creative = weight("creative_weight")
        preference = weight("preference_weight")

        if "avoid_unless_asked" in tags or (phase in {"conflict", "boundary"} and max(scar, emotional_debt) >= 0.78):
            return "avoid_unless_asked", 0.18
        if visibility == "bot_self" or reality in {"bot_action", "persona_life", "fictional_content"}:
            if max(open_loop, promise, creative) >= 0.58:
                return "soft_echo", 0.56
            if self.mention_policy_relax:
                return "soft_echo", 0.52
            return "tone_only", 0.34
        hint = clean_text(mention_hint, 40).lower()
        if hint == "avoid_unless_asked":
            return "avoid_unless_asked", 0.22
        if hint == "tone_only":
            return "tone_only", 0.38
        if hint == "direct" and scar < 0.35 and record.sayability == "direct" and float(record.confidence or 0.0) >= 0.65:
            return "direct", 0.70
        if hint == "soft_echo" and scar < 0.78:
            return "soft_echo", 0.58
        if max(scar, emotional_debt, emotional) >= 0.66:
            if self.mention_policy_relax:
                return "soft_echo", 0.50
            return "tone_only", 0.36
        vulnerability = weight("vulnerability_weight")
        intimacy = weight("intimacy_weight")
        if vulnerability >= 0.58 and scar < 0.35:
            return "soft_echo", 0.48
        if max(open_loop, promise, relationship, creative, intimacy) >= 0.45 or decay_mode in {"no_decay", "scar_slow_decay", "creative_milestone"}:
            return "soft_echo", 0.58
        if memory_type in {"manual_memory", "explicit_memory", "user_profile", "user_preference", "user_habit"} or preference >= 0.58:
            return "direct", 0.72
        if record.sayability == "direct" and record.confidence >= 0.72 and scar < 0.35:
            return "direct", 0.66
        return "soft_echo", 0.50

    @staticmethod
    def _memory_reason(active: list[str], weights: dict[str, Any]) -> str:
        labels = {
            "preference": "用户偏好/画像",
            "relationship": "关系意义",
            "promise": "承诺或约定",
            "open_loop": "未完成事项",
            "creative": "创作连续性",
            "emotional": "情绪转折",
            "self_continuity": "Bot自我连续性",
            "intimacy": "亲密信任",
            "vulnerability": "脆弱时刻",
        }
        chosen = [labels.get(item, item) for item in active[:3]]
        phase = clean_text(weights.get("relationship_phase"), 40)
        decay = clean_text(weights.get("decay_mode"), 40)
        scar = float(weights.get("scar_weight") or 0.0)
        suffix: list[str] = []
        if phase and phase != "neutral":
            suffix.append(f"关系阶段={phase}")
        if scar >= 0.45:
            suffix.append("带伤痕感，召回时应更克制")
        if decay in {"no_decay", "scar_slow_decay", "creative_milestone"}:
            suffix.append(f"衰减策略={decay}")
        if not chosen:
            base = "普通长期记忆，按事实相关性使用。"
        else:
            base = "；".join(chosen) + "较强，回复时应保留连续感和分寸。"
        return base + ((" " + "；".join(suffix) + "。") if suffix else "")

    @staticmethod
    def _event_time(record: MemoryRecord) -> str:
        return clean_text(record.occurred_at or record.updated_at or record.created_at, 80)

    def _freshness_weight(
        self,
        occurred_at: str,
        emotional: float,
        relationship: float,
        open_loop: float,
        promise: float,
    ) -> float:
        days = self._age_days(occurred_at)
        if days is None:
            return 0.0
        sensitivity = max(emotional, relationship * 0.82, open_loop * 0.9, promise * 0.88, 0.18)
        return sensitivity * self._exp_decay(days, 10.0)

    @staticmethod
    def _normalize_emotional_polarity(value: Any) -> str:
        if not isinstance(value, str):
            return ""
        cleaned = clean_text(value, 24).lower()
        if cleaned == "warm":
            return "positive"
        if cleaned == "hurt":
            return "negative"
        if cleaned in {"positive", "neutral", "negative", "mixed"}:
            return cleaned
        return ""

    @staticmethod
    def _normalize_optional_bool(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            cleaned = clean_text(value, 16).lower()
            if cleaned in {"true", "yes", "1"}:
                return True
            if cleaned in {"false", "no", "0"}:
                return False
        return None

    def _scar_weight(
        self,
        relationship: float,
        emotional: float,
        phase: str,
        *,
        sentiment: str = "",
        emotional_polarity: str = "",
        unresolved_hurt: bool | None = None,
    ) -> float:
        sentiment_lower = clean_text(sentiment, 40).lower()
        polarity = self._normalize_emotional_polarity(emotional_polarity)
        hurt_flag = self._normalize_optional_bool(unresolved_hurt)

        is_conflict_phase = phase in {"conflict", "boundary"}
        is_positive_sentiment = sentiment_lower == "positive" or polarity == "positive"
        is_negative_sentiment = sentiment_lower == "negative" or polarity == "negative"

        if hurt_flag is False:
            if is_positive_sentiment:
                return 0.0
            if polarity == "mixed":
                return min(0.22, emotional * 0.18 + relationship * 0.08)
            if polarity == "negative":
                return min(0.28, 0.10 + emotional * 0.20)
            return 0.0

        if polarity == "positive":
            if hurt_flag is True:
                return min(0.35, 0.18 + emotional * 0.20)
            return 0.0

        if hurt_flag is True:
            base = 0.50 if is_negative_sentiment else 0.42
            phase_bonus = 0.12 if is_conflict_phase else 0.0
            blended = emotional * 0.28 + relationship * 0.14
            return max(0.0, min(0.95, base + phase_bonus + blended))

        if not is_conflict_phase and not is_negative_sentiment:
            if phase in {"repair", "comfort"} and not is_positive_sentiment:
                return min(0.24, 0.10 + emotional * 0.14)
            return 0.0

        score = 0.0
        if is_conflict_phase:
            score += 0.30
        if is_negative_sentiment:
            score += 0.22
        score = min(0.95, score + emotional * 0.38 + relationship * 0.18)
        if is_positive_sentiment:
            score = min(0.42, score * 0.55)
        return max(0.0, score)

    @staticmethod
    def _emotional_debt_weight(
        emotional: float,
        relationship: float,
        open_loop: float,
        promise: float,
        phase: str,
    ) -> float:
        phase_bonus = 0.14 if phase in {"conflict", "boundary", "repair", "comfort", "sensitive"} else 0.0
        return min(0.95, phase_bonus + emotional * 0.44 + relationship * 0.18 + max(open_loop, promise) * 0.20)

    @staticmethod
    def _relationship_phase(
        relationship: float,
        emotional: float,
        promise: float,
        *,
        sentiment: str = "",
    ) -> str:
        if promise >= 0.45:
            return "promise"
        if sentiment == "negative" and emotional >= 0.46:
            return "sensitive"
        if relationship >= 0.35 or emotional >= 0.42:
            return "sensitive"
        return "neutral"

    @staticmethod
    def _decay_mode(record: MemoryRecord, weights: dict[str, float], scar: float, phase: str) -> str:
        memory_type = clean_text(record.memory_type, 120).lower()
        tags = {clean_text(tag, 80).lower() for tag in record.tags or []}

        def weight(key: str) -> float:
            try:
                return max(0.0, min(1.0, float(weights.get(key) or 0.0)))
            except Exception:
                return 0.0

        if memory_type in {"manual_memory", "explicit_memory", "relationship_claim"} or tags & {"manual", "protected", "no_decay", "keep"}:
            return "no_decay"
        if max(weight("promise_weight"), weight("open_loop_weight"), weight("emotional_debt_weight")) >= 0.70:
            return "no_decay"
        if scar >= 0.55 or phase in {"conflict", "boundary", "repair", "comfort"}:
            return "scar_slow_decay"
        if memory_type == "creative_work" or weight("creative_weight") >= 0.66 or "creative_work" in tags:
            return "creative_milestone"
        if max(weight("relationship_weight"), weight("emotional_weight"), weight("preference_weight"), weight("intimacy_weight")) >= 0.52:
            return "slow_decay"
        if memory_type in {"conversation_summary", "memory_decay_summary"}:
            return "summary_decay"
        return "normal_decay"

    @staticmethod
    def _age_days(iso_text: str) -> float | None:
        text = clean_text(iso_text, 80)
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400)
        except Exception:
            return None

    @staticmethod
    def _exp_decay(days: float, half_like_days: float) -> float:
        return max(0.0, min(1.0, 2.0 ** (-max(0.0, days) / max(1.0, half_like_days))))

    @staticmethod
    def _base_importance(value: Any) -> float:
        try:
            return max(0.0, min(1.0, float(value)))
        except Exception:
            return 0.3

    @staticmethod
    def _memory_text(record: MemoryRecord) -> str:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        parts: list[str] = [
            record.memory_type,
            record.reality_level,
            record.lifecycle,
            record.content,
            record.evidence,
            " ".join(record.tags or []),
        ]
        for key in (
            "canonical_summary",
            "persona_summary",
            "key_facts",
            "topics",
            "participants",
            "title",
            "note_type",
        ):
            value = metadata.get(key)
            if isinstance(value, list):
                value = " ".join(str(item) for item in value if item)
            parts.append(clean_text(value, 1200))
        return clean_text(" ".join(part for part in parts if part), 5000)

    @staticmethod
    def _memory_type_bonus(record: MemoryRecord) -> float:
        memory_type = clean_text(record.memory_type, 120).lower()
        reality = clean_text(record.reality_level, 120).lower()
        tags = {clean_text(tag, 80).lower() for tag in record.tags or []}
        bonus = 0.0
        if memory_type in {"manual_memory", "explicit_memory"} or "explicit_memory" in tags:
            bonus += 0.20
        if memory_type in {"user_profile", "user_preference"} or {"user_profile", "user_preference"} & tags:
            bonus += 0.16
        if memory_type == "conversation_summary":
            bonus += 0.11
        if memory_type in {"tool_memory", "companion_note"}:
            bonus += 0.10
        if memory_type in {"creative_work", "image_action", "search_action", "qzone_action"}:
            bonus += 0.08
        if memory_type in {"schedule_fragment", "persona_life"}:
            bonus += 0.05
        if memory_type == "proactive_message":
            bonus += 0.04
        if memory_type.endswith("graph:relationship") or "relationship" in tags:
            bonus += 0.07
        if reality in {"real_user_fact", "persona_life", "llm_summary"}:
            bonus += 0.05
        if record.lifecycle == "raw_event":
            bonus -= 0.07
        return bonus

    @staticmethod
    def _lifecycle_bonus(record: MemoryRecord) -> float:
        if record.lifecycle == "stable_memory":
            return 0.04
        if record.lifecycle == "raw_event":
            return -0.04
        if record.lifecycle == "archived":
            return -0.08
        return 0.0

    @staticmethod
    def _metadata_bonus(record: MemoryRecord) -> float:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        bonus = 0.0
        if clean_text(metadata.get("canonical_summary"), 800):
            bonus += 0.04
        key_facts = metadata.get("key_facts")
        if isinstance(key_facts, list) and key_facts:
            bonus += min(0.10, 0.025 * len(key_facts))
        topics = metadata.get("topics")
        if isinstance(topics, list) and topics:
            bonus += min(0.05, 0.015 * len(topics))
        signals = metadata.get("signals") if isinstance(metadata.get("signals"), dict) else {}
        if (
            clean_text(metadata.get("sentiment"), 40).lower() in {"positive", "negative"}
            or clean_text(metadata.get("emotional_polarity"), 40).lower() in {"positive", "negative", "mixed", "warm", "hurt"}
            or clean_text(signals.get("emotional_polarity"), 40).lower() in {"positive", "negative", "mixed", "warm", "hurt"}
        ):
            bonus += 0.03
        source_count = metadata.get("source_memory_count") or metadata.get("summary_event_count")
        try:
            count = int(source_count or 0)
        except Exception:
            count = 0
        if count >= 8:
            bonus += 0.04
        if count >= 20:
            bonus += 0.04
        return min(0.18, bonus)

    @staticmethod
    def _length_bonus(text: str) -> float:
        length = len(text)
        if length >= 800:
            return 0.05
        if length >= 300:
            return 0.035
        if length >= 80:
            return 0.02
        return 0.0

    @staticmethod
    def _confidence_bonus(record: MemoryRecord) -> float:
        try:
            confidence = max(0.0, min(1.0, float(record.confidence)))
        except Exception:
            confidence = 0.5
        return (confidence - 0.5) * 0.10

    @staticmethod
    def _low_value_penalty(compact: str, record: MemoryRecord) -> float:
        if not compact:
            return 0.12
        penalty = 0.0
        if record.lifecycle == "raw_event" and len(compact) <= 24:
            penalty += 0.08
        if "[图片]" in compact or "[语音]" in compact or "[视频]" in compact:
            penalty += 0.04
        return min(0.20, penalty)

    @staticmethod
    def _min_floor(record: MemoryRecord) -> float:
        if record.memory_type in {"manual_memory", "explicit_memory"}:
            return 0.72
        if record.memory_type == "conversation_summary":
            return 0.48
        if record.lifecycle == "stable_memory":
            return 0.30
        return 0.05

    @staticmethod
    def _source_preserved_floor(record: MemoryRecord, base_score: float) -> float:
        memory_type = clean_text(record.memory_type, 120).lower()
        if memory_type in {"manual_memory", "explicit_memory"}:
            return base_score * 0.98
        if memory_type in {"tool_memory", "companion_note"}:
            return base_score * 0.94
        if memory_type == "conversation_summary":
            return base_score * 0.92
        if record.lifecycle == "stable_memory" and record.reality_level == "real_user_fact":
            return base_score * 0.92
        return 0.0

    @staticmethod
    def _max_ceiling(record: MemoryRecord) -> float:
        if record.lifecycle == "raw_event":
            return 0.56
        if record.memory_type == "memory_decay_summary":
            return 0.82
        if record.memory_type in {"manual_memory", "explicit_memory"}:
            return 0.95
        return 0.90

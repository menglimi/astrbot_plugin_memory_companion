"""Private companion coordination & dedupe, reaction feedback, memory expression policy, temporal intent backoff & short reply-chain policy, relationship phases, address evolution, and scar gate."""
from __future__ import annotations
import asyncio
import hashlib
import math
import re
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any
from ..astrbot_compat import detect_private_companion_request, logger, sanitize_request_history
from ..companion_linkage import (
    ForegroundLinkedLeaseVerification,
    pull_foreground_linked_memories_with_verification,
)
from ..context_orchestrator import RetrievalIntent
from ..identity import (
    maybe_await,
    normalize_session_context_fields,
    sanitize_display_name,
    session_target_id,
)
from ..injection import (
    InjectionComposer,
    MAX_INJECTION_CHARS,
    MIN_INJECTION_CHARS,
    TEMPORAL_INJECTION_CHARS,
)
from ..json_persistence import plain_json_copy
from ..laya_turn_bundle import extract_laya_turn_bundle, extract_temporal_recall_scope
from ..local_time import local_tz
from ..memory_lifecycle import is_open_loop_resolved, open_loop_expired
from ..models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    clean_text,
    json_dumps,
    json_loads,
    utc_now,
)
from ..recall_gate import classify_temporal_recall_scope_via_laya
from ..retrieval import RetrievalEngine
from ..scope_envelope import normalize_persona_id
from ..time_intent import (
    TimeIntent,
    VALID_TEMPORAL_RECALL_SCOPES,
    _now as _time_intent_now,
    extract_temporal_intent_via_llm,
    parse_calendar_syntax_time_intent,
    parse_time_intent,
    time_intent_from_temporal_scope,
)
from ..turn_signal import message_terms
from ..visibility import VisibilityPolicy
from .common import MemoryRouteDecision
from .routing import ServiceRoutingMixin


class ServiceCompanionMixin:
    """Private companion coordination & dedupe, reaction feedback, memory expression policy, temporal intent backoff & short reply-chain policy, relationship phases, address evolution, and scar gate."""

    def _sanitize_request_history_for_companion(self, ctx: SessionContext, req: Any) -> None:
        sanitized = sanitize_request_history(
            req,
            clean_proactive_guidance=self.config.bool("private_companion_bridge.clean_proactive_history", False),
            allow_context_mutation=False,
        )
        if int(sanitized.get("removed", 0) or 0) or int(sanitized.get("cleaned", 0) or 0):
            logger.info(
                "[MemoryCompanion] 已清理陪伴主动消息历史残留: session=%s removed=%s cleaned=%s before=%s after=%s",
                ctx.session_id,
                sanitized.get("removed"),
                sanitized.get("cleaned"),
                sanitized.get("before"),
                sanitized.get("after"),
            )

    def companion_coordination_status(self) -> dict[str, Any]:
        bridge_enabled = self.config.bool("private_companion_bridge.enabled", True)
        return {
            "available": True,
            "state": "ready" if bridge_enabled else "local_only",
            "degraded": False,
            "schedule_fast_context": bridge_enabled and self.config.bool(
                "private_companion_bridge.schedule_fast_context_enabled",
                True,
            ),
            "outfit_fast_context": bridge_enabled and self.config.bool(
                "private_companion_bridge.outfit_fast_context_enabled",
                True,
            ),
            "bridge_enabled": bridge_enabled,
            "memory_injection_enabled": self.config.bool("memory_injection.enabled", True),
            "dedupe_prompt_context": self.config.bool("private_companion_bridge.dedupe_prompt_context", True),
            "prefer_memory_companion_memory": self.config.bool("private_companion_bridge.prefer_memory_companion_memory", True),
            "clean_proactive_history": self.config.bool("private_companion_bridge.clean_proactive_history", False),
            "suppress_self_timeline_when_companion_seen": self.config.bool("private_companion_bridge.suppress_self_timeline_when_companion_seen", True),
            "suppress_user_context_when_companion_seen": self.config.bool("private_companion_bridge.suppress_user_context_when_companion_seen", True),
        }

    def should_private_companion_defer_section(self, section: str) -> bool:
        if not self.config.bool("memory_injection.enabled", True):
            return False
        if not self.config.bool("private_companion_bridge.dedupe_prompt_context", True):
            return False
        normalized = clean_text(section, 80)
        if normalized in {"self_timeline", "private_context", "livingmemory_guidance"}:
            return self.config.bool("private_companion_bridge.prefer_memory_companion_memory", True)
        if normalized in {"companion_memory", "dialogue_history"}:
            return self.config.bool("private_companion_bridge.prefer_memory_companion_memory", True)
        return False

    def _companion_deferred_sections(self, event: Any, req: Any) -> set[str]:
        sections: set[str] = set()
        for target in (event, req):
            if target is None:
                continue
            for attr in (
                "memory_companion_companion_deferred_sections",
                "_memory_companion_companion_deferred_sections",
            ):
                raw = getattr(target, attr, None)
                if isinstance(raw, str):
                    sections.update(clean_text(part, 80) for part in raw.split(",") if clean_text(part, 80))
                elif isinstance(raw, (list, tuple, set)):
                    sections.update(clean_text(part, 80) for part in raw if clean_text(part, 80))
        return sections

    def _companion_memory_context_present(self, state: dict[str, Any], deferred_sections: set[str]) -> bool:
        if not self.config.bool("private_companion_bridge.dedupe_prompt_context", True):
            return False
        if not bool(state.get("has_any")) and not deferred_sections:
            return False
        state_memory_deferred = bool({"private_context", "companion_memory", "dialogue_history"} & deferred_sections)
        self_timeline_deferred = "self_timeline" in deferred_sections
        return bool(
            (state.get("has_state") and not state_memory_deferred)
            or state.get("has_group_context")
            or (state.get("has_self_timeline") and not self_timeline_deferred)
            or state.get("has_recall_query")
            or (state.get("has_v2") and not state_memory_deferred)
            or state.get("has_user_profile")
            or state.get("has_cross_window")
            or state.get("has_external_memory")
        )

    def _apply_companion_dedupe(
        self,
        slot_map: dict[str, list[Any]],
        companion_state: dict[str, Any],
        companion_memory_present: bool,
        companion_deferred: set[str],
        blocked: list[dict[str, str]],
    ) -> tuple[dict[str, list[Any]], list[Any]]:
        """Apply companion-context dedup in one step, returning updated slot_map and flattened results."""
        results: list[Any] = []
        slot_map, companion_current_reasons = self._filter_companion_current_state_overlap(
            slot_map, companion_state, companion_memory_present,
        )
        if companion_current_reasons:
            blocked.extend({"id": "", "reason": reason, "content": ""} for reason in companion_current_reasons)
            results = self._flatten_slot_map(slot_map)
        slot_map, slot_dedupe_reasons = self._dedupe_slots_for_companion(
            slot_map,
            companion_state,
            companion_memory_present,
            companion_deferred,
        )
        if slot_dedupe_reasons:
            blocked.extend({"id": "", "reason": reason, "content": ""} for reason in slot_dedupe_reasons)
            results = self._flatten_slot_map(slot_map)
        return slot_map, results

    def _dedupe_slots_for_companion(
        self,
        slot_map: dict[str, list[Any]],
        companion_state: dict[str, Any],
        companion_memory_present: bool,
        deferred_sections: set[str] | None = None,
    ) -> tuple[dict[str, list[Any]], list[str]]:
        if not companion_memory_present:
            return slot_map, []
        deferred_sections = set(deferred_sections or set())
        cleaned = {key: list(value or []) for key, value in slot_map.items()}
        reasons: list[str] = []

        def drop(slot: str, reason: str) -> None:
            items = cleaned.get(slot) or []
            if not items:
                return
            cleaned[slot] = []
            reasons.append(reason)

        if self.config.bool("private_companion_bridge.suppress_self_timeline_when_companion_seen", True):
            if companion_state.get("has_self_timeline") or companion_state.get("has_state"):
                drop("self_timeline", "companion_context_detected:self_timeline_slot_suppressed")
        if self.config.bool("private_companion_bridge.suppress_user_context_when_companion_seen", True):
            private_context_deferred = bool(
                {"private_context", "companion_memory", "dialogue_history", "livingmemory_guidance"} & deferred_sections
            )
            if (
                (companion_state.get("has_state") or companion_state.get("has_user_profile"))
                and not private_context_deferred
                and not self._memory_companion_state_is_passive_only(companion_state)
            ):
                drop("user_profile", "companion_context_detected:user_profile_slot_suppressed")
        return cleaned, reasons

    def _filter_companion_current_state_overlap(
        self,
        slot_map: dict[str, list[Any]],
        companion_state: dict[str, Any],
        companion_memory_present: bool,
    ) -> tuple[dict[str, list[Any]], list[str]]:
        if not companion_memory_present or not bool(companion_state.get("has_state")):
            return slot_map, []
        cleaned: dict[str, list[Any]] = {}
        dropped_by_slot: Counter[str] = Counter()
        for slot, items in (slot_map or {}).items():
            kept = []
            for item in items or []:
                memory = getattr(item, "memory", None)
                if memory is not None and self._memory_repeats_companion_current_state(memory):
                    dropped_by_slot[slot] += 1
                    continue
                kept.append(item)
            cleaned[slot] = kept
        if not dropped_by_slot:
            return slot_map, []
        reasons = [
            f"companion_current_state_overlap:{slot}:dropped={count}"
            for slot, count in sorted(dropped_by_slot.items())
        ]
        return cleaned, reasons

    def _memory_repeats_companion_current_state(self, memory: MemoryRecord) -> bool:
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        if self._memory_has_long_term_explanatory_value(memory, metadata):
            return False
        memory_type = clean_text(memory.memory_type, 80).lower()
        lifecycle = clean_text(memory.lifecycle, 80).lower()
        reality = clean_text(memory.reality_level, 80).lower()
        tags = {clean_text(tag, 80).lower() for tag in (memory.tags or [])}
        content = re.sub(
            r"\s+",
            "",
            " ".join(
                clean_text(value, 1000)
                for value in (
                    memory.content,
                    memory.evidence,
                    " ".join(memory.tags or []),
                    clean_text(metadata.get("canonical_summary"), 1000),
                    clean_text(metadata.get("persona_summary"), 1000),
                )
                if clean_text(value, 1000)
            ),
        ).lower()
        current_markers = (
            "当前状态",
            "情绪底色",
            "当前情绪",
            "当前日程",
            "今日状态",
            "今天的日程",
            "这会儿",
            "正在",
            "睡着",
            "休息",
            "起床",
            "吃饭",
            "天气",
        )
        current_type = (
            memory_type in {"schedule_fragment", "persona_life", "proactive_message", "self_action", "timeline_event"}
            or reality in {"bot_action", "persona_life"}
            or bool(tags & {"current_state", "self_timeline", "today", "recent"})
            or lifecycle == "raw_event"
        )
        if not current_type:
            return False
        age_days = self._memory_age_days(memory)
        recent = age_days is None or age_days <= 2.0
        return recent and any(marker in content for marker in current_markers)

    def _memory_has_long_term_explanatory_value(self, memory: MemoryRecord, metadata: dict[str, Any]) -> bool:
        durable = max(
            self._metadata_weight(metadata, "relationship_weight"),
            self._metadata_weight(metadata, "promise_weight"),
            self._metadata_weight(metadata, "open_loop_weight"),
            self._metadata_weight(metadata, "creative_weight"),
            self._metadata_weight(metadata, "scar_weight"),
            self._metadata_weight(metadata, "emotional_debt_weight"),
        )
        phase = clean_text(metadata.get("relationship_phase"), 80).lower()
        decay_mode = clean_text(metadata.get("decay_mode"), 80).lower()
        if durable >= 0.45:
            return True
        if phase in {"conflict", "repair", "comfort", "closeness", "promise"}:
            return True
        if decay_mode in {"no_decay", "scar_slow_decay", "creative_milestone"}:
            return True
        return clean_text(memory.memory_type, 80).lower() in {
            "manual_memory",
            "explicit_memory",
            "user_profile",
            "user_preference",
            "relationship_claim",
            "creative_work",
        }

    def _memory_companion_state_is_passive_only(self, state: dict[str, Any]) -> bool:
        return bool(state.get("has_state")) and not any(
            bool(state.get(key))
            for key in (
                "has_private_context",
                "has_group_context",
                "has_self_timeline",
                "has_companion_memory",
                "has_dialogue_history",
                "has_recall_query",
                "has_v2",
                "has_user_profile",
                "has_cross_window",
                "has_external_memory",
            )
        )

    async def _apply_user_reaction_feedback(
        self,
        ctx: SessionContext,
        *,
        structured_reaction: str = "",
    ) -> None:
        """Apply optional pre-classified structured reaction feedback on the turn.

        Noisy online Chinese substring reaction matching has been retired;
        grounded reaction feedback is authored by the summarizer LLM via
        ``memory_feedback`` and applied idempotently in
        ``_apply_summary_memory_feedback``.
        """
        if not self.config.bool("memory_capture.enabled", True):
            return
        if not structured_reaction:
            ctx_meta = getattr(ctx, "metadata", None)
            if isinstance(ctx_meta, dict):
                structured_reaction = clean_text(ctx_meta.get("memory_reaction"), 40).lower()
        local_reaction = self._classify_memory_reaction(
            ctx.message_text,
            structured_reaction=structured_reaction,
        )
        engine = self._write_gate_engine()
        can_refine_with_jev = (
            engine == "auto_jev"
            and getattr(self, "context", None) is not None
            and len(clean_text(ctx.message_text, 400)) >= 2
        )
        if not local_reaction and not can_refine_with_jev:
            return
        rows = await self._recent_timeline_cached(
            limit=8,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        rows = self._filter_rows_after_window_reset(ctx.session_id, rows)
        target_ids: list[str] = []
        source_timeline_id = ""
        for row in rows:
            if clean_text(row.get("event_type"), 80) != "bot_response":
                continue
            metadata = json_loads(row.get("metadata"), {})
            state = metadata.get("memory_companion_injection_state") if isinstance(metadata, dict) else {}
            if not isinstance(state, dict):
                state = {}
            target_ids = [
                clean_text(memory_id, 120)
                for memory_id in (state.get("feedback_target_memory_ids") or [])
                if clean_text(memory_id, 120)
            ]
            if target_ids:
                source_timeline_id = clean_text(row.get("id"), 120)
                break
        if not target_ids:
            return
        reaction = local_reaction
        if can_refine_with_jev and await self._write_gates().has_fast_decision_provider(
            getattr(self, "context", None)
        ):
            recalled_snippets: list[str] = []
            try:
                memories = await self.store.get_memories_by_ids(target_ids[:3])
                recalled_snippets = [
                    clean_text(getattr(rec, "content", ""), 180)
                    for rec in memories.values()
                    if clean_text(getattr(rec, "content", ""), 180)
                ]
            except Exception:
                recalled_snippets = []
            gate_verdict = await self._write_gates().classify_memory_reaction(
                context=getattr(self, "context", None),
                engine=engine,
                text=ctx.message_text,
                local_reaction=local_reaction,
                recalled_snippets=recalled_snippets,
            )
            reaction = gate_verdict.reaction
        if not reaction:
            return
        if reaction in {"corrected", "denied", "awkward"}:
            target_ids = await self._filter_reaction_feedback_targets(ctx.message_text, target_ids)
            if not target_ids:
                logger.info(
                    "[MemoryCompanion] 用户负向反应未命中具体记忆，跳过批量反馈: session=%s reaction=%s",
                    ctx.session_id,
                    reaction,
                )
                return
        deltas = self._reaction_feedback_deltas(reaction)
        updated = 0
        for memory_id in target_ids[:8]:
            ok = await self.store.update_memory_reaction_feedback(
                memory_id,
                reaction=reaction,
                evidence=ctx.message_text,
                source_id=source_timeline_id,
                mention_delta=deltas["mention"],
                confidence_delta=deltas["confidence"],
                emotional_delta=deltas["emotional"],
            )
            updated += int(bool(ok))
        if updated:
            logger.info(
                "[MemoryCompanion] 已根据结构化反应更新记忆提及反馈: session=%s reaction=%s memories=%s",
                ctx.session_id,
                reaction,
                updated,
            )

    async def _filter_reaction_feedback_targets(self, evidence: str, target_ids: list[str]) -> list[str]:
        ids = [clean_text(memory_id, 120) for memory_id in target_ids if clean_text(memory_id, 120)]
        if not ids:
            return []
        memories = await self.store.get_memories_by_ids(ids[:8])
        evidence_terms = set(self._anchor_terms_for_text(evidence))
        evidence_compact = re.sub(r"\s+", "", clean_text(evidence, 800)).lower()
        filtered: list[str] = []
        fallback: list[tuple[str, float]] = []
        for memory_id in ids[:8]:
            memory = memories.get(memory_id)
            if memory is None:
                continue
            metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
            haystack = " ".join(
                clean_text(part, 1000)
                for part in (
                    memory.content,
                    memory.evidence,
                    metadata.get("canonical_summary"),
                    metadata.get("persona_summary"),
                    " ".join(str(item) for item in metadata.get("key_facts", [])[:6]) if isinstance(metadata.get("key_facts"), list) else "",
                )
                if clean_text(part, 1000)
            )
            memory_terms = set(self._anchor_terms_for_text(haystack))
            overlap = evidence_terms & memory_terms
            score = 0.0
            if overlap:
                score += sum(max(1.0, len(term) / 2.0) for term in overlap)
            compact_memory = re.sub(r"\s+", "", clean_text(haystack, 1800)).lower()
            for term in evidence_terms:
                if len(term) >= 3 and term in compact_memory:
                    score += 1.5
            if evidence_compact and len(evidence_compact) >= 6 and evidence_compact in compact_memory:
                score += 4.0
            if score >= 3.0:
                filtered.append(memory_id)
            elif score > 0:
                fallback.append((memory_id, score))
        if filtered:
            return filtered[:3]
        fallback.sort(key=lambda item: item[1], reverse=True)
        return [memory_id for memory_id, score in fallback[:1] if score >= 1.5]

    @classmethod
    def _classify_memory_reaction(cls, text: str = "", *, structured_reaction: str = "") -> str:
        """Schema-first reaction validator (zero Chinese substring lexicon)."""
        _ = text
        cleaned = clean_text(structured_reaction, 40).lower()
        return cleaned if cleaned in cls._VALID_MEMORY_REACTIONS else ""

    @staticmethod
    def _reaction_feedback_deltas(reaction: str) -> dict[str, float]:
        if reaction == "accepted":
            return {"mention": 0.08, "confidence": 0.03, "emotional": 0.02}
        if reaction == "comforted":
            return {"mention": 0.11, "confidence": 0.02, "emotional": 0.08}
        if reaction == "touched":
            return {"mention": 0.14, "confidence": 0.04, "emotional": 0.12}
        if reaction == "nostalgic":
            return {"mention": 0.10, "confidence": 0.03, "emotional": 0.06}
        if reaction == "awkward":
            return {"mention": -0.12, "confidence": 0.0, "emotional": 0.02}
        if reaction == "denied":
            return {"mention": -0.18, "confidence": -0.12, "emotional": 0.0}
        if reaction == "corrected":
            return {"mention": -0.15, "confidence": -0.08, "emotional": 0.0}
        return {"mention": 0.0, "confidence": 0.0, "emotional": 0.0}

    async def _merge_foreground_linked_memories(
        self,
        ctx: SessionContext,
        *,
        retrieval_query: str,
        slot_map: dict[str, list[Any]],
        results: list[Any],
        core_memories: list[Any],
        retrieval_path_info: dict[str, Any],
        limit: int = 4,
    ) -> tuple[list[Any], dict[str, list[Any]], ForegroundLinkedLeaseVerification | None]:
        """Merge lease-authorized sibling-account private memories into Layer-4 slots.

        Keeps sibling memories strictly out of the Layer-2 frozen system prefix so
        KV cache stability is preserved and scope revocations take effect in 0ms.
        """
        exclude_ids: set[str] = set()
        for item in results or ():
            mid = clean_text(getattr(getattr(item, "memory", None), "id", ""), 120)
            if mid:
                exclude_ids.add(mid)
        for rec in core_memories or ():
            mid = clean_text(getattr(rec, "id", ""), 120)
            if mid:
                exclude_ids.add(mid)
        linked_results, linked_meta, verification = await pull_foreground_linked_memories_with_verification(
            self,
            ctx,
            query=retrieval_query,
            limit=limit,
            exclude_ids=exclude_ids,
            purpose="recall",
        )
        if linked_meta:
            retrieval_path_info["linked_scope"] = linked_meta
        if not linked_results:
            return results, slot_map, None
        updated_slots = {key: list(items) for key, items in (slot_map or {}).items()}
        for item in linked_results:
            memory = getattr(item, "memory", None)
            mtype = clean_text(getattr(memory, "memory_type", ""), 60).lower()
            if mtype == "conversation_summary":
                target_slot = "conversation_summary"
            elif mtype == "open_loop":
                target_slot = "open_loop"
            elif mtype == "user_profile":
                target_slot = "user_profile"
            else:
                target_slot = "stable_memory"
            updated_slots.setdefault(target_slot, []).append(item)
        return self._flatten_slot_map(updated_slots), updated_slots, verification

    def _flatten_slot_map(self, slot_map: dict[str, list[Any]]) -> list[Any]:
        items: list[Any] = []
        seen: set[str] = set()
        for slot in ["time_window_timeline", "open_loop", "self_timeline", "user_profile", "current_window", "conversation_summary", "stable_memory"]:
            for item in slot_map.get(slot) or []:
                memory_id = clean_text(getattr(getattr(item, "memory", None), "id", ""), 120)
                if memory_id and memory_id in seen:
                    continue
                if memory_id:
                    seen.add(memory_id)
                items.append(item)
        return items

    async def _apply_memory_expression_policy(
        self,
        ctx: SessionContext,
        slot_map: dict[str, list[Any]],
        decision: MemoryRouteDecision,
        time_intent: TimeIntent,
        *,
        query_text: str = "",
    ) -> dict[str, list[Any]]:
        if not slot_map:
            return slot_map
        text = clean_text(query_text or ctx.message_text, 800)
        recently_injected = (
            await self._recently_injected_memory_ids(session_id=ctx.session_id, scope=ctx.scope)
            if slot_map.get("open_loop") else set()
        )
        open_loop_followup = RetrievalEngine._looks_like_open_loop_followup(text)
        relevance_engine = None
        if slot_map.get("open_loop") and text:
            try:
                relevance_engine = self._retrieval_validation_engine()
            except Exception:
                relevance_engine = None
        result: dict[str, list[Any]] = {}
        for slot, items in slot_map.items():
            annotated: list[Any] = []
            for item in items or []:
                memory = getattr(item, "memory", None)
                if memory is None:
                    annotated.append(item)
                    continue
                metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
                if slot == "open_loop" and (
                    is_open_loop_resolved(memory)
                    or open_loop_expired(memory)
                ):
                    continue
                open_loop_related = False
                if slot == "open_loop":
                    if relevance_engine is not None:
                        try:
                            open_loop_related = relevance_engine._strong_lexical_match(text, memory)
                        except Exception:
                            open_loop_related = False
                    open_loop_related = open_loop_related or open_loop_followup
                expression, reason = self._memory_expression_decision(
                    ctx,
                    memory,
                    item,
                    slot,
                    decision,
                    time_intent,
                    query_text=query_text,
                    open_loop_related=open_loop_related,
                    open_loop_followup=open_loop_followup,
                    recently_injected=memory.id in recently_injected,
                )
                annotated.append(
                    SearchResult(
                        memory=memory,
                        score=float(getattr(item, "score", 0.0) or 0.0),
                        reason=self._append_expression_reason(getattr(item, "reason", ""), expression, reason),
                    )
                )
            result[slot] = annotated
        return result

    def _memory_expression_decision(
        self,
        ctx: SessionContext,
        memory: MemoryRecord,
        item: Any,
        slot: str,
        decision: MemoryRouteDecision,
        time_intent: TimeIntent,
        *,
        query_text: str = "",
        open_loop_related: bool = False,
        open_loop_followup: bool = False,
        recently_injected: bool = False,
    ) -> tuple[str, str]:
        memory_type = clean_text(memory.memory_type, 80).lower()
        reality = clean_text(memory.reality_level, 80).lower()
        tags = {clean_text(tag, 80).lower() for tag in (memory.tags or [])}
        confidence = float(getattr(memory, "confidence", 0.0) or 0.0)
        score = float(getattr(item, "score", 0.0) or 0.0)
        age_days = self._memory_age_days(memory)

        if confidence < 0.5:
            return "uncertain", "low_confidence"
        text = clean_text(query_text or ctx.message_text, 800)
        explicit_memory = self._message_is_contextual_memory_request(text) or self._message_requests_temporal_aggregate(text)
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        if slot == "open_loop":
            if is_open_loop_resolved(memory) or open_loop_expired(memory):
                return "tone", "open_loop_closed_or_expired"
            if recently_injected and not (explicit_memory or open_loop_followup):
                return "tone", "open_loop_recently_surfaced"
            if not explicit_memory and not open_loop_related:
                return "tone", "open_loop_not_current_topic"
        # 关闭语气抽象不会覆盖话头的相关性、解决状态和重复提及约束。
        if not self.config.bool("memory_injection.enable_tone_abstraction", True):
            return ("candidate", "tone_abstraction_disabled")
        companion_cap_reason = self._companion_memory_mention_cap(ctx, explicit_memory=explicit_memory)
        if companion_cap_reason:
            return "tone", companion_cap_reason
        acl_authorized_for_sender = self._acl_authorized_private_group_result(
            ctx,
            memory,
            item,
        )
        short_rest_check = self._message_is_short_rest_check(text)
        mention_policy = clean_text(metadata.get("mention_policy"), 60)
        try:
            mentionability = float(metadata.get("mentionability_score", 0.5) or 0.5)
        except Exception:
            mentionability = 0.5
        if decision.layer == "future_arrangement_chat":
            if self._memory_is_authoritative_bot_arrangement(memory, slot, age_days):
                return "mention", "future_arrangement:bot_self_evidence"
            if memory.scope == "group" or memory.visibility == "group_public":
                return "uncertain", "future_arrangement:group_background"
            if memory_type in {"conversation_summary", "timeline_event"} or "summary" in tags:
                return "uncertain", "future_arrangement:summary_requires_direct_evidence"
            return "tone", "future_arrangement:indirect_background"
        if time_intent.active or decision.layer == "time_window":
            return "mention", "time_window_requested"
        if acl_authorized_for_sender and not explicit_memory:
            if mention_policy == "tone_only":
                return "tone", "mention_policy:tone_only"
            return "candidate", "acl_authorized_private_candidate"
        if not explicit_memory and mention_policy == "avoid_unless_asked":
            return "tone", "mention_policy:avoid_unless_asked"
        if not explicit_memory and mention_policy == "tone_only":
            return "tone", "mention_policy:tone_only"
        if not explicit_memory and mentionability <= 0.25:
            return "tone", "user_reaction_boundary:low_mentionability"
        if decision.layer == "shared_routine":
            if self._memory_supports_shared_routine(memory, text):
                return "mention", "shared_routine:direct_evidence"
            return "tone", "shared_routine:indirect_background"
        if slot == "open_loop":
            if short_rest_check and not explicit_memory:
                return "tone", "short_rest_check:open_loop_tone_only"
            if confidence < 0.58:
                return "uncertain", "open_loop_low_confidence"
            if mention_policy == "avoid_unless_asked" and not explicit_memory:
                return "tone", "open_loop_avoid_unless_asked"
            if mention_policy == "tone_only" and not explicit_memory:
                return "tone", "open_loop_tone_only"
            return "mention", "open_loop_relevant_followup"
        if decision.layer in {"recent_context", "current_correction", "low_information", "short_context_followup"}:
            return "tone", f"route_layer:{decision.layer}"
        if decision.layer == "current_state_chat":
            return "mention", "current_state_recent_context"

        if confidence < 0.55 or (age_days is not None and age_days >= 45 and score < 1.15):
            if confidence < 0.55:
                return "uncertain", f"low_confidence:confidence={confidence:.2f}:threshold=0.55"
            return "uncertain", "low_confidence_or_old"
        if (
            ctx.scope == "group"
            and slot in {"self_timeline", "user_profile"}
            and not explicit_memory
            and not acl_authorized_for_sender
        ):
            return "tone", "group_boundary"
        if memory.visibility == "bot_self" or slot == "self_timeline" or reality in {"bot_action", "persona_life", "fictional_content"}:
            if self._memory_has_long_term_explanatory_value(memory, metadata) and (explicit_memory or score >= 1.2):
                return "mention", "self_memory_with_long_term_explanation"
            return ("mention", "explicit_self_memory_requested") if explicit_memory else ("tone", "self_timeline_background")
        if memory_type in {"conversation_summary", "timeline_event"} or "summary" in tags:
            if short_rest_check and not explicit_memory:
                return "tone", "short_rest_check:summary_tone_only"
            if explicit_memory or acl_authorized_for_sender or slot == "time_window_timeline":
                return "mention", "summary_requested"
            return "tone", "conversation_continuity_background"
        if memory_type in {"user_profile", "user_preference", "relationship_claim", "explicit_memory", "manual_memory"}:
            if mention_policy == "tone_only" and not explicit_memory:
                return "tone", "mention_policy:tone_only"
            if mention_policy == "soft_echo" and not explicit_memory and score < 1.0:
                return "tone", "mention_policy:soft_echo_background"
            if explicit_memory or acl_authorized_for_sender or score >= 1.0:
                return "mention", "stable_user_fact"
            return "tone", "profile_background"
        if memory.sayability == "indirect" and not explicit_memory and not acl_authorized_for_sender:
            return "tone", "indirect_memory"
        return "mention", "direct_relevance"

    @staticmethod
    def _companion_memory_mention_cap(ctx: SessionContext, *, explicit_memory: bool) -> str:
        """Return a reason when Companion limits unsolicited memory expression."""

        if explicit_memory or ctx.scope != "private" or not ctx.companion_expression_contract:
            return ""
        if ctx.companion_expression_blocker:
            return "companion_expression:blocker"
        if ctx.companion_expression_safety_mode != "normal":
            return f"companion_expression:safety_{ctx.companion_expression_safety_mode}"
        if ctx.companion_expression_band in {"avoidant", "hurt"}:
            return f"companion_expression:band_{ctx.companion_expression_band}"
        mention_capable = {"support", "followup", "shared_ritual"}
        if not mention_capable.intersection(ctx.companion_expression_allowed_behaviors):
            return "companion_expression:behavior_cap"
        return ""

    def _memory_age_days(self, memory: MemoryRecord) -> float | None:
        timestamp = clean_text(memory.occurred_at or memory.updated_at or memory.created_at, 80)
        parsed = self._parse_utc_datetime(timestamp)
        if parsed is None:
            return None
        return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds() / 86400)

    @staticmethod
    def _memory_is_authoritative_bot_arrangement(memory: MemoryRecord, slot: str, age_days: float | None) -> bool:
        memory_type = clean_text(memory.memory_type, 80).lower()
        reality = clean_text(memory.reality_level, 80).lower()
        subject_kind = clean_text(getattr(memory.subject, "kind", ""), 40).lower()
        if memory.visibility == "bot_self":
            if memory_type in {"schedule_fragment", "self_action", "proactive_message", "companion_note"}:
                return age_days is None or age_days <= 3.0
            return reality in {"persona_life", "bot_action", "fictional_content"}
        if subject_kind != "bot":
            return False
        if slot == "self_timeline" and memory_type in {"schedule_fragment", "persona_life", "self_action", "companion_note"}:
            return age_days is None or age_days <= 3.0 or memory_type == "persona_life"
        return reality in {"persona_life", "bot_action"} and memory_type in {
            "persona_life",
            "schedule_fragment",
            "self_action",
            "companion_note",
        }

    @staticmethod
    def _message_is_short_rest_check(text: str) -> bool:
        text = clean_text(text, 80)
        if not text or len(text) > 20:
            return False
        compact = re.sub(r"[\s，。！？!?,.、~～…]+", "", text)
        if not compact:
            return False
        check_like = (
            compact in {"查岗", "查岗了", "在吗", "在不在", "还在吗", "睡了吗", "睡没", "醒着吗"}
            or any(word in compact for word in ("查岗", "在不在", "还在吗", "醒着吗"))
        )
        if not check_like:
            return False
        try:
            hour = datetime.now(local_tz()).hour
        except Exception:
            return True
        return hour >= 23 or hour < 7

    @staticmethod
    def _message_is_shared_routine_invocation(text: str) -> bool:
        text = clean_text(text, 80)
        if not text or len(text) > 24:
            return False
        compact = re.sub(r"[\s，。！？!?,.、~～…]+", "", text)
        if not compact:
            return False
        markers = ("例行检查", "日常检查", "每日检查", "晚间检查", "夜间检查")
        prefixes = (
            "开始", "来", "继续", "进行", "该",
            "那", "那么", "那就", "嗯", "嗯那", "嗯那就", "好", "好吧", "好那就",
        )
        suffixes = ("啦", "咯", "了", "开始", "时间", "时间到", "一下")
        variants = set(markers)
        for marker in markers:
            variants.update(f"{prefix}{marker}" for prefix in prefixes)
            variants.update(f"{marker}{suffix}" for suffix in suffixes)
            variants.update(f"{prefix}{marker}{suffix}" for prefix in prefixes for suffix in suffixes)
        return compact in variants

    @staticmethod
    def _memory_supports_shared_routine(memory: MemoryRecord, query_text: str) -> bool:
        if not ServiceCompanionMixin._message_is_shared_routine_invocation(query_text):
            return False
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        metadata_parts: list[str] = []
        for key in ("canonical_summary", "memory_reason"):
            value = clean_text(metadata.get(key), 1000)
            if value:
                metadata_parts.append(value)
        for key in ("key_facts", "routine_check_notes"):
            values = metadata.get(key)
            if isinstance(values, list):
                metadata_parts.extend(clean_text(value, 500) for value in values if clean_text(value, 500))
        evidence = " ".join(
            [
                clean_text(memory.content, 3000),
                clean_text(memory.evidence, 1500),
                *metadata_parts,
            ]
        )
        return any(marker in evidence for marker in ("例行检查", "日常检查", "每日检查", "晚间检查", "夜间检查"))

    @staticmethod
    def _append_expression_reason(reason: Any, expression: str, expression_reason: str) -> str:
        base = clean_text(reason, 1200)
        cleaned_expression = clean_text(expression, 40) or "mention"
        cleaned_reason = clean_text(expression_reason, 120)
        parts = [part for part in base.split(";") if part and not part.startswith("expression=") and not part.startswith("expression_reason=")]
        parts.append(f"expression={cleaned_expression}")
        if cleaned_reason:
            parts.append(f"expression_reason={cleaned_reason}")
        return ";".join(parts)

    @staticmethod
    def _expression_from_reason(reason: Any) -> str:
        match = re.search(r"(?:^|;)expression=([^;]+)", clean_text(reason, 1200))
        return clean_text(match.group(1), 40) if match else "mention"

    def _mark_memory_companion_injection_state(
        self,
        event: Any,
        req: Any,
        *,
        injected: bool,
        conversation_memory: bool,
        slot_map: dict[str, list[Any]],
        memory_refs: list[dict[str, str]] | None = None,
        continuity_snapshot: dict[str, Any] | None = None,
        reason_code: str = "",
    ) -> None:
        selected_ids: list[str] = []
        feedback_ids: list[str] = []
        seen: set[str] = set()
        feedback_seen: set[str] = set()
        for _slot, items in (slot_map or {}).items():
            for item in items or []:
                memory = getattr(item, "memory", None)
                memory_id = clean_text(getattr(memory, "id", ""), 120)
                if not memory_id:
                    continue
                if memory_id not in seen:
                    selected_ids.append(memory_id)
                    seen.add(memory_id)
                if self._expression_from_reason(getattr(item, "reason", "")) == "mention" and memory_id not in feedback_seen:
                    feedback_ids.append(memory_id)
                    feedback_seen.add(memory_id)
        injected_ids = {ref["id"] for ref in memory_refs or []} if injected else set()
        payload = {
            "active": True,
            "injected": bool(injected),
            "conversation_memory": bool(conversation_memory),
            "slots": [slot for slot, items in slot_map.items() if items],
            "selected_memory_ids": selected_ids,
            "feedback_target_memory_ids": [key for key in feedback_ids if key in injected_ids],
            "injected_memory_ids": sorted(injected_ids),
            "memory_refs": list(memory_refs or []) if injected else [],
            "snapshot_id": continuity_snapshot.get("snapshot_id") if injected and continuity_snapshot else None,
            "reason_code": reason_code,
        }
        self._remember_observed_refs(event, payload["memory_refs"])
        for target in (event, req):
            if target is None:
                continue
            try:
                setattr(target, "memory_companion_injection_state", deepcopy(payload))
                setattr(target, "memory_companion_continuity_snapshot", deepcopy(continuity_snapshot) if injected else None)
            except Exception:
                pass

    @staticmethod
    def _memory_companion_injection_payload(target: Any) -> dict[str, Any]:
        payload = getattr(target, "memory_companion_injection_state", None)
        if isinstance(payload, dict):
            return payload
        return {}

    async def _resolve_temporal_llm_provider(self, ctx: SessionContext) -> Any:
        provider_id = clean_text(self.config.get("retrieval.temporal_llm_provider_id", ""), 160)
        if provider_id and self.context is not None:
            getter = getattr(self.context, "get_provider_by_id", None)
            if callable(getter):
                try:
                    found = await maybe_await(getter(provider_id))
                    if found is not None:
                        return found
                except Exception:
                    pass
        return await self._current_session_provider(ctx)

    async def _resolve_turn_time_intent(
        self,
        ctx: SessionContext,
        query: str = "",
        *,
        event: Any = None,
        req: Any = None,
        now: datetime | None = None,
        explicit_temporal_scope: str | None = None,
        allow_standalone_laya: bool = True,
        allow_aux_llm: bool = True,
    ) -> TimeIntent:
        """Resolve turn ``TimeIntent`` via Contract A (Laya) -> calendar syntax -> optional LLM."""
        text = clean_text(query or ctx.message_text, 1000)

        # 0. Explicit caller override (e.g. panel /search temporal_recall_scope)
        if explicit_temporal_scope is not None:
            norm = clean_text(explicit_temporal_scope, 40).lower()
            if norm in VALID_TEMPORAL_RECALL_SCOPES:
                return time_intent_from_temporal_scope(
                    norm,
                    now=now,
                    text=text,
                    decision_source="explicit_scope",
                )

        # 1. Shared Contract A from authoritative Laya TurnIntentBundle on event/req
        bundle_scope, bundle = extract_temporal_recall_scope(event, req)
        if bundle_scope is not None:
            ti = time_intent_from_temporal_scope(
                bundle_scope,
                now=now,
                text=text,
                focus_query=bundle.temporal_focus_query if bundle is not None else "",
                decision_source="laya_bundle",
            )
            if bundle_scope == "specific_past" and not ti.active and allow_aux_llm:
                if self.config.bool("retrieval.temporal_llm_fallback_enabled", False):
                    provider = await self._resolve_temporal_llm_provider(ctx)
                    llm_ti = await extract_temporal_intent_via_llm(text, provider, now=now)
                    if llm_ti is not None:
                        return llm_ti
            return ti

        # 2. Standalone Laya decision port / DecisionService fallback (no paid LLM)
        if allow_standalone_laya and text:
            standalone_scope, standalone_src = await classify_temporal_recall_scope_via_laya(
                text,
                event=event,
                req=req,
                context=self.context,
                now=now,
                timeout_seconds=self.config.float("recall_gate.timeout_seconds", 1.2),
            )
            if standalone_scope is not None:
                ti = time_intent_from_temporal_scope(
                    standalone_scope,
                    now=now,
                    text=text,
                    decision_source=standalone_src or "laya_standalone",
                )
                if standalone_scope == "specific_past" and not ti.active and allow_aux_llm:
                    if self.config.bool("retrieval.temporal_llm_fallback_enabled", False):
                        provider = await self._resolve_temporal_llm_provider(ctx)
                        llm_ti = await extract_temporal_intent_via_llm(text, provider, now=now)
                        if llm_ti is not None:
                            return llm_ti
                return ti

        # 3. Deterministic pure calendar/numeric syntax (YYYY-MM-DD / M月D日 / N小时/分钟/天前)
        cal_ti = parse_calendar_syntax_time_intent(text, now=now)
        if cal_ti.active:
            return cal_ti

        # 4. Optional lightweight auxiliary LLM structured extraction (opt-in)
        if allow_aux_llm and text and self.config.bool("retrieval.temporal_llm_fallback_enabled", False):
            provider = await self._resolve_temporal_llm_provider(ctx)
            llm_ti = await extract_temporal_intent_via_llm(text, provider, now=now)
            if llm_ti is not None:
                return llm_ti

        # 4b. Respect authoritative Laya recall=none verdict before legacy calendar keywords
        # (prevents casual turns like "今天好热" from bypassing recall_gate via "今天").
        laya_bundle = extract_laya_turn_bundle(event, req)
        if (
            laya_bundle is not None
            and laya_bundle.has_recall_decision
            and laya_bundle.memory_recall_need == "none"
        ):
            return TimeIntent(temporal_scope="none", decision_source="laya_bundle")

        # 5. Backward-compatible calendar anchors on main
        return parse_time_intent(text, now=now)

    @staticmethod
    def _slot_map_has_hits(slot_map: dict[str, list[Any]]) -> bool:
        return any(bool(items) for items in (slot_map or {}).values())

    def _same_day_fallback_time_intent(
        self,
        time_intent: TimeIntent,
        *,
        now: datetime | None = None,
    ) -> TimeIntent | None:
        if (
            not time_intent.active
            or time_intent.granularity != "subday"
            or time_intent.temporal_scope not in {"today_morning", "today_noon", "today_afternoon", "today_evening"}
        ):
            return None
        start_utc = self._parse_utc_datetime(time_intent.start_at)
        if start_utc is None:
            return None
        tz = local_tz()
        local_start = start_utc.astimezone(tz)
        day_start = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        current = now or _time_intent_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=tz)
        current_local = current.astimezone(tz)
        if current_local.date() == day_start.date() and current_local > day_start:
            day_end = min(day_end, current_local)
        if day_end <= day_start:
            return None
        return time_intent.with_window(
            start_at=day_start.astimezone(timezone.utc).isoformat(timespec="seconds"),
            end_at=day_end.astimezone(timezone.utc).isoformat(timespec="seconds"),
            display_start=day_start.strftime("%Y-%m-%d %H:%M"),
            display_end=day_end.strftime("%Y-%m-%d %H:%M"),
            widened_stage="same_day",
            label=f"{time_intent.label or '该时段'}（精确时段无记录，参考当日其他时段）",
        )

    async def _search_time_window_with_backoff(
        self,
        ctx: SessionContext,
        query: str,
        top_k: int,
        time_intent: TimeIntent,
        *,
        admin_read_all: bool = False,
        now: datetime | None = None,
    ) -> tuple[list[SearchResult], list[dict[str, Any]], dict[str, list[SearchResult]], TimeIntent]:
        """Run dual-source (memories + timeline) search with strict in-day buffer backoff.

        Never widens across calendar days into unrelated older memories.
        """
        results, blocked, slot_map = await self.search_context_slots(
            query,
            ctx,
            top_k,
            admin_read_all=admin_read_all,
            time_intent=time_intent,
        )
        await self._add_time_window_timeline_slot(ctx, slot_map, time_intent)
        if self._slot_map_has_hits(slot_map):
            return self._flatten_slot_map(slot_map), blocked, slot_map, time_intent

        # Backoff stage 1: smooth in-window buffer (e.g. 04:00-13:00 for morning)
        if time_intent.buffer_start_at and time_intent.buffer_end_at:
            buf_start_dt = self._parse_utc_datetime(time_intent.buffer_start_at)
            buf_end_dt = self._parse_utc_datetime(time_intent.buffer_end_at)
            tz = local_tz()
            ds = buf_start_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if buf_start_dt else time_intent.display_start
            de = buf_end_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if buf_end_dt else time_intent.display_end
            buffer_intent = time_intent.with_window(
                start_at=time_intent.buffer_start_at,
                end_at=time_intent.buffer_end_at,
                display_start=ds,
                display_end=de,
                widened_stage="buffer",
            )
            results, blocked, slot_map = await self.search_context_slots(
                query,
                ctx,
                top_k,
                admin_read_all=admin_read_all,
                time_intent=buffer_intent,
            )
            await self._add_time_window_timeline_slot(ctx, slot_map, buffer_intent)
            if self._slot_map_has_hits(slot_map):
                return self._flatten_slot_map(slot_map), blocked, slot_map, buffer_intent

        # Backoff stage 2: same calendar day ONLY (strictly never cross-day)
        same_day_intent = self._same_day_fallback_time_intent(time_intent, now=now)
        if same_day_intent is not None:
            results, blocked, slot_map = await self.search_context_slots(
                query,
                ctx,
                top_k,
                admin_read_all=admin_read_all,
                time_intent=same_day_intent,
            )
            await self._add_time_window_timeline_slot(ctx, slot_map, same_day_intent)
            if self._slot_map_has_hits(slot_map):
                return self._flatten_slot_map(slot_map), blocked, slot_map, same_day_intent

        return results, blocked, slot_map, time_intent

    def _query_for_time_intent(self, query: str, time_intent: TimeIntent) -> str:
        if time_intent.active and time_intent.summary_like:
            return ""
        if time_intent.active and time_intent.stripped_query:
            return clean_text(time_intent.stripped_query, 1400)
        return clean_text(query, 1400)

    def _retrieval_top_k_for_query(
        self,
        ctx: SessionContext,
        query: str,
        *,
        time_intent: TimeIntent | None = None,
        recall_depth: str = "normal",
    ) -> int:
        base = self.config.int("memory_injection.top_k", 8)
        temporal_active = bool(
            (time_intent is not None and time_intent.active)
            or self._message_requests_temporal_aggregate(ctx.message_text or query)
        )
        if temporal_active:
            if time_intent is not None and time_intent.summary_like:
                top_k = max(base, 12)
            else:
                top_k = max(base, 10)
        else:
            # 信息量大的问句（长句、多问号）多给几条，短寒暄保持精简。
            probe = clean_text(ctx.message_text or query, 600)
            if len(probe) >= 40 or probe.count("？") + probe.count("?") >= 2:
                top_k = min(base + 2, 20)
            else:
                top_k = base
        depth = clean_text(recall_depth, 24).lower()
        if depth == "light" and not temporal_active:
            return max(2, int(round(top_k * 0.6)))
        if depth == "deep":
            return min(20, max(top_k + 2, int(round(top_k * 1.25))))
        return top_k

    def _injection_max_chars_for_query(self, ctx: SessionContext, query: str, *, time_intent: TimeIntent | None = None) -> int:
        # R13：不管配置写多大、走哪条分支，单轮注入都不超过 MAX_INJECTION_CHARS。
        base = min(
            self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
            MAX_INJECTION_CHARS,
        )
        if (time_intent is not None and time_intent.active) or self._message_requests_temporal_aggregate(ctx.message_text or query):
            return min(
                max(
                    base,
                    self.config.int(
                        "memory_injection.temporal_aggregate_max_chars",
                        TEMPORAL_INJECTION_CHARS,
                    ),
                ),
                MAX_INJECTION_CHARS,
            )
        return max(MIN_INJECTION_CHARS, base)

    def _slot_limits(self, top_k: int, *, query: str = "", time_intent: TimeIntent | None = None) -> dict[str, int]:
        total = max(1, int(top_k or 1))
        conversation_limit = self.config.int("context_orchestration.conversation_summary_limit", 3)
        open_loop_limit = 1
        if self._message_is_vague_recent_followup(query):
            open_loop_limit = min(total, 3)
        if (time_intent is not None and time_intent.active) or self._message_requests_temporal_aggregate(query):
            conversation_limit = max(conversation_limit, min(total, 8))
            open_loop_limit = max(open_loop_limit, min(total, 2))
        return {
            "open_loop": min(total, open_loop_limit),
            "self_timeline": min(total, self.config.int("context_orchestration.self_timeline_limit", 2)),
            "user_profile": min(total, self.config.int("context_orchestration.user_profile_limit", 2)),
            "current_window": min(total, self.config.int("context_orchestration.current_window_limit", 3)),
            "conversation_summary": min(total, conversation_limit),
            "stable_memory": min(total, self.config.int("context_orchestration.stable_memory_limit", 4)),
        }

    def _slot_capped_slots(
        self,
        query: str,
        *,
        time_intent: TimeIntent | None = None,
        bot_id: str = "",
    ) -> set[str]:
        # Keep unbounded timelines and commitments inside diversity budgets.
        capped = {"self_timeline", "open_loop"}
        if self._query_focuses_self_timeline(query, time_intent=time_intent, bot_id=bot_id):
            capped.discard("self_timeline")
        if self._query_focuses_open_loop(query):
            capped.discard("open_loop")
        return capped

    @staticmethod
    def _query_focuses_open_loop(query: str) -> bool:
        """Recognize an explicit unresolved-workflow request.

        These are positive workflow forms, so ordinary schedule words such as
        "明天" or "提醒" in a stored record cannot grant open-loop overflow by
        themselves.
        """
        compact = re.sub(r"\s+", "", clean_text(query, 1000)).lower()
        if not compact:
            return False
        if ServiceRoutingMixin._message_is_vague_recent_followup(compact):
            return True
        patterns = (
            r"(?:未完成|没完成|没做完|没写完|待办|待续|未了事项|没聊完|还欠着)",
            r"(?:承诺|答应|约定).{0,12}(?:还记得|完成|兑现|做到|没做)",
            r"(?:提醒|下次|回头).{0,12}(?:什么|哪些|还有|没)",
            r"(?:open[ _-]?loop|unfinished|todo|promise|commitment)",
        )
        return any(re.search(pattern, compact) for pattern in patterns)

    def _query_focuses_self_timeline(
        self,
        query: str,
        *,
        time_intent: TimeIntent | None = None,
        bot_id: str = "",
    ) -> bool:
        compact = re.sub(r"\s+", "", clean_text(query, 1000)).lower()
        if not compact:
            return False
        if self._message_is_future_arrangement_question(compact, bot_id=bot_id):
            return True
        return self._message_targets_bot_personal_schedule(
            compact,
            bot_id=bot_id,
            allow_implicit_temporal=bool(time_intent is not None and time_intent.active),
        )

    def _short_reply_chain_anchor(self, ctx: SessionContext, event: Any) -> str:
        if ctx.scope != "group" or event is None:
            return ""
        current = clean_text(ctx.message_text, 180)
        compact = re.sub(r"\s+", "", current)
        if not compact or len(compact) > 32:
            return ""
        if self._message_requests_memory_context(current) or self._message_requests_temporal_aggregate(current):
            return ""
        chain = self.reply_chain.cached_chain_for_event(event)
        if not chain:
            return ""
        direct = next(
            (row for row in chain if int(row.get("depth") or 1) == 1 and clean_text(row.get("text"), 360)),
            None,
        )
        if direct is None:
            return ""
        quoted = clean_text(direct.get("text"), 360)
        return clean_text(f"{current} {quoted}", 520) if quoted else ""

    def _apply_short_reply_chain_policy(
        self,
        ctx: SessionContext,
        event: Any,
        slot_map: dict[str, list[Any]],
        blocked: list[dict[str, Any]],
        retrieval_path_info: dict[str, Any],
    ) -> tuple[str, dict[str, list[Any]]]:
        anchor = self._short_reply_chain_anchor(ctx, event)
        if not anchor:
            return "", slot_map
        filtered = self._filter_short_reply_chain_slots(slot_map, anchor, blocked)
        retrieval_path_info["short_reply_chain"] = True
        retrieval_path_info["short_reply_selected"] = len(self._flatten_slot_map(filtered))
        return anchor, filtered

    @staticmethod
    def _short_reply_chain_guard() -> str:
        return (
            "- 当前是短引用接话：优先依据本轮用户文字和直接引用，旧记忆只补充少量连续性。\n"
            "- 人物、动作和地点尽量按原句对应；除非上下文明确指向同一对象，不要把引用中信使、第三方或旧记忆里的动作顺手换到另一个人身上。"
        )

    def _filter_short_reply_chain_slots(
        self,
        slot_map: dict[str, list[Any]],
        anchor_text: str,
        blocked: list[dict[str, Any]],
    ) -> dict[str, list[Any]]:
        ignored_terms = {"给你", "让你", "这个", "那个", "怎么", "什么", "可以", "不是", "就是", "一下"}
        anchors = {term for term in message_terms(anchor_text, limit=60) if term not in ignored_terms}
        if not anchors:
            return {}
        slot_limits = {
            "open_loop": 1,
            "self_timeline": 1,
            "conversation_summary": 1,
            "current_window": 1,
        }
        for slot, items in slot_map.items():
            if slot in slot_limits:
                continue
            for item in items or []:
                memory = getattr(item, "memory", None)
                blocked.append(
                    {
                        "id": clean_text(getattr(memory, "id", ""), 120),
                        "reason": f"short_reply_slot_suppressed:{clean_text(slot, 60)}",
                        "content": clean_text(getattr(memory, "content", ""), 180),
                    }
                )
        filtered: dict[str, list[Any]] = {}
        total = 0
        for slot in ("open_loop", "self_timeline", "conversation_summary", "current_window"):
            kept: list[Any] = []
            for item in slot_map.get(slot) or []:
                memory = getattr(item, "memory", None)
                if memory is None:
                    continue
                if total >= 3:
                    blocked.append(
                        {
                            "id": clean_text(memory.id, 120),
                            "reason": "short_reply_global_limit",
                            "content": clean_text(memory.content, 180),
                        }
                    )
                    continue
                if len(kept) >= slot_limits[slot]:
                    blocked.append(
                        {
                            "id": clean_text(memory.id, 120),
                            "reason": f"short_reply_slot_limit:{slot}",
                            "content": clean_text(memory.content, 180),
                        }
                    )
                    continue
                metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
                memory_text = " ".join(
                    [
                        clean_text(memory.content, 2200),
                        clean_text(memory.evidence, 1000),
                        " ".join(clean_text(tag, 80) for tag in (memory.tags or [])),
                        clean_text(metadata.get("canonical_summary"), 1000),
                    ]
                )
                memory_terms = set(message_terms(memory_text, limit=120))
                if not anchors.intersection(memory_terms):
                    blocked.append(
                        {
                            "id": clean_text(memory.id, 120),
                            "reason": "short_reply_quote_topic_mismatch",
                            "content": clean_text(memory.content, 180),
                        }
                    )
                    continue
                kept.append(item)
                total += 1
            if kept:
                filtered[slot] = kept
        return filtered

    def _intent_context_for_injection(self, intent: RetrievalIntent, *, time_intent: TimeIntent | None = None) -> str:
        if not self.config.bool("context_orchestration.include_intent_context", True):
            base = ""
        else:
            # R12：注入正文默认不写内部遥测（检索模式/关键词/Bot 心理能量），
            # 只有显式把 context_orchestration.include_intent_diagnostics 打开才回显。
            base = intent.format_for_injection(
                self.config.int("context_orchestration.intent_max_chars", 520),
                include_diagnostics=self.config.bool(
                    "context_orchestration.include_intent_diagnostics", False
                ),
            )
        if time_intent is not None and time_intent.active:
            line = f"- 时间窗口：{time_intent.display_range}（{time_intent.label or time_intent.source}）"
            if time_intent.widened_stage == "same_day":
                line += "；精确时段无记录，以下为当日其他时段供参考。"
            elif time_intent.summary_like:
                line += "；本轮按时间聚合摘要优先。"
            return f"{line}\n{base}" if base else line
        return base

    @staticmethod
    def _is_authorized_group_self_timeline_row(
        ctx: SessionContext,
        row: dict[str, Any],
        group_policy: dict[str, Any] | None,
    ) -> bool:
        """Check whether a group timeline row is an authorized self-authored cross-window row for a private reader."""
        if (
            ctx.scope != "private"
            or ctx.strict_session_only
            or not isinstance(group_policy, dict)
            or not group_policy.get("enabled")
        ):
            return False
        if clean_text(row.get("scope"), 40) != "group":
            return False
        row_group_id = clean_text(row.get("object_id"), 120)
        if not row_group_id:
            return False
        if row_group_id in (group_policy.get("denied_groups") or ()):
            return False
        if not group_policy.get("allow_all_groups") and row_group_id not in (group_policy.get("allowed_groups") or ()):
            return False
        sender_id = clean_text(ctx.user_id, 120)
        if not sender_id:
            return False
        if clean_text(row.get("event_type"), 40) != "user_message":
            return False
        if clean_text(row.get("subject_id"), 120) != sender_id:
            return False
        raw_meta = row.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else json_loads(raw_meta, {})
        meta = meta if isinstance(meta, dict) else {}
        participant_id = clean_text(meta.get("participant_user_id"), 120)
        if participant_id and participant_id != sender_id:
            return False
        current_bot_id = clean_text(ctx.bot_id, 120)
        row_bot_id = clean_text(row.get("bot_id"), 120)
        if current_bot_id and row_bot_id and row_bot_id != current_bot_id:
            return False
        row_owner_bot = clean_text(meta.get("owner_bot_id"), 120)
        if row_owner_bot == "self":
            return False
        if current_bot_id and row_owner_bot and row_owner_bot != current_bot_id:
            return False
        row_meta_bot = clean_text(meta.get("bot_id"), 120)
        if current_bot_id and row_meta_bot and row_meta_bot != current_bot_id:
            return False
        current_persona_id = clean_text(ctx.persona_id, 96)
        row_persona = clean_text(meta.get("persona_id"), 96)
        if row_persona not in {"", "legacy", current_persona_id}:
            return False
        current_platform = clean_text(ctx.platform, 80).lower()
        row_platform = clean_text(meta.get("platform"), 80).lower()
        if current_platform and row_platform and row_platform != current_platform:
            return False
        return True

    async def _add_time_window_timeline_slot(
        self,
        ctx: SessionContext,
        slot_map: dict[str, list[Any]],
        time_intent: TimeIntent,
    ) -> None:
        if not time_intent.active:
            return
        limit = self.config.int("conversation_memory.time_window_timeline_limit", 12)
        if limit <= 0:
            return
        rows = await self.store.timeline_window(
            start_at=time_intent.start_at,
            end_at=time_intent.end_at,
            limit=limit,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
            bot_id=ctx.bot_id,
        )
        if ctx.scope == "private":
            group_policy = await self._authorized_private_group_read_policy(ctx)
            if group_policy["enabled"]:
                group_rows = await self.store.authorized_group_self_timeline_window(
                    start_at=time_intent.start_at,
                    end_at=time_intent.end_at,
                    user_id=ctx.user_id,
                    limit=limit,
                    bot_id=ctx.bot_id,
                    platform=ctx.platform,
                    persona_id=ctx.persona_id,
                    allow_all_groups=group_policy["allow_all_groups"],
                    allowed_group_ids=tuple(group_policy["allowed_groups"]),
                    denied_group_ids=tuple(group_policy["denied_groups"]),
                )
                merged_by_id: dict[str, dict[str, Any]] = {
                    clean_text(row.get("id"), 160): row
                    for row in rows
                    if clean_text(row.get("id"), 160)
                }
                for row in group_rows:
                    row_id = clean_text(row.get("id"), 160)
                    if not row_id or row_id in merged_by_id:
                        continue
                    if not self._is_authorized_group_self_timeline_row(ctx, row, group_policy):
                        continue
                    merged_by_id[row_id] = row

                def _row_sort_key(item: dict[str, Any]) -> tuple[float, str, str]:
                    moment = self._parse_utc_datetime(
                        clean_text(item.get("occurred_at") or item.get("created_at"), 80)
                    )
                    ts = moment.timestamp() if moment is not None else float("-inf")
                    return ts, clean_text(item.get("created_at"), 80), clean_text(item.get("id"), 160)

                rows = sorted(merged_by_id.values(), key=_row_sort_key, reverse=True)[:limit]
        # Collect time intervals already covered by selected conversation summaries
        # so raw timeline rows inside summarized ranges do not duplicate budget.
        covered_ranges: list[tuple[datetime, datetime]] = []
        for slot_items in (slot_map or {}).values():
            for item in slot_items or []:
                mem = getattr(item, "memory", None)
                if mem is None:
                    continue
                if clean_text(getattr(mem, "memory_type", ""), 80).lower() != "conversation_summary":
                    continue
                meta = getattr(mem, "metadata", None)
                if not isinstance(meta, dict):
                    continue
                for s_key, e_key in (("source_start_at", "source_end_at"), ("start_at", "end_at")):
                    s_dt = self._parse_utc_datetime(clean_text(meta.get(s_key), 80))
                    e_dt = self._parse_utc_datetime(clean_text(meta.get(e_key), 80))
                    if s_dt is not None and e_dt is not None:
                        if e_dt < s_dt:
                            e_dt = s_dt
                        covered_ranges.append((s_dt, e_dt))

        existing = list(slot_map.get("time_window_timeline") or [])
        existing_ids = {
            clean_text(getattr(getattr(item, "memory", None), "id", ""), 160)
            for item in existing
            if getattr(item, "memory", None) is not None
        }
        items: list[SearchResult] = []
        for row in reversed(rows):
            if covered_ranges:
                row_dt = self._parse_utc_datetime(
                    clean_text(row.get("occurred_at") or row.get("created_at"), 80)
                )
                if row_dt is not None and any(s_dt <= row_dt <= e_dt for s_dt, e_dt in covered_ranges):
                    continue
            record = self._timeline_row_as_memory(ctx, row)
            if record is not None and record.id not in existing_ids:
                existing_ids.add(record.id)
                items.append(SearchResult(memory=record, score=1.0, reason="time_window_timeline"))
        if not items:
            return
        slot_map["time_window_timeline"] = [*existing, *items]

    def _timeline_row_as_memory(self, ctx: SessionContext, row: dict[str, Any]) -> MemoryRecord | None:
        content = clean_text(row.get("content"), 600)
        if not content or self._timeline_content_is_internal_placeholder(content):
            return None
        event_type = clean_text(row.get("event_type"), 60)
        subject_id = clean_text(row.get("subject_id"), 120)
        raw_metadata = row.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else json_loads(raw_metadata, {})
        metadata = metadata if isinstance(metadata, dict) else {}
        sender_name = clean_text(metadata.get("sender_name"), 120)
        if event_type == "bot_response" or subject_id == "self":
            subject = self._bot_entity(ctx)
            prefix = "Bot"
        else:
            subject = EntityRef(kind="user", id=subject_id, name=sender_name, role="timeline_speaker")
            prefix = sender_name or subject_id or "用户"
        row_scope = clean_text(row.get("scope"), 40) or ctx.scope
        row_session_id = clean_text(row.get("session_id"), 200) or ctx.session_id
        cross_window_group_self = ctx.scope == "private" and row_scope == "group"
        row_group_id = (
            clean_text(row.get("object_id"), 120) or session_target_id(row_session_id, "group")
            if row_scope == "group"
            else ctx.group_id
        )
        occurred = clean_text(str(row.get("occurred_at") or row.get("created_at") or ""), 80)
        extra_meta = {"cross_window_group_self": True} if cross_window_group_self else {}
        return MemoryRecord(
            id=f"timeline_{clean_text(row.get('id'), 100)}",
            memory_type="timeline_event",
            subject=subject,
            object=EntityRef(
                kind="group" if row_scope == "group" else "user",
                id=row_group_id if row_scope == "group" else ctx.current_target_id,
                name=ctx.group_name if row_scope == "group" and not cross_window_group_self else ("" if cross_window_group_self else ctx.user_name),
                role="authorized_group_self" if cross_window_group_self else "current_window",
            ),
            scope=row_scope,
            session_id=row_session_id,
            platform=clean_text(metadata.get("platform"), 80) or ctx.platform,
            group_id=row_group_id,
            visibility="group_public" if row_scope == "group" else "private_pair",
            sayability="indirect",
            reality_level="observed_utterance",
            lifecycle="raw_event",
            content=f"{prefix}：{content}",
            evidence=content,
            confidence=0.74,
            importance=0.42,
            review_status="auto",
            tags=["timeline", row_scope, event_type],
            metadata={"source": "time_window_timeline", "event_type": event_type,
                      "source_ref": f"timeline:{clean_text(row.get('id'), 100)}",
                      "owner_bot_id": clean_text(metadata.get("owner_bot_id"), 120),
                      "persona_id": clean_text(metadata.get("persona_id"), 120),
                      **extra_meta},
            created_at=clean_text(str(row.get("created_at") or occurred), 80),
            updated_at=clean_text(str(row.get("created_at") or occurred), 80),
            occurred_at=occurred,
            source_plugin="memory_companion",
        )

    def _slot_sections(self, slot_map: dict[str, list[Any]]) -> list[tuple[str, list[Any]]]:
        labels = {
            "time_window_timeline": "time_window_timeline",
            "open_loop": "open_loop",
            "self_timeline": "bot_self_timeline",
            "user_profile": "current_user_profile",
            "current_window": "current_window_memory",
            "conversation_summary": "conversation_continuity",
            "stable_memory": "stable_memory",
        }
        sections: list[tuple[str, list[Any]]] = []
        for key in ["time_window_timeline", "open_loop", "self_timeline", "user_profile", "current_window", "conversation_summary", "stable_memory"]:
            items = slot_map.get(key) or []
            if items:
                sections.append((labels[key], items))
        return sections

    @staticmethod
    def _conversation_memory_injection_note(
        slot_map: dict[str, list[Any]],
        *,
        recent_fact_context: str = "",
    ) -> str:
        count = len(slot_map.get("conversation_summary") or [])
        fact_guard = 1 if clean_text(recent_fact_context, 20) else 0
        return f"conversation_summary_hits={count}; raw_window_injection=0; recent_fact_guard={fact_guard}"

    def _filter_recent_context_rows(self, ctx: SessionContext, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        kept: list[dict[str, Any]] = []
        for row in rows:
            content = clean_text(row.get("content"), 2000)
            if self._timeline_content_is_internal_placeholder(content):
                continue
            kept.append(row)
        return kept

    def _timeline_content_is_internal_placeholder(self, content: str) -> bool:
        compact = clean_text(content, 500)
        if not compact:
            return False
        lowered = compact.lower()
        if compact.startswith("[SYSTEM:") or compact.startswith("【SYSTEM:"):
            return True
        return "user actively interrupted" in lowered or "partial output before interruption" in lowered

    async def note_identity(self, ctx: SessionContext) -> None:
        identities: list[dict[str, Any]] = []
        if ctx.user_id:
            now = utc_now()
            is_group = ctx.scope == "group" and bool(ctx.group_id)
            group_card = sanitize_display_name(ctx.group_card or (ctx.user_name if is_group else ""), 80)
            platform_nick = sanitize_display_name(ctx.platform_nickname, 80)
            user_aliases = list(
                dict.fromkeys(
                    cleaned
                    for raw in (ctx.user_name, group_card, platform_nick)
                    if (cleaned := sanitize_display_name(raw, 80))
                )
            )
            user_profile: dict[str, Any] = {
                "last_session": ctx.session_id,
                "last_scope": ctx.scope,
            }
            if platform_nick:
                user_profile["platform_nickname"] = platform_nick
            if is_group:
                if group_card:
                    user_profile["group_names"] = {
                        ctx.group_id: {"name": group_card, "updated_at": now}
                    }
                group_observed_aliases = list(
                    dict.fromkeys(
                        cleaned
                        for raw in (group_card, platform_nick, ctx.user_name)
                        if (cleaned := sanitize_display_name(raw, 80))
                    )
                )
                if group_observed_aliases:
                    user_profile["group_aliases"] = {ctx.group_id: group_observed_aliases}
            identities.append(
                {
                    "platform": ctx.platform,
                    "entity": EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="current_sender"),
                    "aliases": user_aliases,
                    "profile": user_profile,
                    "confidence": 0.7,
                }
            )
        if ctx.group_id:
            identities.append(
                {
                    "platform": ctx.platform,
                    "entity": EntityRef(kind="group", id=ctx.group_id, name=ctx.group_name, role="group"),
                    "profile": {"last_session": ctx.session_id},
                    "confidence": 0.7,
                }
            )
        if identities:
            await self.store.upsert_identities(identities)

    async def note_relationships(self, ctx: SessionContext, source_memory_id: str = "") -> None:
        if ctx.scope == "group" and ctx.user_id and ctx.group_id:
            await self.store.upsert_relationship(
                subject=EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="group_member"),
                object=EntityRef(kind="group", id=ctx.group_id, name=ctx.group_name, role="group"),
                relation_type="member_of_group",
                scope="group",
                session_id=ctx.session_id,
                group_id=ctx.group_id,
                visibility="group_public",
                evidence=clean_text(ctx.message_text, 500),
                confidence=0.8,
                review_status="auto",
                source_memory_id=source_memory_id,
                metadata={"observed_from": "group_message"},
            )

    def visibility_policy(self, *, admin_read_all: bool = False) -> VisibilityPolicy:
        return VisibilityPolicy(
            allow_self_timeline_everywhere=self.config.bool("visibility.allow_self_timeline_everywhere", True),
            allow_group_public_in_private=self.config.bool("visibility.allow_group_public_in_private", False),
            hide_pending_review=self.config.bool("visibility.hide_pending_review", True),
            include_raw_events=self.config.bool("memory_injection.include_raw_events", False),
            enable_acl_rules=self.config.bool("visibility.enable_acl_rules", True) and not admin_read_all,
            admin_read_all=admin_read_all,
        )

    def session_context_from_bridge(self, session_context: SessionContext | dict[str, Any] | None) -> SessionContext:
        if isinstance(session_context, SessionContext):
            return self._normalized_session_context(session_context)
        payload = session_context or {}
        normalized = normalize_session_context_fields(
            session_id=str(payload.get("session_id") or ""),
            scope=str(payload.get("scope") or "unknown"),
            platform=str(payload.get("platform") or ""),
            user_id=str(payload.get("user_id") or ""),
            group_id=str(payload.get("group_id") or ""),
        )
        return SessionContext(
            session_id=normalized["session_id"],
            scope=normalized["scope"],
            platform=normalized["platform"],
            user_id=normalized["user_id"],
            user_name=str(payload.get("user_name") or ""),
            group_id=normalized["group_id"],
            group_name=str(payload.get("group_name") or ""),
            bot_id=str(payload.get("bot_id") or ""),
            persona_id=str(payload.get("persona_id") or ""),
            message_id=str(payload.get("message_id") or ""),
            message_text=str(payload.get("message_text") or ""),
            strict_session_only=bool(payload.get("strict_session_only", False)),
            preferred_address=str(payload.get("preferred_address") or ""),
            preferred_address_locked=bool(payload.get("preferred_address_locked", False)),
            group_card=str(payload.get("group_card") or ""),
            platform_nickname=str(payload.get("platform_nickname") or ""),
        )

    def _normalized_session_context(self, ctx: SessionContext) -> SessionContext:
        normalized = normalize_session_context_fields(
            session_id=ctx.session_id,
            scope=ctx.scope,
            platform=ctx.platform,
            user_id=ctx.user_id,
            group_id=ctx.group_id,
        )
        return SessionContext(
            session_id=normalized["session_id"],
            scope=normalized["scope"],
            platform=normalized["platform"],
            user_id=normalized["user_id"],
            user_name=ctx.user_name,
            group_id=normalized["group_id"],
            group_name=ctx.group_name,
            bot_id=ctx.bot_id,
            persona_id=ctx.persona_id,
            subject_person_id=ctx.subject_person_id,
            identity_assurance=ctx.identity_assurance,
            message_id=ctx.message_id,
            message_text=ctx.message_text,
            strict_session_only=ctx.strict_session_only,
            preferred_address=ctx.preferred_address,
            preferred_address_locked=ctx.preferred_address_locked,
            group_card=ctx.group_card,
            platform_nickname=ctx.platform_nickname,
        )

    def stable_id(self, *parts: Any) -> str:
        raw = "|".join(clean_text(part, 500) for part in parts if part is not None)
        digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]
        return f"mem_{digest}"

    def _compute_time_of_day(self) -> str:
        """Compute time-of-day category for atmosphere hints."""
        try:
            hour = datetime.now(local_tz()).hour
        except Exception:
            return ""
        if 23 <= hour or hour < 4:
            return "late_night"
        if 4 <= hour < 7:
            return "dawn"
        if 7 <= hour < 11:
            return "early_morning"
        if 11 <= hour < 17:
            return "afternoon"
        if 17 <= hour < 20:
            return "evening"
        return "night"

    @staticmethod
    def _companion_v2_owns_relationship(
        ctx: SessionContext,
        *,
        companion_state: dict[str, Any] | None = None,
        event: Any = None,
        req: Any = None,
    ) -> bool:
        """Detect when private_companion V2 already owns relationship tone/profile context."""
        if isinstance(companion_state, dict) and companion_state.get("has_v2_relationship_context"):
            return True
        if companion_state is None and req is not None:
            detected = detect_private_companion_request(req)
            if detected.get("has_v2_relationship_context"):
                return True
        for target in (event, req):
            if target is None:
                continue
            for attr in (
                "private_companion_context",
                "companion_context",
                "memory_companion_context",
            ):
                payload = getattr(target, attr, None)
                if not isinstance(payload, dict):
                    continue
                rel_proj = payload.get("relationship_projection")
                if not isinstance(rel_proj, dict):
                    continue
                version = clean_text(rel_proj.get("version"), 24).lower()
                authority = clean_text(rel_proj.get("authority"), 80)
                if version == "v2" or authority == "private_companion.v2.relationship_profile":
                    return True
        return False

    def _maybe_record_persona_touch(
        self,
        ctx: SessionContext,
        results: list[Any],
        *,
        emotional_tone: str = "neutral",
        intimacy_level: float = 0.0,
        companion_state: dict[str, Any] | None = None,
        event: Any = None,
        req: Any = None,
    ) -> None:
        """Record a lightweight persona touch log from positive/resonant recall or warm interaction.

        Passive recall of historical memories must never subtract relationship momentum.
        """
        if self._companion_v2_owns_relationship(
            ctx,
            companion_state=companion_state,
            event=event,
            req=req,
        ):
            return
        message_id = clean_text(ctx.message_id, 160)
        if not message_id:
            return
        emotional_w = 0.0
        relationship_w = 0.0
        scar_w = 0.0
        positive_resonance = 0.0
        for item in results or []:
            memory = getattr(item, "memory", None)
            if memory is None:
                continue
            metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
            try:
                item_emotional_w = float(metadata.get("emotional_weight") or 0.0)
                item_relationship_w = float(metadata.get("relationship_weight") or 0.0)
                item_scar_w = float(metadata.get("scar_weight") or 0.0)
            except Exception:
                item_emotional_w = item_relationship_w = item_scar_w = 0.0
            emotional_w = max(emotional_w, item_emotional_w)
            relationship_w = max(relationship_w, item_relationship_w)
            scar_w = max(scar_w, item_scar_w)
            positive_resonance = max(
                positive_resonance,
                item_emotional_w * 0.5 + item_relationship_w * 0.3,
            )
        tone = clean_text(emotional_tone, 40).lower() or "neutral"
        try:
            intimacy = max(0.0, min(1.0, float(intimacy_level or 0.0)))
        except (TypeError, ValueError):
            intimacy = 0.0
        if positive_resonance >= 0.35 or emotional_w >= 0.50 or relationship_w >= 0.40:
            touch_type = "warm" if emotional_w >= 0.50 else "resonance"
        elif tone in {"warm", "playful", "nostalgic", "vulnerable"} or intimacy >= 0.35:
            touch_type = "warm" if tone in {"warm", "playful"} else "resonance"
            emotional_w = max(emotional_w, 0.45 if touch_type == "warm" else 0.35)
            relationship_w = max(relationship_w, intimacy)
        else:
            return
        self._update_relationship_phase_momentum(
            ctx,
            message_id=message_id,
            touch_type=touch_type,
            emotional_w=emotional_w,
            relationship_w=relationship_w,
            scar_w=scar_w,
            emotional_tone=tone,
            origin="memory_recall",
            companion_state=companion_state,
            event=event,
            req=req,
        )

    def _phase_key(self, ctx: SessionContext) -> str:
        identity = self._phase_identity(ctx)
        digest = hashlib.sha1(json_dumps(identity).encode("utf-8", errors="ignore")).hexdigest()[:24]
        return f"relationship_v2:{digest}"

    def _phase_identity(self, ctx: SessionContext) -> dict[str, str]:
        normalized = self._normalized_session_context(ctx)
        scope = clean_text(normalized.scope, 40) or "unknown"
        target_id = normalized.group_id if scope == "group" else normalized.user_id
        return {
            "platform": clean_text(normalized.platform, 80),
            "bot_id": clean_text(normalized.bot_id, 120),
            "scope": scope,
            "target_id": clean_text(target_id or normalized.session_id, 200),
            "member_id": clean_text(normalized.user_id, 120) if scope == "group" else "",
        }

    def _load_relationship_phase_state(self) -> None:
        try:
            if self._RELATIONSHIP_PHASE_FILE.exists():
                data = json_loads(self._RELATIONSHIP_PHASE_FILE.read_text(encoding="utf-8"), {})
                if isinstance(data, dict):
                    self._relationship_phase_state = data
                    self._cleanup_relationship_phase_state(force=True)
        except Exception:
            pass

    def _cleanup_relationship_phase_state(self, *, force: bool = False) -> None:
        """Bound persisted relationship state by age and count without touching active state."""

        now = time.time()
        if not force and now - self._relationship_phase_last_cleanup < 60.0:
            return
        self._relationship_phase_last_cleanup = now
        stale_keys: list[str] = []
        ranked: list[tuple[float, str]] = []
        for key, state in self._relationship_phase_state.items():
            if not isinstance(state, dict):
                stale_keys.append(key)
                continue
            updated_at = clean_text(state.get("updated_at"), 80)
            timestamp = 0.0
            if updated_at:
                dt = self._parse_iso(updated_at)
                if dt is not None:
                    timestamp = (dt - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
            if timestamp and now - timestamp > self._RELATIONSHIP_PHASE_STATE_TTL:
                stale_keys.append(key)
            else:
                ranked.append((timestamp, key))
        for key in stale_keys:
            self._relationship_phase_state.pop(key, None)
        overflow = len(ranked) - self._RELATIONSHIP_PHASE_STATE_MAX
        if overflow > 0:
            for _timestamp, key in sorted(ranked)[:overflow]:
                self._relationship_phase_state.pop(key, None)

    def _save_relationship_phase_state(self) -> None:
        """Persist relationship phases without serialising on the event loop.

        The document is small today but bounded at ``_RELATIONSHIP_PHASE_STATE_MAX``
        entries, so a write can grow into a multi-megabyte serialisation. Updates
        are coalesced into a background write; ``flush_relationship_phase_state``
        or shutdown flushes make the newest snapshot durable.
        """
        self._cleanup_relationship_phase_state()
        self._relationship_phase_writer.request()

    async def flush_relationship_phase_state(self) -> None:
        """Make the newest relationship snapshot durable without blocking the loop."""
        await self._relationship_phase_writer.flush_async()

    def _relationship_phase_snapshot(self) -> Any:
        return plain_json_copy(self._relationship_phase_state)

    def _get_relationship_phase(self, ctx: SessionContext) -> dict[str, Any]:
        identity = self._phase_identity(ctx)
        key = self._phase_key(ctx)
        if key not in self._relationship_phase_state and not identity["bot_id"]:
            matches = [
                state
                for state in self._relationship_phase_state.values()
                if isinstance(state, dict)
                and isinstance(state.get("_identity"), dict)
                and all(
                    state["_identity"].get(field, "") == identity[field]
                    for field in ("platform", "scope", "target_id", "member_id")
                )
            ]
            if len(matches) == 1:
                return matches[0]
        legacy_key = clean_text(f"{ctx.scope}:{ctx.current_target_id or ctx.session_id}", 120)
        if key not in self._relationship_phase_state and legacy_key in self._relationship_phase_state:
            self._relationship_phase_state[key] = self._relationship_phase_state.pop(legacy_key)
        if key not in self._relationship_phase_state:
            self._relationship_phase_state[key] = {
                "phase": "acquaintance",
                "momentum": 0.0,
                "last_transition_at": "",
                "touch_count": 0,
                "updated_at": utc_now(),
            }
        state = self._relationship_phase_state[key]
        state["_identity"] = identity
        return state

    def _peek_relationship_phase(self, ctx: SessionContext) -> dict[str, Any]:
        """Project an existing phase without creating or saving state."""
        fallback = {"observed": False, "phase": "unknown", "momentum_band": "unknown"}
        try:
            identity = self._phase_identity(ctx)
            key = self._phase_key(ctx)
            state = self._relationship_phase_state.get(key)
            if type(state) is not dict and not identity["bot_id"]:
                matches = [
                    candidate
                    for candidate in self._relationship_phase_state.values()
                    if type(candidate) is dict
                    and type(candidate.get("_identity")) is dict
                    and all(candidate["_identity"].get(field, "") == identity[field] for field in ("platform", "scope", "target_id", "member_id"))
                ]
                if len(matches) == 1:
                    state = matches[0]
            if type(state) is not dict:
                legacy_key = clean_text(f"{ctx.scope}:{ctx.current_target_id or ctx.session_id}", 120)
                legacy_state = self._relationship_phase_state.get(legacy_key)
                if type(legacy_state) is dict:
                    state = legacy_state
            if type(state) is not dict:
                return fallback
            phase = state.get("phase")
            momentum = state.get("momentum")
            touch_count = state.get("touch_count")
            if type(phase) is not str or phase not in self._PHASES:
                return fallback
            if type(momentum) not in {int, float} or type(momentum) is bool:
                return fallback
            if not math.isfinite(momentum):
                return fallback
            if type(touch_count) is not int:
                return fallback
        except Exception:
            return fallback
        momentum_band = "rising" if momentum >= 0.08 else "cooling" if momentum <= -0.08 else "steady"
        return {
            "observed": True,
            "phase": phase,
            "momentum_band": momentum_band,
            "touch_count": max(0, min(256, touch_count)),
        }

    def _update_relationship_phase_momentum(
        self,
        ctx: SessionContext,
        *,
        message_id: str = "",
        touch_type: str = "",
        emotional_w: float = 0.0,
        relationship_w: float = 0.0,
        scar_w: float = 0.0,
        emotional_tone: str = "neutral",
        origin: str = "interaction",
        companion_state: dict[str, Any] | None = None,
        event: Any = None,
        req: Any = None,
    ) -> bool:
        message_id = clean_text(message_id or ctx.message_id, 160)
        if not message_id:
            return False
        if (
            ctx.relationship_authority_source == "private_companion.relationship_score"
            or ctx.companion_expression_contract
            or self._companion_v2_owns_relationship(
                ctx,
                companion_state=companion_state,
                event=event,
                req=req,
            )
        ):
            return False
        state = self._get_relationship_phase(ctx)
        recent_ids = state.get("recent_touch_message_ids")
        if not isinstance(recent_ids, list):
            recent_ids = []
        recent_ids = [clean_text(item, 160) for item in recent_ids if clean_text(item, 160)]
        if message_id in recent_ids:
            return False
        delta = 0.0
        if touch_type == "warm":
            delta = 0.025 + emotional_w * 0.015
        elif touch_type == "resonance":
            delta = 0.02 + relationship_w * 0.01
        elif touch_type == "scar":
            if origin == "memory_recall":
                delta = 0.0
            else:
                delta = -0.05
                if emotional_tone == "vulnerable":
                    delta *= 0.5
        current_momentum = float(state.get("momentum", 0.0) or 0.0)
        if delta > 0.0 and current_momentum < 0.0:
            # 清理历史误判遗留的负动量（例如长期卡在 -0.3 的 acquaintance 状态），
            # 让正常正向互动可以自然爬升；高阶段真实负动量则平滑减半恢复而非一步清零。
            if state.get("phase", "acquaintance") == "acquaintance":
                current_momentum = 0.0
            else:
                current_momentum = current_momentum * 0.5
        state["momentum"] = max(
            self._PHASE_MOMENTUM_MIN,
            min(self._PHASE_MOMENTUM_MAX, current_momentum + delta),
        )
        state["touch_count"] = state.get("touch_count", 0) + 1
        recent_ids.append(message_id)
        state["recent_touch_message_ids"] = recent_ids[-self._RELATIONSHIP_TOUCH_HISTORY_LIMIT :]
        state["updated_at"] = utc_now()
        self._maybe_transition_phase(ctx, state)
        self._save_relationship_phase_state()
        return True

    def _maybe_transition_phase(self, ctx: SessionContext, state: dict[str, Any]) -> None:
        current = state.get("phase", "acquaintance")
        momentum = state.get("momentum", 0.0)
        try:
            idx = self._PHASES.index(current)
        except ValueError:
            idx = 0
        # Check upgrade
        if idx < len(self._PHASES) - 1:
            threshold = self._PHASE_THRESHOLDS[min(idx + 1, len(self._PHASE_THRESHOLDS) - 1)]
            if momentum >= threshold and state.get("touch_count", 0) >= 5:
                state["phase"] = self._PHASES[idx + 1]
                state["last_transition_at"] = utc_now()
                state["momentum"] = max(0.0, momentum - threshold * 0.5)
                logger.info(
                    "[MemoryCompanion] 关系阶段晋升: session=%s phase=%s->%s momentum=%.3f",
                    ctx.session_id, current, state["phase"], state["momentum"],
                )
        # Check downgrade (only if momentum very negative)
        if idx > 0 and momentum < self._PHASE_MOMENTUM_MIN * 0.8:
            state["phase"] = self._PHASES[idx - 1] if idx > 0 else current
            state["last_transition_at"] = utc_now()
            logger.info(
                "[MemoryCompanion] 关系阶段回退: session=%s phase=%s->%s momentum=%.3f",
                ctx.session_id, current, state["phase"], state["momentum"],
            )

    def _detect_address_phase(self, text: str) -> str:
        """Detect the address phase from user message text."""
        if not text:
            return ""
        lower = text.lower()
        for phase, terms in self._ADDRESS_TERMS.items():
            for term in terms:
                if term in lower:
                    return phase
        return ""

    def _update_address_evolution(
        self,
        ctx: SessionContext,
        text: str,
        *,
        companion_state: dict[str, Any] | None = None,
        event: Any = None,
        req: Any = None,
    ) -> None:
        """Track address evolution in the relationship phase state."""
        if (
            ctx.relationship_authority_source == "private_companion.relationship_score"
            or ctx.companion_expression_contract
            or self._companion_v2_owns_relationship(
                ctx,
                companion_state=companion_state,
                event=event,
                req=req,
            )
        ):
            return
        phase = self._detect_address_phase(text)
        if not phase:
            return
        state = self._get_relationship_phase(ctx)
        address_log = state.get("address_log")
        if not isinstance(address_log, list):
            address_log = []
            state["address_log"] = address_log
        current_phase = state.get("current_address_phase", "")
        if phase != current_phase:
            address_log.append({
                "ts": utc_now(),
                "phase": phase,
                "previous": current_phase,
            })
            if len(address_log) > 10:
                address_log[:] = address_log[-10:]
            state["current_address_phase"] = phase
            self._save_relationship_phase_state()

    def _address_hint_for_injection(
        self,
        ctx: SessionContext,
        *,
        companion_state: dict[str, Any] | None = None,
        event: Any = None,
        req: Any = None,
    ) -> str:
        """Generate address hint for injection context.

        Combines user-side address phase detection with bot-side address suggestions
        based on the current relationship phase, creating a bidirectional address
        evolution system.
        """
        preferred_address = clean_text(ctx.preferred_address, 80)
        if ctx.scope == "private" and ctx.preferred_address_locked and preferred_address:
            return (
                f"当前对象已明确固定称呼为“{preferred_address}”。需要直接称呼时只使用这一项，"
                "不必每句都带称呼；关系阶段建议、历史称呼、显示名和旧记忆只作识别资料，"
                "不能另造或追加亲昵称呼。若对方本轮明确要求改称呼，以本轮最新要求为准。"
            )
        if ctx.companion_expression_contract:
            return ""
        if ctx.relationship_authority_source == "private_companion.relationship_score":
            label = clean_text(ctx.companion_relationship_phase_label, 40) or clean_text(
                ctx.companion_relationship_phase_key,
                40,
            )
            tone = clean_text(ctx.companion_relationship_tone, 160)
            address = clean_text(ctx.companion_relationship_address_level, 120)
            return (
                f"陪伴插件是长期亲密度权威：当前阶段为“{label or '未标注'}”。"
                f"基础语气按“{tone or '自然、尊重当前节奏'}”，称呼尺度按“{address or '沿用已确认称呼'}”。"
                "Memory 仅提供记忆触动趋势和相关事实，不得用自身阶段另行升级称呼、语气或权限。"
            )
        if self._companion_v2_owns_relationship(
            ctx,
            companion_state=companion_state,
            event=event,
            req=req,
        ):
            return ""
        state = self._get_relationship_phase(ctx)
        user_address_phase = state.get("current_address_phase", "")
        relationship_phase = state.get("phase", "acquaintance")
        user_hints = {
            "casual": "对方用比较随意的语气称呼你，可以更放松地回应。",
            "intimate": "对方用了亲密称呼，记忆中如果有共同经历可以更自然地融入，用'我也记得'的语气。",
            "playful": "对方在开玩笑，可以用轻松的方式提起有趣的旧事。",
        }
        # A mismatch needs one calibrated instruction, not a concatenation of
        # contradictory address advice from different historical signals.
        if user_address_phase == "intimate" and relationship_phase in ("acquaintance", "familiar"):
            return "对方用了更亲密的称呼；自然接住这份亲近，但先保持轻量回应，不要直接翻共同历史或过度跟进。"
        if user_address_phase == "formal" and relationship_phase in ("close", "intimate", "deeply_bonded"):
            return "对方突然变正式了；自然配合对方当前的节奏，不主动加重亲密称呼。"
        if user_address_phase and user_address_phase != "formal":
            return user_hints.get(user_address_phase, "")
        bot_suggestion = self._BOT_ADDRESS_SUGGESTIONS.get(relationship_phase, {})
        return clean_text(bot_suggestion.get("hint"), 240)

    def _apply_scar_scene_gate(
        self,
        ctx: SessionContext,
        slot_map: dict[str, list[Any]],
        *,
        companion_bot_energy: float = 0.0,
        time_of_day: str = "",
    ) -> dict[str, list[Any]]:
        """Gate scar memories based on time-of-day and bot energy."""
        if not slot_map:
            return slot_map
        is_late_night = time_of_day in ("late_night", "dawn")
        low_energy = 0 < companion_bot_energy < 40
        if not is_late_night and not low_energy:
            return slot_map
        result: dict[str, list[Any]] = {}
        for slot, items in slot_map.items():
            gated: list[Any] = []
            for item in items or []:
                memory = getattr(item, "memory", None)
                if memory is None:
                    gated.append(item)
                    continue
                metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
                try:
                    scar_w = float(metadata.get("scar_weight") or 0.0)
                except Exception:
                    scar_w = 0.0
                if self._is_genuine_scar_memory(memory, metadata, scar_w) and (is_late_night or low_energy):
                    policy = clean_text(metadata.get("mention_policy"), 60)
                    if policy != "avoid_unless_asked":
                        metadata = dict(metadata)
                        if not metadata.get("_scene_gated"):
                            if "mention_policy" in metadata:
                                metadata["_persisted_mention_policy"] = metadata["mention_policy"]
                                metadata.pop("_persisted_mention_policy_missing", None)
                            else:
                                metadata["_persisted_mention_policy_missing"] = True
                                metadata.pop("_persisted_mention_policy", None)
                        metadata["mention_policy"] = "tone_only"
                        metadata["_scene_gated"] = True
                        try:
                            memory.metadata = metadata
                        except Exception:
                            pass
                gated.append(item)
            result[slot] = gated
        return result

    async def _apply_scar_scene_gate_async(
        self,
        ctx: SessionContext,
        slot_map: dict[str, list[Any]],
        *,
        companion_bot_energy: float = 0.0,
        time_of_day: str = "",
    ) -> dict[str, list[Any]]:
        """Deterministic scar scene gate + optional fast Laya/JEV monotonic sensitivity gate."""
        gated_map = self._apply_scar_scene_gate(
            ctx,
            slot_map,
            companion_bot_energy=companion_bot_energy,
            time_of_day=time_of_day,
        )
        if not gated_map:
            return gated_map
        engine = self._write_gate_engine()
        context = getattr(self, "context", None)
        if engine == "rules_only" or context is None:
            return gated_map
        candidates: list[tuple[Any, dict[str, Any], float, str]] = []
        for items in gated_map.values():
            for item in items or []:
                memory = getattr(item, "memory", None)
                if memory is None:
                    continue
                metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
                try:
                    scar_w = float(metadata.get("scar_weight") or 0.0)
                except Exception:
                    scar_w = 0.0
                if not self._is_genuine_scar_memory(memory, metadata, scar_w):
                    continue
                current_policy = clean_text(metadata.get("mention_policy"), 60)
                if current_policy == "avoid_unless_asked":
                    continue
                candidates.append((memory, metadata, scar_w, current_policy))
        if not candidates:
            return gated_map
        gates = self._write_gates()
        if not await gates.has_fast_decision_provider(context):
            return gated_map
        user_msg = clean_text(getattr(ctx, "message_text", ""), 400)
        sem = asyncio.Semaphore(3)

        async def _eval_one(
            memory: Any,
            scar_w: float,
            current_policy: str,
        ) -> Any:
            async with sem:
                return await gates.judge_scar_scene_sensitivity(
                    context=context,
                    engine=engine,
                    memory_content=clean_text(getattr(memory, "content", ""), 400),
                    user_message=user_msg,
                    scar_weight=scar_w,
                    time_of_day=time_of_day,
                    bot_energy=companion_bot_energy,
                    current_policy=current_policy,
                )

        verdicts = await asyncio.gather(
            *(_eval_one(memory, scar_w, current_policy) for memory, _meta, scar_w, current_policy in candidates)
        )
        for (memory, metadata, _scar_w, _current_policy), verdict in zip(candidates, verdicts):
            if verdict.tightened and verdict.policy in {"tone_only", "avoid_unless_asked"}:
                updated_meta = dict(metadata)
                if not updated_meta.get("_scene_gated"):
                    if "mention_policy" in updated_meta:
                        updated_meta["_persisted_mention_policy"] = updated_meta["mention_policy"]
                        updated_meta.pop("_persisted_mention_policy_missing", None)
                    else:
                        updated_meta["_persisted_mention_policy_missing"] = True
                        updated_meta.pop("_persisted_mention_policy", None)
                updated_meta["mention_policy"] = verdict.policy
                updated_meta["_scene_gated"] = True
                updated_meta["_scar_gate_source"] = verdict.source
                try:
                    memory.metadata = updated_meta
                except Exception:
                    pass
        return gated_map

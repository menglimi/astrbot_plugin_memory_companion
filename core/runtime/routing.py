"""Retrieval cache & search entrypoints, cross-window/recent-fact guards, recall gate evaluation, route decisions, contextual query anchor expansion, and slot filtering."""
from __future__ import annotations
import hashlib
import re
import time
from collections import Counter, OrderedDict, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from ..astrbot_compat import (
    is_static_begin_dialog_context_item,
    logger,
    retrieval_history_text,
)
from ..context_orchestrator import RetrievalIntent
from ..forward_extractor import strip_forward_digest_segments
from ..identity import session_target_id
from ..latency import MAX_MODEL_CALL_TIMEOUT_MS, bounded_model_call_timeout_ms
from ..laya_turn_bundle import extract_laya_turn_bundle
from ..local_time import local_tz
from ..models import SessionContext, clean_text, json_dumps, json_loads
from ..recall_gate import HybridRecallGate, RecallGateDecision, resolve_recall_gate_mode
from ..scope_envelope import ScopeEnvelope, normalize_persona_id
from ..time_intent import TimeIntent, parse_time_intent
from ..turn_signal import message_terms
from .common import (
    MemoryRouteDecision,
    SlotSearchOutcome,
    _HOOK_STAGE_TIMER,
    _RECENT_FACT_ASSERTION_MARKERS,
    _RECENT_FACT_PATTERNS,
    _TURN_RETRIEVAL_PATH_INFO,
    _TURN_TRACE_UNSET,
)


class ServiceRoutingMixin:
    """Retrieval cache & search entrypoints, cross-window/recent-fact guards, recall gate evaluation, route decisions, contextual query anchor expansion, and slot filtering."""

    async def _retrieval_cache_key(
        self,
        kind: str,
        query: str,
        ctx: SessionContext,
        top_k: int,
        *,
        admin_read_all: bool = False,
        time_intent: TimeIntent | None = None,
        slot_limits: dict[str, int] | None = None,
        capped_slots: set[str] | None = None,
        target_filter: Any = None,
    ) -> str:
        try:
            revision = await self._turn_memory_revision()
        except Exception:
            revision = ""
        if not revision:
            return ""
        knowledge_graph_enabled = self.config.bool(
            "knowledge_graph.retrieval_expansion_enabled", True
        )
        knowledge_revision = ""
        if knowledge_graph_enabled:
            kg_rev_fn = getattr(self.store, "knowledge_revision", None)
            if callable(kg_rev_fn):
                try:
                    knowledge_revision = await kg_rev_fn()
                except Exception:
                    knowledge_revision = ""
        time_payload = {}
        if time_intent is not None:
            time_payload = {
                "active": bool(time_intent.active),
                "label": clean_text(time_intent.label, 80),
                "start_at": clean_text(time_intent.start_at, 80),
                "end_at": clean_text(time_intent.end_at, 80),
                "summary_like": bool(time_intent.summary_like),
                "source": clean_text(time_intent.source, 80),
            }
        config_payload = {
            "retrieval_mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
            "rerank_provider_id": clean_text(self.config.get("retrieval.rerank_provider_id", ""), 160),
            "rerank_candidate_multiplier": self.config.int("retrieval.rerank_candidate_multiplier", 5),
            "rerank_candidate_limit": self.config.int("retrieval.rerank_candidate_limit", 32),
            "rerank_timeout_ms": bounded_model_call_timeout_ms(
                self.config.int("retrieval.rerank_timeout_ms", MAX_MODEL_CALL_TIMEOUT_MS)
            ),
            "latency_budget_ms": self.performance_plan().recall_latency_budget_ms,
            "query_vector_cache_ttl_seconds": self.config.float(
                "retrieval_advanced.query_vector_cache_ttl_seconds", 30.0
            ),
            "vector_precision": self._configured_vector_precision(),
            "embedding_enabled": self.config.bool("retrieval.embedding_enabled", False),
            "embedding_provider_id": clean_text(self.config.get("retrieval.embedding_provider_id", ""), 160),
            "embedding_candidate_limit": self.config.int("retrieval.embedding_candidate_limit", 1200),
            "embedding_top_k": self.config.int("retrieval.embedding_top_k", 32),
            "embedding_score_threshold": self.config.float("retrieval.embedding_score_threshold", 0.34),
            "embedding_weight": self.config.float("retrieval.embedding_weight", 0.55),
            # 这两个同样改「送进 embedding 的文本长度 / 调用期限」→ 改向量召回结果；
            # 默认值与引擎构造处（_embedding_timeout_ms() / 1200）逐字同口径。
            "embedding_timeout_ms": self._embedding_timeout_ms(),
            "embedding_max_text_chars": self.config.int("retrieval.embedding_max_text_chars", 1200),
            "non_conversation_budget": self.config.int(
                "retrieval_advanced.non_conversation_budget", 2
            ),
            # 下面六个 retrieval_advanced 旋钮直接改打分与候选筛选（引擎构造见
            # _retrieval_engine）。默认值与那里逐字一致；漏在缓存 key 外会让面板改完
            # 要等 TTL 过期才生效，看起来像「改了没反应」。
            "relax_keyword_min_hits": self.config.bool(
                "retrieval_advanced.relax_keyword_min_hits", False
            ),
            "proactive_message_score_penalty": self.config.float(
                "retrieval_advanced.proactive_message_score_penalty", 1.0
            ),
            "dedupe_content_ratio": self.config.float(
                "retrieval_advanced.dedupe_content_ratio", 0.0
            ),
            "anchor_floor_enabled": self.config.bool(
                "retrieval_advanced.anchor_floor_enabled", False
            ),
            "scope_bonus_scale": self.config.float(
                "retrieval_advanced.scope_bonus_scale", 0.2
            ),
            "mmr_redundancy_weight": self.config.float(
                "retrieval_advanced.mmr_redundancy_weight", 0.35
            ),
            # 来源主次三项 + 注册表：注册名集合参与「未声明来源恒 1.0」的判定，
            # 所以它同样影响结果，必须一起进 key。
            "source_surface_priority": str(
                self.config.get("retrieval_advanced.source_surface_priority", "equal")
            ),
            "source_surface_weight": self.config.float(
                "retrieval_advanced.source_surface_weight", 1.0
            ),
            "source_surface_weights": self._source_surface_weights(),
            "source_surface_registry": list(self._source_surface_names()),
            "current_window_candidate_limit": self.config.int("retrieval.current_window_candidate_limit", 600),
            "keyword_fallback_min_fts_candidates": self.config.int(
                "retrieval.keyword_fallback_min_fts_candidates", 80
            ),
            "knowledge_graph_enabled": knowledge_graph_enabled,
            "knowledge_graph_expansion_limit": self.config.int("knowledge_graph.expansion_limit", 12),
            "context_orchestration_enabled": self.config.bool("context_orchestration.enabled", True),
            "allow_self_timeline_everywhere": self.config.bool(
                "visibility.allow_self_timeline_everywhere", True
            ),
            "allow_group_public_in_private": self.config.bool(
                "visibility.allow_group_public_in_private", False
            ),
            "enable_acl_rules": self.config.bool("visibility.enable_acl_rules", True),
            "hide_pending_review": self.config.bool("visibility.hide_pending_review", True),
            "include_raw_events": self.config.bool("memory_injection.include_raw_events", False),
            "private_topology_enabled": self._scope_feature_enabled("private", "topology"),
            "group_topology_enabled": self._scope_feature_enabled("group", "topology"),
        }
        envelope = ScopeEnvelope.from_context(ctx)
        payload = {
            "kind": clean_text(kind, 40),
            "query": clean_text(query, 1400).lower(),
            "top_k": max(1, int(top_k or 1)),
            "admin_read_all": bool(admin_read_all),
            "ctx": {
                **envelope.cache_key_dict(),
                "bot_id": clean_text(ctx.bot_id, 120),
                "subject_person_id": clean_text(ctx.subject_person_id, 80),
                "identity_assurance": clean_text(ctx.identity_assurance, 40),
            },
            "time": time_payload,
            "target": (
                target_filter.cache_key_dict()
                if target_filter is not None and hasattr(target_filter, "cache_key_dict")
                else {}
            ),
            "slots": slot_limits or {},
            "capped_slots": sorted(clean_text(slot, 60) for slot in (capped_slots or set()) if clean_text(slot, 60)),
            "config": config_payload,
            "revision": revision,
            "knowledge_revision": knowledge_revision,
        }
        raw = json_dumps(payload)
        return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()

    def _get_retrieval_cache(self, cache_key: str) -> dict[str, Any] | None:
        if not cache_key:
            return None
        cache = self._retrieval_result_cache
        item = cache.get(cache_key)
        now = time.monotonic()
        if not isinstance(item, dict):
            self._retrieval_result_cache_stats["misses"] = self._retrieval_result_cache_stats.get("misses", 0) + 1
            return None
        if now - float(item.get("ts") or 0.0) > self._RETRIEVAL_RESULT_CACHE_TTL:
            cache.pop(cache_key, None)
            self._retrieval_result_cache_stats["misses"] = self._retrieval_result_cache_stats.get("misses", 0) + 1
            return None
        item["last_hit"] = now
        item["hits"] = int(item.get("hits") or 0) + 1
        self._retrieval_result_cache_stats["hits"] = self._retrieval_result_cache_stats.get("hits", 0) + 1
        return deepcopy(item.get("payload") or {})

    def _set_retrieval_cache(self, cache_key: str, payload: dict[str, Any]) -> None:
        if not cache_key or not isinstance(payload, dict):
            return
        cache = self._retrieval_result_cache
        now = time.monotonic()
        cache[cache_key] = {"ts": now, "last_hit": now, "hits": 0, "payload": deepcopy(payload)}
        if len(cache) <= self._RETRIEVAL_RESULT_CACHE_MAX:
            return
        stale = sorted(
            cache.items(),
            key=lambda pair: (
                int((pair[1] if isinstance(pair[1], dict) else {}).get("hits") or 0),
                float((pair[1] if isinstance(pair[1], dict) else {}).get("last_hit") or 0.0),
            ),
        )
        remove_count = max(1, len(cache) - self._RETRIEVAL_RESULT_CACHE_MAX)
        for key, _item in stale[:remove_count]:
            cache.pop(key, None)
        self._retrieval_result_cache_stats["evictions"] = self._retrieval_result_cache_stats.get("evictions", 0) + remove_count

    def invalidate_retrieval_cache(self) -> None:
        """Clear in-memory retrieval result cache after admin memory remediation."""
        self._retrieval_result_cache.clear()
        self._last_blocked_index = {}
        self._last_stage_timings_ms = {}
        self._last_intent_profile = {}

    async def _mark_injected_memories(self, memory_ids: list[str]) -> None:
        """Record passive injection telemetry for records present in the final request context.

        Passive injection tracks ``injection_count`` and ``last_injected_at``
        only; it deliberately does not increment ``access_count`` or inflate
        ``reinforcement_score``.
        """
        unique_ids: list[str] = []
        for value in memory_ids or []:
            memory_id = clean_text(value, 120)
            if memory_id and memory_id not in unique_ids:
                unique_ids.append(memory_id)
        marker = getattr(self.store, "mark_injected", None)
        if unique_ids and callable(marker):
            await marker(unique_ids)

    def _record_turn_retrieval_diagnostics(
        self,
        path_info: dict[str, Any],
        *,
        blocked_index: dict[str, Any] | None = None,
        stage_timings_ms: dict[str, Any] | None = None,
        intent_profile: dict[str, Any] | None = None,
    ) -> None:
        """Record coroutine-isolated turn diagnostics; update fallback only outside a turn scope."""
        self._last_retrieval_path_info = dict(path_info or {})
        if blocked_index is not None:
            blocked_copy = deepcopy(blocked_index)
            self._last_blocked_index = blocked_copy
        if stage_timings_ms is not None:
            timings_copy = dict(stage_timings_ms)
            self._last_stage_timings_ms = timings_copy
        if intent_profile is not None:
            intent_copy = dict(intent_profile)
            self._last_intent_profile = intent_copy

    async def search(
        self,
        query: str,
        ctx: SessionContext,
        top_k: int = 6,
        *,
        admin_read_all: bool = False,
        time_intent: TimeIntent | None = None,
    ):
        ctx = self._normalized_session_context(ctx)
        if not admin_read_all and not self._scope_feature_enabled(ctx, "recall"):
            self._record_turn_retrieval_diagnostics(
                {
                    "mode": "disabled",
                    "path": "skipped",
                    "reason": "scope_recall_disabled",
                    "scope": clean_text(ctx.scope, 40),
                    "slot_counts": {},
                    "slot_limits": {},
                    "capped_slots": [],
                }
            )
            return []
        cache_key = await self._retrieval_cache_key(
            "search",
            query,
            ctx,
            top_k,
            admin_read_all=admin_read_all,
            time_intent=time_intent,
        )
        cached = self._get_retrieval_cache(cache_key)
        if isinstance(cached, dict):
            results = deepcopy(cached.get("results") or [])
            engine = self._retrieval_validation_engine(admin_read_all=admin_read_all)
            results = await engine.revalidate_cached_results(results, ctx)
            path_info = dict(cached.get("path_info") or {})
            path_info["cache"] = "hit"
            self._record_turn_retrieval_diagnostics(path_info)
            return results
        engine = await self._retrieval_engine(ctx, admin_read_all=admin_read_all)
        results = await engine.search(query, ctx, top_k, time_intent=time_intent)
        path_info = dict(engine.last_path_info or {})
        path_info["cache"] = "miss"
        self._record_turn_retrieval_diagnostics(path_info)
        self._set_retrieval_cache(cache_key, {"results": deepcopy(results), "path_info": dict(path_info)})
        return results

    async def search_with_diagnostics(
        self,
        query: str,
        ctx: SessionContext,
        top_k: int = 6,
        *,
        admin_read_all: bool = False,
        time_intent: TimeIntent | None = None,
    ):
        ctx = self._normalized_session_context(ctx)
        if not admin_read_all and not self._scope_feature_enabled(ctx, "recall"):
            self._record_turn_retrieval_diagnostics(
                {
                    "mode": "disabled",
                    "path": "skipped",
                    "reason": "scope_recall_disabled",
                    "scope": clean_text(ctx.scope, 40),
                },
                blocked_index={},
                stage_timings_ms={},
                intent_profile={},
            )
            return [], []
        cache_key = await self._retrieval_cache_key(
            "diagnostics",
            query,
            ctx,
            top_k,
            admin_read_all=admin_read_all,
            time_intent=time_intent,
        )
        cached = self._get_retrieval_cache(cache_key)
        if isinstance(cached, dict):
            results = deepcopy(cached.get("results") or [])
            engine = self._retrieval_validation_engine(admin_read_all=admin_read_all)
            results = await engine.revalidate_cached_results(results, ctx)
            blocked = deepcopy(cached.get("blocked") or [])
            blocked = await engine.revalidate_cached_diagnostics(blocked, ctx)
            path_info = dict(cached.get("path_info") or {})
            path_info["cache"] = "hit"
            blocked_index = deepcopy(cached.get("blocked_index") or {})
            stage_timings = dict(path_info.get("stage_timings_ms") or {})
            intent_profile = dict(path_info.get("intent_profile") or {})
            self._record_turn_retrieval_diagnostics(
                path_info,
                blocked_index=blocked_index,
                stage_timings_ms=stage_timings,
                intent_profile=intent_profile,
            )
            return results, blocked
        engine = await self._retrieval_engine(ctx, admin_read_all=admin_read_all)
        results, blocked = await engine.search_with_diagnostics(query, ctx, top_k, time_intent=time_intent)
        path_info = dict(engine.last_path_info or {})
        path_info["cache"] = "miss"
        blocked_index = deepcopy(getattr(engine, "last_blocked_index", None) or {})
        stage_timings = dict(getattr(engine, "last_stage_timings_ms", None) or {})
        intent_profile = dict(getattr(engine, "last_intent_profile", None) or {})
        self._record_turn_retrieval_diagnostics(
            path_info,
            blocked_index=blocked_index,
            stage_timings_ms=stage_timings,
            intent_profile=intent_profile,
        )
        self._set_retrieval_cache(
            cache_key,
            {
                "results": deepcopy(results),
                "blocked": deepcopy(blocked),
                "blocked_index": deepcopy(blocked_index),
                "path_info": dict(path_info),
            },
        )
        return results, blocked

    async def search_context_slots_with_trace(
        self,
        query: str,
        ctx: SessionContext,
        top_k: int = 6,
        *,
        admin_read_all: bool = False,
        time_intent: TimeIntent | None = None,
        target_filter: Any = None,
        recall_depth: str = "normal",
        recent_turns: list[str] | tuple[str, ...] | None = None,
    ) -> SlotSearchOutcome:
        ctx = self._normalized_session_context(ctx)
        depth = clean_text(recall_depth, 24).lower()
        if depth not in {"light", "normal", "deep"}:
            depth = "normal"
        if not admin_read_all and not self._scope_feature_enabled(ctx, "recall"):
            path_info = {
                "mode": "disabled",
                "path": "skipped",
                "reason": "scope_recall_disabled",
                "scope": clean_text(ctx.scope, 40),
            }
            self._record_turn_retrieval_diagnostics(
                path_info, blocked_index={}, stage_timings_ms={}, intent_profile={},
            )
            return SlotSearchOutcome([], [], {}, path_info, {}, {}, {})
        slot_query = clean_text(query, 1000) or clean_text(ctx.message_text, 1000)
        slot_limits = self._slot_limits(top_k, query=slot_query, time_intent=time_intent)
        capped_slots = self._slot_capped_slots(
            slot_query,
            time_intent=time_intent,
            bot_id=ctx.bot_id,
        )
        cache_key = await self._retrieval_cache_key(
            "slots",
            query,
            ctx,
            top_k,
            admin_read_all=admin_read_all,
            time_intent=time_intent,
            slot_limits=slot_limits,
            capped_slots=capped_slots,
            target_filter=target_filter,
        )
        if depth != "normal":
            cache_key = f"{cache_key}:depth={depth}"
        if recent_turns:
            turns_digest = hashlib.blake2b(
                "\n".join(str(t) for t in recent_turns[:5]).encode("utf-8", errors="ignore"),
                digest_size=8,
            ).hexdigest()
            cache_key = f"{cache_key}:mtw={turns_digest}"
        cached = self._get_retrieval_cache(cache_key)
        if isinstance(cached, dict):
            results = deepcopy(cached.get("results") or [])
            engine = self._retrieval_validation_engine(admin_read_all=admin_read_all)
            results = await engine.revalidate_cached_results(results, ctx)
            if target_filter is not None and hasattr(target_filter, "matches_memory"):
                results = [item for item in results if target_filter.matches_memory(item.memory)]
            blocked = deepcopy(cached.get("blocked") or [])
            blocked = await engine.revalidate_cached_diagnostics(blocked, ctx)
            slot_map = deepcopy(cached.get("slot_map") or {})
            valid_by_id = {
                clean_text(getattr(item.memory, "id", ""), 120): item
                for item in results
                if clean_text(getattr(item.memory, "id", ""), 120)
            }
            slot_map = {
                slot: [
                    valid_by_id[memory_id]
                    for cached_item in items
                    if (memory_id := clean_text(getattr(getattr(cached_item, "memory", None), "id", ""), 120))
                    in valid_by_id
                ]
                for slot, items in slot_map.items()
                if isinstance(items, list)
            }
            slot_map = {slot: items for slot, items in slot_map.items() if items}
            path_info = dict(cached.get("path_info") or {})
            path_info["cache"] = "hit"
            path_info["slot_counts"] = {
                slot: len(items) for slot, items in slot_map.items()
            }
            blocked_index = deepcopy(cached.get("blocked_index") or {})
            stage_timings = dict(path_info.get("stage_timings_ms") or {})
            intent_profile = dict(path_info.get("intent_profile") or {})
            self._record_turn_retrieval_diagnostics(
                path_info,
                blocked_index=blocked_index,
                stage_timings_ms=stage_timings,
                intent_profile=intent_profile,
            )
            return SlotSearchOutcome(
                results, blocked, slot_map, path_info, blocked_index, stage_timings, intent_profile,
            )
        engine = await self._retrieval_engine(ctx, admin_read_all=admin_read_all)
        if depth == "light":
            engine.knowledge_graph_enabled = False
        if not self.config.bool("context_orchestration.enabled", True):
            diag_kwargs: dict[str, Any] = {
                "time_intent": time_intent,
                "target_filter": target_filter,
            }
            if recent_turns:
                diag_kwargs["recent_turns"] = recent_turns
            results, blocked = await engine.search_with_diagnostics(
                query,
                ctx,
                top_k,
                **diag_kwargs,
            )
            path_info = dict(engine.last_path_info or {})
            path_info["cache"] = "miss"
            blocked_index = deepcopy(getattr(engine, "last_blocked_index", None) or {})
            stage_timings = dict(getattr(engine, "last_stage_timings_ms", None) or {})
            intent_profile = dict(getattr(engine, "last_intent_profile", None) or {})
            slot_map = {"stable_memory": results}
            path_info.update({
                "slot_counts": {slot: len(items) for slot, items in slot_map.items()},
                "slot_limits": {},
                "capped_slots": [],
            })
            self._record_turn_retrieval_diagnostics(
                path_info,
                blocked_index=blocked_index,
                stage_timings_ms=stage_timings,
                intent_profile=intent_profile,
            )
            self._set_retrieval_cache(
                cache_key,
                {
                    "results": deepcopy(results),
                    "blocked": deepcopy(blocked),
                    "blocked_index": deepcopy(blocked_index),
                    "slot_map": deepcopy(slot_map),
                    "path_info": dict(path_info),
                },
            )
            return SlotSearchOutcome(
                results, blocked, slot_map, path_info, blocked_index, stage_timings, intent_profile,
            )
        slot_kwargs: dict[str, Any] = {
            "slot_limits": slot_limits,
            "total_limit": top_k,
            "time_intent": time_intent,
            "capped_slots": capped_slots,
            "target_filter": target_filter,
        }
        if recent_turns:
            slot_kwargs["recent_turns"] = recent_turns
        results, blocked, slot_map = await engine.search_by_slots(
            query,
            ctx,
            **slot_kwargs,
        )
        path_info = dict(engine.last_path_info or {})
        path_info["cache"] = "miss"
        blocked_index = deepcopy(getattr(engine, "last_blocked_index", None) or {})
        stage_timings = dict(getattr(engine, "last_stage_timings_ms", None) or {})
        intent_profile = dict(getattr(engine, "last_intent_profile", None) or {})
        actual_capped_slots = set(capped_slots)
        actual_capped_slots.update(
            clean_text(item.get("slot"), 60)
            for item in blocked
            if str(item.get("reason", "")).startswith("slot_capped:")
        )
        path_info.update({
            "slot_counts": {slot: len(items) for slot, items in slot_map.items()},
            "slot_limits": dict(slot_limits),
            "capped_slots": sorted(slot for slot in actual_capped_slots if slot),
        })
        self._record_turn_retrieval_diagnostics(
            path_info,
            blocked_index=blocked_index,
            stage_timings_ms=stage_timings,
            intent_profile=intent_profile,
        )
        self._set_retrieval_cache(
            cache_key,
            {
                "results": deepcopy(results),
                "blocked": deepcopy(blocked),
                "blocked_index": deepcopy(blocked_index),
                "slot_map": deepcopy(slot_map),
                "path_info": dict(path_info),
            },
        )
        return SlotSearchOutcome(
            results, blocked, slot_map, path_info, blocked_index, stage_timings, intent_profile,
        )

    async def search_context_slots(
        self,
        query: str,
        ctx: SessionContext,
        top_k: int = 6,
        *,
        admin_read_all: bool = False,
        time_intent: TimeIntent | None = None,
        target_filter: Any = None,
        recall_depth: str = "normal",
        recent_turns: list[str] | tuple[str, ...] | None = None,
    ):
        outcome = await self.search_context_slots_with_trace(
            query,
            ctx,
            top_k,
            admin_read_all=admin_read_all,
            time_intent=time_intent,
            target_filter=target_filter,
            recall_depth=recall_depth,
            recent_turns=recent_turns,
        )
        return outcome.results, outcome.blocked, outcome.slot_map

    async def _previous_context_gap_minutes(self, ctx: SessionContext) -> float | None:
        rows = await self._recent_timeline_cached(
            limit=1,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        rows = self._filter_rows_after_window_reset(ctx.session_id, rows)
        if not rows:
            return None
        timestamp = str(rows[0].get("occurred_at") or rows[0].get("created_at") or "")
        previous = self._parse_utc_datetime(timestamp)
        if previous is None:
            return None
        return max(0.0, (datetime.now(timezone.utc) - previous).total_seconds() / 60)

    def _parse_utc_datetime(self, value: str) -> datetime | None:
        text = clean_text(value, 80)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _local_time_label(value: Any) -> str:
        text = clean_text(value, 80)
        if not text:
            return ""
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _recent_fact_categories(text: Any) -> set[str]:
        compact = clean_text(text, 600)
        if not compact:
            return set()
        question_like = bool(re.search(r"[?？]|吗|是不是|有没有|什么时候|几点", compact))
        self_marker = bool(re.search(r"我|俺|咱|本人", compact))
        if question_like and not self_marker:
            return set()
        if question_like and re.search(
            r"你.{0,12}(?:吃|洗澡|冲澡|上班|下班|加班|到家|回家|回宿舍|休息|睡觉|睡醒)",
            compact,
        ):
            return set()
        assertive = any(marker in compact for marker in _RECENT_FACT_ASSERTION_MARKERS)
        if not assertive and not re.search(r"(?:了|啦|过|着|中)[~～。.!！]*$", compact):
            return set()
        return {name for name, pattern in _RECENT_FACT_PATTERNS if pattern.search(compact)}

    @staticmethod
    def _recent_fact_direct_text(value: Any) -> str:
        text = clean_text(value, 600)
        if not text:
            return ""
        text = text.split("[引用链上下文]", 1)[0]
        return clean_text(text, 180)

    @staticmethod
    def _message_explicitly_shares_private_context(text: Any) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        if re.search(r"(?:不要|别|不许|禁止|不能|不可以|拒绝).{0,16}(?:私聊|私信|小窗|单聊)", compact):
            return False
        if re.search(r"(?:私聊|私信|小窗|单聊).{0,16}(?:不要|别|不许|禁止|不能|不可以|拒绝).{0,12}(?:群|公开|说|提|发|同步|带)", compact):
            return False
        private_reference = r"(?:私聊|私信|小窗|单聊|单独聊)"
        group_destination = r"(?:群里|群聊|这个群|大家|公开)"
        private_then_group = re.search(
            rf"{private_reference}.{{0,24}}(?:带到|拿到|同步到|转到|发到|贴到|放到|接到|搬到|公开给|告诉).{{0,8}}{group_destination}",
            compact,
        )
        group_then_private = re.search(
            rf"{group_destination}.{{0,16}}(?:继续|接着|说|聊|同步|公开|提起|提到).{{0,20}}{private_reference}",
            compact,
        )
        private_in_group = re.search(
            rf"{private_reference}.{{0,20}}(?:在|到).{{0,6}}{group_destination}.{{0,12}}(?:继续|接着|说|聊|同步|公开|提起|提到)",
            compact,
        )
        return bool(private_then_group or group_then_private or private_in_group)

    def _cross_window_excluded_groups(self, ctx: SessionContext) -> frozenset[str]:
        raw = self._context_value(ctx, "cross_window_excluded_groups", "")
        if isinstance(raw, (list, tuple, set, frozenset)):
            items = [clean_text(item, 120) for item in raw]
        else:
            items = [clean_text(part, 120) for part in re.split(r"[,，;；\s]+", str(raw or ""))]
        return frozenset(item for item in items if item)

    async def _authorized_private_group_read_policy(self, ctx: SessionContext) -> dict[str, Any]:
        """Resolve whether a private reader may read only their own messages from authorized groups."""
        empty = {
            "enabled": False,
            "allow_all_groups": False,
            "allowed_groups": frozenset(),
            "denied_groups": frozenset(),
        }
        if (
            ctx.scope != "private"
            or ctx.strict_session_only
            or not clean_text(ctx.user_id, 120)
            or not clean_text(ctx.bot_id, 120)
            or not clean_text(ctx.platform, 80)
        ):
            return empty
        excluded = self._cross_window_excluded_groups(ctx)
        allow_all = self.config.bool("visibility.allow_group_public_in_private", False)
        denied: set[str] = set(excluded)
        allowed: set[str] = set()
        if self.config.bool("visibility.enable_acl_rules", True):
            if (
                not self.config.bool("scope_control.private_topology_enabled", True)
                or not self.config.bool("scope_control.group_topology_enabled", True)
            ):
                return empty
            rules = await self.store.list_acl_rules(
                owner_scope="group",
                reader_scope="private",
                reader_id=clean_text(ctx.user_id, 120),
                enabled_only=True,
            )
            for rule in rules:
                owner_id = clean_text(rule.get("owner_id"), 120)
                if not owner_id:
                    continue
                if clean_text(rule.get("effect"), 20).lower() == "deny":
                    denied.add(owner_id)
                else:
                    allowed.add(owner_id)
        effective_allowed = frozenset(allowed - denied)
        return {
            "enabled": bool(allow_all or effective_allowed),
            "allow_all_groups": allow_all,
            "allowed_groups": effective_allowed,
            "denied_groups": frozenset(denied),
        }

    async def _recent_cross_window_context(self, ctx: SessionContext) -> str:
        if bool(getattr(ctx, "strict_session_only", False)):
            return ""
        if not self._context_bool(ctx, "cross_window_recent_continuity_enabled", True):
            return ""
        if ctx.scope not in {"private", "group"}:
            return ""
        current_session_id = clean_text(ctx.session_id, 200)
        current_user_id = clean_text(ctx.user_id, 120)
        current_bot_id = clean_text(ctx.bot_id, 120)
        current_platform = clean_text(ctx.platform, 80).lower()
        if not current_session_id or not current_user_id or not current_bot_id or not current_platform:
            return ""

        envelope = ScopeEnvelope.from_context(ctx, owner_bot_id=current_bot_id)
        private_topology_enabled = self._scope_feature_enabled("private", "topology")
        group_topology_enabled = self._scope_feature_enabled("group", "topology")
        excluded_groups = self._cross_window_excluded_groups(ctx)
        current_group_id = clean_text(ctx.group_id, 120) or session_target_id(current_session_id, "group")
        routes: list[tuple[str, str, bool]] = []
        if ctx.scope == "private":
            if (
                private_topology_enabled
                and group_topology_enabled
                and self._context_bool(ctx, "cross_window_group_to_private_enabled", True)
            ):
                routes.append(("group", "近期群聊到当前私聊", True))
        elif ctx.scope == "group":
            if (
                private_topology_enabled
                and group_topology_enabled
                and self._context_bool(ctx, "cross_window_private_to_group_enabled", True)
                and self._message_explicitly_shares_private_context(ctx.message_text)
            ):
                routes.append(("private", "经当前用户本轮明确授权，从近期私聊到当前群聊", True))
            if (
                group_topology_enabled
                and self._context_bool(ctx, "cross_window_group_to_group_enabled", True)
                and (not current_group_id or current_group_id not in excluded_groups)
            ):
                routes.append(("group", "同一用户近期在其他群的公开发言到当前群", False))
        if not routes:
            return ""

        denied_owners: set[tuple[str, str]] = set()
        if self.config.bool("visibility.enable_acl_rules", True):
            reader_scope = ctx.scope
            reader_id = current_group_id if ctx.scope == "group" else current_user_id
            if reader_id:
                try:
                    acl_rules = await self.store.list_acl_rules(
                        reader_scope=reader_scope,
                        reader_id=reader_id,
                        enabled_only=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "[memory_companion] cross-window ACL lookup failed (%s); failing closed for %s:%s",
                        exc,
                        reader_scope,
                        reader_id,
                    )
                    return ""
                for rule in acl_rules or []:
                    if clean_text(rule.get("effect"), 20).lower() != "deny":
                        continue
                    o_scope = clean_text(rule.get("owner_scope"), 40).lower()
                    o_id = clean_text(rule.get("owner_id"), 160)
                    if o_scope and o_id:
                        denied_owners.add((o_scope, o_id))

        ttl_minutes = max(1, min(24 * 60, self._context_int(ctx, "cross_window_recent_minutes", 30)))
        event_limit = max(1, min(12, self._context_int(ctx, "cross_window_recent_event_limit", 6)))
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=ttl_minutes)
        current_reset_at = self.get_window_reset_at(current_session_id)

        for source_scope, direction, include_bot_responses in routes:
            rows = await self.store.recent_cross_window_timeline(
                source_scope=source_scope,
                current_session_id=current_session_id,
                since_at=cutoff.isoformat(timespec="seconds"),
                limit=max(32, event_limit * 8),
                bot_id=ctx.bot_id,
                subject_id=current_user_id,
                include_bot_responses=include_bot_responses,
                excluded_group_ids=tuple(excluded_groups) if source_scope == "group" else (),
            )
            if not rows:
                continue

            selected: list[dict[str, Any]] = []
            for row in rows:
                raw_metadata = row.get("metadata")
                metadata = raw_metadata if isinstance(raw_metadata, dict) else json_loads(raw_metadata, {})
                if not isinstance(metadata, dict):
                    continue
                if clean_text(metadata.get("owner_bot_id"), 120) != current_bot_id:
                    continue
                if clean_text(metadata.get("platform"), 80).lower() != current_platform:
                    continue
                row_persona_id = normalize_persona_id(metadata.get("persona_id"))
                if not envelope.persona_matches(row_persona_id, allow_legacy_empty=False):
                    continue
                participant_id = clean_text(metadata.get("participant_user_id"), 120)
                source_group_id = (
                    clean_text(row.get("object_id"), 120)
                    or session_target_id(clean_text(row.get("session_id"), 200), "group")
                ) if source_scope == "group" else ""
                if source_scope == "group" and excluded_groups:
                    if source_group_id and source_group_id in excluded_groups:
                        continue

                event_type = clean_text(row.get("event_type"), 40)
                subject_id = clean_text(row.get("subject_id"), 120)
                if denied_owners:
                    if source_scope == "group" and source_group_id and ("group", source_group_id) in denied_owners:
                        continue
                    if source_scope == "private":
                        source_private_id = (
                            participant_id
                            or (subject_id if event_type == "user_message" else clean_text(row.get("object_id"), 120))
                            or session_target_id(clean_text(row.get("session_id"), 200), "private")
                        )
                        if source_private_id and ("private", source_private_id) in denied_owners:
                            continue
                if not include_bot_responses and event_type == "bot_response":
                    # Group-to-group continuity carries only the same user's public
                    # words; the bot's own replies from another group stay there.
                    continue
                if event_type == "user_message":
                    if subject_id != current_user_id:
                        continue
                    if participant_id and participant_id != current_user_id:
                        continue
                    speaker = "当前用户"
                elif event_type == "bot_response":
                    if subject_id not in {current_bot_id, "self"}:
                        continue
                    if participant_id != current_user_id:
                        if not (
                            source_scope == "private"
                            and not participant_id
                            and clean_text(row.get("object_id"), 120) == current_user_id
                        ):
                            continue
                    speaker = "Bot"
                else:
                    continue

                occurred_at = self._parse_utc_datetime(
                    clean_text(row.get("occurred_at") or row.get("created_at"), 80)
                )
                if occurred_at is None or occurred_at < cutoff:
                    continue
                source_reset_at = self.get_window_reset_at(clean_text(row.get("session_id"), 200))
                reset_at = max(
                    (boundary for boundary in (current_reset_at, source_reset_at) if boundary is not None),
                    default=None,
                )
                if reset_at is not None and not self._timeline_row_after_reset(row, occurred_at, reset_at):
                    continue
                visible = self._sanitize_visible_timeline_text(row.get("content"))
                snippet = self._recent_fact_direct_text(visible)
                snippet = self.injection._redact_sensitive_text(snippet)
                if not snippet:
                    continue
                selected.append(
                    {
                        "occurred_at": occurred_at,
                        "speaker": speaker,
                        "text": clean_text(snippet, 160),
                    }
                )
                if len(selected) >= event_limit:
                    break

            if not selected:
                continue
            scope_note = (
                "仅含当前用户本人在其他群的公开发言片段（不含 Bot 回复与他人发言）。"
                if not include_bot_responses
                else "仅含当前用户与同一 Bot 的片段。"
            )
            lines = [f"方向：{direction}；有效窗口：近 {ttl_minutes} 分钟；{scope_note}"]
            for item in reversed(selected):
                local_time = item["occurred_at"].astimezone(local_tz()).strftime("%H:%M")
                lines.append(f"{local_time} {item['speaker']}：{item['text']}")
            return clean_text(" | ".join(lines), 1100)

        return ""

    async def _recent_fact_guard_context(self, ctx: SessionContext) -> str:
        if ctx.scope != "private" or not ctx.session_id or not ctx.user_id:
            return ""
        if not self._context_bool(ctx, "recent_fact_guard_enabled", True):
            return ""

        event_limit = max(8, min(80, self._context_int(ctx, "recent_fact_guard_event_limit", 24)))
        max_items = max(1, min(8, self._context_int(ctx, "recent_fact_guard_max_items", 4)))
        ttl_hours = max(1, min(24, self._context_int(ctx, "recent_fact_guard_hours", 3)))
        rows = await self._recent_timeline_cached(
            limit=event_limit,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.user_id,
            bot_id=ctx.bot_id,
        )
        if not rows:
            return ""

        envelope = ScopeEnvelope.from_context(ctx, owner_bot_id=self._bot_subject_id(ctx))
        if envelope.has_attribution_conflict:
            return ""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=ttl_hours)
        reset_at = self.get_window_reset_at(ctx.session_id)
        events: list[dict[str, Any]] = []
        for row in reversed(rows):
            event_type = clean_text(row.get("event_type"), 40)
            if event_type not in {"user_message", "bot_response"}:
                continue
            if event_type == "user_message" and clean_text(row.get("subject_id"), 120) != ctx.user_id:
                continue
            raw_metadata = row.get("metadata")
            metadata = raw_metadata if isinstance(raw_metadata, dict) else json_loads(raw_metadata, {})
            if not isinstance(metadata, dict):
                metadata = {}
            row_persona_id = normalize_persona_id(metadata.get("persona_id"))
            if not envelope.persona_matches(row_persona_id, allow_legacy_empty=False):
                continue
            if ctx.message_id and clean_text(row.get("message_id"), 120) == clean_text(ctx.message_id, 120):
                continue
            occurred_at = self._parse_utc_datetime(
                clean_text(row.get("occurred_at") or row.get("created_at"), 80)
            )
            if occurred_at is None or occurred_at < cutoff:
                continue
            if reset_at is not None and not self._timeline_row_after_reset(row, occurred_at, reset_at):
                continue
            text = self._recent_fact_direct_text(self._sanitize_visible_timeline_text(row.get("content")))
            if not text:
                continue
            categories = (
                self._recent_fact_categories(text)
                if event_type == "user_message"
                else {name for name, pattern in _RECENT_FACT_PATTERNS if pattern.search(text)}
            )
            events.append(
                {
                    "event_type": event_type,
                    "text": text,
                    "categories": categories,
                    "occurred_at": occurred_at,
                }
            )

        user_facts: list[dict[str, Any]] = []
        for item in events:
            if item["event_type"] != "user_message" or not item["categories"]:
                continue
            user_facts.append(dict(item))
        if not user_facts:
            return ""

        selected_newest: list[dict[str, Any]] = []
        covered_categories: set[str] = set()
        for fact in reversed(user_facts):
            if fact["categories"].issubset(covered_categories):
                continue
            selected_newest.append(fact)
            covered_categories.update(fact["categories"])
            if len(selected_newest) >= max_items:
                break
        selected = list(reversed(selected_newest))

        lines = [
            f"以下是同一私聊近 {ttl_hours} 小时的原始事实锚点，不是长期摘要；有更新时以较新的明确说法为准："
        ]
        for fact in selected:
            local_time = fact["occurred_at"].astimezone(local_tz()).strftime("%H:%M")
            user_text = self.injection._redact_sensitive_text(fact["text"])
            line = f"- {local_time} 用户明确说：{user_text}"
            acknowledgements = [
                item
                for item in events
                if item["event_type"] == "bot_response"
                and fact["categories"] & item["categories"]
                and fact["occurred_at"] <= item["occurred_at"] <= fact["occurred_at"] + timedelta(minutes=10)
            ]
            if acknowledgements:
                acknowledgement = min(acknowledgements, key=lambda item: item["occurred_at"])
                bot_text = self.injection._redact_sensitive_text(acknowledgement["text"])
                line += f"；Bot 随后已围绕此事回应：{bot_text}"
            lines.append(line)
        lines.append(
            "回复前留意准备询问的状态是否已经有答案；若 Bot 已有针对性回应，更自然的处理是承认刚才没接上，而不是说‘没看到’。"
        )
        return clean_text("\n".join(lines), 900)

    def _topic_shift_guard_reason(self, turn_signal: Any, rows: list[dict[str, Any]]) -> str:
        if turn_signal.low_information or turn_signal.context_dependent or not turn_signal.standalone_request:
            return ""
        current_terms = set(turn_signal.terms or [])
        if len(current_terms) < 2 or not rows:
            return ""
        recent_text = " ".join(clean_text(row.get("content"), 500) for row in rows if row.get("content"))
        recent_terms = set(message_terms(recent_text, limit=120))
        if not recent_terms:
            return ""
        overlap = current_terms & recent_terms
        if overlap:
            return ""
        preview_terms = "、".join(list(current_terms)[:8])
        return f"standalone_request_no_recent_overlap terms={preview_terms}"

    @property
    def _last_recall_gate_trace(self) -> dict[str, Any]:
        var = self.__dict__.get("_recall_gate_trace_var")
        if var is not None:
            val = var.get()
            if val is not _TURN_TRACE_UNSET:
                return val if isinstance(val, dict) else {}
        fallback = self.__dict__.get("_last_recall_gate_trace_fallback")
        return fallback if isinstance(fallback, dict) else {}

    @_last_recall_gate_trace.setter
    def _last_recall_gate_trace(self, value: dict[str, Any] | None) -> None:
        normalized = dict(value) if isinstance(value, dict) else {}
        var = self.__dict__.get("_recall_gate_trace_var")
        if var is not None:
            var.set(normalized)
        self.__dict__["_last_recall_gate_trace_fallback"] = normalized

    @property
    def _last_retrieval_path_info(self) -> dict[str, Any] | None:
        if _HOOK_STAGE_TIMER.get() is not None:
            return _TURN_RETRIEVAL_PATH_INFO.get()
        var = self.__dict__.get("_retrieval_path_info_var")
        if var is not None:
            val = var.get()
            if val is not _TURN_TRACE_UNSET:
                return val
        return self.__dict__.get("_last_retrieval_path_info_fallback")

    @_last_retrieval_path_info.setter
    def _last_retrieval_path_info(self, value: dict[str, Any] | None) -> None:
        if _HOOK_STAGE_TIMER.get() is not None:
            _TURN_RETRIEVAL_PATH_INFO.set(value)
        var = self.__dict__.get("_retrieval_path_info_var")
        if var is not None:
            var.set(value)
        self.__dict__["_last_retrieval_path_info_fallback"] = value

    def _record_session_recall_gate_trace(self, session_id: str, trace: dict[str, Any]) -> None:
        key = clean_text(session_id, 200)
        if not key:
            return
        store = self.__dict__.get("_recall_gate_traces_by_session")
        if not isinstance(store, OrderedDict):
            store = OrderedDict()
            self.__dict__["_recall_gate_traces_by_session"] = store
        store[key] = dict(trace)
        store.move_to_end(key)
        while len(store) > 128:
            store.popitem(last=False)

    def _recall_gate_explicit_signal(
        self,
        ctx: SessionContext,
        decision: MemoryRouteDecision,
        time_intent: TimeIntent,
        *,
        event: Any = None,
        req: Any = None,
        retrieval_query: str = "",
    ) -> bool:
        """Return True when an explicit recall tool or deep query signal bypasses short-turn gating."""
        if bool(getattr(event, "_memory_companion_explicit_recall", False)):
            return True
        if bool(getattr(req, "_memory_companion_explicit_recall", False)):
            return True
        if getattr(time_intent, "active", False):
            if getattr(time_intent, "source", "") != "today" or getattr(time_intent, "summary_like", False):
                return True
        if decision.layer in {
            "future_arrangement_chat",
            "shared_routine",
            "personalized_generation",
        }:
            return True
        text = clean_text(ctx.message_text, 1200) or clean_text(retrieval_query, 1200)
        if (
            self._message_has_long_term_recall_cue(text)
            or self._message_is_contextual_memory_request(text)
            or self._message_requests_memory_context(text)
            or self._message_requests_personalized_context(text)
            or self._message_requests_temporal_aggregate(text)
        ):
            return True
        contexts = getattr(req, "contexts", None)
        if isinstance(contexts, (list, tuple)) and contexts:
            tail = contexts[-1]
            role = tail.get("role") if isinstance(tail, Mapping) else getattr(tail, "role", "")
            tool_name = tail.get("name") if isinstance(tail, Mapping) else getattr(tail, "name", "")
            if str(role or "").lower() == "tool" and str(tool_name or "").startswith("memory_companion_"):
                return True
        return False

    @staticmethod
    def _recent_gate_messages(req: Any) -> list[str]:
        contexts = getattr(req, "contexts", None)
        if not isinstance(contexts, (list, tuple)):
            return []
        recent: list[str] = []
        for item in contexts[-6:]:
            if is_static_begin_dialog_context_item(item):
                continue
            role = item.get("role") if isinstance(item, Mapping) else getattr(item, "role", "")
            if role not in {"user", "assistant"}:
                continue
            content = item.get("content") if isinstance(item, Mapping) else getattr(item, "content", None)
            snippet = clean_text(retrieval_history_text(content), 160)
            if snippet:
                recent.append(f"{role}: {snippet}")
        return recent[-3:]

    async def _evaluate_recall_gate(
        self,
        ctx: SessionContext,
        decision: MemoryRouteDecision,
        time_intent: TimeIntent,
        *,
        event: Any = None,
        req: Any = None,
        retrieval_query: str = "",
    ) -> RecallGateDecision | None:
        """Evaluate the configurable semantic recall gate for hot-path recall preparation."""
        mode = resolve_recall_gate_mode(self.config)
        if mode == "off":
            off_trace = {
                "needs_recall": True,
                "recall_depth": "normal",
                "source": "disabled",
                "reason": "recall_gate_off",
                "mode": "off",
            }
            self._last_recall_gate_trace = off_trace
            self._record_session_recall_gate_trace(ctx.session_id, off_trace)
            return None
        explicit_recall = self._recall_gate_explicit_signal(
            ctx,
            decision,
            time_intent,
            event=event,
            req=req,
            retrieval_query=retrieval_query,
        )
        gate = getattr(self, "recall_gate", None)
        if not isinstance(gate, HybridRecallGate):
            gate = HybridRecallGate(self.config, context=getattr(self, "context", None))
            self.recall_gate = gate
        else:
            gate.config = self.config
            gate.context = getattr(self, "context", None)
        # Fall back to non-empty retrieval_query on image-only / quote-only /
        # forward-only turns whose ctx.message_text is empty so recall is not
        # mistakenly skipped as empty_message.
        gate_text = clean_text(ctx.message_text, 1200) or clean_text(retrieval_query, 1200)
        verdict = await gate.evaluate(
            gate_text,
            event=event,
            context=getattr(self, "context", None),
            scope=ctx.scope,
            explicit_recall=explicit_recall,
            recent_messages=self._recent_gate_messages(req),
        )
        trace = verdict.as_dict()
        self._last_recall_gate_trace = trace
        self._record_session_recall_gate_trace(ctx.session_id, trace)
        return verdict

    @staticmethod
    def _message_has_long_term_recall_cue(text: str) -> bool:
        """Return whether the text carries an explicit past/long-term recall cue."""
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        markers = (
            "之前",
            "以前",
            "那次",
            "当时",
            "当年",
            "上次",
            "还记得",
            "记得之前",
            "记得上次",
            "你记得吗",
            "我说过",
            "你忘了",
            "记不记得",
            "还记不记得",
            "想起之前",
            "往事",
            "过去",
            "回忆",
            "沿用",
            "老样子",
            "按我喜欢",
            "按我的",
            "我的偏好",
            "我喜欢的",
            "我常用",
            "我的设定",
            "我的人设",
            "我叫什么",
            "你知道我",
            "我们说过",
            "remember",
            "lasttime",
            "asbefore",
        )
        return any(marker in compact for marker in markers)

    def _memory_route_decision(
        self,
        ctx: SessionContext,
        turn_signal: Any,
        time_intent: TimeIntent,
        *,
        route_text: str = "",
        isolate_request_context: bool = False,
        topic_shift_reason: str = "",
        directed_at_bot: bool = False,
        ) -> MemoryRouteDecision:
        text = clean_text(route_text or ctx.message_text, 1200)
        vague_recent_followup = self._message_is_vague_recent_followup(text)
        recent_context_request = self._message_requests_recent_context(text)
        temporal_request = self._message_requests_temporal_aggregate(text) or (time_intent.active and time_intent.summary_like)
        long_term_recall_cue = self._message_has_long_term_recall_cue(text)
        explicit_memory = (
            (
                (self._message_is_contextual_memory_request(text) or long_term_recall_cue)
                and (not vague_recent_followup or long_term_recall_cue)
                and (not recent_context_request or long_term_recall_cue)
            )
            or temporal_request
        )
        personalized_context = self._message_requests_personalized_context(text)
        lightweight_generation = self._message_is_lightweight_generation_request(text)
        personalized_generation = personalized_context and (
            lightweight_generation or self._message_is_personalized_generation_request(text)
        )
        correction = (
            clean_text(getattr(turn_signal, "kind", ""), 40) == "correction"
            or self._looks_like_user_correction_text(text)
        )
        if time_intent.active and time_intent.decision_source in {
            "laya_bundle",
            "laya_standalone",
            "aux_llm",
            "explicit_scope",
        }:
            return MemoryRouteDecision(
                layer="time_window",
                query_mode="current_message",
                allow_contextual_expansion=False,
                guard_lines=[f"- 当前消息包含时间窗口：{time_intent.display_range}；只围绕该时间范围组织记忆。"],
            )
        if self._message_is_future_arrangement_question(text, bot_id=ctx.bot_id):
            return MemoryRouteDecision(
                layer="future_arrangement_chat",
                query_mode="current_message",
                allow_contextual_expansion=False,
                guard_lines=[
                    "- 当前消息在确认未来安排；优先使用 Bot 自身日程、明确承诺或当前对话里已经说清的安排。",
                    "- 群聊多人内容和旧摘要可以帮助理解气氛，但不能证明 Bot 或当前对象明天要做什么。",
                    "- 证据不足时可以自然推测或反问，但要保留不确定感；不要把推测说成“你又忘了”式共同历史。",
                ],
            )
        if time_intent.active:
            return MemoryRouteDecision(
                layer="time_window",
                query_mode="current_message",
                allow_contextual_expansion=False,
                guard_lines=[f"- 当前消息包含时间窗口：{time_intent.display_range}；只围绕该时间范围组织记忆。"],
            )
        if recent_context_request and not explicit_memory:
            return MemoryRouteDecision(
                layer="recent_context",
                query_mode="current_message",
                allow_contextual_expansion=False,
                suppress_long_memory=True,
                suppress_reason="recent_context_request",
                guard_lines=["- 当前消息询问或承接近端原始上下文；优先依据 AstrBot 原始上下文，不主动召回长期记忆。"],
            )
        if self._message_is_shared_routine_invocation(text):
            return MemoryRouteDecision(
                layer="shared_routine",
                query_mode="current_message",
                allow_contextual_expansion=False,
                guard_lines=[
                    "- 当前消息可能是双方约定俗成的例行互动简称，也可能只是普通状态确认；结合当前上下文和直接相关记忆判断。",
                    "- 如果多条可靠记忆对简称含义给出一致线索，可以自然承接；不要仅因处于夜间或休息状态就忽略这些线索。",
                    "- 证据不足、只有单条弱线索或彼此矛盾时，简短自然地确认含义；只使用必要信息，不复述密码、无关私密细节或旧检查结果。",
                ],
            )
        if personalized_generation and not explicit_memory:
            return MemoryRouteDecision(
                layer="personalized_generation",
                query_mode="current_message",
                allow_contextual_expansion=False,
                guard_lines=["- 当前消息需要个性化创作；只使用与当前发言者或明确对象直接相关的画像和记忆，不要顺带展开无关旧事。"],
            )
        if lightweight_generation and not explicit_memory:
            return MemoryRouteDecision(
                layer="standalone_generation",
                query_mode="current_message",
                allow_contextual_expansion=False,
                suppress_long_memory=True,
                suppress_reason="standalone_generation_request",
                guard_lines=["- 当前消息是独立的轻量创作请求；直接完成当前请求，不主动翻出旧聊天、用户画像或跨窗口记忆。"],
            )
        if correction and not explicit_memory:
            return MemoryRouteDecision(
                layer="current_correction",
                query_mode="current_message",
                allow_contextual_expansion=False,
                suppress_long_memory=True,
                suppress_reason=f"current_correction:{getattr(turn_signal, 'reason', '') or 'correction'}",
                guard_lines=["- 当前消息是低信息纠错/否定；只回应纠正本身，不主动召回或延续旧长期记忆。"],
            )
        if self._message_is_casual_current_state_question(text) and not explicit_memory:
            return MemoryRouteDecision(
                layer="current_state_chat",
                query_mode="current_message",
                allow_contextual_expansion=False,
                guard_lines=["- 当前消息是当前状态寒暄/询问；只能使用近期且直接命中当前状态的记忆，不要用旧长期记忆回答今天、现在或此刻的状态。"],
            )
        if bool(getattr(turn_signal, "low_information", False)) and not explicit_memory:
            reason = f"low_information_turn:{getattr(turn_signal, 'kind', 'unknown')}:{getattr(turn_signal, 'reason', '')}"
            return MemoryRouteDecision(
                layer="low_information",
                query_mode="current_message",
                allow_contextual_expansion=False,
                suppress_long_memory=self._context_bool(ctx, "suppress_memory_on_low_information", True),
                suppress_reason=reason,
                guard_lines=["- 当前消息信息量较低；优先贴着当前消息与原始短上下文，不主动展开长期记忆。"],
            )
        if (
            bool(getattr(turn_signal, "context_dependent", False))
            and not explicit_memory
            and not directed_at_bot
        ):
            return MemoryRouteDecision(
                layer="short_context_followup",
                query_mode="current_message",
                allow_contextual_expansion=False,
                suppress_long_memory=True,
                suppress_reason="context_dependent_short_followup",
                guard_lines=["- 当前消息依赖最近原始对话承接；不要把旧长期记忆当成新检索目标。"],
            )
        if isolate_request_context and not explicit_memory:
            reason = "topic_shift_guard:long_term_memory_suppressed" if topic_shift_reason else "isolated_current_request"
            return MemoryRouteDecision(
                layer="isolated_current_request",
                query_mode="current_message",
                allow_contextual_expansion=False,
                suppress_long_memory=bool(topic_shift_reason) and self._context_bool(ctx, "suppress_memory_on_topic_shift", True),
                suppress_reason=reason,
                guard_lines=[
                    "- 当前消息被判定为新的独立请求；不要让原始历史或联动插件中的旧话题主导当前任务。",
                    "- 仍要留意同一会话近期明确事实，尽量别重复询问已经回答的问题，也别和刚发生的事情打架。",
                ],
            )
        return MemoryRouteDecision(
            layer="memory_retrieval",
            query_mode=str(self.config.get("context_orchestration.query_mode", "") or "current_message"),
            allow_contextual_expansion=True,
        )

    async def _expand_contextual_retrieval_intent(
        self,
        ctx: SessionContext,
        intent: RetrievalIntent,
        turn_signal: Any,
        *,
        req: Any = None,
    ) -> RetrievalIntent:
        if not self.config.bool("context_orchestration.contextual_query_expansion_enabled", True):
            return intent
        query = clean_text(intent.query or ctx.message_text, 1400)
        if parse_time_intent(query).active:
            return intent
        if not query or not self._should_expand_contextual_query(query, turn_signal):
            return intent
        limit = self.config.int(
            "conversation_memory.recent_events_for_followup",
            self.config.int("context_orchestration.contextual_query_recent_events", 12),
        )
        live_contexts = [
            item
            for item in (getattr(req, "contexts", None) or [])
            if not is_static_begin_dialog_context_item(item)
        ]
        rows = []
        for item in reversed(live_contexts[-max(1, limit):]):
            role = item.get("role") if isinstance(item, dict) else getattr(item, "role", "")
            content = item.get("content") if isinstance(item, dict) else getattr(item, "content", None)
            if role not in {"user", "assistant"}:
                continue
            text = clean_text(retrieval_history_text(content), 2000)
            if text:
                rows.append({"event_type": "bot_response" if role == "assistant" else "user_message", "content": text})
        if not rows:
            rows = await self._recent_timeline_cached(
                limit=limit, scope=ctx.scope, session_id=ctx.session_id, entity_id=ctx.current_target_id,
                bot_id=ctx.bot_id,
            )
            rows = self._filter_rows_after_window_reset(ctx.session_id, rows)
            rows = [
                {**row, "content": text}
                for row in rows
                if (text := clean_text(retrieval_history_text(row.get("content")), 2000))
            ]
        if not self._recent_context_supports_memory_expansion(query, rows, turn_signal):
            return intent
        anchors = self._contextual_query_anchors(
            query,
            rows,
            limit=self.config.int("context_orchestration.contextual_query_anchor_limit", 8),
        )
        if not anchors:
            return intent
        current_anchors = self._anchor_terms_for_text(query)
        replace_current = self._should_replace_current_query_with_anchors(query, turn_signal, current_anchors)
        query_parts = [*current_anchors, *anchors] if replace_current else [query, *anchors]
        expanded_query = clean_text(" ".join(dict.fromkeys(part for part in query_parts if clean_text(part, 80))), 1400)
        if not expanded_query or expanded_query == query:
            return intent
        intent.query = expanded_query
        intent.source = "contextual" if intent.source == "message" else f"{intent.source}+contextual"
        intent.query_mode = "contextual_expanded"
        intent.keywords = list(dict.fromkeys([*intent.keywords, *anchors]))[:12]
        note = "连续对话补全：" + "、".join(anchors[:6])
        intent.notes = list(dict.fromkeys([*intent.notes, note]))[:6]
        return intent

    def _should_expand_contextual_query(self, query: str, turn_signal: Any) -> bool:
        if self._message_has_explicit_memory_target(query):
            return False
        if self._looks_like_user_correction_text(query) and not self._message_is_contextual_memory_request(query):
            return False
        if bool(getattr(turn_signal, "standalone_request", False)) and not self._message_is_contextual_memory_request(query):
            return False
        # A small number of extracted anchors does not make a complete recall
        # question a follow-up. Keep its query intact; the reply model can use
        # the visible conversation to choose semantic follow-up searches.
        return bool(
            getattr(turn_signal, "low_information", False)
            or getattr(turn_signal, "context_dependent", False)
        )

    def _should_replace_current_query_with_anchors(self, query: str, turn_signal: Any, anchors: list[str]) -> bool:
        compact = re.sub(r"\s+", "", clean_text(query, 500)).lower()
        # Keep the user's explicit memory intent in the retrieval query.  A
        # follow-up such as "还记得水蜜桃是什么情况吗" may be context-dependent,
        # but replacing it with recent dialogue anchors removes the recall
        # markers and reintroduces the multi-term keyword gate.
        if self._message_is_contextual_memory_request(compact):
            return False
        if bool(getattr(turn_signal, "low_information", False)):
            return True
        if bool(getattr(turn_signal, "context_dependent", False)) and (len(anchors) <= 2 or len(compact) <= 8):
            return True
        return len(compact) <= 12 and len(anchors) <= 2

    def _recent_context_supports_memory_expansion(
        self,
        query: str,
        rows: list[dict[str, Any]],
        turn_signal: Any,
    ) -> bool:
        if self._message_is_contextual_memory_request(query) or self._looks_like_user_correction_text(query):
            return True
        if not (bool(getattr(turn_signal, "low_information", False)) or bool(getattr(turn_signal, "context_dependent", False))):
            return False
        # Low-information follow-ups like "还有的吧" should only inherit a memory
        # search scene while that scene is still live in the newest turns.
        for row in (rows or [])[:3]:
            text = clean_text(strip_forward_digest_segments(row.get("content")), 600)
            if not text:
                continue
            speaker_is_user = clean_text(row.get("event_type"), 40) != "bot_response" and clean_text(row.get("subject_id"), 80) != "self"
            if speaker_is_user and self._message_is_contextual_memory_request(text):
                return True
            if speaker_is_user and self._looks_like_user_correction_text(text):
                return True
        return False

    def _contextual_query_anchors(
        self,
        query: str,
        rows: list[dict[str, Any]],
        *,
        limit: int,
    ) -> list[str]:
        current_terms = set(self._anchor_terms_for_text(query))
        scores: dict[str, float] = {}
        by_term_rows: dict[str, set[int]] = defaultdict(set)
        by_term_roles: dict[str, set[str]] = defaultdict(set)
        correction_terms: set[str] = set()
        memory_request_terms: set[str] = set()
        newest_support_index = 999
        relevant_indices = self._contextual_anchor_row_indices(rows)
        for index, row in enumerate(rows or []):
            if relevant_indices and index not in relevant_indices:
                continue
            raw_text = clean_text(row.get("content"), 900)
            if not raw_text:
                continue
            event_type = clean_text(row.get("event_type"), 40)
            speaker_is_user = event_type != "bot_response" and clean_text(row.get("subject_id"), 80) != "self"
            own_text = clean_text(strip_forward_digest_segments(row.get("content")), 900) if speaker_is_user else raw_text
            text = own_text if speaker_is_user else raw_text
            if not text:
                continue
            correction = speaker_is_user and self._looks_like_user_correction_text(own_text)
            memory_request = speaker_is_user and self._message_is_contextual_memory_request(own_text)
            if correction or memory_request:
                newest_support_index = min(newest_support_index, index)
            recency = 1.0 / (1.0 + index * 0.18)
            role_weight = 1.0 if speaker_is_user else 0.32
            if correction:
                role_weight *= 2.9
            elif memory_request and speaker_is_user:
                role_weight *= 1.45
            terms = self._anchor_terms_for_text(text)
            row_terms = set(terms)
            for term in row_terms:
                by_term_rows[term].add(index)
                by_term_roles[term].add("user" if speaker_is_user else "bot")
            if correction:
                correction_terms.update(row_terms)
            if memory_request:
                memory_request_terms.update(row_terms)
            for term in self._anchor_terms_for_text(text):
                term_role_weight = role_weight
                if not speaker_is_user and term not in current_terms:
                    term_role_weight *= 0.48
                quality = max(0.1, self._anchor_term_quality(term))
                score = quality * term_role_weight * recency
                if term in current_terms:
                    score += 1.8
                if correction:
                    score += 1.65
                elif memory_request:
                    score += 0.55
                scores[term] = scores.get(term, 0.0) + score
        if not scores:
            return []
        for term, row_set in by_term_rows.items():
            roles = by_term_roles.get(term, set())
            if "user" in roles and "bot" in roles:
                scores[term] = scores.get(term, 0.0) + 0.9
            if len(row_set) >= 2:
                scores[term] = scores.get(term, 0.0) + min(1.2, 0.35 * len(row_set))
            if term in correction_terms:
                scores[term] = scores.get(term, 0.0) + 1.35
            if term in memory_request_terms:
                scores[term] = scores.get(term, 0.0) + 0.45
            if "bot" in roles and "user" not in roles and len(row_set) <= 1 and term not in current_terms:
                scores[term] = scores.get(term, 0.0) * 0.42
            if newest_support_index != 999 and min(row_set or {999}) > newest_support_index + 5:
                scores[term] = scores.get(term, 0.0) * 0.65
        ordered = sorted(
            scores.items(),
            key=lambda item: (-item[1], -self._anchor_term_quality(item[0]), -len(item[0]), item[0]),
        )
        selected: list[str] = []
        for term, score in ordered:
            if score < 0.75:
                continue
            if self._anchor_redundant_with_selected(term, selected):
                continue
            selected.append(term)
            if len(selected) >= max(1, int(limit or 1)):
                break
        return selected

    def _contextual_anchor_row_indices(self, rows: list[dict[str, Any]]) -> set[int]:
        support: set[int] = set()
        for index, row in enumerate(rows or []):
            text = clean_text(strip_forward_digest_segments(row.get("content")), 800)
            if not text:
                continue
            speaker_is_user = clean_text(row.get("event_type"), 40) != "bot_response" and clean_text(row.get("subject_id"), 80) != "self"
            if (speaker_is_user and self._message_is_contextual_memory_request(text)) or (speaker_is_user and self._looks_like_user_correction_text(text)):
                support.add(index)
        if not support:
            return set()
        relevant: set[int] = set()
        for index in support:
            for nearby in range(max(0, index - 2), min(len(rows or []), index + 4)):
                relevant.add(nearby)
        return relevant

    def _anchor_terms_for_text(self, text: str) -> list[str]:
        normalized = clean_text(text, 900).lower()
        if not normalized:
            return []
        candidates: dict[str, float] = {}
        first_seen: dict[str, int] = {}
        order = 0

        def add(term: str, bonus: float = 0.0) -> None:
            nonlocal order
            cleaned = self._trim_anchor_boundaries(clean_text(term, 80).lower())
            if self._is_contextual_anchor_noise(cleaned):
                return
            quality = self._anchor_term_quality(cleaned) + bonus
            if quality <= 0.65:
                return
            if cleaned not in first_seen:
                first_seen[cleaned] = order
                order += 1
            candidates[cleaned] = max(candidates.get(cleaned, 0.0), quality)

        for token in re.findall(r"[a-z0-9_]{2,}", normalized):
            add(token, 0.2)

        compact = re.sub(r"[\s,，。.!！~～…、:：;；\"'“”‘’()（）\[\]【】<>《》]+", "", normalized)
        for block in re.findall(r"[\u4e00-\u9fff]+", compact):
            if len(block) <= 1:
                continue
            for segment in self._anchor_candidate_segments(block):
                if len(segment) <= 1:
                    continue
                if 2 <= len(segment) <= 6:
                    add(segment, 0.45 if len(segment) >= 3 else 0.0)
                max_size = min(6, len(segment))
                for size in range(max_size, 1, -1):
                    for index in range(0, len(segment) - size + 1):
                        chunk = segment[index : index + size]
                        add(chunk, 0.18 if size >= 3 else 0.0)

        if not candidates:
            return []
        frequency = Counter(self._trim_anchor_boundaries(term) for term in message_terms(text, limit=160))
        scored = [
            (
                term,
                score + min(0.8, frequency.get(term, 0) * 0.18),
            )
            for term, score in candidates.items()
        ]
        scored.sort(key=lambda item: (-item[1], first_seen.get(item[0], 9999), -len(item[0]), item[0]))

        selected: list[str] = []
        for term, _score in scored:
            if self._anchor_redundant_with_selected(term, selected):
                continue
            selected.append(term)
            if len(selected) >= 40:
                break
        return selected

    @staticmethod
    def _anchor_candidate_segments(block: str) -> list[str]:
        if not block:
            return []
        pieces = re.split(
            r"(?:为什么|怎么|什么|哪个|哪次|多少|是不是|有没有|就是|当时|之前|以前|上次|那次|刚才|"
            r"你再|再来|继续|接着|想想|想起|记得|回忆|明明|原来|其实|应该|不是|不对|错了|"
            r"我才|才说|说的是|说你是|说我是|叫你|叫我|问你|问我|告诉|直接|一直提|提起|提到|念叨|"
            r"不爱吃|爱吃|不吃|好吃|难吃|吃|喝|说|叫|问|想|"
            r"竟然|居然|突然|好像|可能|大概|"
            r"因为|所以|然后|但是|不过|如果|还是|只是|一个|这个|那个|这些|那些|"
            r"[我你他她它咱咱们我们你们他们她们它们的是了嘛吗呢吧呀哦啊嗯哈和与或在有把被给让对向从到地])",
            block,
        )
        result = [piece for piece in pieces if piece]
        return result or [block]

    @staticmethod
    def _trim_anchor_boundaries(term: str) -> str:
        text = clean_text(term, 80).lower()
        if not text:
            return ""
        leading_units = (
            "为什么",
            "怎么",
            "什么",
            "就是",
            "当时",
            "之前",
            "以前",
            "上次",
            "那次",
            "刚才",
            "明明",
            "原来",
            "其实",
            "应该",
            "不是",
            "不对",
            "错了",
            "因为",
            "所以",
            "然后",
            "但是",
            "不过",
            "如果",
            "一直",
            "提起",
            "提到",
            "念叨",
            "竟然",
            "居然",
            "突然",
            "好像",
            "可能",
            "大概",
            "不爱吃",
            "喜欢",
            "爱吃",
            "好吃",
            "不爱",
            "不吃",
            "吃",
            "喝",
            "说你",
            "说我",
            "你是",
            "我是",
        )
        trailing_units = (
            "为什么",
            "怎么",
            "什么",
            "就是",
            "当时",
            "之前",
            "以前",
            "上次",
            "那次",
            "刚才",
            "因为",
            "所以",
            "然后",
            "但是",
            "不过",
            "如果",
            "一直",
            "提起",
            "提到",
            "念叨",
            "竟然",
            "居然",
            "突然",
            "好像",
            "可能",
            "大概",
            "不爱吃",
            "喜欢",
            "爱吃",
            "好吃",
            "难吃",
            "不爱",
            "不吃",
            "吃",
            "喝",
            "说你",
            "说我",
            "你是",
            "我是",
        )
        changed = True
        while changed and len(text) > 1:
            changed = False
            for unit in leading_units:
                if text.startswith(unit) and len(text) > len(unit) + 1:
                    text = text[len(unit) :]
                    changed = True
                    break
            if changed:
                continue
            for unit in trailing_units:
                if text.endswith(unit) and len(text) > len(unit) + 1:
                    text = text[: -len(unit)]
                    changed = True
                    break
        edge_chars = "的是了嘛吗呢吧呀哦啊嗯哈我你他她它这那才又还再就和与或但把被给让在对向从到为问说叫想地"
        return text.strip(edge_chars)

    @staticmethod
    def _anchor_term_quality(term: str) -> float:
        if not term:
            return 0.0
        score = 1.0 + min(2.1, len(term) * 0.2)
        if re.fullmatch(r"[a-z_]+", term) and len(term) <= 2:
            score -= 1.0
        if len(term) >= 4:
            score += 0.75
        if len(term) >= 7:
            score -= 0.45
        edge_chars = "的是了嘛吗呢吧呀哦啊嗯哈我你他她它这那才又还再就和与或但把被给让在对向从到为问说叫想地"
        if term[0] in edge_chars:
            score -= 1.1
        if term[-1] in edge_chars:
            score -= 0.8
        scaffold_hits = len(
            re.findall(
                r"为什么|怎么|什么|说你|说我|你是|我是|才说|一直提|记得|想想|还有|继续|直接|告诉|"
                r"竟然|居然|突然|好像|可能|大概",
                term,
            )
        )
        if scaffold_hits:
            score -= 1.15 * scaffold_hits
        if len(term) >= 3 and not re.search(r"[的是了嘛吗呢吧呀哦啊嗯哈我你他她它这那才又还再就和与或但把被给让在对向从到为问说叫想]", term):
            score += 0.45
        if len(set(term)) <= 1:
            score -= 1.0
        return score

    @staticmethod
    def _looks_like_user_correction_text(text: str) -> bool:
        own = strip_forward_digest_segments(text)
        compact = re.sub(r"\s+", "", clean_text(own, 500)).lower()
        if not compact:
            return False
        correction_markers = (
            "不是",
            "不对",
            "错了",
            "明明",
            "其实是",
            "应该是",
            "原来是",
            "才是",
            "说的是",
        )
        if any(marker in compact for marker in correction_markers):
            return True
        return compact.startswith("是") and 3 <= len(compact) <= 14

    @staticmethod
    def _is_contextual_anchor_noise(term: str) -> bool:
        if not term or len(term) < 2:
            return True
        if re.fullmatch(r"[的是了嘛吗呢吧呀哦啊嗯哈]+", term):
            return True
        if re.fullmatch(
            r"(?:就是|当时|什么|为什么|怎么|继续|还有|有的|想想|明明|原来|其实|不是|不对|应该|因为|所以|"
            r"这个|那个|这些|那些|直接|告诉|一直|用户|当前|消息|回复|记得|之前|以前|上次|那次|刚才|现在|真的|感觉|"
            r"竟然|居然|突然|好像|可能|大概|"
            r"还有的|有的吧|还有的吧)+",
            term,
        ):
            return True
        if len(term) == 2 and term[0] in "我是你他她它这那" and term[1] in "的是在有说叫想问才":
            return True
        if re.fullmatch(r"(?:为什|什么|么说|说你|说我|你是|我是|才说|直提|提什|提什么|么我|我才)+", term):
            return True
        return False

    def _anchor_redundant_with_selected(self, term: str, selected: list[str]) -> bool:
        quality = self._anchor_term_quality(term)
        for kept in selected:
            if term == kept:
                return True
            kept_quality = self._anchor_term_quality(kept)
            if term in kept:
                if len(term) == 2 and quality >= kept_quality - 0.25:
                    continue
                return True
            if kept in term:
                if quality <= kept_quality + 0.35 or self._bad_anchor_boundary(term):
                    return True
        return False

    @staticmethod
    def _bad_anchor_boundary(term: str) -> bool:
        edge_chars = "的是了嘛吗呢吧呀哦啊嗯哈我你他她它这那才又还再就和与或但把被给让在对向从到为问说叫想地"
        return bool(term) and (term[0] in edge_chars or term[-1] in edge_chars)

    def _message_requests_memory_context(self, text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        markers = (
            "记得",
            "记忆",
            "回忆",
            "当时",
            "之前",
            "以前",
            "上次",
            "刚才",
            "刚刚",
            "那次",
            "继续刚才",
            "接着刚才",
            "沿用",
            "老样子",
            "按我喜欢",
            "按我的",
            "我的偏好",
            "我喜欢的",
            "我常用",
            "我的设定",
            "我的人设",
            "我叫什么",
            "你知道我",
            "我们说过",
            "还记不记得",
            "remember",
            "previous",
            "lasttime",
            "asbefore",
        )
        return any(marker in compact for marker in markers)

    @staticmethod
    def _message_is_lightweight_generation_request(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        return bool(
            re.search(
                r"(?:给我|请|能不能|可以|来)?(?:讲|说|编|写|来)(?:一个|个|一段|段|一则|则|一篇|篇)?"
                r"(?:冷笑话|笑话|故事|段子|谜语|脑筋急转弯)",
                compact,
            )
        )

    @staticmethod
    def _message_is_personalized_generation_request(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        return bool(
            re.search(
                r"^(?:你)?(?:(?:(?:能不能|可以|请)?(?:给我)?(?:讲|编|写))|来)"
                r"(?:一个|个|一段|段|一则|则|一篇|篇)?[^。！？!?；;，,\n]{0,36}"
                r"(?:冷笑话|笑话|故事|段子|谜语|脑筋急转弯)",
                compact,
            )
        )

    @staticmethod
    def _message_requests_personalized_context(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        markers = (
            "适合我",
            "符合我",
            "结合我",
            "根据我",
            "照着我",
            "我会喜欢",
            "我可能喜欢",
            "我的性格",
            "我的口味",
            "我的习惯",
            "我的风格",
            "专属于我",
            "像平时那样",
            "平时那种",
            "咱们平时",
            "按你的风格",
            "按照你的风格",
            "符合你的人设",
            "结合你的经历",
            "你会喜欢",
        )
        return any(marker in compact for marker in markers)

    def _message_is_contextual_memory_request(self, text: str) -> bool:
        from ..retrieval import RetrievalEngine
        return self._message_requests_memory_context(text) or RetrievalEngine._looks_like_contextual_recall_query(text)

    def _message_has_explicit_memory_target(self, text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact or not self._message_requests_memory_context(compact):
            return False
        if self._message_is_vague_recent_followup(compact):
            return False
        if self._message_requests_temporal_aggregate(compact):
            return True
        anchors = self._anchor_terms_for_text(compact)
        return len(anchors) >= 3 and len(compact) >= 10

    @staticmethod
    def _message_is_vague_recent_followup(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        vague_followups = (
            "还有吗",
            "还有的吧",
            "还有呢",
            "还有什么",
            "继续",
            "接着",
            "那个呢",
            "这个呢",
            "刚才那个",
            "刚刚那个",
            "上面那个",
            "前面那个",
            "继续刚才",
            "接着刚才",
            "继续上面",
            "接着上面",
        )
        return any(marker in compact for marker in vague_followups) and len(compact) <= 14

    @staticmethod
    def _message_requests_temporal_aggregate(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        temporal_markers = (
            "最近一周",
            "近一周",
            "这一周",
            "这周",
            "本周",
            "最近几天",
            "这几天",
            "近几天",
            "最近7天",
            "最近七天",
            "过去一周",
            "过去7天",
            "过去七天",
        )
        if any(marker in compact for marker in temporal_markers):
            return True
        return bool(re.search(r"(最近|过去|近)\d{1,2}天", compact))

    def _message_requests_recent_context(self, text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact:
            return False
        direct_markers = (
            "刚才",
            "刚刚",
            "上文",
            "上一轮",
            "前面",
            "前几句",
            "我们聊了什么",
            "聊到哪",
            "发生了什么",
            "最近发生",
            "最近聊",
            "最近互动",
            "印象深刻的互动",
            "recent",
            "previous",
            "lastturn",
        )
        if any(marker in compact for marker in direct_markers):
            return True
        return "最近" in compact and any(marker in compact for marker in ("互动", "对话", "聊天", "聊过", "发生", "印象"))

    @staticmethod
    def _message_is_casual_current_state_question(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact or len(compact) > 24:
            return False
        if any(marker in compact for marker in ("记得", "记忆", "之前", "以前", "上次", "那次", "按我", "我喜欢", "偏好")):
            return False
        patterns = (
            r"(吃|喝).*(了吗|了没|没|没有|吗|呢|呀|嘛)$",
            r"(早餐|午饭|晚饭|夜宵).*(吃|用|解决)?.*(了吗|了没|没|没有|吗|呢|呀|嘛)$",
            r"(在干嘛|在干啥|在做什么|在做啥|忙什么|忙啥|干什么呢|干嘛呢)",
            r"(累不累|困不困|饿不饿|冷不冷|热不热|还好吗|还好嘛)",
            r"(心情|状态|感觉).*(怎么样|如何|好吗|还好吗|呢|吗)",
            r"(今天|现在|此刻|这会儿|这会).*(穿什么|穿了什么|穿的什么|穿啥|穿了啥)",
        )
        return any(re.search(pattern, compact) for pattern in patterns)

    @staticmethod
    def _schedule_query_owner(
        text: str,
        *,
        bot_id: str = "",
        allow_implicit_temporal: bool = False,
    ) -> str:
        """Return the structured owner of a personal-schedule question.

        This is deliberately a positive grammar rather than a list of topics to
        reject.  A schedule overflow is only useful when the query identifies a
        Bot-owned plan, or is the short conversational form of a personal status
        question (for example, ``明天有空吗``).  Generic schedule nouns remain
        ordinary retrieval candidates.
        """
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact or len(compact) > 80:
            return ""

        normalized_bot_id = clean_text(bot_id, 120).lower()
        bot_tokens = ["你", "您", "bot"]
        if normalized_bot_id and normalized_bot_id not in {"self", "bot"}:
            bot_tokens.append(normalized_bot_id)
        bot_pattern = "(?:" + "|".join(
            re.escape(token) for token in sorted(set(bot_tokens), key=len, reverse=True) if token
        ) + ")"
        temporal = (
            r"(?:今天|今日|昨天|昨日|前天|明天|后天|今晚|明早|明晚|现在|当前|目前|"
            r"最近|本周|这周|这一周|下周|周末|这周末|本月|下个月)"
        )
        schedule_noun = r"(?:日程|行程|安排|计划|待办|提醒事项|时间表)"
        # Modifiers accepted after an explicit Bot owner are themselves
        # personal/time qualifiers.  An arbitrary domain noun (for example
        # ``项目计划`` or ``会议安排``) must not turn a generic plan into Bot
        # autobiography.
        personal_modifier = r"(?:今天|今日|昨天|昨日|前天|明天|后天|今晚|明早|明晚|"
        personal_modifier += r"现在|当前|目前|最近|本周|这周|这一周|下周|周末|这周末|"
        personal_modifier += r"本月|下个月|工作|生活|休息|学习|任务)"
        personal_action = r"(?:上班|下班|加班|上学|上课|出门|回家|回宿舍|休息|起床|睡觉|睡|工作)"
        personal_status = (
            r"(?:有事|有安排|有计划|忙|有空|有时间|"
            r"(?:要|会|得|准备)?(?:上班|上学|上课|出门|休息|睡觉|睡|起床|赖床|工作))"
        )
        status_suffix = r"(?:吗|呢|呀|嘛|不|了没|没有)?[?？]?$"

        bot_patterns = (
            # Possessive forms: 你的日程、你明天的安排、bot 的待办。
            rf"{bot_pattern}(?:{personal_modifier})?(?:的)?{schedule_noun}",
            rf"{bot_pattern}的(?:{personal_modifier})?{schedule_noun}",
            rf"{bot_pattern}的(?:schedule|calendar|itinerary|todo)",
            # Subject forms: 你今天有什么安排、本周你有空吗、你什么时候上班。
            rf"{bot_pattern}(?:知道|能不能|可以|能|会不会|想问|问(?:一下|下)?)?"
            rf"(?:{temporal})?(?:的)?(?:都)?(?:有|有没有|有什么|有哪些){schedule_noun}",
            rf"{temporal}{bot_pattern}(?:的)?(?:都)?(?:有|有没有|有什么|有哪些){schedule_noun}",
            rf"{bot_pattern}(?:{temporal})?(?:几点|什么时候|何时)(?:要|会|得|准备)?{personal_action}",
            rf"{temporal}{bot_pattern}(?:几点|什么时候|何时)?(?:要|会|得|准备)?{personal_action}",
            rf"{bot_pattern}(?:{temporal})?(?:几点|什么时候|何时){personal_status}{status_suffix}",
            rf"{temporal}{bot_pattern}(?:几点|什么时候|何时)?{personal_status}{status_suffix}",
            rf"{bot_pattern}(?:{temporal})?{personal_status}{status_suffix}",
            rf"{temporal}{bot_pattern}{personal_status}{status_suffix}",
            rf"{bot_pattern}(?:{temporal})?(?:在)?(?:做了什么|做什么|要做什么|准备做什么|"
            rf"去(?:了)?哪(?:里|儿)?|干什么|干嘛)",
            rf"{temporal}{bot_pattern}(?:在)?(?:做了什么|做什么|要做什么|准备做什么|"
            rf"去(?:了)?哪(?:里|儿)?|干什么|干嘛)",
        )

        def last_match_end(patterns: tuple[str, ...]) -> int:
            ends = [match.end() for pattern in patterns for match in re.finditer(pattern, compact)]
            return max(ends, default=-1)

        bot_end = last_match_end(bot_patterns)

        english_owner = r"(?:your|bot(?:'s)?"
        if normalized_bot_id and normalized_bot_id not in {"self", "bot"}:
            english_owner += rf"|{re.escape(normalized_bot_id)}(?:'s)?"
        english_owner += r")"
        english_bot_end = last_match_end((rf"{english_owner}(?:schedule|calendar|itinerary|todo)",))
        bot_end = max(bot_end, english_bot_end)

        # User-owned forms are checked separately so a polite prefix such as
        # "你能查一下" cannot make ``我的日程`` look like a Bot request.
        user_patterns = (
            rf"(?:我|我的|咱们|我们|本人|自己)(?:{personal_modifier})?(?:的)?{schedule_noun}",
            rf"(?:我|咱们|我们|本人|自己)(?:{temporal})?{personal_status}{status_suffix}",
            rf"(?:我|咱们|我们|本人|自己)(?:{temporal})?(?:要|会|得|准备)?{personal_action}",
            r"(?:my)(?:schedule|calendar|itinerary|todo)",
        )
        user_end = last_match_end(user_patterns)

        # A named/group owner is any explicit possessive or subject that is not
        # one of the pronouns above.  The owner is intentionally structural;
        # no domain-specific blacklist is needed for ``小王的日程`` or
        # ``会议的安排``.
        generic_owner = r"(?:他|她|它|他们|她们|对方|群|群聊|会议|活动|课程|[\u4e00-\u9fff]{2,16}|[a-z][a-z0-9_.-]{1,40})"
        other_patterns = (
            rf"{generic_owner}的(?:{personal_modifier})?{schedule_noun}",
            rf"{generic_owner}(?:{temporal})?{personal_status}{status_suffix}",
            rf"{generic_owner}(?:{temporal})?(?:要|会|得|准备)?{personal_action}",
            r"(?:my|project)(?:schedule|calendar|itinerary|todo)",
        )
        other_end = -1
        temporal_words = {
            "今天",
            "今日",
            "昨天",
            "昨日",
            "前天",
            "明天",
            "后天",
            "今晚",
            "明早",
            "明晚",
            "现在",
            "当前",
            "目前",
            "最近",
            "本周",
            "这周",
            "这一周",
            "下周",
            "周末",
            "这周末",
            "本月",
            "下个月",
        }
        for pattern in other_patterns:
            for match in re.finditer(pattern, compact):
                owner = clean_text(match.group(0), 120).lower()
                # The generic pattern may also see an ASCII Bot id.  Do not
                # treat it as a third-party owner when it is the configured Bot.
                if normalized_bot_id and owner.startswith(normalized_bot_id):
                    continue
                if owner.startswith(("你", "您", "bot", "我", "咱", "我们", "本人", "自己")):
                    continue
                if any(owner.startswith(word) for word in temporal_words):
                    continue
                other_end = max(other_end, match.end())

        # The nearest explicit owner wins when a query mentions both parties
        # (e.g. "我想问你的日程").
        if bot_end >= 0 and bot_end >= max(user_end, other_end):
            return "bot"
        if user_end >= 0 and user_end >= other_end:
            return "user"
        if other_end >= 0:
            return "other"

        if not allow_implicit_temporal:
            return ""
        # Short owner-omitted status questions are conventionally addressed to
        # the Bot in a chat.  Keep this grammar anchored so "明天考试有什么
        # 安排" and other group/event schedules remain ambiguous.
        implicit_state = (
            rf"(?:{personal_status}|(?:要|会|得|准备)?{personal_action}|"
            r"(?:要|会|得|准备)?(?:做什么|干什么|干嘛)|"
            r"(?:几点|什么时候|何时)(?:要|会|得|准备)?(?:上班|下班|加班|上学|上课|出门|回家|回宿舍|休息|睡觉|睡|工作))"
        )
        prefix = r"(?:请问|想问(?:一下|下)?|问(?:一下|下)?)?"
        suffix = r"(?:吗|呢|呀|嘛|不|了没|没有)?[?？]?"
        if re.fullmatch(rf"{prefix}{temporal}{implicit_state}{suffix}", compact):
            return "implicit"
        return ""

    @staticmethod
    def _message_targets_bot_personal_schedule(
        text: str,
        *,
        bot_id: str = "",
        allow_implicit_temporal: bool = False,
    ) -> bool:
        return ServiceRoutingMixin._schedule_query_owner(
            text,
            bot_id=bot_id,
            allow_implicit_temporal=allow_implicit_temporal,
        ) in {"bot", "implicit"}

    @staticmethod
    def _message_is_future_arrangement_question(text: str, *, bot_id: str = "") -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 800)).lower()
        if not compact or len(compact) > 48:
            return False
        future_markers = (
            "明天",
            "后天",
            "明早",
            "明晚",
            "今晚",
            "过会",
            "一会儿",
            "待会",
            "下周",
            "本周",
            "这周",
            "这一周",
            "周末",
            "下个月",
        )
        question_markers = ("？", "?", "吗", "呢", "呀", "嘛", "是不是", "有没有", "会不会", "能不能", "有空不")
        if not (
            any(marker in compact for marker in future_markers)
            and any(marker in compact for marker in question_markers)
        ):
            return False
        return ServiceRoutingMixin._message_targets_bot_personal_schedule(
            compact,
            bot_id=bot_id,
            allow_implicit_temporal=True,
        )

    def _filter_current_state_memory_slots(
        self,
        ctx: SessionContext,
        slot_map: dict[str, list[Any]],
        *,
        time_intent: TimeIntent | None = None,
    ) -> tuple[dict[str, list[Any]], list[str]]:
        if time_intent is not None and time_intent.active:
            return slot_map, []
        if not self.config.bool("context_orchestration.current_state_relevance_guard_enabled", True):
            return slot_map, []
        anchors = self._current_state_query_anchors(ctx.message_text)
        if not anchors:
            return slot_map, []
        cleaned: dict[str, list[Any]] = {}
        reasons: list[str] = []
        dropped = 0
        for slot, items in (slot_map or {}).items():
            kept = []
            for item in items or []:
                memory = getattr(item, "memory", None)
                if memory is not None and self._memory_is_current_state_candidate(memory, anchors):
                    kept.append(item)
                else:
                    dropped += 1
            if kept:
                cleaned[slot] = kept
            else:
                cleaned[slot] = []
        if dropped:
            reasons.append(f"current_state_relevance_guard:dropped={dropped}:anchors={','.join(sorted(anchors))}")
        return cleaned, reasons

    def _current_state_query_anchors(self, text: str) -> set[str]:
        from ..retrieval import RetrievalEngine
        compact = clean_text(text, 500)
        compact = re.sub(r"\s+", "", compact).lower()
        if not compact:
            return set()
        current_markers = ("今天", "现在", "此刻", "这会", "刚刚", "目前", "现在的", "今天的")
        if self._message_is_contextual_memory_request(compact) and not any(
            marker in compact for marker in current_markers
        ):
            return set()
        anchors: set[str] = set()
        if any(token in compact for token in ("穿", "衣服", "衣着", "衣装", "制服", "裙", "外套", "裤", "胖次")):
            anchors.update({"穿", "衣服", "衣着", "衣装", "制服", "裙", "外套", "裤", "胖次"})
        meal_specific = False
        for meal in ("早餐", "早饭", "午饭", "午餐", "晚饭", "晚餐", "夜宵"):
            if meal in compact:
                anchors.add(meal)
                meal_specific = True
        if meal_specific:
            anchors.update({"吃", "饭", "餐"})
        elif any(token in compact for token in ("吃什么", "吃了", "吃饭", "喝什么", "喝了")):
            anchors.update({"吃", "喝", "饭", "餐"})
        if any(token in compact for token in ("心情", "状态", "感觉怎么样", "累不累", "困不困")):
            anchors.update({"心情", "状态", "感觉", "累", "困", "开心", "难过"})
        if not anchors:
            return set()
        question_markers = ("什么", "啥", "怎样", "怎么样", "吗", "呢", "？", "?")
        if any(marker in compact for marker in current_markers) or any(marker in compact for marker in question_markers):
            return anchors
        return set()

    def _filter_group_actor_memory_slots(
        self,
        ctx: SessionContext,
        slot_map: dict[str, list[Any]],
        *,
        query_text: str = "",
    ) -> tuple[dict[str, list[Any]], list[dict[str, str]]]:
        """Keep group injections tied to the current speaker without disabling explicit sharing."""
        if ctx.scope != "group" or not slot_map:
            return slot_map, []
        if not self._context_bool(ctx, "group_actor_relevance_guard_enabled", True):
            return slot_map, []

        query = clean_text(query_text or ctx.message_text, 1200)
        explicit_recall = self._message_is_contextual_memory_request(query) or self._message_requests_temporal_aggregate(query)
        personalized_context = self._message_requests_personalized_context(query)
        contextual_private_use = explicit_recall or personalized_context
        current_user_id = clean_text(ctx.user_id, 160)
        cleaned = {slot: list(items or []) for slot, items in (slot_map or {}).items()}
        blocked: list[dict[str, str]] = []

        for slot, items in cleaned.items():
            kept: list[Any] = []
            for item in items:
                memory = getattr(item, "memory", None)
                if memory is None:
                    kept.append(item)
                    continue
                owner_id, owner_names = self._memory_user_actor(memory)
                actor_mentioned = self._query_mentions_memory_actor(query, owner_id, owner_names)
                memory_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
                visibility = clean_text(getattr(memory, "visibility", ""), 80).lower()
                is_private = clean_text(getattr(memory, "scope", ""), 40).lower() == "private" or visibility == "private_pair"
                acl_authorized_for_sender = self._acl_authorized_private_group_result(
                    ctx,
                    memory,
                    item,
                )
                is_user_profile = slot == "user_profile" or memory_type in {
                    "user_profile",
                    "user_preference",
                    "relationship_claim",
                    "explicit_memory",
                    "manual_memory",
                }

                reason = ""
                if is_private:
                    if not contextual_private_use and not acl_authorized_for_sender:
                        reason = "group_private_memory_requires_recall_or_personalization"
                    elif not owner_id:
                        reason = "group_private_memory_actor_unknown"
                    # Mentioning another member is not an authorization to
                    # disclose that member's private conversation. Only the
                    # current speaker's own private memory may cross into the
                    # group, after visibility/ACL checks have allowed it.
                    elif current_user_id and owner_id and owner_id != current_user_id:
                        reason = "group_private_memory_actor_not_current_sender"
                    elif not current_user_id:
                        reason = "group_private_memory_sender_unknown"
                elif is_user_profile and owner_id and current_user_id and owner_id != current_user_id and not actor_mentioned:
                    reason = "group_profile_actor_not_current_sender"

                if reason:
                    blocked.append({
                        "id": clean_text(getattr(memory, "id", ""), 120),
                        "reason": reason,
                        "content": "",
                    })
                    continue
                kept.append(item)
            cleaned[slot] = kept
        return cleaned, blocked

    def _acl_authorized_private_group_result(
        self,
        ctx: SessionContext,
        memory: Any,
        item: Any,
    ) -> bool:
        """Recognize a relevant private candidate structurally shared to this speaker's group."""
        if ctx.scope != "group":
            return False
        visibility = clean_text(getattr(memory, "visibility", ""), 80).lower()
        scope = clean_text(getattr(memory, "scope", ""), 40).lower()
        if scope != "private" and visibility != "private_pair":
            return False
        owner_id, _owner_names = self._memory_user_actor(memory)
        current_user_id = clean_text(ctx.user_id, 160)
        reader_id = clean_text(ctx.group_id or ctx.session_id, 160)
        if not owner_id or not current_user_id or owner_id != current_user_id or not reader_id:
            return False
        reason = clean_text(getattr(item, "reason", ""), 2000)
        acl_reason = f"acl_allowed:private:{owner_id}->group:{reader_id}"
        if acl_reason not in reason:
            return False
        if not self._search_result_has_relevance_evidence(reason):
            return False
        return True

    def _search_result_has_relevance_evidence(self, reason: str) -> bool:
        """Require actual lexical or semantic evidence before seamless ACL use."""
        if re.search(r"(?:^|;)exact=1(?:;|$)", reason):
            return True
        hits = re.search(r"(?:^|;)hits=(\d+)(?:;|$)", reason)
        if hits and int(hits.group(1)) > 0:
            return True
        vector = re.search(r"(?:^|;)vector=([0-9]+(?:\.[0-9]+)?)(?:;|$)", reason)
        threshold = max(0.0, min(1.0, self.config.float("retrieval.embedding_score_threshold", 0.34)))
        return bool(vector and float(vector.group(1)) >= threshold)

    @staticmethod
    def _memory_user_actor(memory: Any) -> tuple[str, list[str]]:
        ids: list[str] = []
        names: list[str] = []
        for entity in (
            getattr(memory, "subject", None),
            getattr(memory, "object", None),
        ):
            if clean_text(getattr(entity, "kind", ""), 40).lower() != "user":
                continue
            entity_id = clean_text(getattr(entity, "id", ""), 160)
            if entity_id and entity_id != "self" and entity_id not in ids:
                ids.append(entity_id)
            name = clean_text(getattr(entity, "name", ""), 160)
            if name and name not in names:
                names.append(name)
        if not ids:
            session_id = clean_text(getattr(memory, "session_id", ""), 200)
            fallback = session_target_id(session_id, "private") if session_id else ""
            if fallback and fallback != "self":
                ids.append(fallback)
        return (ids[0] if ids else ""), names

    @staticmethod
    def _query_mentions_memory_actor(query: str, actor_id: str, actor_names: list[str]) -> bool:
        compact = re.sub(r"\s+", "", clean_text(query, 1200)).lower()
        if not compact:
            return False
        if actor_id and actor_id.lower() in compact:
            return True
        ignored_names = {"用户", "对方", "群成员", "本人", "自己", "bot"}
        return any(
            len(name) >= 2 and name.lower() not in ignored_names and name.lower() in compact
            for name in actor_names
        )

    def _memory_matches_current_state_anchors(self, memory: Any, anchors: set[str]) -> bool:
        if not anchors:
            return True
        text = " ".join(
            clean_text(value, 1000)
            for value in (
                getattr(memory, "content", ""),
                getattr(memory, "evidence", ""),
                " ".join(getattr(memory, "tags", []) or []),
                getattr(getattr(memory, "subject", None), "name", ""),
                getattr(getattr(memory, "object", None), "name", ""),
            )
            if clean_text(value, 1000)
        )
        return any(anchor in text for anchor in anchors)

    def _memory_is_current_state_candidate(self, memory: Any, anchors: set[str]) -> bool:
        if not self._memory_matches_current_state_anchors(memory, anchors):
            return False
        age_days = self._memory_age_days(memory)
        if age_days is None:
            return False
        if age_days > 1.5:
            return False
        lifecycle = clean_text(getattr(memory, "lifecycle", ""), 80).lower()
        memory_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
        tags = {clean_text(tag, 80).lower() for tag in (getattr(memory, "tags", []) or [])}
        if lifecycle == "raw_event":
            return True
        return bool(
            memory_type
            in {
                "self_action",
                "persona_life",
                "schedule_fragment",
                "companion_note",
                "conversation_summary",
                "conversation_event",
                "timeline_event",
                "explicit_memory",
                "tool_memory",
                "manual_memory",
            }
            or tags & {"current_state", "self_timeline", "today", "recent"}
        )

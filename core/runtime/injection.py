"""Memory injection composition, person card block cache, visual/image observation & recall hints, inject_memories pipeline, reply ref validation, and injection debug logging."""
from __future__ import annotations
import asyncio
import hashlib
import inspect
import time
from dataclasses import replace
from typing import Any, Mapping
from ..astrbot_compat import (
    append_temp_text,
    detect_private_companion_request,
    is_static_begin_dialog_context_item,
    logger,
    remove_temp_text,
    retrieval_history_text,
)
from ..capture_runtime import get_incoming_capture_receipt, get_incoming_capture_receipts
from ..companion_linkage import ForegroundLinkedLeaseVerification
from ..continuity import build_context_snapshot
from ..injection import (
    DEFAULT_CORE_MEMORY_CHARS,
    DEFAULT_MAX_ITEM_CHARS,
    MAX_INJECTION_CHARS,
    MEMORY_COMPANION_INJECTION_FOOTER,
    MEMORY_COMPANION_INJECTION_HEADER,
    MEMORY_CONTEXT_RULES_HEADER,
    MIN_INJECTION_CHARS,
    SHORT_REPLY_INJECTION_CHARS,
)
from ..laya_turn_bundle import extract_laya_turn_bundle
from ..memory_revision import current_memory, memory_ref
from ..models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clean_text,
    json_dumps,
    json_loads,
    utc_now,
)
from ..multi_turn_window import extract_recent_turns_from_context
from ..person_card import build_person_card, render_person_card
from ..person_weight import merge_external_weight
from ..recall_gate import resolve_recall_gate_mode
from ..scope_envelope import ScopeEnvelope
from ..time_intent import TimeIntent
from ..turn_signal import analyze_turn_signal
from .common import (
    MemoryRouteDecision,
    _HOOK_STAGE_TIMER,
    _TURN_INJECTION_MEMO,
    _TURN_TIMELINE_CACHE,
    _canonical_history_digest,
)


class ServiceInjectionMixin:
    """Memory injection composition, person card block cache, visual/image observation & recall hints, inject_memories pipeline, reply ref validation, and injection debug logging."""

    def _config_percent(self, dotted: str, default: int) -> float:
        value = max(0, min(100, self.config.int(dotted, default)))
        return value / 100.0

    def _context_value(self, ctx: SessionContext, key: str, default: Any) -> Any:
        marker = object()
        scope = clean_text(ctx.scope, 40)
        if scope in {"private", "group"}:
            value = self.config.get(f"conversation_memory.{scope}.{key}", marker)
            if value is not marker:
                return value
        value = self.config.get(f"conversation_memory.{key}", marker)
        if value is not marker:
            return value
        return self.config.get(f"conversation_memory_advanced.{key}", default)

    def _context_bool(self, ctx: SessionContext, key: str, default: bool) -> bool:
        value = self._context_value(ctx, key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "开", "开启"}
        return bool(value)

    def _context_int(self, ctx: SessionContext, key: str, default: int) -> int:
        try:
            return int(self._context_value(ctx, key, default))
        except Exception:
            return default

    def _context_float(self, ctx: SessionContext, key: str, default: float) -> float:
        try:
            return float(self._context_value(ctx, key, default))
        except Exception:
            return default

    def _context_str(self, ctx: SessionContext, key: str, default: str = "") -> str:
        return str(self._context_value(ctx, key, default) or "")

    async def _compose_memory_injection(
        self,
        ctx: SessionContext,
        **kwargs: Any,
    ) -> str:
        """先摆上"这个人是谁"，再摆"想起了什么"。"""
        body = await self._compose_memory_injection_core(ctx, **kwargs)
        try:
            card = await self._compose_person_card_block(ctx)
        except Exception as exc:  # 人卡坏了不能把整条注入拖死
            logger.warning("[MemoryCompanion] 人卡拼装失败: %s", exc)
            card = ""
        if not card:
            return body
        if not body:
            return card
        return f"{card}\n{body}"

    def _invalidate_person_card_cache(self) -> None:
        # Replace the dictionary so a render already awaiting its snapshot cannot
        # put an outdated card back into the active cache.
        self._person_card_cache = {}

    def _person_card_cache_key(
        self,
        ctx: SessionContext,
        *,
        max_chars: int | None = None,
        max_items: int | None = None,
        relationship_score: float | None = None,
    ) -> tuple[Any, ...]:
        budget = int(max_chars if max_chars is not None else self.config.int("persona_memory.max_chars", 420))
        items = int(max_items if max_items is not None else self.config.int("persona_memory.max_items", 6))
        if relationship_score is None:
            raw_score = getattr(ctx, "companion_relationship_score", None)
            try:
                rel_score = round(float(raw_score), 2) if raw_score else 0.0
            except (TypeError, ValueError):
                rel_score = 0.0
        else:
            try:
                rel_score = round(float(relationship_score), 2)
            except (TypeError, ValueError):
                rel_score = 0.0
        strict = bool(getattr(ctx, "strict_session_only", False))
        return (
            clean_text(getattr(ctx, "bot_id", ""), 120),
            clean_text(getattr(ctx, "platform", ""), 40),
            clean_text(getattr(ctx, "persona_id", ""), 96),
            clean_text(getattr(ctx, "user_id", ""), 120),
            clean_text(getattr(ctx, "scope", ""), 40),
            clean_text(getattr(ctx, "group_id", ""), 120),
            "1" if strict else "0",
            clean_text(getattr(ctx, "session_id", ""), 200) if strict else "",
            budget,
            items,
            rel_score,
            clean_text(getattr(ctx, "user_name", ""), 80),
        )

    def _cached_person_card_for_fallback(self, ctx: SessionContext) -> str:
        if not clean_text(getattr(ctx, "persona_id", ""), 96):
            return ""
        if not self.config.bool("persona_memory.enabled", True):
            return ""
        cache = getattr(self, "_person_card_cache", None)
        if not isinstance(cache, dict):
            return ""
        cached = cache.get(self._person_card_cache_key(ctx))
        if not isinstance(cached, tuple) or len(cached) != 3:
            return ""
        try:
            age = time.time() - float(cached[0])
        except (TypeError, ValueError):
            return ""
        address = clean_text(getattr(ctx, "preferred_address", ""), 60)
        cached_address = clean_text(cached[2], 60)
        if age < 0 or age >= 30.0 or (address and address != cached_address):
            return ""
        return str(cached[1] or "")

    def _append_cached_person_card_on_fallback(self, ctx: SessionContext, req: Any) -> bool:
        block = self._cached_person_card_for_fallback(ctx)
        if not block:
            return False
        prompt = getattr(req, "prompt", "")
        prompt = prompt if isinstance(prompt, str) else str(prompt or "")
        parts = getattr(req, "extra_user_content_parts", None) or ()
        if MEMORY_COMPANION_INJECTION_HEADER in prompt or any(
            MEMORY_COMPANION_INJECTION_HEADER in str(getattr(part, "text", "") or "")
            for part in parts
        ):
            return False
        marked = (
            f"{MEMORY_COMPANION_INJECTION_HEADER}\n{block}\n"
            f"{MEMORY_COMPANION_INJECTION_FOOTER}"
        )
        if append_temp_text(req, marked):
            return True
        req.prompt = f"{prompt.rstrip()}\n\n{marked}" if prompt else marked
        return True

    async def _compose_person_card_block(
        self,
        ctx: SessionContext,
        *,
        max_chars: int | None = None,
        max_items: int | None = None,
    ) -> str:
        if not self.config.bool("persona_memory.enabled", True):
            return ""
        user_id = clean_text(getattr(ctx, "user_id", ""), 120)
        if not user_id:
            return ""
        bot_id = clean_text(getattr(ctx, "bot_id", ""), 120)
        platform = clean_text(getattr(ctx, "platform", ""), 40)
        address = clean_text(getattr(ctx, "preferred_address", ""), 60)
        budget = int(
            max_chars or self.config.int("persona_memory.max_chars", 420)
        )
        items = int(max_items or self.config.int("persona_memory.max_items", 6))

        cache = getattr(self, "_person_card_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._person_card_cache = cache
        scope = clean_text(getattr(ctx, "scope", ""), 40)
        group_id = clean_text(getattr(ctx, "group_id", ""), 120)
        # Cache identity includes persona, context, budget, item limit, relationship score, and display name.
        cache_key = self._person_card_cache_key(
            ctx,
            max_chars=budget,
            max_items=items,
        )
        now = time.time()
        cached = cache.get(cache_key)
        if (
            isinstance(cached, tuple)
            and len(cached) == 3
            and 0 <= now - float(cached[0]) < 30.0
            and clean_text(cached[2], 60) == address
        ):
            return str(cached[1] or "")

        envelope = ScopeEnvelope.from_context(ctx, owner_bot_id=self._bot_subject_id(ctx))
        snapshot = await self.store.person_snapshot(
            user_id=user_id,
            platform=platform,
            bot_id=bot_id,
            limit=16,
            scope=scope,
            group_id=group_id,
            hide_pending=self.config.bool("visibility.hide_pending_review", True),
            include_raw_events=self.config.bool("memory_injection.include_raw_events", False),
            allow_group_public_in_private=self.config.bool(
                "privacy_guard.allow_group_public_in_private", False
            ),
            persona_id=envelope.persona_id,
            session_id=envelope.session_id,
            strict_session_only=envelope.strict_session_only,
            enable_acl_rules=self.config.bool("visibility.enable_acl_rules", True),
            envelope=envelope,
        )
        raw_identity = snapshot.get("identity") or {}
        if not isinstance(raw_identity, dict):
            raw_identity = {}
        identity_profile = raw_identity.get("profile")
        if isinstance(identity_profile, str):
            identity_profile = json_loads(identity_profile, {})
        if not isinstance(identity_profile, dict):
            identity_profile = {}
        entity = EntityRef(
            kind="user",
            id=user_id,
            name=clean_text(getattr(ctx, "user_name", ""), 80),
        )
        scoped_relation: dict[str, Any] = {}
        if hasattr(self.store, "identity_relation"):
            try:
                scoped_relation = await self.store.identity_relation(
                    platform=platform, entity=entity, envelope=envelope
                )
            except Exception:
                scoped_relation = {}
        # 分量：别人报了就用别人的（人形化/关系插件），没人报就自己按记忆掂量。
        # 群聊也照样算——她心里这个人多重，不该因为换了个场合就不知道。
        local_weight: dict[str, Any] = {}
        if self.config.bool("persona_memory.weight_enabled", True):
            try:
                local_weight = await self.store.person_weight(
                    user_id=user_id, platform=platform, bot_id=bot_id
                )
            except Exception as exc:  # 算不出来就按普通处理，别把注入拖死
                logger.info("[MemoryCompanion] 分量计算失败（先按普通处理）: %s", exc)
        if envelope.is_group:
            # 群聊严格白名单：严禁携带私聊关系称呼/亲密关系/住址/健康/界限与私聊伴侣分数。
            weight_info = merge_external_weight(local_weight, None, external_phase="")
            relation_label = clean_text(scoped_relation.get("relation_label"), 40)
            relation_address = clean_text(scoped_relation.get("relation_address"), 60)
            effective_identity: dict[str, Any] = {
                "person_id": clean_text(raw_identity.get("person_id"), 80),
                "display_name": clean_text(getattr(ctx, "user_name", ""), 80)
                or clean_text(raw_identity.get("display_name"), 80),
                "aliases": [],
                "profile": {},
            }
            card = build_person_card(
                user_id=user_id,
                user_name=getattr(ctx, "user_name", ""),
                platform=platform,
                bot_id=bot_id,
                scope="group",
                envelope=envelope,
                identity=effective_identity,
                memories=snapshot.get("memories") or [],
                preferred_address=relation_address,
                relationship_label=(
                    relation_label or clean_text(weight_info.get("band_label"), 40)
                ),
                relationship_score=None,
                relationship_phase="",
                memory_total=int(snapshot.get("total") or 0),
                max_anchors=max(items, 8),
            )
        else:
            # ctx 上这个字段默认是 0（表示「没人报过」），不能当成外部报了 0 分。
            external_score = getattr(ctx, "companion_relationship_score", None)
            try:
                external_score = int(external_score) if external_score else None
            except (TypeError, ValueError):
                external_score = None
            if external_score is not None and external_score <= 0:
                external_score = None
            weight_info = merge_external_weight(
                local_weight,
                external_score,
                external_phase=clean_text(
                    getattr(ctx, "companion_relationship_phase_key", ""), 40
                ),
            )
            private_profile = dict(identity_profile)
            if envelope.persona_id or scoped_relation:
                for rel_key in (
                    "relation_label",
                    "relation_address",
                    "relation_note",
                    "relation_source",
                    "relation_seen_at",
                ):
                    private_profile.pop(rel_key, None)
            private_profile.update(scoped_relation)
            effective_identity = {**raw_identity, "profile": private_profile}
            relation_label = clean_text(private_profile.get("relation_label"), 40)
            relation_address = clean_text(private_profile.get("relation_address"), 60)
            card = build_person_card(
                user_id=user_id,
                user_name=getattr(ctx, "user_name", ""),
                platform=platform,
                bot_id=bot_id,
                scope=envelope.scope or scope,
                envelope=envelope,
                identity=effective_identity,
                memories=snapshot.get("memories") or [],
                preferred_address=address or relation_address,
                relationship_label=(
                    clean_text(getattr(ctx, "companion_relationship_phase_label", ""), 40)
                    or relation_label
                    or clean_text(weight_info.get("band_label"), 40)
                ),
                # 只有别人真报了分数才把数字写进卡；自己掂量的只给一句「什么人」，
                # 免得她张口就念「好感度 62」这种不像人说的话。
                relationship_score=(
                    weight_info.get("weight")
                    if weight_info.get("source") == "companion"
                    else None
                ),
                relationship_phase=clean_text(weight_info.get("phase"), 40),
                memory_total=int(snapshot.get("total") or 0),
                max_anchors=max(items, 8),
            )
        block = render_person_card(
            card,
            max_chars=budget,
            max_items=items,
            max_item_chars=self.config.int("persona_memory.max_item_chars", 90),
        )
        cache[cache_key] = (now, block, address)
        if len(cache) > 256:
            for key in list(cache.keys())[:64]:
                cache.pop(key, None)
        return block

    async def _compose_memory_injection_core(
        self,
        ctx: SessionContext,
        *,
        req: Any = None,
        event: Any = None,
        explicit_query: str = "",
        top_k: int | None = None,
        max_chars: int | None = None,
        note: str = "composed",
        write_log: bool = True,
        companion_bot_mood: str = "",
        companion_bot_energy: float = 0.0,
    ) -> str:
        ctx = self._normalized_session_context(ctx)
        core_memory_max_chars = self.config.int("core_memory.max_chars", DEFAULT_CORE_MEMORY_CHARS)
        (
            core_memories,
            recent_fact_context,
            recent_cross_window_context,
        ) = await self._load_static_memory_context(ctx, None)
        shared_bundle = self._extract_optional_laya_turn_bundle(event, req)
        turn_signal = analyze_turn_signal(
            explicit_query or ctx.message_text,
            laya_turn_bundle=shared_bundle,
            role_aliases=self._active_role_aliases(ctx, event=event, req=req),
        )
        time_intent = await self._resolve_turn_time_intent(
            ctx, explicit_query or ctx.message_text, event=event, req=req
        )
        route_text = explicit_query or ctx.message_text
        directed_at_bot = ctx.scope == "group" and self._message_is_directed_at_bot(ctx, event)
        decision = self._memory_route_decision(
            ctx, turn_signal, time_intent, route_text=route_text, directed_at_bot=directed_at_bot
        )
        query_mode = decision.query_mode
        intent = self.intent_builder.build(
            ctx,
            req=req,
            event=event,
            explicit_query=explicit_query,
            query_mode=query_mode,
        )
        if decision.allow_contextual_expansion:
            intent = await self._expand_contextual_retrieval_intent(ctx, intent, turn_signal, req=req)
        retrieval_query = self._query_for_time_intent(intent.query, time_intent)

        static_included_memory_ids: list[str] = []
        recall_tools_available = req is not None and self._recall_tools_available_for_request(ctx, req)

        def compose_recent_guard(intent_context: str) -> str:
            if not core_memories and not recent_fact_context and not recent_cross_window_context:
                return ""
            return self.injection.compose(
                ctx,
                [],
                max_chars or self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
                intent_context=intent_context,
                emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
                intimacy_level=getattr(turn_signal, "intimacy_level", 0.0),
                companion_bot_mood=companion_bot_mood,
                companion_bot_energy=companion_bot_energy,
                time_of_day=self._compute_time_of_day(),
                recent_fact_context=recent_fact_context,
                recent_cross_window_context=recent_cross_window_context,
                core_memories=core_memories,
                core_memory_max_chars=core_memory_max_chars,
                included_memory_ids=static_included_memory_ids,
                max_item_chars=self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS),
                recall_tools_available=recall_tools_available,
            )

        if decision.suppress_long_memory:
            retrieval_path_info = {
                "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
                "path": "skipped",
                "reason": decision.suppress_reason or decision.layer,
                "route_layer": decision.layer,
            }
            blocked = [{"id": "", "reason": decision.suppress_reason or decision.layer, "content": clean_text(ctx.message_text, 180)}]
            intent_context = "\n".join(decision.guard_lines)
            injection = compose_recent_guard(intent_context)
            self._log_injection_debug(
                ctx=ctx,
                intent=intent,
                results=[],
                slot_map={},
                blocked=blocked,
                conversation_memory=self._conversation_memory_injection_note(
                    {},
                    recent_fact_context=(
                        recent_fact_context if "<recent_fact_context>" in injection else ""
                    ),
                ),
                intent_context=intent_context,
                injection=injection,
                note=f"{note}:route_suppressed",
                retrieval_info=retrieval_path_info,
            )
            if write_log and self.config.bool("memory_injection.enable_injection_logs", True):
                await self.store.add_injection_log(
                    session_id=ctx.session_id,
                    scope=ctx.scope,
                    query=intent.query,
                    selected_memory_ids=static_included_memory_ids,
                    blocked_reasons=blocked,
                    injection_chars=len(injection),
                    user_id=ctx.user_id,
                    bot_id=ctx.bot_id,
                )
            return injection
        if not retrieval_query and not time_intent.active:
            retrieval_path_info = {
                "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
                "path": "skipped",
                "reason": "empty_retrieval_query",
                "route_layer": decision.layer,
            }
            blocked = [{"id": "", "reason": "empty_retrieval_query", "content": ""}]
            injection = compose_recent_guard("")
            self._log_injection_debug(
                ctx=ctx,
                intent=intent,
                results=[],
                slot_map={},
                blocked=blocked,
                conversation_memory=self._conversation_memory_injection_note(
                    {},
                    recent_fact_context=(
                        recent_fact_context if "<recent_fact_context>" in injection else ""
                    ),
                ),
                intent_context="",
                injection=injection,
                note="empty_retrieval_query",
                retrieval_info=retrieval_path_info,
            )
            if write_log and self.config.bool("memory_injection.enable_injection_logs", True):
                await self.store.add_injection_log(
                    session_id=ctx.session_id,
                    scope=ctx.scope,
                    query="",
                    selected_memory_ids=static_included_memory_ids,
                    blocked_reasons=blocked,
                    injection_chars=len(injection),
                    user_id=ctx.user_id,
                    bot_id=ctx.bot_id,
                )
            return injection

        effective_top_k = top_k or self._retrieval_top_k_for_query(ctx, retrieval_query, time_intent=time_intent)
        if time_intent.active:
            results, blocked, slot_map, time_intent = await self._search_time_window_with_backoff(
                ctx,
                retrieval_query,
                effective_top_k,
                time_intent,
            )
            timeline_already_added = True
            retrieval_path_info = dict(self._last_retrieval_path_info or {})
        elif "search_context_slots" in self.__dict__:
            results, search_blocked, slot_map = await self.search_context_slots(
                retrieval_query,
                ctx,
                effective_top_k,
                time_intent=None,
            )
            blocked = list(search_blocked)
            timeline_already_added = False
            retrieval_path_info = dict(self._last_retrieval_path_info or {})
        else:
            from ..multi_turn_window import extract_recent_turns_from_context

            mtw_turns = (
                extract_recent_turns_from_context(
                    req_contexts=getattr(req, "contexts", None),
                    current_query=retrieval_query,
                    clean_history_fn=retrieval_history_text,
                    skip_item_fn=is_static_begin_dialog_context_item,
                )
                if self.config.bool("retrieval.multi_turn_window_enabled", True)
                else []
            )
            search_outcome = await self.search_context_slots_with_trace(
                retrieval_query,
                ctx,
                effective_top_k,
                time_intent=None,
                recent_turns=mtw_turns or None,
            )
            results = search_outcome.results
            blocked = list(search_outcome.blocked)
            slot_map = search_outcome.slot_map
            timeline_already_added = False
            retrieval_path_info = dict(search_outcome.path_info or {})
        retrieval_path_info["route_layer"] = decision.layer
        slot_map, current_state_reasons = self._filter_current_state_memory_slots(
            ctx, slot_map, time_intent=time_intent
        )
        if current_state_reasons:
            blocked.extend({"id": "", "reason": reason, "content": clean_text(ctx.message_text, 180)} for reason in current_state_reasons)
            results = self._flatten_slot_map(slot_map)
        slot_map, group_actor_reasons = self._filter_group_actor_memory_slots(
            ctx,
            slot_map,
            query_text=intent.query or route_text,
        )
        if group_actor_reasons:
            blocked.extend(group_actor_reasons)
            results = self._flatten_slot_map(slot_map)

        companion_state = detect_private_companion_request(req) if req is not None else {}
        companion_deferred = self._companion_deferred_sections(event, req)
        companion_memory_present = self._companion_memory_context_present(companion_state, companion_deferred)
        slot_map, _ = self._apply_companion_dedupe(
            slot_map, companion_state, companion_memory_present, companion_deferred, blocked,
        )
        results = self._flatten_slot_map(slot_map)

        if not timeline_already_added:
            await self._add_time_window_timeline_slot(ctx, slot_map, time_intent)
        slot_map = await self._apply_memory_expression_policy(
            ctx,
            slot_map,
            decision,
            time_intent,
            query_text=intent.query or route_text,
        )
        short_reply_anchor, slot_map = self._apply_short_reply_chain_policy(
            ctx,
            event,
            slot_map,
            blocked,
            retrieval_path_info,
        )
        results = self._flatten_slot_map(slot_map)
        intent_context = self._intent_context_for_injection(intent, time_intent=time_intent)
        if decision.guard_lines:
            guard_text = "\n".join(decision.guard_lines)
            intent_context = f"{guard_text}\n{intent_context}" if intent_context else guard_text
        if short_reply_anchor:
            short_reply_guard = self._short_reply_chain_guard()
            intent_context = f"{short_reply_guard}\n{intent_context}" if intent_context else short_reply_guard
        # Merge companion emotional state: explicit params take priority, fall back to intent-extracted values
        merged_bot_mood = companion_bot_mood or getattr(intent, "companion_bot_mood", "") or ""
        merged_bot_energy = companion_bot_energy or getattr(intent, "companion_bot_energy", 0.0) or 0.0
        scene_time_of_day = self._compute_time_of_day()
        slot_map = await self._apply_scar_scene_gate_async(
            ctx, slot_map,
            companion_bot_energy=merged_bot_energy,
            time_of_day=scene_time_of_day,
        )
        results = self._flatten_slot_map(slot_map)
        injection_max_chars = max_chars or self._injection_max_chars_for_query(
            ctx,
            retrieval_query,
            time_intent=time_intent,
        )
        if short_reply_anchor:
            injection_max_chars = min(injection_max_chars, SHORT_REPLY_INJECTION_CHARS)
        injection_max_chars = max(MIN_INJECTION_CHARS, min(injection_max_chars, MAX_INJECTION_CHARS))
        included_memory_ids: list[str] = []
        injection = self.injection.compose(
            ctx,
            results,
            injection_max_chars,
            intent_context=intent_context,
            slot_sections=self._slot_sections(slot_map),
            compact_memory=bool(short_reply_anchor) or time_intent.active or self._message_requests_temporal_aggregate(ctx.message_text or intent.query),
            time_context=time_intent.display_range if time_intent.active else "",
            emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
            intimacy_level=getattr(turn_signal, "intimacy_level", 0.0),
            companion_bot_mood=merged_bot_mood,
            companion_bot_energy=merged_bot_energy,
            time_of_day=scene_time_of_day,
            cross_window_emotional_hint=self._get_cross_window_emotional_hint(ctx),
            address_hint=self._address_hint_for_injection(
                ctx,
                companion_state=companion_state,
                event=event,
                req=req,
            ),
            recent_fact_context=recent_fact_context,
            recent_cross_window_context=recent_cross_window_context,
            included_memory_ids=included_memory_ids,
            core_memories=core_memories,
            core_memory_max_chars=core_memory_max_chars,
            max_item_chars=self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS),
            recall_tools_available=recall_tools_available,
            offered_tools=self._active_request_tool_names(req) if req is not None else None,
        )
        injection_omissions, _diagnostic_included_memory_ids = self.injection.diagnostic_snapshot()
        blocked.extend(injection_omissions)
        conversation_memory_note = self._conversation_memory_injection_note(
            slot_map,
            recent_fact_context=(recent_fact_context if "<recent_fact_context>" in injection else ""),
        )
        await self._detect_and_queue_emotional_events(
            ctx, results,
            companion_bot_mood=merged_bot_mood,
            companion_bot_energy=merged_bot_energy,
            emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
        )
        self._maybe_record_persona_touch(
            ctx,
            results,
            emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
            intimacy_level=getattr(turn_signal, "intimacy_level", 0.0),
            companion_state=companion_state,
            event=event,
            req=req,
        )
        self._log_injection_debug(
            ctx=ctx,
            intent=intent,
            results=results,
            slot_map=slot_map,
            blocked=blocked,
            conversation_memory=conversation_memory_note,
            intent_context=intent_context,
            injection=injection,
            note=note if injection else f"{note}:no_injection_body",
            retrieval_info=retrieval_path_info,
        )
        if write_log and self.config.bool(
            "memory_injection.enable_injection_logs", True
        ):
            await self.store.add_injection_log(
                session_id=ctx.session_id,
                scope=ctx.scope,
                query=intent.query,
                selected_memory_ids=included_memory_ids,
                blocked_reasons=blocked[:30],
                injection_chars=len(injection),
                user_id=ctx.user_id,
                bot_id=ctx.bot_id,
            )
        return injection

    async def _turn_memory_revision(self, *, fresh_if_untracked: bool = False) -> str:
        """Turn-local memoized memory_revision(), automatically invalidated on any in-process write."""
        memo = _TURN_INJECTION_MEMO.get()
        counter = self._memory_change_counter()
        if memo is not None and "memory_revision" in memo:
            if isinstance(counter, int):
                if memo.get("mem_rev_counter") == counter:
                    return str(memo["memory_revision"])
            elif not fresh_if_untracked:
                return str(memo["memory_revision"])
        revision = str(await self.store.memory_revision())
        if memo is not None and counter == self._memory_change_counter():
            memo["memory_revision"] = revision
            memo["mem_rev_counter"] = counter
        return revision

    async def _turn_core_memories(
        self,
        ctx: SessionContext,
        *,
        limit: int | None = None,
    ) -> list[MemoryRecord]:
        """Turn-local memoized core_memories_for_context(ctx), invalidated on any in-process write."""
        memo = _TURN_INJECTION_MEMO.get()
        counter = self._memory_change_counter()
        cache_key = (
            clean_text(getattr(ctx, "scope", ""), 40),
            clean_text(getattr(ctx, "session_id", ""), 200),
            clean_text(getattr(ctx, "user_id", ""), 120),
            clean_text(getattr(ctx, "group_id", ""), 120),
            clean_text(getattr(ctx, "bot_id", ""), 120),
            clean_text(getattr(ctx, "persona_id", ""), 120),
            clean_text(getattr(ctx, "subject_person_id", ""), 80),
            clean_text(getattr(ctx, "identity_assurance", ""), 40),
            bool(getattr(ctx, "strict_session_only", False)),
            limit,
        )
        if memo is not None:
            core_map = memo.setdefault("core_memories", {})
            cached = core_map.get(cache_key)
            if cached is not None:
                stored_counter, stored_records = cached
                if stored_counter == counter:
                    return list(stored_records)
        records = (
            await self.core_memories_for_context(ctx)
            if limit is None
            else await self.core_memories_for_context(ctx, limit=limit)
        )
        if memo is not None and counter == self._memory_change_counter():
            memo.setdefault("core_memories", {})[cache_key] = (counter, list(records))
        return records

    @staticmethod
    def _event_observed_image_asset_ids(event: Any) -> list[str]:
        if event is None:
            return []
        from ..image_memory import EVENT_OBSERVED_IMAGE_REFS_ATTR

        raw = getattr(event, EVENT_OBSERVED_IMAGE_REFS_ATTR, None)
        if not isinstance(raw, (list, tuple)):
            return []
        return list(dict.fromkeys(clean_text(x, 120) for x in raw if clean_text(x, 120)))

    @staticmethod
    def _event_observed_new_image_asset_ids(event: Any) -> list[str]:
        if event is None:
            return []
        from ..image_memory import EVENT_OBSERVED_NEW_IMAGE_REFS_ATTR

        raw = getattr(event, EVENT_OBSERVED_NEW_IMAGE_REFS_ATTR, None)
        if not isinstance(raw, (list, tuple)):
            return []
        return list(dict.fromkeys(clean_text(x, 120) for x in raw if clean_text(x, 120)))

    @classmethod
    def _remember_event_observed_images(
        cls,
        event: Any,
        saved: list[dict[str, Any]],
    ) -> list[str]:
        ids = list(
            dict.fromkeys(
                clean_text(rec.get("id"), 120)
                for rec in (saved or ())
                if isinstance(rec, dict) and clean_text(rec.get("id"), 120)
            )
        )
        if not ids or event is None:
            return ids
        from ..image_memory import (
            EVENT_OBSERVED_IMAGE_REFS_ATTR,
            EVENT_OBSERVED_NEW_IMAGE_REFS_ATTR,
        )

        merged = list(dict.fromkeys([*cls._event_observed_image_asset_ids(event), *ids]))
        new_ids = list(
            dict.fromkeys(
                [
                    *cls._event_observed_new_image_asset_ids(event),
                    *(
                        clean_text(rec.get("id"), 120)
                        for rec in (saved or ())
                        if isinstance(rec, dict)
                        and clean_text(rec.get("id"), 120)
                        and not bool(rec.get("deduplicated"))
                    ),
                ]
            )
        )
        try:
            setattr(event, EVENT_OBSERVED_IMAGE_REFS_ATTR, merged)
            if new_ids:
                setattr(event, EVENT_OBSERVED_NEW_IMAGE_REFS_ATTR, new_ids)
        except (AttributeError, TypeError):
            pass
        return merged

    @staticmethod
    def _collect_batch_image_refs(
        rows: list[dict[str, Any]] | tuple[dict[str, Any], ...],
        payload: dict[str, Any] | None = None,
    ) -> list[str]:
        from ..image_memory import extract_image_refs_from_metadata

        refs: list[str] = []
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            for aid in extract_image_refs_from_metadata(row.get("metadata")):
                if aid not in refs:
                    refs.append(aid)
        if isinstance(payload, dict):
            for aid in extract_image_refs_from_metadata(payload):
                if aid not in refs:
                    refs.append(aid)
        return refs[:16]

    def _lookup_cached_text_embedding(self, text: str) -> list[float]:
        """Synchronously reuse a cached normalized embedding vector (0ms, zero I/O)."""
        if not text:
            return []
        cache = self.__dict__.get("_query_vector_cache")
        if not isinstance(cache, dict) or not cache:
            return []
        from ..vector_search import normalize_query_embedding_text

        norm_text = normalize_query_embedding_text(text)
        if not norm_text:
            return []
        ttl = max(
            0.0,
            float(
                self.config.float("retrieval_advanced.query_vector_cache_ttl_seconds", 30.0)
                if getattr(self, "config", None) is not None
                else 30.0
            ),
        )
        if ttl <= 0.0:
            return []
        now = time.monotonic()
        configured_pid = (
            clean_text(self.config.get("retrieval.embedding_provider_id", ""), 160)
            if getattr(self, "config", None) is not None
            else ""
        )
        if configured_pid:
            entry = cache.get((configured_pid, norm_text))
            if isinstance(entry, tuple) and len(entry) == 2:
                stored_at, vec = entry
                if now - float(stored_at) <= ttl and vec:
                    return list(vec)
        for key, entry in list(cache.items()):
            if not (isinstance(key, tuple) and len(key) == 2 and key[1] == norm_text):
                continue
            if not (isinstance(entry, tuple) and len(entry) == 2):
                continue
            stored_at, vec = entry
            if now - float(stored_at) <= ttl and vec:
                return list(vec)
        return []

    async def _compute_text_embedding_best_effort(
        self,
        ctx: SessionContext,
        text: str,
        *,
        usage_task: str = "image_caption_embedding",
    ) -> list[float]:
        """Compute or reuse a normalized embedding via the existing gateway; graceful empty fallback."""
        cleaned = clean_text(text, 400)
        if not cleaned:
            return []
        cached = self._lookup_cached_text_embedding(cleaned)
        if cached:
            return cached
        cfg = getattr(self, "config", None)
        if cfg is None or not cfg.bool("retrieval.embedding_enabled", False):
            return []
        resolver = getattr(self, "_resolve_embedding_provider", None)
        embedder = getattr(self, "_embed_text_with_provider", None)
        if not callable(resolver) or not callable(embedder):
            return []
        try:
            provider, provider_id = await resolver(ctx)
            if provider is None:
                return []
            resolved_pid = clean_text(provider_id, 160) or self._provider_runtime_id(provider) or "<auto>"
            raw_vec = await embedder(
                provider,
                cleaned,
                provider_id=resolved_pid,
                usage_task=usage_task,
            )
            vec = self._normalize_embedding_vector(raw_vec)
            if not vec:
                return []
            from ..vector_search import normalize_query_embedding_text, put_shared_query_embedding

            norm_text = normalize_query_embedding_text(cleaned)
            cache = self.__dict__.get("_query_vector_cache")
            if isinstance(cache, dict) and norm_text:
                cache[(resolved_pid, norm_text)] = (time.monotonic(), list(vec))
                if len(cache) > 64:
                    oldest = min(cache.items(), key=lambda item: item[1][0])[0]
                    cache.pop(oldest, None)
            if norm_text:
                put_shared_query_embedding(provider, resolved_pid, norm_text, vec)
            return vec
        except Exception as exc:
            logger.debug("[MemoryCompanion] 图片说明向量计算回落为空: %s", exc)
            return []

    def _schedule_image_asset_embedding(
        self,
        ctx: SessionContext,
        *,
        asset_id: str,
        caption: str,
    ) -> None:
        """Asynchronously compute and backfill embedding_blob for a visual asset without blocking turns."""
        aid = clean_text(asset_id, 120)
        cleaned_caption = clean_text(caption, 400)
        if not aid or not cleaned_caption:
            return
        cfg = getattr(self, "config", None)
        if cfg is None or not cfg.bool("retrieval.embedding_enabled", False):
            return
        if not callable(getattr(self.store, "update_image_asset_embedding", None)):
            return
        inflight = self.__dict__.setdefault("_image_embedding_inflight", set())
        if aid in inflight:
            return
        inflight.add(aid)

        async def _run() -> None:
            try:
                from ..image_memory import pack_embedding_f32

                vec = await self._compute_text_embedding_best_effort(
                    ctx,
                    cleaned_caption,
                    usage_task="image_caption_embedding",
                )
                blob = pack_embedding_f32(vec)
                if blob:
                    await self.store.update_image_asset_embedding(
                        aid,
                        blob,
                        expected_caption=cleaned_caption,
                    )
            except Exception as exc:
                logger.debug("[MemoryCompanion] 图片说明向量异步回填失败: asset=%s error=%s", aid, exc)
            finally:
                inflight.discard(aid)

        task = self._enqueue_hook_persistence(_run(), label=f"image-embed:{aid[:12]}")
        if task is None:
            inflight.discard(aid)

    async def _backfill_event_image_refs(self, event: Any, asset_ids: list[str]) -> None:
        """Attach observed image asset IDs onto already-committed incoming timeline rows."""
        if event is None or not asset_ids:
            return
        if not callable(getattr(self.store, "backfill_timeline_display_metadata", None)):
            return
        raw_receipts = get_incoming_capture_receipts(event)
        receipt = get_incoming_capture_receipt(event)
        receipts = (
            list(raw_receipts)
            if isinstance(raw_receipts, list) and raw_receipts
            else ([receipt] if isinstance(receipt, dict) else [])
        )
        for item in receipts:
            if (
                not isinstance(item, dict)
                or item.get("status") != "committed"
                or item.get("source_state") != "current"
            ):
                continue
            tl_id = clean_text(str(item.get("source_ref") or "").removeprefix("timeline:"), 160)
            if not tl_id:
                continue
            try:
                await self.store.backfill_timeline_display_metadata(
                    tl_id,
                    {
                        "image_asset_ids": list(asset_ids),
                        "image_refs": list(asset_ids),
                    },
                )
            except Exception as exc:
                logger.debug("[MemoryCompanion] 回填时间线图片引用失败: tl=%s error=%s", tl_id, exc)

    async def _bind_summary_image_assets(
        self,
        ctx: SessionContext,
        rows: list[dict[str, Any]],
        payload: dict[str, Any] | None,
        memory_id: str,
        *,
        fallback_content: str = "",
    ) -> list[dict[str, Any]]:
        """Bind observed image assets from a summarized batch onto the new summary memory_id."""
        mid = clean_text(memory_id, 120)
        binder = getattr(self.store, "bind_image_assets_to_memory", None)
        if not mid or not callable(binder):
            return []
        from ..image_memory import (
            DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
            build_summary_image_caption,
            parse_iso_utc,
            resolve_summary_image_caption_for_asset,
        )

        explicit_ids = self._collect_batch_image_refs(rows, payload)
        occurred_dts = [
            dt
            for row in (rows or ())
            if isinstance(row, dict)
            for dt in (parse_iso_utc(row.get("occurred_at")),)
            if dt is not None
        ]
        if not occurred_dts:
            occurred_dts = [
                dt
                for row in (rows or ())
                if isinstance(row, dict)
                for dt in (parse_iso_utc(row.get("created_at")),)
                if dt is not None
            ]
        window_start = min(occurred_dts).isoformat() if occurred_dts else ""
        window_end = max(occurred_dts).isoformat() if occurred_dts else ""
        if not explicit_ids and not window_start:
            return []

        env = ScopeEnvelope.from_context(ctx)
        if env.has_attribution_conflict:
            return []
        effective_scope = env.scope or clean_text(ctx.scope, 32)
        summary_caption = build_summary_image_caption(
            payload,
            fallback_content=fallback_content,
            max_chars=DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
            scope=effective_scope,
            multi_asset_batch=len(explicit_ids) > 1,
        )

        def _resolve_asset_caption(asset_info: dict[str, Any]) -> str:
            return resolve_summary_image_caption_for_asset(
                asset_id=str(asset_info.get("id") or ""),
                asset_user_id=str(asset_info.get("user_id") or ""),
                asset_seen_at=str(
                    asset_info.get("last_seen_at") or asset_info.get("first_seen_at") or ""
                ),
                scope=effective_scope,
                rows=rows,
                payload=payload,
                fallback_content=fallback_content,
                max_chars=DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
                total_bound_assets=int(asset_info.get("total_bound_assets") or 1),
            )

        bind_kwargs: dict[str, Any] = {
            "memory_id": mid,
            "scope": effective_scope,
            "owner_bot_id": env.owner_bot_id or clean_text(ctx.bot_id, 120),
            "persona_id": env.persona_id or clean_text(ctx.persona_id, 120),
            "session_id": env.session_id or clean_text(ctx.session_id, 160),
            "group_id": env.group_id or clean_text(ctx.group_id, 120),
            "user_id": env.user_id or clean_text(ctx.user_id, 120),
            "asset_ids": explicit_ids,
            "caption": summary_caption,
            "window_start": window_start,
            "window_end": window_end,
        }
        try:
            sig = inspect.signature(binder)
            if "caption_resolver" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                bind_kwargs["caption_resolver"] = _resolve_asset_caption
        except (TypeError, ValueError):
            pass
        try:
            bound = await binder(**bind_kwargs)
        except Exception as exc:
            logger.debug(
                "[MemoryCompanion] 摘要写回绑定视觉资产失败: session=%s memory=%s error=%s",
                ctx.session_id,
                mid,
                exc,
            )
            return []
        for item in bound or ():
            if not isinstance(item, dict):
                continue
            item_caption = clean_text(item.get("caption"), 400)
            if item_caption and (item.get("caption_updated") or not item.get("has_embedding")):
                self._schedule_image_asset_embedding(
                    ctx,
                    asset_id=str(item.get("id") or ""),
                    caption=item_caption,
                )
        return list(bound or ())

    async def observe_inbound_images(
        self,
        ctx: SessionContext,
        *,
        event: Any = None,
        req: Any = None,
        image_bytes_list: list[bytes] | None = None,
        caption: str = "",
        captions: list[str] | None = None,
        memory_id: str = "",
        embedding: list[float] | None = None,
        embeddings: list[list[float] | None] | None = None,
        compute_embedding: bool = True,
    ) -> list[dict[str, Any]]:
        """Persist perceptual dHash signatures, real captions, and async embeddings within ScopeEnvelope."""
        from ..image_memory import (
            extract_inbound_image_captions,
            extract_inbound_image_entries,
            record_image_observation,
        )

        if image_bytes_list is None:
            entries = extract_inbound_image_entries(event=event, req=req)
            payloads = [blob for blob, _cap in entries]
            extracted_captions = [cap for _blob, cap in entries]
        else:
            payloads = list(image_bytes_list)
            extracted_captions = (
                list(captions)
                if captions is not None
                else (
                    []
                    if caption
                    else extract_inbound_image_captions(event=event, req=req)
                )
            )
        if not payloads:
            return []

        saved: list[dict[str, Any]] = []
        for idx, blob in enumerate(payloads[:4]):
            item_caption = ""
            if captions is not None and idx < len(captions) and clean_text(captions[idx], 400):
                item_caption = clean_text(captions[idx], 400)
            elif caption:
                item_caption = clean_text(caption, 400)
            elif idx < len(extracted_captions) and clean_text(extracted_captions[idx], 400):
                item_caption = clean_text(extracted_captions[idx], 400)
            elif len(extracted_captions) == 1 and clean_text(extracted_captions[0], 400):
                item_caption = clean_text(extracted_captions[0], 400)

            item_embedding: list[float] | None = None
            if embeddings is not None and idx < len(embeddings) and embeddings[idx]:
                item_embedding = list(embeddings[idx] or [])
            elif embedding is not None and (idx == 0 or len(payloads) == 1 or bool(caption)):
                item_embedding = list(embedding)
            elif item_caption and compute_embedding:
                cached_vec = self._lookup_cached_text_embedding(item_caption)
                if cached_vec:
                    item_embedding = cached_vec

            try:
                rec = await record_image_observation(
                    self.store,
                    image_bytes=blob,
                    ctx=ctx,
                    caption=item_caption,
                    memory_id=memory_id,
                    embedding=item_embedding,
                )
                if rec:
                    saved.append(rec)
                    effective_caption = clean_text(rec.get("caption"), 400)
                    if (
                        compute_embedding
                        and effective_caption
                        and item_embedding is None
                        and (not rec.get("has_embedding") or rec.get("caption_changed"))
                    ):
                        self._schedule_image_asset_embedding(
                            ctx,
                            asset_id=str(rec.get("id") or ""),
                            caption=effective_caption,
                        )
            except Exception as exc:
                logger.debug("[MemoryCompanion] 记录图片感知指纹失败: %s", exc)

        if saved and event is not None:
            saved_ids = self._remember_event_observed_images(event, saved)
            if saved_ids:
                self._enqueue_hook_persistence(
                    self._backfill_event_image_refs(event, saved_ids),
                    label="image-ref-backfill",
                )
        return saved

    async def recall_and_inject_visual_hints(
        self,
        ctx: SessionContext,
        req: Any,
        *,
        event: Any = None,
        query_embedding: list[float] | None = None,
        observe_images: bool = True,
    ) -> list[Any]:
        """Recall scoped visual memories (<1ms dHash / caption vector) and inject into Zone C only."""
        from ..image_memory import (
            extract_inbound_image_entries,
            inject_visual_memory_hints,
            recall_visual_memories,
        )

        entries = extract_inbound_image_entries(event=event, req=req)
        payloads = [blob for blob, _cap in entries]
        captions = [cap for _blob, cap in entries]
        effective_query_embedding = (
            list(query_embedding)
            if query_embedding
            else (
                self._lookup_cached_text_embedding(ctx.message_text)
                if getattr(ctx, "message_text", "")
                else []
            )
        )
        if not payloads and not effective_query_embedding:
            return []
        try:
            allow_group_pub = bool(
                getattr(getattr(self, "policy", None), "allow_group_public_in_private", False)
            )
            already_observed = bool(self._event_observed_image_asset_ids(event))
            exclude_ids = self._event_observed_new_image_asset_ids(event)
            matches, elapsed_ms = await recall_visual_memories(
                self.store,
                ctx=ctx,
                image_bytes_list=payloads,
                query_embedding=effective_query_embedding or None,
                limit=2,
                allow_group_public_in_private=allow_group_pub,
                exclude_asset_ids=exclude_ids,
            )
            if matches:
                inject_visual_memory_hints(req, matches, max_items=2)
                logger.debug(
                    "[MemoryCompanion] 注入视觉记忆提示: session=%s matches=%d elapsed_ms=%.2f",
                    ctx.session_id,
                    len(matches),
                    elapsed_ms,
                )
            if payloads and observe_images and not already_observed:
                primary_caption = next((c for c in captions if c), "")
                initial_embeddings: list[list[float] | None] = [
                    (self._lookup_cached_text_embedding(c) or None) if c else None
                    for c in captions
                ]
                primary_embedding = next((vec for vec in initial_embeddings if vec), None)
                await self.observe_inbound_images(
                    ctx,
                    event=event,
                    req=req,
                    image_bytes_list=payloads,
                    caption=primary_caption,
                    captions=captions,
                    embedding=primary_embedding,
                    embeddings=initial_embeddings,
                )
            return matches
        except Exception as exc:
            logger.debug("[MemoryCompanion] 视觉记忆召回跳过: %s", exc)
            return []

    async def inject_memories(self, ctx: SessionContext, req: Any, *, event: Any = None) -> None:
        timeline_token = None
        memo_token = None
        if _TURN_TIMELINE_CACHE.get() is None:
            timeline_token = _TURN_TIMELINE_CACHE.set({})
        if _TURN_INJECTION_MEMO.get() is None:
            memo_token = _TURN_INJECTION_MEMO.set({})
        try:
            return await self._inject_memories_impl(ctx, req, event=event)
        finally:
            if memo_token is not None:
                _TURN_INJECTION_MEMO.reset(memo_token)
            if timeline_token is not None:
                _TURN_TIMELINE_CACHE.reset(timeline_token)

    async def _inject_memories_impl(self, ctx: SessionContext, req: Any, *, event: Any = None) -> None:
        if _TURN_INJECTION_MEMO.get() is None:
            memo_token = _TURN_INJECTION_MEMO.set({})
            try:
                return await self._inject_memories_body(ctx, req, event=event)
            finally:
                _TURN_INJECTION_MEMO.reset(memo_token)
        return await self._inject_memories_body(ctx, req, event=event)

    async def _inject_memories_body(self, ctx: SessionContext, req: Any, *, event: Any = None) -> None:
        stage_timer = _HOOK_STAGE_TIMER.get() or getattr(self, "_hook_stage_timer", None)
        self._apply_core_memory_prefix_text(req, "")
        self._apply_group_regulars_prefix_text(req, "")
        self._mark_memory_companion_injection_state(event, req, injected=False, conversation_memory=False, slot_map={})
        removed = remove_temp_text(
            req,
            MEMORY_COMPANION_INJECTION_HEADER,
            MEMORY_COMPANION_INJECTION_FOOTER,
        )
        from ..image_memory import VISUAL_MEMORY_HINTS_FOOTER, VISUAL_MEMORY_HINTS_HEADER
        remove_temp_text(req, VISUAL_MEMORY_HINTS_HEADER, VISUAL_MEMORY_HINTS_FOOTER)
        if removed:
            logger.info("[MemoryCompanion] 已清理历史记忆包注入片段: session=%s count=%s", ctx.session_id, removed)
        if not self.config.bool("memory_injection.enabled", True):
            self._mark_memory_companion_injection_state(event, req, injected=False, conversation_memory=False, slot_map={})
            if self.config.bool("memory_injection.debug_log_injection_enabled", False):
                logger.info("[MemoryCompanion] 记忆注入已关闭: session=%s", ctx.session_id)
            return
        if not self._scope_feature_enabled(ctx, "recall"):
            self._mark_memory_companion_injection_state(
                event, req, injected=False, conversation_memory=False, slot_map={}
            )
            return
        # Rendered text contains the current turn. Only the retrieval layer may
        # reuse cached candidates; it keys and revalidates them independently.
        cache = getattr(self, "_injection_cache", None)
        if isinstance(cache, dict):
            cache.pop(ctx.session_id, None)
        p5_gate = await self._await_profiled_stage(
            self._p5_gate(event=event, sink="memory_recall"),
            stage_timer,
            "p5_gate_wait",
        )
        if stage_timer:
            stage_timer.mark("p5_gate")
        if not p5_gate.get("ok"):
            self._mark_memory_companion_injection_state(
                event,
                req,
                injected=False,
                conversation_memory=False,
                slot_map={},
            )
            logger.info(
                "[MemoryCompanion] P5 召回闸门未放行本轮记忆注入: session=%s state=%s error=%s",
                ctx.session_id,
                p5_gate.get("state"),
                p5_gate.get("error_code"),
            )
            return
        self._sanitize_request_history_for_companion(ctx, req)
        visual_matches = await self.recall_and_inject_visual_hints(ctx, req, event=event)
        shared_bundle = self._extract_optional_laya_turn_bundle(event, req)
        turn_signal = analyze_turn_signal(
            ctx.message_text,
            laya_turn_bundle=shared_bundle,
            role_aliases=self._active_role_aliases(ctx, event=event, req=req),
        )
        low_guard_enabled = self._context_bool(ctx, "low_information_guard_enabled", True)
        skip_long_memory = bool(
            low_guard_enabled
            and turn_signal.low_information
            and turn_signal.kind == "affection"
            and self._context_bool(ctx, "suppress_memory_on_low_information", True)
        )
        core_memory_max_chars = self.config.int("core_memory.max_chars", DEFAULT_CORE_MEMORY_CHARS)
        freeze_generation = getattr(self, "_frozen_core_generation", 0)
        frozen_core_snapshot = self._get_frozen_core_memory_snapshot(
            ctx,
            max_chars=core_memory_max_chars,
            touch=True,
            allow_fallback_persona=False,
        )
        core_memory_tail_delta = ""
        core_memory_delta_records: list[MemoryRecord] = []
        current_core_mutation_seq = int(getattr(self, "_core_memory_mutation_seq", 0))
        need_live_core_for_delta = (
            frozen_core_snapshot is not None
            and frozen_core_snapshot.mutation_seq_seen != current_core_mutation_seq
        )
        static_core_revision = ""
        if skip_long_memory:
            # Low-information turns skip Layer 4 dynamic memory & recent fact windows,
            # while Layer 2 <core_memory> stays frozen for the session to keep KV-Cache stable.
            recent_fact_context = ""
            recent_cross_window_context = ""
            if frozen_core_snapshot is not None:
                core_memories = []
                if stage_timer:
                    stage_timer.mark("core_memories")
                    stage_timer.mark("recent_fact")
                    stage_timer.mark("cross_window")
            else:
                static_core_revision = await self._turn_memory_revision()
                core_memories = (
                    await self._await_profiled_stage(
                        self._turn_core_memories(ctx),
                        stage_timer,
                        "core_memories",
                    )
                    if self.config.bool("core_memory.enabled", True)
                    else []
                )
                if stage_timer:
                    stage_timer.mark("core_memories")
                    stage_timer.mark("recent_fact")
                    stage_timer.mark("cross_window")
        else:
            skip_core_query = frozen_core_snapshot is not None and not need_live_core_for_delta
            if not skip_core_query:
                static_core_revision, static_context = await asyncio.gather(
                    self._turn_memory_revision(),
                    self._load_static_memory_context(ctx, stage_timer),
                )
            else:
                static_context = await self._load_static_memory_context(
                    ctx, stage_timer, skip_core_memories=True
                )
            core_memories, recent_fact_context, recent_cross_window_context = static_context
        if need_live_core_for_delta and frozen_core_snapshot is not None:
            delta_opts = self._core_memory_render_options(ctx)
            core_memory_tail_delta, core_memory_delta_records = self._compose_core_memory_tail_delta(
                frozen_core_snapshot,
                core_memories,
                content_filter_patterns=delta_opts["content_filter_patterns"],
                max_block_chars=delta_opts["max_block_chars"],
            )
        # Publish and freeze Layer 2 <core_memory> as soon as core_memories are loaded
        # (before slow recall_gate / embedding / rerank I/O) so a hook-budget timeout
        # during Layer 4 retrieval never strips core memory on cold-start or idle-refresh turns.
        core_ids, core_refs, core_published, core_prefix_chars = await self._await_profiled_stage(
            self._publish_core_memory_prefix(
                ctx,
                req,
                core_memories,
                core_memory_max_chars,
                preloaded_core_revision=static_core_revision,
                frozen_snapshot=frozen_core_snapshot,
                freeze_generation=freeze_generation,
            ),
            stage_timer,
            "core_memory_publish",
        )
        isolate_low_information = False
        isolate_topic_shift = False
        topic_shift_reason = ""
        previous_gap = None
        if low_guard_enabled and turn_signal.low_information:
            if turn_signal.kind == "affection":
                isolate_low_information = True
            else:
                previous_gap = await self._previous_context_gap_minutes(ctx)
                gap_limit = max(0, self._context_int(ctx, "low_information_gap_minutes", 20))
                isolate_low_information = previous_gap is None
                if not isolate_low_information and gap_limit > 0:
                    isolate_low_information = previous_gap >= gap_limit
        elif self._context_bool(ctx, "topic_shift_guard_enabled", True):
            recent_rows = await self._recent_timeline_cached(
                limit=self._context_int(ctx, "topic_shift_guard_recent_events", 6),
                scope=ctx.scope,
                session_id=ctx.session_id,
                entity_id=ctx.current_target_id,
            )
            recent_rows = self._filter_rows_after_window_reset(ctx.session_id, recent_rows)
            if not self._message_requests_personalized_context(ctx.message_text):
                topic_shift_reason = self._topic_shift_guard_reason(turn_signal, recent_rows)
            isolate_topic_shift = bool(topic_shift_reason)

        isolate_request_context = isolate_low_information or isolate_topic_shift
        if isolate_low_information:
            logger.info(
                "[MemoryCompanion] 低信息输入已抑制旧长期记忆并保留原始对话: session=%s kind=%s reason=%s previous_gap=%s",
                ctx.session_id,
                turn_signal.kind,
                turn_signal.reason,
                f"{previous_gap:.1f}m" if previous_gap is not None else "none",
            )
        if isolate_topic_shift:
            logger.info(
                "[MemoryCompanion] 新话题请求已抑制旧长期记忆并保留原始对话: session=%s reason=%s",
                ctx.session_id,
                topic_shift_reason,
            )

        companion_state = detect_private_companion_request(req)
        if stage_timer:
            stage_timer.mark("guards")
        companion_deferred = self._companion_deferred_sections(event, req)
        companion_memory_present = self._companion_memory_context_present(companion_state, companion_deferred)
        companion_v2_blocked: list[dict[str, Any]] = []
        if companion_memory_present and companion_state.get("has_cross_window") and recent_cross_window_context:
            recent_cross_window_context = ""
            companion_v2_blocked.append(
                {"id": "", "reason": "companion_v2_dedup:recent_cross_window_suppressed", "content": ""}
            )
        time_intent = await self._resolve_turn_time_intent(
            ctx, ctx.message_text, event=event, req=req
        )
        decision = self._memory_route_decision(
            ctx,
            turn_signal,
            time_intent,
            isolate_request_context=isolate_request_context,
            topic_shift_reason=topic_shift_reason,
            directed_at_bot=(
                ctx.scope == "group" and self._message_is_directed_at_bot(ctx, event)
            ),
        )
        query_mode = decision.query_mode
        intent = self.intent_builder.build(
            ctx,
            req=req,
            event=event,
            query_mode=query_mode,
        )
        if decision.allow_contextual_expansion:
            intent = await self._expand_contextual_retrieval_intent(ctx, intent, turn_signal, req=req)
        retrieval_query = self._query_for_time_intent(intent.query, time_intent)
        if stage_timer:
            stage_timer.mark("intent")
        if not retrieval_query and not time_intent.active:
            retrieval_path_info = {
                "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
                "path": "skipped",
                "reason": "empty_retrieval_query",
                "route_layer": decision.layer,
            }
            blocked = [{"id": "", "reason": "empty_retrieval_query", "content": ""}, *companion_v2_blocked]
            intent_context = "\n".join(decision.guard_lines)
            injection = ""
            actual_injected_memory_ids: list[str] = []
            recall_tools_available = self._recall_tools_available_for_request(ctx, req)
            _req_prompt_text = str(getattr(req, "prompt", "") or "")
            _msg_snippet = clean_text(ctx.message_text, 280)
            _include_current_msg = bool(_msg_snippet and _msg_snippet not in _req_prompt_text)
            _static_rules_hoisted = MEMORY_CONTEXT_RULES_HEADER in str(getattr(req, "system_prompt", "") or "")
            if recent_fact_context or recent_cross_window_context or core_memory_tail_delta:
                injection = self.injection.compose(
                    ctx,
                    [],
                    self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
                    intent_context=intent_context,
                    emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
                    intimacy_level=getattr(turn_signal, "intimacy_level", 0.0),
                    companion_bot_mood=getattr(intent, "companion_bot_mood", "") or "",
                    companion_bot_energy=getattr(intent, "companion_bot_energy", 0.0) or 0.0,
                    time_of_day=self._compute_time_of_day(),
                    recent_fact_context=recent_fact_context,
                    recent_cross_window_context=recent_cross_window_context,
                    core_memory_delta=core_memory_tail_delta,
                    core_memory_delta_records=core_memory_delta_records,
                    core_memories=[],
                    core_memory_max_chars=core_memory_max_chars,
                    included_memory_ids=actual_injected_memory_ids,
                    max_item_chars=self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS),
                    recall_tools_available=recall_tools_available,
                    static_rules_hoisted=_static_rules_hoisted,
                    include_current_user_message=_include_current_msg,
                    skip_empty_context=True,
                )
            self._log_injection_debug(
                ctx=ctx,
                intent=intent,
                results=[],
                slot_map={},
                blocked=blocked,
                conversation_memory=self._conversation_memory_injection_note(
                    {},
                    recent_fact_context=(recent_fact_context if "<recent_fact_context>" in injection else ""),
                ),
                intent_context=intent_context,
                injection=injection,
                note="empty_retrieval_query",
                retrieval_info=retrieval_path_info,
            )
            published = False
            if injection:
                published = await self._publish_reply_memory_context(
                    ctx, req, event=event, injection=injection, slot_map={},
                    strategy_id="existing.core_and_recent_context",
                )
            core_ids, core_refs, core_published, core_prefix_chars = self._reconcile_early_core_memory_prefix(
                ctx,
                req,
                core_memory_max_chars=core_memory_max_chars,
                core_published=core_published,
            )
            if core_published:
                await self._merge_core_memory_publication(
                    event, req, slot_map={}, core_ids=core_ids, core_refs=core_refs,
                    layer4_published=published, actual_injected_memory_ids=actual_injected_memory_ids,
                )
                published = True
            _reg_pub, reg_prefix_chars = await self._publish_group_regulars_prefix(
                ctx, req, freeze_generation=freeze_generation
            )
            total_injected_chars = (
                (len(injection) if injection and published else 0)
                + (core_prefix_chars if core_published else 0)
                + (reg_prefix_chars if _reg_pub else 0)
            )
            if self.config.bool("memory_injection.enable_injection_logs", True):
                self._enqueue_hook_persistence(
                    self.store.add_injection_log(
                        session_id=ctx.session_id,
                        scope=ctx.scope,
                        query="",
                        selected_memory_ids=actual_injected_memory_ids if published else [],
                        blocked_reasons=blocked,
                        injection_chars=total_injected_chars if published else 0,
                        user_id=ctx.user_id,
                        bot_id=ctx.bot_id,
                    ),
                    label="injection-log-empty-query",
                )
            return
        blocked: list[dict[str, Any]] = list(companion_v2_blocked)
        retrieval_path_info: dict[str, Any] = {
            "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
            "path": "skipped",
            "reason": "not_started",
        }
        suppress_topic_shift_memory = (
            isolate_topic_shift
            and self._context_bool(ctx, "suppress_memory_on_topic_shift", True)
            and not time_intent.active
            and not self._message_requests_memory_context(ctx.message_text)
            and not self._message_requests_personalized_context(ctx.message_text)
        )
        timeline_already_added = False
        recall_suppressed = False
        if decision.suppress_long_memory:
            recall_suppressed = True
            results = []
            slot_map = {}
            blocked.append(
                {
                    "id": "",
                    "reason": decision.suppress_reason or decision.layer,
                    "content": clean_text(ctx.message_text, 180),
                }
            )
            retrieval_path_info = {
                "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
                "path": "skipped",
                "reason": decision.suppress_reason or decision.layer,
                "route_layer": decision.layer,
            }
        elif suppress_topic_shift_memory:
            recall_suppressed = True
            results = []
            slot_map = {}
            blocked.append(
                {
                    "id": "",
                    "reason": "topic_shift_guard:long_term_memory_suppressed",
                    "content": topic_shift_reason,
                }
            )
            retrieval_path_info = {
                "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
                "path": "skipped",
                "reason": "topic_shift_guard:long_term_memory_suppressed",
                "route_layer": decision.layer,
            }
        else:
            recall_gate_decision = await self._await_profiled_stage(
                self._evaluate_recall_gate(
                    ctx,
                    decision,
                    time_intent,
                    event=event,
                    req=req,
                    retrieval_query=retrieval_query,
                ),
                stage_timer,
                "recall_gate",
            )
            if stage_timer:
                stage_timer.mark("recall_gate")
            if recall_gate_decision is not None and not recall_gate_decision.needs_recall and not time_intent.active:
                recall_suppressed = True
                results = []
                slot_map = {}
                gate_trace = recall_gate_decision.as_dict()
                blocked.append(
                    {
                        "id": "",
                        "reason": f"recall_gate:{recall_gate_decision.source}:{recall_gate_decision.reason}",
                        "content": clean_text(ctx.message_text or retrieval_query, 180),
                    }
                )
                retrieval_path_info = {
                    "mode": clean_text(self.config.get("retrieval.mode", "auto"), 40),
                    "path": "skipped",
                    "reason": f"recall_gate:{recall_gate_decision.reason}",
                    "route_layer": decision.layer,
                    "recall_gate": gate_trace,
                }
                self._last_retrieval_path_info = dict(retrieval_path_info)
            else:
                recall_depth = (
                    clean_text(getattr(recall_gate_decision, "recall_depth", ""), 24).lower()
                    if recall_gate_decision is not None
                    else "normal"
                ) or "normal"
                retrieval_top_k = self._retrieval_top_k_for_query(
                    ctx,
                    retrieval_query,
                    time_intent=time_intent,
                    recall_depth=recall_depth,
                )
                if time_intent.active:
                    results, search_blocked, slot_map, time_intent = await self._await_profiled_stage(
                        self._search_time_window_with_backoff(
                            ctx,
                            retrieval_query,
                            retrieval_top_k,
                            time_intent,
                        ),
                        stage_timer,
                        "retrieve",
                    )
                    blocked.extend(search_blocked)
                    timeline_already_added = True
                    retrieval_path_info = dict(self._last_retrieval_path_info or {})
                elif "search_context_slots" in self.__dict__:
                    results, search_blocked, slot_map = await self._await_profiled_stage(
                        self.search_context_slots(
                            retrieval_query,
                            ctx,
                            retrieval_top_k,
                            time_intent=None,
                            recall_depth=recall_depth,
                        ),
                        stage_timer,
                        "retrieve",
                    )
                    blocked.extend(search_blocked)
                    retrieval_path_info = dict(self._last_retrieval_path_info or {})
                else:
                    mtw_turns = (
                        extract_recent_turns_from_context(
                            req_contexts=getattr(req, "contexts", None),
                            current_query=retrieval_query,
                            clean_history_fn=retrieval_history_text,
                            skip_item_fn=is_static_begin_dialog_context_item,
                        )
                        if self.config.bool("retrieval.multi_turn_window_enabled", True)
                        else []
                    )
                    search_outcome = await self._await_profiled_stage(
                        self.search_context_slots_with_trace(
                            retrieval_query,
                            ctx,
                            retrieval_top_k,
                            time_intent=None,
                            recall_depth=recall_depth,
                            recent_turns=mtw_turns or None,
                        ),
                        stage_timer,
                        "retrieve",
                    )
                    results = search_outcome.results
                    blocked.extend(search_outcome.blocked)
                    slot_map = search_outcome.slot_map
                    retrieval_path_info = dict(search_outcome.path_info or {})
                retrieval_path_info["route_layer"] = decision.layer
                if time_intent.active:
                    retrieval_path_info["time_intent"] = time_intent.to_dict()
                if recall_gate_decision is not None:
                    gate_trace = recall_gate_decision.as_dict()
                    retrieval_path_info["recall_gate"] = gate_trace
                    retrieval_path_info["recall_depth"] = recall_depth
                    retrieval_path_info["retrieval_top_k"] = retrieval_top_k
                self._last_retrieval_path_info = dict(retrieval_path_info)
        linked_verification: ForegroundLinkedLeaseVerification | None = None
        if (
            ctx.scope == "private"
            and not skip_long_memory
            and not isolate_request_context
            and not recall_suppressed
        ):
            linked_limit = min(6, max(2, int(retrieval_path_info.get("retrieval_top_k") or 4)))
            results, slot_map, linked_verification = await self._merge_foreground_linked_memories(
                ctx,
                retrieval_query=retrieval_query,
                slot_map=slot_map,
                results=results,
                core_memories=core_memories,
                retrieval_path_info=retrieval_path_info,
                limit=linked_limit,
            )
            self._last_retrieval_path_info = dict(retrieval_path_info)
        if stage_timer:
            stage_timer.mark("retrieve")
        if not visual_matches:
            cached_visual_query_vec = (
                self._lookup_cached_text_embedding(retrieval_query)
                or self._lookup_cached_text_embedding(ctx.message_text)
            )
            if cached_visual_query_vec:
                visual_matches = await self.recall_and_inject_visual_hints(
                    ctx,
                    req,
                    event=event,
                    query_embedding=cached_visual_query_vec,
                    observe_images=False,
                )
        slot_map, current_state_reasons = self._filter_current_state_memory_slots(
            ctx, slot_map, time_intent=time_intent
        )
        if current_state_reasons:
            blocked.extend({"id": "", "reason": reason, "content": clean_text(ctx.message_text, 180)} for reason in current_state_reasons)
            results = self._flatten_slot_map(slot_map)
        slot_map, group_actor_reasons = self._filter_group_actor_memory_slots(
            ctx,
            slot_map,
            query_text=intent.query or ctx.message_text,
        )
        if group_actor_reasons:
            blocked.extend(group_actor_reasons)
            results = self._flatten_slot_map(slot_map)
        slot_map, _ = self._apply_companion_dedupe(
            slot_map, companion_state, companion_memory_present, companion_deferred, blocked,
        )
        results = self._flatten_slot_map(slot_map)

        if not timeline_already_added:
            await self._add_time_window_timeline_slot(ctx, slot_map, time_intent)
        slot_map = await self._apply_memory_expression_policy(
            ctx,
            slot_map,
            decision,
            time_intent,
            query_text=intent.query or ctx.message_text,
        )
        short_reply_anchor, slot_map = self._apply_short_reply_chain_policy(
            ctx,
            event,
            slot_map,
            blocked,
            retrieval_path_info,
        )
        results = self._flatten_slot_map(slot_map)
        if stage_timer:
            stage_timer.mark("filter_policy")
        intent_context = self._intent_context_for_injection(intent, time_intent=time_intent)
        if decision.guard_lines:
            guard_text = "\n".join(decision.guard_lines)
            intent_context = f"{guard_text}\n{intent_context}" if intent_context else guard_text
        if short_reply_anchor:
            short_reply_guard = self._short_reply_chain_guard()
            intent_context = f"{short_reply_guard}\n{intent_context}" if intent_context else short_reply_guard

        _bot_mood = getattr(intent, "companion_bot_mood", "") or ""
        _bot_energy = getattr(intent, "companion_bot_energy", 0.0) or 0.0
        scene_time_of_day = self._compute_time_of_day()
        slot_map = await self._apply_scar_scene_gate_async(
            ctx,
            slot_map,
            companion_bot_energy=_bot_energy,
            time_of_day=scene_time_of_day,
        )
        retrieval_path_info["slot_counts"] = {
            slot: len(items) for slot, items in slot_map.items() if items
        }
        results = self._flatten_slot_map(slot_map)
        injection_max_chars = self._injection_max_chars_for_query(ctx, retrieval_query, time_intent=time_intent)
        if short_reply_anchor:
            injection_max_chars = min(injection_max_chars, SHORT_REPLY_INJECTION_CHARS)
        injection_max_chars = max(MIN_INJECTION_CHARS, min(injection_max_chars, MAX_INJECTION_CHARS))
        actual_injected_memory_ids: list[str] = []
        recall_tools_available = self._recall_tools_available_for_request(ctx, req)
        effective_address_hint = (
            ""
            if (companion_memory_present and companion_state.get("has_address_hint"))
            else self._address_hint_for_injection(
                ctx, companion_state=companion_state, event=event, req=req,
            )
        )
        _req_prompt_text = str(getattr(req, "prompt", "") or "")
        _msg_snippet = clean_text(ctx.message_text, 280)
        _include_current_msg = bool(_msg_snippet and _msg_snippet not in _req_prompt_text)
        _static_rules_hoisted = MEMORY_CONTEXT_RULES_HEADER in str(getattr(req, "system_prompt", "") or "")
        # Main reply injection intentionally composes Layer 2 frozen <core_memory> + Layer 4
        # InjectionComposer (under N9 memory_refs continuity & companion V2 dedup) rather than
        # duplicating _compose_person_card_block() (used by bridge_compose_injection and 0ms
        # timeout fallback). person_weights freshness is maintained independently via
        # post-summary/post-assertion incremental refresh and sleep_maintenance().
        injection = self.injection.compose(
            ctx,
            results,
            injection_max_chars,
            intent_context=intent_context,
            slot_sections=self._slot_sections(slot_map),
            compact_memory=bool(short_reply_anchor) or time_intent.active or self._message_requests_temporal_aggregate(ctx.message_text or intent.query),
            time_context=time_intent.display_range if time_intent.active else "",
            emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
            intimacy_level=getattr(turn_signal, "intimacy_level", 0.0),
            companion_bot_mood=_bot_mood,
            companion_bot_energy=_bot_energy,
            time_of_day=scene_time_of_day,
            cross_window_emotional_hint=self._get_cross_window_emotional_hint(ctx),
            address_hint=effective_address_hint,
            recent_fact_context=recent_fact_context,
            recent_cross_window_context=recent_cross_window_context,
            core_memory_delta=core_memory_tail_delta,
            core_memory_delta_records=core_memory_delta_records,
            included_memory_ids=actual_injected_memory_ids,
            core_memories=[],
            core_memory_max_chars=core_memory_max_chars,
            max_item_chars=self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS),
            recall_tools_available=recall_tools_available,
            static_rules_hoisted=_static_rules_hoisted,
            include_current_user_message=_include_current_msg,
            skip_empty_context=True,
            offered_tools=self._active_request_tool_names(req),
        )
        injection_omissions, _diagnostic_included_memory_ids = self.injection.diagnostic_snapshot()
        blocked.extend(injection_omissions)
        if stage_timer:
            stage_timer.mark("compose")
        conversation_memory_note = self._conversation_memory_injection_note(
            slot_map,
            recent_fact_context=(recent_fact_context if "<recent_fact_context>" in injection else ""),
        )
        pending_emotion_events = self._collect_and_queue_emotional_events(
            ctx,
            results,
            companion_bot_mood=_bot_mood,
            companion_bot_energy=_bot_energy,
            emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
        )
        self._maybe_record_persona_touch(
            ctx,
            results,
            emotional_tone=getattr(turn_signal, "emotional_tone", "neutral"),
            intimacy_level=getattr(turn_signal, "intimacy_level", 0.0),
            companion_state=companion_state,
            event=event,
            req=req,
        )
        if stage_timer:
            stage_timer.mark("emotion")
        self._log_injection_debug(
            ctx=ctx,
            intent=intent,
            results=results,
            slot_map=slot_map,
            blocked=blocked,
            conversation_memory=conversation_memory_note,
            intent_context=intent_context,
            injection=injection,
            note="composed" if injection else "no_injection_body",
            retrieval_info=retrieval_path_info,
        )
        published = False
        if injection:
            published = await self._publish_reply_memory_context(
                ctx, req, event=event, injection=injection, slot_map=slot_map,
                strategy_id="existing.search_context_slots",
                retrieval_info=retrieval_path_info,
                preloaded_core_memories=core_memories if static_core_revision else None,
                preloaded_core_revision=static_core_revision,
                linked_verification=linked_verification,
            )
        else:
            self._mark_memory_companion_injection_state(event, req, injected=False, conversation_memory=False, slot_map=slot_map)
        layer4_published = published
        core_ids, core_refs, core_published, core_prefix_chars = self._reconcile_early_core_memory_prefix(
            ctx,
            req,
            core_memory_max_chars=core_memory_max_chars,
            core_published=core_published,
        )
        if core_published:
            await self._merge_core_memory_publication(
                event, req, slot_map=slot_map, core_ids=core_ids, core_refs=core_refs,
                layer4_published=layer4_published, actual_injected_memory_ids=actual_injected_memory_ids,
            )
            published = True
        _reg_pub, reg_prefix_chars = await self._publish_group_regulars_prefix(
            ctx, req, freeze_generation=freeze_generation
        )
        if stage_timer:
            stage_timer.mark("publish")
        if not published:
            reason = self._memory_companion_injection_payload(req).get("reason_code")
            if reason:
                blocked.append({"id": "", "reason": reason, "content": ""})
        total_injected_chars = (
            (len(injection) if layer4_published else 0)
            + (core_prefix_chars if core_published else 0)
            + (reg_prefix_chars if _reg_pub else 0)
        )
        log_kwargs: dict[str, Any] | None = None
        if self.config.bool("memory_injection.enable_injection_logs", True):
            log_kwargs = {
                "session_id": ctx.session_id,
                "scope": ctx.scope,
                "query": intent.query,
                "selected_memory_ids": actual_injected_memory_ids if published else [],
                "blocked_reasons": blocked[:30],
                "injection_chars": total_injected_chars if published else 0,
                "retrieval_info": {
                    "slot_counts": retrieval_path_info.get("slot_counts", {}),
                    "slot_limits": retrieval_path_info.get("slot_limits", {}),
                    "capped_slots": retrieval_path_info.get("capped_slots", []),
                    **(
                        {"recall_gate": retrieval_path_info["recall_gate"]}
                        if isinstance(retrieval_path_info.get("recall_gate"), dict)
                        else {}
                    ),
                },
                "user_id": ctx.user_id,
                "bot_id": ctx.bot_id,
            }
        if pending_emotion_events or log_kwargs is not None:
            self._enqueue_hook_persistence(
                self._persist_post_injection_bookkeeping(pending_emotion_events, log_kwargs),
                label="post-injection-bookkeeping",
            )
        if stage_timer:
            stage_timer.mark("compose_log")

    async def _merge_core_memory_publication(
        self,
        event: Any,
        req: Any,
        *,
        slot_map: dict[str, list[Any]],
        core_ids: list[str],
        core_refs: list[dict[str, str]],
        layer4_published: bool,
        actual_injected_memory_ids: list[str],
    ) -> None:
        """Record hoisted Layer 2 core memory IDs/refs in injection state & usage metrics."""
        for mid in core_ids:
            if mid and mid not in actual_injected_memory_ids:
                actual_injected_memory_ids.insert(0, mid)
        if layer4_published:
            existing_state = self._memory_companion_injection_payload(req) or self._memory_companion_injection_payload(event)
            existing_refs = list(existing_state.get("memory_refs") or []) if isinstance(existing_state, dict) else []
            seen_ids = {ref.get("id") for ref in existing_refs if isinstance(ref, dict)}
            merged_refs = [ref for ref in core_refs if ref.get("id") not in seen_ids] + existing_refs
            self._mark_memory_companion_injection_state(
                event,
                req,
                injected=True,
                conversation_memory=bool(slot_map.get("conversation_summary")),
                slot_map=slot_map,
                memory_refs=merged_refs,
                continuity_snapshot=existing_state.get("continuity_snapshot") if isinstance(existing_state, dict) else None,
            )
        else:
            self._mark_memory_companion_injection_state(
                event,
                req,
                injected=True,
                conversation_memory=False,
                slot_map=slot_map,
                memory_refs=list(core_refs),
            )
        if "_mark_injected_memories" in self.__dict__:
            await self._mark_injected_memories(list(core_ids))
        elif core_ids:
            self._enqueue_hook_persistence(
                self._mark_injected_memories(list(core_ids)),
                label="mark-injected-core-memories",
            )

    async def _validate_reply_memory_refs(
        self, ctx: SessionContext, refs: list[dict[str, str]], slot_map: dict[str, list[Any]],
        *, timeline_reads: list[dict[str, str]] | None = None,
        preloaded_core_memories: list[MemoryRecord] | None = None,
        preloaded_core_revision: str = "",
        linked_verification: ForegroundLinkedLeaseVerification | None = None,
    ) -> tuple[bool, str]:
        timeline_items = {
            item.memory.id: item.memory for items in slot_map.values() for item in items
            if item.memory.memory_type == "timeline_event"
            and (item.memory.metadata or {}).get("source") == "time_window_timeline"
        }
        timeline_candidate_ids = [ref["id"] for ref in refs if ref["id"] in timeline_items]

        async def _load_records() -> dict[str, MemoryRecord]:
            return await self.store.get_memories_by_ids([ref["id"] for ref in refs]) if refs else {}

        async def _load_timeline_rows() -> dict[str, dict[str, Any]]:
            if not timeline_candidate_ids:
                return {}
            return await self.store.get_timeline_by_ids(
                [key.removeprefix("timeline_") for key in timeline_candidate_ids]
            )

        revision, records, rows = await asyncio.gather(
            self._turn_memory_revision(),
            _load_records(),
            _load_timeline_rows(),
        )
        timeline_ids = [key for key in timeline_candidate_ids if key not in records]
        need_group_policy = bool(
            timeline_ids
            and ctx.scope == "private"
            and any(
                row is not None and clean_text(row.get("scope"), 40) == "group"
                for row in rows.values()
            )
        )
        linked_authorized_ids = (
            linked_verification.authorized_ids
            if linked_verification is not None
            else frozenset()
        )
        linked_ref_ids = {
            ref["id"] for ref in refs if ref["id"] in linked_authorized_ids
        }
        core_ids = {
            key for key, record in records.items()
            if (record.memory_type == "core_memory" or (record.metadata or {}).get("core_memory") is True)
            and key not in linked_ref_ids
        }
        need_core_fetch = bool(
            core_ids
            and not (
                preloaded_core_memories is not None
                and preloaded_core_revision
                and preloaded_core_revision == revision
            )
        )
        group_policy: dict[str, Any] | None = None
        fetched_core_memories: list[MemoryRecord] | None = None
        if need_group_policy and need_core_fetch:
            group_policy, fetched_core_memories = await asyncio.gather(
                self._authorized_private_group_read_policy(ctx),
                self._turn_core_memories(ctx),
            )
        elif need_group_policy:
            group_policy = await self._authorized_private_group_read_policy(ctx)
        elif need_core_fetch:
            fetched_core_memories = await self._turn_core_memories(ctx)

        if timeline_ids:
            for key in timeline_ids:
                row = rows.get(key.removeprefix("timeline_"))
                if not row:
                    continue
                same_window = (
                    row.get("session_id") == ctx.session_id
                    and row.get("scope") == ctx.scope
                )
                authorized_group_self = (
                    not same_window
                    and self._is_authorized_group_self_timeline_row(ctx, row, group_policy)
                )
                if same_window or authorized_group_self:
                    record = self._timeline_row_as_memory(ctx, row)
                    if record is not None:
                        records[key] = record
        if core_ids:
            if (
                preloaded_core_memories is not None
                and preloaded_core_revision
                and preloaded_core_revision == revision
            ):
                allowed_core = {record.id for record in preloaded_core_memories}
            else:
                allowed_core = {record.id for record in (fetched_core_memories or [])}
            if not core_ids.issubset(allowed_core):
                return False, revision
        for ref in refs:
            record = records.get(ref["id"])
            if record is None or not current_memory(record) or memory_ref(record) != ref:
                return False, revision
            persona_id = (record.metadata or {}).get("persona_id")
            if persona_id not in {None, "", "legacy", ctx.persona_id}:
                return False, revision
        if refs:
            if linked_ref_ids:
                if linked_verification is None or not await linked_verification.revalidate(
                    self.store, self.config, linked_ref_ids
                ):
                    return False, revision
            non_timeline_records = [
                record
                for key, record in records.items()
                if key not in timeline_ids and key not in linked_ref_ids
            ]
            local_expected_ids = {
                ref["id"] for ref in refs if ref["id"] not in linked_ref_ids
            }
            if timeline_ids:
                # Explicit timeline evidence is separate from raw Memory rows; run both visibility checks concurrently.
                mem_engine = self._retrieval_validation_engine()
                tl_engine = self._retrieval_validation_engine()
                tl_engine.policy.include_raw_events = True
                (visible, _), (timeline_visible, _) = await asyncio.gather(
                    mem_engine.filter_visible_candidates(
                        non_timeline_records,
                        ctx,
                        reason="reply_injection",
                        include_core_memory=True,
                    ),
                    tl_engine.filter_visible_candidates(
                        [records[key] for key in timeline_ids],
                        ctx,
                        reason="reply_timeline_source",
                    ),
                )
                visible = [*visible, *timeline_visible]
            elif non_timeline_records:
                engine = self._retrieval_validation_engine()
                visible, _ = await engine.filter_visible_candidates(
                    non_timeline_records,
                    ctx,
                    reason="reply_injection",
                    include_core_memory=True,
                )
            else:
                visible = []
            if {item.memory.id for item in visible} != local_expected_ids:
                return False, revision
        # A concurrent write must not combine rows and ACL from different revisions.
        current = revision == await self._turn_memory_revision(fresh_if_untracked=True)
        if current and timeline_reads is not None:
            from ..source_evidence import message_source_version
            timeline_reads.extend({**ref, "source_id": ref["id"].removeprefix("timeline_"),
                "source_version": message_source_version(rows[ref["id"].removeprefix("timeline_")])}
                for ref in refs if ref["id"] in timeline_ids)
        return current, revision

    async def _publish_reply_memory_context(
        self, ctx: SessionContext, req: Any, *, event: Any, injection: str,
        slot_map: dict[str, list[Any]], strategy_id: str,
        retrieval_info: dict[str, Any] | None = None,
        preloaded_core_memories: list[MemoryRecord] | None = None,
        preloaded_core_revision: str = "",
        linked_verification: ForegroundLinkedLeaseVerification | None = None,
    ) -> bool:
        remove_temp_text(req, MEMORY_COMPANION_INJECTION_HEADER, MEMORY_COMPANION_INJECTION_FOOTER)
        self._mark_memory_companion_injection_state(event, req, injected=False, conversation_memory=False, slot_map=slot_map)
        rendered = getattr(injection, "continuity_snapshot", None)
        refs = getattr(injection, "memory_refs", None)
        if not isinstance(rendered, dict) or not isinstance(refs, list):
            self._mark_memory_companion_injection_state(
                event, req, injected=False, conversation_memory=False, slot_map=slot_map,
                reason_code="continuity_refs_missing",
            )
            return False
        snapshot_refs = rendered.get("continuity_refs", [])
        if {(ref["ref_id"], ref["version"]) for ref in snapshot_refs} != {
            (ref["id"], ref["version"]) for ref in refs
        }:
            self._mark_memory_companion_injection_state(
                event, req, injected=False, conversation_memory=False, slot_map=slot_map,
                reason_code="continuity_refs_incomplete",
            )
            return False
        timeline_reads = []
        current, revision = await self._validate_reply_memory_refs(
            ctx,
            refs,
            slot_map,
            timeline_reads=timeline_reads,
            preloaded_core_memories=preloaded_core_memories,
            preloaded_core_revision=preloaded_core_revision,
            linked_verification=linked_verification,
        )
        if not current:
            self._mark_memory_companion_injection_state(
                event, req, injected=False, conversation_memory=False, slot_map=slot_map,
                reason_code="memory_changed_or_unavailable",
            )
            logger.info("[MemoryCompanion] 本轮记忆依据已变化或不可用，继续使用当前对话: session=%s", ctx.session_id)
            return False
        history = getattr(req, "contexts", None) or []
        history_digest, history_count = _canonical_history_digest(history)
        immediate_refs = [f"history:{history_digest}"]
        if ctx.message_id:
            immediate_refs.append(f"message:{ctx.message_id}")
        snapshot = build_context_snapshot(
            ctx,
            memory_refs=[{**ref, "purpose": "reply"} for ref in snapshot_refs],
            memory_revision=revision,
            immediate_refs=immediate_refs,
            coverage={
                "strategy_id": strategy_id,
                "mode": "existing_temporal" if slot_map.get("time_window_timeline") else "relevant",
                "complete": False,
                "available_history_items": history_count,
                "recent_fact_context": "<recent_fact_context>" in injection,
                "recent_cross_window_context": "<recent_cross_window_context>" in injection,
                "memory_refs_revalidated": True,
                "history_recovery": "not_performed",
            },
            usage={
                "rendered_items": len(refs), "injected_chars": len(injection),
                "injection_digest": hashlib.sha256(injection.encode("utf-8")).hexdigest(),
                "additional_model_calls": 0,
            },
            generated_at=utc_now(),
        ).to_dict()
        role_sources = getattr(self, "_role_input_sources", None)
        role_before = None
        if role_sources is not None:
            from ..role_input_sources import request_parts
            role_before = request_parts(req)
        try:
            if not append_temp_text(req, injection):
                prompt = str(getattr(req, "prompt", "") or "")
                req.prompt = f"{prompt}\n\n{injection}" if prompt else str(injection)
        except Exception:
            remove_temp_text(req, MEMORY_COMPANION_INJECTION_HEADER, MEMORY_COMPANION_INJECTION_FOOTER)
            self._mark_memory_companion_injection_state(
                event, req, injected=False, conversation_memory=False, slot_map=slot_map,
                reason_code="memory_append_failed",
            )
            raise
        self._mark_memory_companion_injection_state(
            event, req, injected=True, conversation_memory=bool(slot_map.get("conversation_summary")),
            slot_map=slot_map, memory_refs=refs, continuity_snapshot=snapshot,
        )
        from ..source_evidence import remember_reply_sources
        remember_reply_sources(event, ctx, timeline_reads)
        if role_sources is not None:
            try:
                role_sources.published(ctx, req, event, injection, refs, timeline_reads, role_before)
            except Exception as exc:
                logger.warning("[MemoryCompanion] Role input receipt unavailable: %s", type(exc).__name__)
        injected_ids = [ref["id"] for ref in refs]
        if "_mark_injected_memories" in self.__dict__:
            await self._mark_injected_memories(injected_ids)
        elif injected_ids:
            self._enqueue_hook_persistence(
                self._mark_injected_memories(injected_ids),
                label="mark-injected",
            )
        info = retrieval_info or {}
        logger.info(
            "[MemoryCompanion] 已注入当前轮记忆: session=%s snapshot=%s count=%s chars=%s slots=%s limits=%s capped=%s",
            ctx.session_id,
            snapshot["snapshot_id"],
            len(refs),
            len(injection),
            json_dumps(info.get("slot_counts", {})),
            json_dumps(info.get("slot_limits", {})),
            json_dumps(info.get("capped_slots", [])),
        )
        return True

    def _log_injection_debug(
        self,
        *,
        ctx: SessionContext,
        intent: Any,
        results: list[Any],
        slot_map: dict[str, list[Any]],
        blocked: list[dict[str, Any]],
        conversation_memory: str,
        intent_context: str,
        injection: str,
        note: str,
        retrieval_info: dict[str, Any] | None = None,
    ) -> None:
        if not self.config.bool("memory_injection.debug_log_injection_enabled", False):
            return
        max_chars = max(1000, self.config.int("memory_injection.debug_log_max_chars", 12000))
        def clip(value: Any, limit: int = max_chars) -> str:
            text = self.injection._redact_sensitive_text(value)
            # Keep multiline diagnostics readable across Windows and Unix logs.
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            if len(text) > limit:
                return text[: max(0, limit - 1)].rstrip() + "…"
            return text

        slot_lines: list[str] = []
        for slot, items in (slot_map or {}).items():
            if not items:
                continue
            slot_lines.append(f"[{slot}] {len(items)}")
            for item in items[:10]:
                memory = getattr(item, "memory", None)
                if memory is None:
                    continue
                slot_lines.append(
                    "  - "
                    + " | ".join(
                        [
                            f"id={clean_text(memory.id, 120)}",
                            f"type={clean_text(memory.memory_type, 60)}",
                            f"score={float(getattr(item, 'score', 0.0) or 0.0):.2f}",
                            f"scope={clean_text(memory.scope, 40)}",
                            f"visibility={clean_text(memory.visibility, 40)}",
                            f"reason={clean_text(getattr(item, 'reason', ''), 180)}",
                            f"expression={self._expression_from_reason(getattr(item, 'reason', ''))}",
                            f"content={clean_text(memory.content, 360)}",
                        ]
                    )
                )
        if not slot_lines and results:
            slot_lines.append("[selected] no_slot_map")
            for item in results[:10]:
                memory = getattr(item, "memory", None)
                if memory is None:
                    continue
                slot_lines.append(
                    "  - "
                    + " | ".join(
                        [
                            f"id={clean_text(memory.id, 120)}",
                            f"type={clean_text(memory.memory_type, 60)}",
                            f"score={float(getattr(item, 'score', 0.0) or 0.0):.2f}",
                            f"expression={self._expression_from_reason(getattr(item, 'reason', ''))}",
                            f"content={clean_text(memory.content, 360)}",
                        ]
                    )
                )
        blocked_lines = []
        for item in (blocked or [])[:20]:
            parts = [
                f"id={clean_text(item.get('id') or item.get('memory_id'), 120)}",
                f"reason={clean_text(item.get('reason'), 220)}",
            ]
            content = clean_text(item.get("content"), 220)
            if content:
                parts.append(f"content={content}")
            blocked_lines.append("  - " + " | ".join(parts))
        retrieval_parts = [
            f"mode={retrieval_info.get('mode')}" if retrieval_info else "mode=",
            f"path={retrieval_info.get('path')}" if retrieval_info else "path=",
            f"layer={retrieval_info.get('route_layer')}" if retrieval_info and retrieval_info.get("route_layer") else "",
            f"provider={retrieval_info.get('provider_id')}" if retrieval_info else "provider=",
            f"reason={retrieval_info.get('reason')}" if retrieval_info else "reason=",
            f"candidates={retrieval_info.get('candidate_count')}" if retrieval_info and retrieval_info.get("candidate_count") is not None else "",
            f"pool={retrieval_info.get('rerank_pool')}" if retrieval_info and retrieval_info.get("rerank_pool") is not None else "",
            f"filtered={retrieval_info.get('rerank_filtered')}" if retrieval_info and retrieval_info.get("rerank_filtered") is not None else "",
            f"reranked={retrieval_info.get('reranked_count')}" if retrieval_info and retrieval_info.get("reranked_count") is not None else "",
            f"query_chars={retrieval_info.get('rerank_query_chars')}" if retrieval_info and retrieval_info.get("rerank_query_chars") is not None else "",
            f"docs={retrieval_info.get('rerank_document_count')}" if retrieval_info and retrieval_info.get("rerank_document_count") is not None else "",
            f"doc_min={retrieval_info.get('rerank_document_min_chars')}" if retrieval_info and retrieval_info.get("rerank_document_min_chars") is not None else "",
            f"doc_max={retrieval_info.get('rerank_document_max_chars')}" if retrieval_info and retrieval_info.get("rerank_document_max_chars") is not None else "",
            f"model_chars={retrieval_info.get('rerank_model_chars')}" if retrieval_info and retrieval_info.get("rerank_model_chars") is not None else "",
            f"anchors={retrieval_info.get('lexical_anchors')}" if retrieval_info and retrieval_info.get("lexical_anchors") is not None else "",
            f"embedding={retrieval_info.get('embedding_reason')}" if retrieval_info and retrieval_info.get("embedding_reason") is not None else "",
            f"emb_provider={retrieval_info.get('embedding_provider_id')}" if retrieval_info and retrieval_info.get("embedding_provider_id") is not None else "",
            f"emb_candidates={retrieval_info.get('embedding_candidates')}" if retrieval_info and retrieval_info.get("embedding_candidates") is not None else "",
            f"emb_hits={retrieval_info.get('embedding_hits')}" if retrieval_info and retrieval_info.get("embedding_hits") is not None else "",
            (
                f"recall_gate={retrieval_info['recall_gate'].get('source')}:{retrieval_info['recall_gate'].get('reason')}"
                f"(needs={retrieval_info['recall_gate'].get('needs_recall')},depth={retrieval_info['recall_gate'].get('recall_depth')})"
                if retrieval_info and isinstance(retrieval_info.get("recall_gate"), dict)
                else ""
            ),
        ]
        summary = "\n".join(
            [
                "========== MemoryCompanion 注入调试 ==========",
                f"note: {clean_text(note, 80)}",
                f"session: {clean_text(ctx.session_id, 200)}",
                f"scope: {clean_text(ctx.scope, 40)}",
                f"target: {clean_text(ctx.label, 240)}",
                f"bot_id: {clean_text(ctx.bot_id, 120) or '<missing>'}",
                f"query_source: {clean_text(getattr(intent, 'source', ''), 80)}",
                f"query: {clean_text(getattr(intent, 'query', ''), 1000)}",
                f"current_user_message: {clean_text(ctx.message_text, 1000)}",
                "retrieval_path: "
                + clean_text(
                    " | ".join(part for part in retrieval_parts if part),
                    800,
                ),
                f"selected_count: {len(results or [])}",
                f"blocked_count: {len(blocked or [])}",
                f"conversation_memory_note: {clean_text(conversation_memory, 300)}",
                f"intent_context_chars: {len(intent_context or '')}",
                f"injection_chars: {len(injection or '')}",
                "",
                "[slot_memories]",
                "\n".join(slot_lines) if slot_lines else "  - none",
                "",
                "[blocked_examples]",
                "\n".join(blocked_lines) if blocked_lines else "  - none",
                "",
                "[intent_context]",
                clip(intent_context),
                "",
                "[conversation_memory]",
                clip(conversation_memory),
                "",
                "[actual_injection]",
                clip(injection),
                "========== MemoryCompanion 注入调试结束 ==========",
            ]
        )
        logger.info("%s", clip(summary))

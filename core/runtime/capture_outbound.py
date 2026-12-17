"""Checkpoint rollback/reconcile, message withdrawal, outgoing capture dedupe & receipts, LLM response/decorating capture, window resets, reply chains, forwards, and visible turns."""
from __future__ import annotations
import re
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from ..absorb import merge_relation_profile, parse_relation_hints
from ..astrbot_compat import clean_private_companion_history_text, logger
from ..bridge import consume_authenticated_companion_projection
from ..capture_runtime import (
    extract_outgoing_capture_segments,
    has_outgoing_capture_receipt,
)
from ..evidence_sanitize import sanitize_protocol_markup
from ..forward_extractor import (
    ParsedForwards,
    TIMELINE_FORWARD_MAX_CHARS,
    extract_forwards,
    format_forward_timeline_text,
    format_single_card_text,
    group_separate_card_entries,
    normalize_forward_timestamp,
    split_distinct_card_entries,
)
from ..identity import (
    event_indicates_context_reset,
    event_looks_like_command,
    is_synthetic_wakeup_event,
    maybe_await,
)
from ..models import EntityRef, SessionContext, clean_text, json_loads, utc_now
from ..scope_envelope import ScopeEnvelope, normalize_persona_id
from ..source_surface import source_surface_metadata
from .common import (
    _read_event_extra,
    extract_explicit_rollback_directive,
    extract_llm_checkpoint_id,
)


class ServiceOutboundCaptureMixin:
    """Checkpoint rollback/reconcile, message withdrawal, outgoing capture dedupe & receipts, LLM response/decorating capture, window resets, reply chains, forwards, and visible turns."""

    async def reconcile_checkpoint_rollback(
        self,
        session_id: str,
        *,
        checkpoint_id: str = "",
        keep_checkpoint_id: str = "",
        inclusive: bool = True,
        bot_id: str = "",
        scope: str = "",
        reason: str = "explicit_rollback",
    ) -> dict[str, Any]:
        """Atomically trim unsummarized timeline tail on checkpoint rollback and advance session_revision."""
        result = await self.store.rollback_session_checkpoint(
            session_id,
            checkpoint_id=checkpoint_id,
            keep_checkpoint_id=keep_checkpoint_id,
            inclusive=inclusive,
            bot_id=bot_id,
            scope=scope,
            reason=reason,
        )
        if result.get("rolled_back"):
            logger.info(
                "[MemoryCompanion] 检查点回滚已裁剪未摘要时间线: session=%s discarded=%s rev=%s->%s reason=%s",
                clean_text(session_id, 200),
                int(result.get("discarded_count") or 0),
                int(result.get("previous_revision") or 0),
                int(result.get("session_revision") or 0),
                clean_text(result.get("reason"), 80),
            )
        return result

    def _remember_withdrawn_message(self, session_id: str, message_id: Any) -> None:
        sid = clean_text(session_id, 200)
        mid = clean_text(message_id, 120)
        if not sid or not mid:
            return
        cache = getattr(self, "_recent_withdrawn_messages", None)
        if not isinstance(cache, dict):
            cache = {}
            self._recent_withdrawn_messages = cache
        now = time.monotonic()
        cutoff = now - self._RECENT_WITHDRAWN_TTL_SECONDS
        stale = [key for key, ts in cache.items() if ts < cutoff]
        for key in stale:
            cache.pop(key, None)
        cache[(sid, mid)] = now
        while len(cache) > self._RECENT_WITHDRAWN_MAX_ENTRIES:
            cache.pop(next(iter(cache)))
        window = getattr(self, "_group_capture_window", None)
        if window is not None:
            window.discard_message(sid, mid)

    def _is_recently_withdrawn_message(self, session_id: str, message_id: Any) -> bool:
        sid = clean_text(session_id, 200)
        mid = clean_text(message_id, 120)
        if not sid or not mid:
            return False
        cache = getattr(self, "_recent_withdrawn_messages", None)
        if not isinstance(cache, dict) or not cache:
            return False
        ts = cache.get((sid, mid))
        if ts is None:
            return False
        if (time.monotonic() - ts) > self._RECENT_WITHDRAWN_TTL_SECONDS:
            cache.pop((sid, mid), None)
            return False
        return True

    async def withdraw_message(
        self,
        session_id: str,
        message_id: Any,
        *,
        reason: str = "message_withdrawn",
        bot_id: str = "",
        scope: str = "",
    ) -> dict[str, Any]:
        """Mark matching recent timeline event(s) withdrawn and exclude them from summary batches."""
        normalized_session = clean_text(session_id, 200)
        normalized_message_id = clean_text(message_id, 120)
        if not normalized_session or not normalized_message_id:
            return {
                "ok": False,
                "withdrawn": False,
                "withdrawn_count": 0,
                "withdrawn_ids": [],
                "already_withdrawn": False,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": "missing_session_or_message_id",
            }
        self._remember_withdrawn_message(normalized_session, normalized_message_id)
        result = await self.store.withdraw_timeline_message(
            normalized_session,
            normalized_message_id,
            reason=reason,
            bot_id=bot_id,
            scope=scope,
        )
        if result.get("withdrawn"):
            logger.info(
                "[MemoryCompanion] 已撤回时间线消息并排除摘要批次: session=%s message_id=%s count=%s reason=%s",
                normalized_session,
                normalized_message_id,
                int(result.get("withdrawn_count") or 0),
                clean_text(result.get("reason"), 80),
            )
        return result

    @staticmethod
    def _event_is_stopped(event: Any) -> bool:
        if event is None:
            return False
        checker = getattr(event, "is_stopped", None)
        if callable(checker):
            try:
                if checker() is True:
                    return True
            except Exception:
                pass
        return False

    @classmethod
    def _event_extra_value(cls, event: Any, key: str) -> Any:
        if event is None:
            return None
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            try:
                value = getter(key)
                if value is not None:
                    return value
            except TypeError:
                try:
                    value = getter(key, None)
                    if value is not None:
                        return value
                except Exception:
                    pass
            except Exception:
                pass
        extras = getattr(event, "extra", None)
        if isinstance(extras, dict) and key in extras:
            return extras.get(key)
        return getattr(event, key, None)

    @classmethod
    def _event_turn_is_suppressed(cls, event: Any) -> bool:
        if cls._event_is_stopped(event):
            return True
        if cls._event_extra_value(event, "agent_stop_requested") is True:
            return True
        for state_key in ("_companion_v2_core_reply_context", "_companion_v2_core_reply"):
            state = cls._event_extra_value(event, state_key)
            if not isinstance(state, dict):
                continue
            if (
                bool(state.get("recall_aborted"))
                or bool(state.get("silent_suppressed"))
                or bool(state.get("_text_presentation_removed"))
            ):
                return True
            gp = state.get("group_participation")
            if isinstance(gp, dict) and clean_text(gp.get("mode"), 40).lower() == "skip":
                return True
        return False

    async def _reconcile_turn_checkpoints(
        self,
        ctx: SessionContext,
        *,
        event: Any,
        req: Any = None,
        event_type: str = "user_message",
        content: str = "",
        checkpoint_id: str = "",
        context_checkpoints: list[str] | None = None,
        rollback_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Reconcile turn checkpoint state only when AstrBot supplies checkpoint signals."""
        if not checkpoint_id and context_checkpoints is None and not rollback_hint:
            return None
        result: dict[str, Any] | None = None
        rollback_already_applied = bool(getattr(event, "_mc_checkpoint_rollback_applied", False))
        if rollback_hint and not rollback_already_applied:
            hint_cp = clean_text(rollback_hint.get("checkpoint_id"), 160)
            hint_keep = clean_text(rollback_hint.get("keep_checkpoint_id"), 160)
            # Never let a bot_response hook discard the same turn's freshly captured user_message:
            # when hint_cp == checkpoint_id on bot_response, Signal A below trims from the prior
            # bot_response onward while preserving the user_message.
            skip_self_user_discard = bool(
                event_type == "bot_response" and hint_cp and checkpoint_id and hint_cp == checkpoint_id
            )
            try:
                setattr(event, "_mc_checkpoint_rollback_applied", True)
            except Exception:
                pass
            if not skip_self_user_discard:
                result = await self.store.rollback_session_checkpoint(
                    ctx.session_id,
                    checkpoint_id=hint_cp,
                    keep_checkpoint_id=hint_keep,
                    inclusive=bool(rollback_hint.get("inclusive", True)),
                    bot_id=ctx.bot_id,
                    scope=ctx.scope,
                    reason=clean_text(rollback_hint.get("reason"), 80) or "event_rollback_hook",
                    exclude_checkpoint_id=(
                        checkpoint_id
                        if event_type == "bot_response" or not (hint_cp and hint_cp == checkpoint_id)
                        else ""
                    ),
                )
                try:
                    setattr(event, "_mc_checkpoint_rollback_result", result)
                except Exception:
                    pass
                if result.get("rolled_back"):
                    logger.info(
                        "[MemoryCompanion] 事件回滚钩子已裁剪时间线: session=%s discarded=%s rev=%s->%s reason=%s",
                        ctx.session_id,
                        int(result.get("discarded_count") or 0),
                        int(result.get("previous_revision") or 0),
                        int(result.get("session_revision") or 0),
                        clean_text(result.get("reason"), 80),
                    )
        elif rollback_already_applied:
            cached = getattr(event, "_mc_checkpoint_rollback_result", None)
            if isinstance(cached, dict):
                result = cached
        if checkpoint_id or context_checkpoints is not None:
            reconciled = await self.store.reconcile_checkpoint_state(
                ctx.session_id,
                current_checkpoint_id=checkpoint_id,
                active_context_checkpoints=context_checkpoints,
                event_type=event_type,
                message_id=ctx.message_id,
                content=content,
                bot_id=ctx.bot_id,
                scope=ctx.scope,
            )
            if reconciled.get("rolled_back"):
                logger.info(
                    "[MemoryCompanion] 检测到检查点重生成/回滚，已裁剪尾部时间线: session=%s discarded=%s rev=%s->%s reason=%s",
                    ctx.session_id,
                    int(reconciled.get("discarded_count") or 0),
                    int(reconciled.get("previous_revision") or 0),
                    int(reconciled.get("session_revision") or 0),
                    clean_text(reconciled.get("reason"), 80),
                )
                result = reconciled
            elif result is None:
                result = reconciled
        return result

    @staticmethod
    def _normalize_outgoing_dedupe_text(text: Any) -> str:
        cleaned = clean_text(text, 2000)
        if not cleaned:
            return ""
        return re.sub(r"\s+", " ", cleaned).strip().casefold()

    def _outgoing_capture_dedupe_store(self) -> OrderedDict[tuple[str, str, str, str], float]:
        store = getattr(self, "_recent_outgoing_dedupe", None)
        if store is None:
            store = OrderedDict()
            self._recent_outgoing_dedupe = store
        return store

    def _purge_expired_outgoing_dedupe(self, now_mono: float) -> None:
        store = self._outgoing_capture_dedupe_store()
        ttl = float(getattr(self, "_OUTGOING_CAPTURE_DEDUPE_TTL", 10.0))
        max_entries = max(32, int(getattr(self, "_OUTGOING_CAPTURE_DEDUPE_MAX", 1024)))
        expired = [
            key
            for key, seen_mono in store.items()
            if (now_mono - seen_mono) >= ttl
        ]
        for key in expired:
            store.pop(key, None)
        while len(store) > max_entries:
            store.popitem(last=False)

    def _claim_outgoing_capture_dedupe(
        self,
        session_id: str,
        text: str,
        *,
        target_sender_id: str = "",
        now_mono: float | None = None,
    ) -> tuple[str, str, str, str] | None:
        normalized_session = clean_text(session_id, 200)
        normalized_text = self._normalize_outgoing_dedupe_text(text)
        if not normalized_session or not normalized_text:
            return None
        normalized_target = clean_text(target_sender_id, 120)
        mono = time.monotonic() if now_mono is None else float(now_mono)
        store = self._outgoing_capture_dedupe_store()
        self._purge_expired_outgoing_dedupe(mono)
        key = (normalized_session, "assistant", normalized_target, normalized_text)
        if key in store:
            return None
        if normalized_target and (normalized_session, "assistant", "", normalized_text) in store:
            return None
        store[key] = mono
        store.move_to_end(key)
        self._purge_expired_outgoing_dedupe(mono)
        return key

    def _remember_outgoing_capture_dedupe(
        self,
        session_id: str,
        text: str,
        *,
        target_sender_id: str = "",
        now_mono: float | None = None,
    ) -> None:
        normalized_session = clean_text(session_id, 200)
        normalized_text = self._normalize_outgoing_dedupe_text(text)
        if not normalized_session or not normalized_text:
            return
        normalized_target = clean_text(target_sender_id, 120)
        mono = time.monotonic() if now_mono is None else float(now_mono)
        store = self._outgoing_capture_dedupe_store()
        self._purge_expired_outgoing_dedupe(mono)
        key = (normalized_session, "assistant", normalized_target, normalized_text)
        store[key] = mono
        store.move_to_end(key)
        self._purge_expired_outgoing_dedupe(mono)

    def _clear_outgoing_capture_dedupe_for_session(self, session_id: str) -> None:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return
        store = self._outgoing_capture_dedupe_store()
        to_remove = [key for key in store if key[0] == normalized_session]
        for key in to_remove:
            store.pop(key, None)

    async def handle_llm_response(self, event: Any, resp: Any) -> None:
        response_dt = datetime.now(timezone.utc)
        if self._event_turn_is_suppressed(event):
            return
        if has_outgoing_capture_receipt(event):
            return  # Outgoing originals were already recorded by the delivery owner.
        if (
            self._private_companion_internal_generation_event(event)
            or is_synthetic_wakeup_event(event, platform_name=await self._event_platform_name(event))
        ):
            return
        if not self.config.bool("memory_capture.enabled", True):
            return
        if not self.config.bool("memory_capture.capture_bot_responses", True):
            return
        if getattr(resp, "role", "") != "assistant":
            return
        if getattr(resp, "tools_call_name", None) or getattr(resp, "tools_call_extra_content", None):
            return

        outgoing_segments = []
        for seg in extract_outgoing_capture_segments(event):
            sanitized_seg_text = self._sanitize_visible_timeline_text(seg["text"], limit=2000)
            if sanitized_seg_text:
                outgoing_segments.append({**seg, "text": sanitized_seg_text})
        is_segmented = bool(outgoing_segments)
        raw_text = self._sanitize_visible_timeline_text(
            getattr(resp, "completion_text", "") or "",
            limit=2000,
        )
        if not is_segmented and not raw_text:
            return

        ctx = await self.identity.resolve_event_context(event)
        if self._is_recently_withdrawn_message(ctx.session_id, ctx.message_id):
            return
        if not self._scope_feature_enabled(ctx, "capture"):
            return
        if event_looks_like_command(event, ctx.message_text):
            return

        if is_segmented:
            pending_segments = [
                seg
                for seg in outgoing_segments
                if self.classifier.from_bot_response(ctx, seg["text"]) is not None
            ]
        else:
            if not self.classifier.from_bot_response(ctx, raw_text):
                return
            pending_segments = [
                {
                    "target_sender_id": "",
                    "target_sender_name": "",
                    "quote_msg_id": "",
                    "text": raw_text,
                }
            ]
        if not pending_segments:
            return

        checkpoint_id = extract_llm_checkpoint_id(event)
        rollback_hint = extract_explicit_rollback_directive(event)
        if checkpoint_id or rollback_hint:
            reconciled = await self._reconcile_turn_checkpoints(
                ctx,
                event=event,
                req=None,
                event_type="bot_response",
                content="\n".join(seg["text"] for seg in pending_segments) if is_segmented else raw_text,
                checkpoint_id=checkpoint_id,
                context_checkpoints=None,
                rollback_hint=rollback_hint,
            )
            if isinstance(reconciled, dict) and reconciled.get("rolled_back"):
                self._clear_outgoing_capture_dedupe_for_session(ctx.session_id)

        injection_state = self._memory_companion_injection_payload(event)
        base_cross_meta = self._cross_window_event_metadata(ctx)
        surface_rules = self._source_surface_rules()
        bot_subject_id = self._bot_subject_id(ctx)
        dedupe_ttl = float(getattr(self, "_OUTGOING_CAPTURE_DEDUPE_TTL", 10.0))
        base_message_id = clean_text(ctx.message_id, 90)
        segment_count = len(pending_segments)
        captured_ids: list[str] = []

        for seg_idx, seg in enumerate(pending_segments):
            seg_text = seg["text"]
            target_sender_id = seg["target_sender_id"]
            target_sender_name = seg["target_sender_name"]
            quote_msg_id = seg["quote_msg_id"]

            if is_segmented:
                if base_message_id:
                    seg_message_id = (
                        clean_text(f"{base_message_id}#seg:{seg_idx}", 120)
                        if segment_count > 1
                        else clean_text(ctx.message_id, 120)
                    )
                elif quote_msg_id:
                    seg_message_id = (
                        clean_text(f"{quote_msg_id}#seg:{seg_idx}", 120)
                        if segment_count > 1
                        else quote_msg_id
                    )
                else:
                    seg_message_id = ""
            else:
                seg_message_id = clean_text(ctx.message_id, 120)

            dedupe_target = target_sender_id if (is_segmented and ctx.scope == "group") else ""
            dedupe_key = self._claim_outgoing_capture_dedupe(
                ctx.session_id,
                seg_text,
                target_sender_id=dedupe_target,
            )
            if dedupe_key is None:
                continue

            if await self._timeline_already_has_message(
                ctx,
                "bot_response",
                content=seg_text,
                message_id=seg_message_id,
                dedupe_window_seconds=dedupe_ttl,
                target_sender_id=dedupe_target,
            ):
                continue

            seg_cross_meta = dict(base_cross_meta)
            if is_segmented and ctx.scope == "group":
                if target_sender_id:
                    seg_cross_meta["participant_user_id"] = target_sender_id
                    if target_sender_name:
                        seg_cross_meta["participant_user_name"] = target_sender_name
                    elif target_sender_id == ctx.user_id and ctx.user_name:
                        seg_cross_meta["participant_user_name"] = clean_text(ctx.user_name, 80)
                    else:
                        seg_cross_meta["participant_user_name"] = ""
                elif segment_count > 1:
                    seg_cross_meta["participant_user_id"] = ""
                    seg_cross_meta["participant_user_name"] = ""

            response_metadata: dict[str, Any] = {
                "memory_id": "",
                "message_id": seg_message_id,
                "memory_companion_injection_state": injection_state,
                **source_surface_metadata(seg_message_id, ctx.platform, **surface_rules),
                **seg_cross_meta,
            }
            if is_segmented:
                response_metadata["multi_target_reply"] = segment_count > 1
                response_metadata["reply_segment_index"] = seg_idx
                response_metadata["reply_segment_count"] = segment_count
                if target_sender_id:
                    response_metadata["reply_to_user_id"] = target_sender_id
                    effective_target_name = target_sender_name or (
                        clean_text(ctx.user_name, 80) if target_sender_id == ctx.user_id else ""
                    )
                    if effective_target_name:
                        response_metadata["reply_to_user_name"] = effective_target_name
                if quote_msg_id:
                    response_metadata["reply_to_message_id"] = quote_msg_id
            if checkpoint_id:
                response_metadata["llm_checkpoint_id"] = checkpoint_id

            seg_occurred_at = (
                (response_dt + timedelta(milliseconds=seg_idx)).isoformat()
                if seg_idx > 0
                else response_dt.isoformat()
            )
            try:
                captured_id = await self.store.add_timeline_event(
                    event_type="bot_response",
                    session_id=ctx.session_id,
                    scope=ctx.scope,
                    subject_id=bot_subject_id,
                    object_id=ctx.current_target_id,
                    content=seg_text,
                    occurred_at=seg_occurred_at,
                    metadata=response_metadata,
                )
            except Exception:
                self._outgoing_capture_dedupe_store().pop(dedupe_key, None)
                raise
            if captured_id:
                captured_ids.append(captured_id)
                self._schedule_source_semantic_maintenance(ctx, captured_id)
            else:
                self._outgoing_capture_dedupe_store().pop(dedupe_key, None)

        if captured_ids:
            if ctx.scope == "group" and self._group_engaged_window_active(ctx):
                window = getattr(self, "_group_capture_window", None)
                if window is not None:
                    window.extend_tail_window(ctx.session_id, bot_id=ctx.bot_id)
            self._schedule_session_summary(ctx, reason="after_bot_response")

    async def handle_decorating_result(self, event: Any) -> bool:
        """Observe AstrBot's ``_clean_group_context_session`` marker and record a window reset boundary."""
        if not event_indicates_context_reset(event):
            return False
        session_id = clean_text(getattr(event, "unified_msg_origin", "") or "", 200)
        if not session_id:
            try:
                ctx = await self.identity.resolve_event_context(event, resolve_persona=False)
                session_id = clean_text(ctx.session_id, 200)
            except Exception:
                session_id = ""
        if not session_id:
            return False
        reset_at = self.mark_window_reset(session_id)
        if reset_at is None:
            return False
        logger.info(
            "[MemoryCompanion] 观察到宿主上下文重置，已建立短时窗口边界: session=%s reset_at=%s",
            session_id,
            reset_at.isoformat(timespec="seconds"),
        )
        return True

    def _evict_expired_window_reset_boundaries(self, now_monotonic: float) -> None:
        ttl = float(getattr(self, "_WINDOW_RESET_BOUNDARY_TTL", 24 * 3600.0))
        if ttl <= 0:
            return
        expired = [
            sid
            for sid, (_dt, _wall, mono) in self._window_reset_boundaries.items()
            if (now_monotonic - mono) > ttl
        ]
        for sid in expired:
            self._window_reset_boundaries.pop(sid, None)

    def mark_window_reset(
        self,
        session_id: str,
        *,
        reset_at: datetime | str | None = None,
        now_monotonic: float | None = None,
    ) -> datetime | None:
        """Record a per-session short-term window reset boundary without deleting long-term memory."""
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return None
        if isinstance(reset_at, datetime):
            reset_dt = (
                reset_at.replace(tzinfo=timezone.utc)
                if reset_at.tzinfo is None
                else reset_at.astimezone(timezone.utc)
            )
        elif isinstance(reset_at, str) and reset_at.strip():
            reset_dt = self._parse_utc_datetime(reset_at) or datetime.now(timezone.utc)
        else:
            reset_dt = datetime.now(timezone.utc)
        mono = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._evict_expired_window_reset_boundaries(mono)
        existing = self._window_reset_boundaries.get(normalized_session)
        if existing is not None and existing[0] > reset_dt:
            reset_dt = existing[0]
        wall_ts = reset_dt.timestamp()
        self._window_reset_boundaries[normalized_session] = (reset_dt, wall_ts, mono)
        self._window_reset_boundaries.move_to_end(normalized_session)
        max_entries = max(1, int(getattr(self, "_WINDOW_RESET_BOUNDARY_MAX", 2048)))
        while len(self._window_reset_boundaries) > max_entries:
            self._window_reset_boundaries.popitem(last=False)
        invalidate = getattr(self, "_invalidate_frozen_core_memory_cache", None)
        if callable(invalidate):
            invalidate(session_id=normalized_session)
        window = getattr(self, "_group_capture_window", None)
        if window is not None:
            window.clear_session(normalized_session)

        # Purge pre-reset in-memory emotional cues for this session.
        queue = self._emotional_event_queue.get(normalized_session)
        if isinstance(queue, list):
            kept: list[dict[str, Any]] = []
            for item in queue:
                if not isinstance(item, dict):
                    continue
                try:
                    item_ts = float(item.get("ts") or 0.0)
                except (TypeError, ValueError):
                    continue
                if item_ts > wall_ts:
                    kept.append(item)
            if kept:
                self._emotional_event_queue[normalized_session] = kept
            else:
                self._emotional_event_queue.pop(normalized_session, None)

        # Drop short-lived injection/retrieval caches so pre-reset packets cannot be replayed.
        self._injection_cache.clear()
        self._invalidate_person_card_cache()
        self._retrieval_result_cache.clear()
        self._clear_outgoing_capture_dedupe_for_session(normalized_session)
        return reset_dt

    def _window_reset_entry(
        self,
        session_id: str,
        *,
        now_monotonic: float | None = None,
    ) -> tuple[datetime, float, float] | None:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return None
        entry = self._window_reset_boundaries.get(normalized_session)
        if entry is None:
            return None
        mono = time.monotonic() if now_monotonic is None else float(now_monotonic)
        ttl = float(getattr(self, "_WINDOW_RESET_BOUNDARY_TTL", 24 * 3600.0))
        if ttl > 0 and (mono - entry[2]) > ttl:
            self._window_reset_boundaries.pop(normalized_session, None)
            return None
        self._window_reset_boundaries.move_to_end(normalized_session)
        return entry

    def get_window_reset_at(
        self,
        session_id: str,
        *,
        now_monotonic: float | None = None,
    ) -> datetime | None:
        entry = self._window_reset_entry(session_id, now_monotonic=now_monotonic)
        return entry[0] if entry is not None else None

    def _window_reset_wall_ts(
        self,
        session_id: str,
        *,
        now_monotonic: float | None = None,
    ) -> float | None:
        entry = self._window_reset_entry(session_id, now_monotonic=now_monotonic)
        return entry[1] if entry is not None else None

    def _filter_rows_after_window_reset(
        self,
        session_id: str,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Exclude short-term timeline rows at or before ``session_id``'s last window reset."""
        if not rows:
            return rows
        reset_at = self.get_window_reset_at(session_id)
        if reset_at is None:
            return rows
        filtered: list[dict[str, Any]] = []
        for row in rows:
            occurred_at = self._parse_utc_datetime(
                clean_text(row.get("occurred_at") or row.get("created_at"), 80)
            )
            if occurred_at is not None and self._timeline_row_after_reset(row, occurred_at, reset_at):
                filtered.append(row)
        return filtered

    def _timeline_row_after_reset(
        self, row: dict[str, Any], occurred_at: datetime, reset_at: datetime
    ) -> bool:
        if occurred_at > reset_at:
            return True
        reset_second = reset_at.replace(microsecond=0)
        if occurred_at != reset_second:
            return False
        # Adapters can report message time only to the second. For a live
        # capture in that same second, use the observation taken before I/O.
        metadata = row.get("metadata")
        if isinstance(metadata, str):
            metadata = json_loads(metadata, {})
        if not isinstance(metadata, dict) or metadata.get("capture_profile") != "memory.source-capture.v1":
            return False
        observed_at = self._parse_utc_datetime(metadata.get("observed_at"))
        return bool(
            observed_at is not None
            and observed_at > reset_at
            and observed_at.replace(microsecond=0) == reset_second
        )

    async def _timeline_already_has_message(
        self,
        ctx: SessionContext,
        event_type: str,
        *,
        content: str = "",
        recent_rows: list[dict[str, Any]] | None = None,
        message_id: str | None = None,
        dedupe_window_seconds: float = 3.0,
        target_sender_id: str = "",
    ) -> bool:
        return bool(
            await self._existing_timeline_message_id(
                ctx,
                event_type,
                content=content,
                recent_rows=recent_rows,
                message_id=message_id,
                dedupe_window_seconds=dedupe_window_seconds,
                target_sender_id=target_sender_id,
            )
        )

    async def _existing_timeline_message_id(
        self,
        ctx: SessionContext,
        event_type: str,
        *,
        content: str = "",
        recent_rows: list[dict[str, Any]] | None = None,
        message_id: str | None = None,
        dedupe_window_seconds: float = 3.0,
        target_sender_id: str = "",
    ) -> str:
        resolved_message_id = clean_text(
            ctx.message_id if message_id is None else message_id,
            120,
        )
        rows = recent_rows
        if rows is None:
            rows = await self.store.recent_timeline(
                limit=20,
                scope=ctx.scope,
                session_id=ctx.session_id,
                entity_id=ctx.current_target_id,
            )
            if event_type == "bot_response":
                rows = self._filter_rows_after_window_reset(ctx.session_id, rows)
        text = clean_text(content or ctx.message_text, 1000)
        normalized_text = self._normalize_outgoing_dedupe_text(text) if event_type == "bot_response" else ""
        normalized_target = clean_text(target_sender_id, 120)
        subject_id = clean_text(
            self._bot_subject_id(ctx) if event_type == "bot_response" else ctx.user_id,
            120,
        )
        for row in rows:
            if clean_text(row.get("event_type"), 80) != event_type:
                continue
            if subject_id and clean_text(row.get("subject_id"), 120) != subject_id:
                continue
            metadata = json_loads(row.get("metadata"), {})
            metadata = metadata if isinstance(metadata, dict) else {}
            existing_message_id = clean_text(
                row.get("message_id") or metadata.get("message_id") or "", 120
            )
            if resolved_message_id and existing_message_id and resolved_message_id == existing_message_id:
                return clean_text(row.get("id"), 160)
            row_text = clean_text(row.get("content"), 1000)
            text_matches = bool(
                text
                and (
                    row_text == text
                    or (
                        normalized_text
                        and self._normalize_outgoing_dedupe_text(row_text) == normalized_text
                    )
                )
            )
            if text_matches:
                if normalized_target:
                    existing_target = clean_text(
                        metadata.get("reply_to_user_id")
                        or (metadata.get("participant_user_id") if metadata.get("multi_target_reply") else ""),
                        120,
                    )
                    if existing_target and existing_target != normalized_target:
                        continue
                previous_at = self._parse_utc_datetime(
                    str(row.get("occurred_at") or row.get("created_at") or "")
                )
                if previous_at is not None:
                    gap_seconds = max(
                        0.0, (datetime.now(timezone.utc) - previous_at).total_seconds()
                    )
                    if gap_seconds <= max(0.0, float(dedupe_window_seconds)):
                        return clean_text(row.get("id"), 160)
        return ""

    async def _conversation_memory_metadata(
        self,
        ctx: SessionContext,
        *,
        source: str,
        recent_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "source": clean_text(source, 80),
            "conversation_memory": True,
            **source_surface_metadata(ctx.message_id, ctx.platform, **self._source_surface_rules()),
        }
        rows = recent_rows
        if rows is None:
            rows = await self.store.recent_timeline(
                limit=1,
                scope=ctx.scope,
                session_id=ctx.session_id,
                entity_id=ctx.current_target_id,
            )
        previous = rows[0] if rows else None
        idle_limit = max(1, self.config.int("conversation_memory.idle_gap_minutes", 20))
        previous_segment_id = ""
        starts_new_segment = True
        if previous:
            previous_metadata = json_loads(previous.get("metadata"), {})
            previous_segment_id = clean_text(previous_metadata.get("conversation_segment_id"), 120)
            previous_at = self._parse_utc_datetime(str(previous.get("occurred_at") or previous.get("created_at") or ""))
            if previous_at is not None:
                gap_minutes = max(0.0, (datetime.now(timezone.utc) - previous_at).total_seconds() / 60)
                metadata["previous_gap_minutes"] = round(gap_minutes, 2)
                starts_new_segment = gap_minutes >= idle_limit
            else:
                starts_new_segment = False
        if starts_new_segment or not previous_segment_id:
            segment_id = self.stable_id(
                "conversation_segment",
                ctx.session_id,
                ctx.message_id or ctx.message_text or utc_now(),
            )
        else:
            segment_id = previous_segment_id
        metadata["conversation_segment_id"] = segment_id
        metadata["conversation_segment_start"] = bool(starts_new_segment)
        return metadata

    async def _reply_chain_for_event(self, event: Any) -> list[dict[str, Any]]:
        if event is None:
            return []
        try:
            chain = await self.reply_chain.resolve(event, max_depth=3)
        except Exception as exc:
            logger.warning("[MemoryCompanion] 引用链解析失败，已跳过: error=%s", exc, exc_info=True)
            return []
        return chain

    def _reply_chain_metadata(self, chain: list[dict[str, Any]]) -> dict[str, Any]:
        return self.reply_chain.metadata(chain)

    def _timeline_content_with_reply_chain(self, message_text: str, chain: list[dict[str, Any]]) -> str:
        text = clean_text(message_text, 1600)
        reply_context = self.reply_chain.format_for_query(chain, max_chars=520)
        if not reply_context:
            return text
        if text:
            return clean_text(f"{text}\n[引用链上下文] {reply_context}", 2000)
        return clean_text(f"[引用链上下文] {reply_context}", 2000)

    def _cross_window_event_metadata(self, ctx: SessionContext) -> dict[str, str]:
        return {
            "owner_bot_id": clean_text(self._bot_subject_id(ctx), 120),
            "persona_id": clean_text(ctx.persona_id, 96),
            "platform": clean_text(ctx.platform, 80),
            "participant_user_id": clean_text(ctx.user_id, 120),
            "participant_user_name": clean_text(ctx.user_name, 80),
            "source_group_id": clean_text(ctx.group_id, 120),
            "source_group_name": clean_text(ctx.group_name, 80),
        }

    def _private_companion_internal_generation_event(self, event: Any) -> bool:
        if event is None:
            return False
        if bool(getattr(event, "private_companion_proactive_framework", False)):
            return True
        text = clean_text(getattr(event, "message_str", "") or "", 1200)
        if not text:
            return False
        return "这不是用户消息" in text and "Private Companion" in text and "主动消息" in text

    def _sanitize_session_context_message_text(self, ctx: SessionContext) -> None:
        cleaned, changed, drop = clean_private_companion_history_text(ctx.message_text)
        if not changed:
            return
        ctx.message_text = "" if drop else clean_text(cleaned, 2000)
        logger.info(
            "[MemoryCompanion] 已清理当前消息里的陪伴插件动态提示残留: session=%s drop=%s",
            ctx.session_id,
            drop,
        )

    async def _extract_event_forwards(self, event: Any) -> ParsedForwards | None:
        if event is None:
            return None
        try:
            return await extract_forwards(event)
        except Exception as exc:
            logger.warning("[MemoryCompanion] 合并转发解析失败，已跳过: error=%s", exc)
            return None

    async def _write_forward_timeline_entries(
        self,
        ctx: SessionContext,
        event: Any,
        parsed_forwards: ParsedForwards,
        *,
        reply_chain: list[dict[str, Any]],
        own_text: str,
        source: str,
    ) -> list[str]:
        message_at = normalize_forward_timestamp(
            getattr(getattr(event, "message_obj", None), "timestamp", None)
        )
        recent_rows = await self.store.recent_timeline(
            limit=max(32, len(parsed_forwards.cards) * 2 + 16),
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        sender_id = clean_text(ctx.user_id, 120)
        existing_msg_ids: set[str] = set()
        recent_contents: list[tuple[str, datetime | None]] = []
        for row in recent_rows:
            if clean_text(row.get("event_type"), 80) != "user_message":
                continue
            if sender_id and clean_text(row.get("subject_id"), 120) != sender_id:
                continue
            meta = json_loads(row.get("metadata"), {})
            mid = clean_text(row.get("message_id") or meta.get("message_id") or "", 120)
            if mid:
                existing_msg_ids.add(mid)
            recent_contents.append(
                (
                    clean_text(row.get("content"), 1000),
                    self._parse_utc_datetime(str(row.get("occurred_at") or row.get("created_at") or "")),
                )
            )

        now_utc = datetime.now(timezone.utc)

        def is_recent_duplicate_content(text: str) -> bool:
            target = clean_text(text, 1000)
            if not target:
                return False
            for old_content, old_dt in recent_contents:
                if old_content == target and old_dt is not None:
                    if abs((now_utc - old_dt).total_seconds()) <= 3.0:
                        return True
            return False

        separate_cards, attached_cards = split_distinct_card_entries(
            parsed_forwards,
            outer_message_id=ctx.message_id,
            has_own_text=bool(own_text),
        )
        written_ids: list[str] = []

        async def write_entry(
            *,
            entry_msg_id: str,
            content: str,
            forward_meta: dict[str, Any],
            occurred_at: str = "",
            include_reply: bool = False,
        ) -> None:
            clean_msg_id = clean_text(entry_msg_id, 120)
            if clean_msg_id and clean_msg_id in existing_msg_ids:
                return
            if not clean_msg_id and is_recent_duplicate_content(content):
                return
            if source == "group_conversation_observer" or ctx.scope == "group":
                event_metadata = await self._conversation_memory_metadata(ctx, source=source)
            else:
                event_metadata = {"source": source, "conversation_memory": False}
            event_metadata.update(
                {
                    "memory_id": "",
                    "sender_name": ctx.user_name,
                    "message_id": clean_msg_id,
                }
            )
            event_metadata.update(self._cross_window_event_metadata(ctx))
            forward_checkpoint_id = extract_llm_checkpoint_id(event)
            if forward_checkpoint_id:
                event_metadata["llm_checkpoint_id"] = forward_checkpoint_id
            if include_reply and reply_chain:
                event_metadata.update(self._reply_chain_metadata(reply_chain))
            event_metadata.update(forward_meta)
            captured_id = await self.store.add_timeline_event(
                event_type="user_message",
                session_id=ctx.session_id,
                scope=ctx.scope,
                subject_id=ctx.user_id,
                object_id=ctx.current_target_id,
                content=content,
                metadata=event_metadata,
                occurred_at=occurred_at or message_at,
            )
            if captured_id:
                if clean_msg_id:
                    existing_msg_ids.add(clean_msg_id)
                recent_contents.append((clean_text(content, 1000), now_utc))
                self._schedule_source_semantic_maintenance(ctx, captured_id)
                written_ids.append(captured_id)

        for group_msg_id, group_cards in group_separate_card_entries(separate_cards):
            if len(group_cards) == 1:
                card = group_cards[0]
                group_content = format_single_card_text(
                    card,
                    max_chars=TIMELINE_FORWARD_MAX_CHARS,
                    single_line=True,
                )
                group_ts = card.timestamp
            else:
                group_parsed = ParsedForwards(
                    version=parsed_forwards.version,
                    source=parsed_forwards.source,
                    cards=tuple(group_cards),
                    total_nodes=sum(c.node_count for c in group_cards),
                    truncated=any(c.truncated for c in group_cards),
                )
                group_content = format_forward_timeline_text(
                    group_parsed,
                    max_chars=TIMELINE_FORWARD_MAX_CHARS,
                )
                group_ts = next((c.timestamp for c in group_cards if c.timestamp), "")
            await write_entry(
                entry_msg_id=group_msg_id,
                content=group_content,
                forward_meta={
                    "has_forward": True,
                    "forward_count": len(group_cards),
                    "forward_node_count": sum(c.node_count for c in group_cards),
                    "forward_ids": [c.forward_id for c in group_cards if c.forward_id],
                    "forward_only": True,
                    "forward_truncated": any(c.truncated for c in group_cards),
                },
                occurred_at=group_ts,
                include_reply=False,
            )

        if attached_cards:
            attached_parsed = ParsedForwards(
                version=parsed_forwards.version,
                source=parsed_forwards.source,
                cards=tuple(attached_cards),
                total_nodes=sum(card.node_count for card in attached_cards),
                truncated=any(card.truncated for card in attached_cards),
            )
            fwd_text = format_forward_timeline_text(attached_parsed, max_chars=TIMELINE_FORWARD_MAX_CHARS)
            combined = f"{own_text}\n{fwd_text}" if own_text else fwd_text
            final_content = self._timeline_content_with_reply_chain(combined, reply_chain)
            outer_msg_id = ctx.message_id or (
                f"forward:{attached_cards[0].forward_id}" if attached_cards[0].forward_id else ""
            )
            await write_entry(
                entry_msg_id=outer_msg_id,
                content=final_content,
                forward_meta={
                    "has_forward": True,
                    "forward_count": len(attached_cards),
                    "forward_node_count": attached_parsed.total_nodes,
                    "forward_ids": [card.forward_id for card in attached_cards if card.forward_id],
                    "forward_only": not bool(own_text),
                    "forward_truncated": bool(attached_parsed.truncated),
                },
                include_reply=True,
            )
        elif own_text:
            await write_entry(
                entry_msg_id=ctx.message_id,
                content=self._timeline_content_with_reply_chain(own_text, reply_chain),
                forward_meta={},
                include_reply=True,
            )

        return written_ids

    async def _observe_forward_message(
        self,
        ctx: SessionContext,
        event: Any,
        parsed_forwards: ParsedForwards,
        *,
        own_text: str,
    ) -> None:
        await self.note_identity(ctx)
        reply_chain = await self._reply_chain_for_event(event)
        written_ids = await self._write_forward_timeline_entries(
            ctx,
            event,
            parsed_forwards,
            reply_chain=reply_chain,
            own_text=own_text,
            source="group_conversation_observer",
        )
        if not written_ids:
            return
        if self.config.bool("memory_capture.record_relationship_edges", True):
            await self.note_relationships(ctx)
        if own_text:
            _fwd_mode, allow_fwd_regex, fwd_hp = await self._hot_path_regex_extraction_policy(ctx)
            if _fwd_mode != "explicit_only" and allow_fwd_regex:
                if fwd_hp:
                    await self.portraits.capture_user_message(
                        ctx, event=event, high_precision_only=True
                    )
                else:
                    await self.portraits.capture_user_message(ctx, event=event)
            if _fwd_mode != "explicit_only":
                self._ensure_portrait_daily_dispatcher()
        self._schedule_session_summary(ctx, reason="group_conversation")

    @staticmethod
    def _apply_private_companion_preferred_address(
        ctx: SessionContext,
        *,
        req: Any = None,
        event: Any = None,
    ) -> None:
        preferred = clean_text(
            getattr(req, "_private_companion_preferred_address", "")
            or getattr(event, "_private_companion_preferred_address", ""),
            80,
        )
        if not preferred:
            return
        ctx.preferred_address = preferred
        ctx.preferred_address_locked = bool(
            getattr(req, "_private_companion_preferred_address_locked", False)
            or getattr(event, "_private_companion_preferred_address_locked", False)
        )

    @staticmethod
    def _request_text_blocks(req: Any) -> list[str]:
        """把请求里可能夹着关系提示的文本都捞出来（系统提示 + 临时追加的文本段）。

        关系插件（user_tag 之类）在 on_llm_request 阶段往请求上挂一段
        `<relation>…</relation>`，位置不固定：可能并进 system_prompt，也可能
        作为一条临时 TextPart 追加在用户内容后面。两种都读，读不到就算了。
        """
        texts: list[str] = []
        system_prompt = getattr(req, "system_prompt", "")
        if isinstance(system_prompt, str) and system_prompt.strip():
            texts.append(system_prompt)
        extra_parts = getattr(req, "extra_user_content_parts", None) or []
        try:
            iterator = list(extra_parts)
        except TypeError:
            iterator = []
        for part in iterator:
            text = part if isinstance(part, str) else getattr(part, "text", "")
            if isinstance(text, str) and text.strip():
                texts.append(text)
        return texts

    async def _absorb_relation_hints(self, ctx: SessionContext, *, req: Any = None) -> None:
        """把别的插件顺手讲出来的「她在这人面前是谁」记下来。

        只做一件事：从这一轮的请求文本里读关系提示，并进这个人自己的身份档案。
        它不是记忆、不进召回，也不会被当成事实讲给别人听；用户亲口说过的关系
        永远更硬（见 core/absorb.py 的 merge 规则）。读不到、没开、写失败都放行。
        """
        if not self.config.bool("persona_memory.absorb_enabled", True):
            return
        if req is None:
            return
        user_id = clean_text(getattr(ctx, "user_id", ""), 120)
        if not user_id:
            return
        hints = parse_relation_hints(self._request_text_blocks(req))
        if not hints:
            return
        platform = clean_text(getattr(ctx, "platform", ""), 40)
        entity = EntityRef(
            kind="user",
            id=user_id,
            name=clean_text(getattr(ctx, "user_name", ""), 80),
        )
        envelope = ScopeEnvelope.from_context(ctx, owner_bot_id=self._bot_subject_id(ctx))
        existing = await self.store.identity_profile(
            platform=platform, entity=entity, envelope=envelope
        )
        for hint in hints:
            merged = merge_relation_profile(existing, hint)
            if not self._relation_profile_changed(existing, merged):
                continue
            await self.store.upsert_identity_relation(
                platform=platform,
                entity=entity,
                envelope=envelope,
                profile=merged,
            )
            existing = merged
            if self.config.bool("memory_injection.debug_log_injection_enabled", False):
                logger.info(
                    "[MemoryCompanion] 吸收关系提示: user=%s scope=%s persona=%s relation=%s address=%s",
                    user_id,
                    envelope.scope,
                    envelope.persona_id,
                    clean_text(merged.get("relation_label"), 40),
                    clean_text(merged.get("relation_address"), 40),
                )

    @staticmethod
    def _relation_profile_changed(before: Any, after: Any) -> bool:
        """只看真正有信息的三项；只是"又看到一次"不算变化，免得每条消息都写库。"""
        old = before if isinstance(before, dict) else {}
        new = after if isinstance(after, dict) else {}
        for key in ("relation_label", "relation_address", "relation_note", "relation_source"):
            if clean_text(old.get(key), 80) != clean_text(new.get(key), 80):
                return True
        return False

    @staticmethod
    def _apply_companion_relationship_projection(
        ctx: SessionContext,
        *,
        event: Any = None,
        req: Any = None,
    ) -> None:
        """Consume a bounded Companion-owned relationship projection in private scope."""

        if ctx.scope != "private":
            return
        raw_projection: Any = None
        for target in (event, req):
            if target is None:
                continue
            for attr in (
                "private_companion_context",
                "companion_context",
                "memory_companion_context",
            ):
                payload = getattr(target, attr, None)
                if isinstance(payload, dict) and isinstance(payload.get("relationship_projection"), dict):
                    raw_projection = payload["relationship_projection"]
                    break
            if raw_projection is not None:
                break
        consumed = consume_authenticated_companion_projection(
            raw_projection,
            kind="relationship",
            expected_person_id=ctx.user_id,
            expected_scope=ctx.scope,
            expected_session_id=ctx.session_id,
            expected_platform=ctx.platform,
            expected_bot_id=ctx.bot_id,
        )
        projection = consumed.get("projection") if isinstance(consumed, dict) else None
        if not isinstance(projection, dict):
            return
        ctx.relationship_authority_source = "private_companion.relationship_score"
        ctx.companion_relationship_score = int(projection.get("score") or 0)
        ctx.companion_relationship_phase_key = clean_text(projection.get("phase_key"), 40)
        ctx.companion_relationship_phase_label = clean_text(projection.get("phase_label"), 40)
        ctx.companion_relationship_tone = clean_text(projection.get("tone"), 160)
        ctx.companion_relationship_address_level = clean_text(projection.get("address_level"), 120)
        interaction = projection.get("current_interaction")
        if isinstance(interaction, dict):
            ctx.companion_interaction_dynamics_version = clean_text(interaction.get("dynamics_version"), 48)
            ctx.companion_interaction_band = clean_text(interaction.get("expression_band"), 24)
            ctx.companion_interaction_recovery_band = clean_text(interaction.get("recovery_band"), 24)
            try:
                ctx.companion_interaction_expires_at = max(0.0, min(10**12, float(interaction.get("expires_at") or 0.0)))
                ctx.companion_interaction_projection_revision = max(0, min(1000000, int(interaction.get("projection_revision") or 0)))
            except (TypeError, ValueError):
                ctx.companion_interaction_expires_at = 0.0
                ctx.companion_interaction_projection_revision = 0

    @staticmethod
    def _apply_companion_expression_decision(
        ctx: SessionContext,
        *,
        event: Any = None,
        req: Any = None,
    ) -> None:
        """Consume a bounded, request-scoped Companion expression decision."""

        if ctx.scope != "private":
            return
        raw_decision: Any = None
        for target in (req, event):
            if target is None:
                continue
            candidate = getattr(target, "_private_companion_expression_decision", None)
            if candidate is not None:
                raw_decision = candidate
                break
        consumed = consume_authenticated_companion_projection(
            raw_decision,
            kind="expression",
            expected_person_id=ctx.user_id,
            expected_scope=ctx.scope,
            expected_session_id=ctx.session_id,
            expected_platform=ctx.platform,
            expected_bot_id=ctx.bot_id,
        )
        decision = consumed.get("decision") if isinstance(consumed, dict) else None
        if not isinstance(decision, dict):
            return
        ctx.companion_expression_contract = clean_text(decision.get("contract"), 80)
        ctx.companion_expression_band = clean_text(decision.get("expression_band"), 40)
        ctx.companion_expression_allowed_behaviors = tuple(decision.get("allowed_behaviors") or ())
        ctx.companion_expression_safety_mode = clean_text(decision.get("safety_mode"), 60)
        ctx.companion_expression_blocker = clean_text(decision.get("blocker"), 60)
        ctx.companion_expression_reason_codes = tuple(decision.get("reason_codes") or ())
        ctx.companion_expression_pacing = clean_text(decision.get("pacing"), 24)
        ctx.companion_expression_directness = clean_text(decision.get("directness"), 24)
        ctx.companion_expression_validation_style = clean_text(decision.get("validation_style"), 24)
        ctx.companion_expression_self_disclosure = clean_text(decision.get("self_disclosure"), 24)
        ctx.companion_expression_humor_mode = clean_text(decision.get("humor_mode"), 24)
        ctx.companion_expression_topic_initiative = clean_text(decision.get("topic_initiative"), 24)

    def _sanitize_visible_timeline_text(self, text: Any, *, limit: int = 1000) -> str:
        if text is None:
            return ""
        cleaned = text if type(text) is str else str(text)
        if not cleaned.strip():
            return ""
        cleaned = sanitize_protocol_markup(
            cleaned,
            preserve_newlines=False,
            truncate_unclosed_think=True,
        )
        cleaned = clean_text(cleaned, max(1, int(limit or 1000)))
        if not cleaned:
            return ""
        lowered = cleaned.lower()
        internal_markers = (
            "private companion",
            "send_message_to_user",
            "image_generation_task_result",
            "工具调用",
            "主动消息人格/世界观判定器",
            "主动私聊发送前的价值复核模型",
        )
        if any(marker in lowered or marker in cleaned for marker in internal_markers):
            return ""
        if re.search(r"^(已经|已|我已经).{0,12}(发送|发给|转给).{0,12}(用户|对方|你)", cleaned, re.IGNORECASE):
            return ""
        if re.fullmatch(r"(已发送|发送成功|已经发送给用户了)[。.!！]*", cleaned, re.IGNORECASE):
            return ""
        return cleaned

    async def record_visible_turn(
        self,
        *,
        role: str,
        content: str,
        scope: str = "unknown",
        session_id: str = "",
        platform: str = "",
        user_id: str = "",
        user_name: str = "",
        group_id: str = "",
        message_id: str = "",
        source: str = "external",
        metadata: dict[str, Any] | None = None,
        occurred_at: str = "",
    ) -> str:
        text = self._sanitize_visible_timeline_text(content)
        if not text:
            return ""
        normalized_role = clean_text(role, 40).lower()
        if normalized_role in {"assistant", "bot", "self"}:
            event_type = "bot_response"
            bridge_ctx = SessionContext(bot_id=clean_text((metadata or {}).get("bot_id"), 120))
            subject_id = self._bot_subject_id(bridge_ctx)
            object_id = clean_text(group_id or user_id or session_id, 120)
        else:
            event_type = "user_message"
            subject_id = clean_text(user_id, 120)
            object_id = clean_text(group_id if scope == "group" else user_id, 120)
        event_metadata = dict(metadata or {})
        if source:
            event_metadata.setdefault("source", clean_text(source, 80))
        if event_type == "bot_response":
            event_metadata.setdefault("owner_bot_id", subject_id)
        if user_name:
            event_metadata.setdefault("sender_name", clean_text(user_name, 120))
        if message_id:
            event_metadata.setdefault("message_id", clean_text(message_id, 120))
        normalized_session_id = clean_text(session_id, 200)
        normalized_scope = clean_text(scope, 40)
        scope_ctx = SessionContext(
            session_id=normalized_session_id,
            scope=normalized_scope,
            platform=clean_text(platform, 40),
            user_id=clean_text(user_id, 120),
            user_name=clean_text(user_name, 120),
            group_id=clean_text(group_id, 120),
            bot_id=clean_text(event_metadata.get("bot_id"), 120),
            persona_id=clean_text(event_metadata.get("persona_id"), 96),
            message_id=clean_text(message_id, 120),
        )
        for key, value in self._cross_window_event_metadata(scope_ctx).items():
            event_metadata.setdefault(key, value)
        if not self._scope_feature_enabled(scope_ctx, "capture"):
            return ""
        event_id = await self.store.add_timeline_event(
            event_type=event_type,
            session_id=normalized_session_id,
            scope=normalized_scope,
            subject_id=subject_id,
            object_id=object_id,
            content=text,
            metadata=event_metadata,
            occurred_at=occurred_at,
        )
        if event_id and normalized_session_id and event_type == "bot_response":
            self._remember_outgoing_capture_dedupe(
                normalized_session_id,
                text,
                target_sender_id=clean_text(event_metadata.get("reply_to_user_id"), 120),
            )
            summary_ctx = SessionContext(
                session_id=normalized_session_id,
                scope=normalized_scope,
                platform=clean_text(platform, 40),
                user_id=clean_text(user_id, 120),
                user_name=clean_text(user_name, 120),
                group_id=clean_text(group_id, 120),
                bot_id=clean_text(event_metadata.get("bot_id"), 120),
                persona_id=scope_ctx.persona_id,
                subject_person_id=scope_ctx.subject_person_id,
                identity_assurance=scope_ctx.identity_assurance,
                message_id=clean_text(message_id, 120),
                message_text=text,
            )
            self._schedule_session_summary(summary_ctx, reason="bridge_visible_turn")
        if event_id:
            self._schedule_source_semantic_maintenance(scope_ctx, event_id)
        return event_id

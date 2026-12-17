"""Session summarization scheduling, recovery loop, transient failure/backoff/coalescing, and maybe_summarize_session core orchestration."""
from __future__ import annotations
import asyncio
import hashlib
import re
import secrets
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from ..assertions import normalize_epistemic_stance
from ..astrbot_compat import logger
from ..identity import is_synthetic_bot_id, sanitize_display_name, session_target_id
from ..local_time import timezone_name
from ..models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clean_text,
    json_dumps,
    json_loads,
    utc_now,
)
from ..portrait import escalate_memory_sensitivity
from ..scope_envelope import normalize_persona_id
from ..source_surface import aggregate_source_surface
from ..summarizer import SummaryFormatError, normalize_weight_adjustment
from ..summary_batches import SummarySessionRevisionMismatchError
from ..summary_worthiness_gate import SummaryWorthinessGate, assess_summary_batch_worthiness


class ServiceSummariesMixin:
    """Session summarization scheduling, recovery loop, transient failure/backoff/coalescing, and maybe_summarize_session core orchestration."""

    def _schedule_session_summary(self, ctx: SessionContext, *, reason: str) -> None:
        if not self._summary_admission.normal:
            return
        if not self.config.bool("memory_summary.enabled", True):
            return
        if not self._scope_feature_enabled(ctx, "capture"):
            return
        snapshot = self._snapshot_context(ctx)
        session_id = snapshot.session_id
        if not session_id:
            logger.debug("[MemoryCompanion] 跳过阶段性总结调度: reason=%s cause=empty_session", reason)
            return

        worker = self._summary_workers.get(session_id)
        if worker is not None and not worker.done():
            self._summary_pending.add(session_id)
            self._summary_pending_contexts[session_id] = snapshot
            self._summary_pending_reasons[session_id] = reason
            logger.debug(
                "[MemoryCompanion] 阶段性总结任务忙，已合并为一次补偿执行: session=%s reason=%s",
                session_id,
                reason,
            )
            return

        task = self._spawn_background(
            self._background_summarize_session(snapshot, reason),
            label=f"summary:{reason}",
        )
        if task is None:
            logger.debug(
                "[MemoryCompanion] 阶段性总结任务未启动: session=%s reason=%s closing=%s closed=%s",
                session_id,
                reason,
                self._closing,
                self._closed,
            )
            return
        self._summary_workers[session_id] = task
        logger.debug("[MemoryCompanion] 阶段性总结任务已启动: session=%s reason=%s", session_id, reason)

    def _ensure_summary_recovery_dispatcher(self) -> None:
        """Start the durable pending-batch dispatcher after database startup."""
        if self._closing or self._closed or not self._database_initialized:
            return
        if not self._summary_admission.normal:
            self._summary_recovery_status["state"] = "paused"
            return
        if not self.config.bool("memory_summary.recovery_enabled", True):
            self._summary_recovery_status["state"] = "disabled"
            return
        task = self._summary_recovery_task
        if task is not None and not task.done():
            return
        task = self._spawn_background(
            self._summary_recovery_loop(),
            label="summary_recovery_dispatcher",
            defer_during_grace=True,
        )
        if task is None:
            self._summary_recovery_status["state"] = "stopped"
            return
        self._summary_recovery_task = task
        self._summary_recovery_status.update(state="scheduled", last_error="")

        def clear(done: asyncio.Task[Any]) -> None:
            if self._summary_recovery_task is done:
                self._summary_recovery_task = None

        task.add_done_callback(clear)

    async def _summary_recovery_loop(self) -> None:
        """Recover due batches and eligible originals without requiring a new message."""
        startup_delay = max(
            0, min(3600, self.config.int("memory_summary.recovery_startup_delay_seconds", 60))
        )
        poll_interval = max(
            5, min(3600, self.config.int("memory_summary.recovery_poll_interval_seconds", 60))
        )
        session_limit = max(
            1, min(32, self.config.int("memory_summary.recovery_sessions_per_round", 1))
        )
        self._summary_recovery_status.update(state="running", last_error="")
        unassigned_retry_at: dict[tuple[str, str], float] = {}
        unassigned_conflict_counts: dict[tuple[str, str], int] = {}
        transient_unfrozen = False
        try:
            if startup_delay:
                await asyncio.sleep(startup_delay)
            while not self._closing and not self._closed:
                if not self._summary_admission.normal or not self.config.bool("memory_summary.enabled", True) or not self.config.bool("memory_summary.recovery_enabled", True):
                    self._summary_recovery_status.update(state="paused", last_scheduled=0, last_skipped=0)
                    await asyncio.sleep(poll_interval)
                    continue
                try:
                    if not transient_unfrozen:
                        try:
                            await self.recover_transient_quarantined_batches()
                            self._clear_maintenance_barrier_backoff("恢复巡检自动解冻隔离批次")
                            transient_unfrozen = True
                        except Exception as exc:
                            if self._is_maintenance_barrier_error(exc):
                                self._log_maintenance_barrier_backoff("恢复巡检自动解冻隔离批次", exc)
                            else:
                                self._clear_maintenance_barrier_backoff("恢复巡检自动解冻隔离批次")
                                logger.warning(
                                    "[MemoryCompanion] 恢复巡检自动解冻瞬时错误隔离批次失败: error=%s",
                                    self._describe_exception(exc),
                                )
                                transient_unfrozen = True
                    if self.config.int("memory_summary.max_calls_per_session_hour", 24) == 0:
                        await self.store.release_summary_budget_deferrals()
                    active_sessions = {
                        session_id
                        for session_id, worker in self._summary_workers.items()
                        if worker is not None and not worker.done()
                    }
                    now = time.monotonic()
                    unassigned_retry_at = {
                        key: deadline for key, deadline in unassigned_retry_at.items() if deadline > now
                    }
                    sessions = await self.store.summary_recovery_sessions(
                        limit=session_limit,
                        exclude_session_ids=active_sessions,
                        after_session_id=self._summary_recovery_cursor,
                    )
                    scheduled = 0
                    skipped = 0
                    for session in sessions:
                        session_id = session["session_id"]
                        self._summary_recovery_cursor = session_id
                        if self._summary_call_semaphore.locked() or not await self.store.summary_budget_available(
                            session_id, self.config.int("memory_summary.max_calls_per_session_hour", 24)
                        ):
                            skipped += 1
                            continue
                        batch = await self.store.next_summary_batch(session_id)
                        scope = session["scope"]
                        window_key = (session_id, scope)
                        window = {}
                        if window_key not in unassigned_retry_at:
                            window = await self.store.unsummarized_timeline_window(
                                session_id=session_id, scope=scope,
                                limit=self.config.int("memory_summary.max_events_per_summary", 40),
                                exclude_assigned=True,
                            )
                        new_ready = bool(window) and self._summary_window_ready(window, force=False)
                        if batch is not None and (not new_ready or self._summary_prefer_old.get(session_id, True)):
                            batch_id = batch["id"]
                            context, reason = await self._summary_recovery_context(batch)
                        elif new_ready:
                            batch_id = ""
                            context, reason = self._summary_context_from_sources(
                                session_id, scope, {}, list(window.get("rows") or [])
                            )
                        else:
                            skipped += 1
                            continue
                        if context is None:
                            skipped += 1
                            if reason == "batch_already_summarized":
                                continue
                            retry_delay = self._summary_identity_retry_delay_seconds(poll_interval)
                            cron_like = await self._summary_recovery_sources_look_like_cron(
                                batch, list(window.get("rows") or []) if not batch_id else None
                            )
                            if cron_like and reason.endswith("_missing"):
                                if batch_id:
                                    await self.store.defer_summary_batch(
                                        batch_id, f"recovery_identity_skipped:{reason}",
                                        delay=retry_delay, only_if_due=True,
                                    )
                                else:
                                    unassigned_retry_at[window_key] = time.monotonic() + retry_delay
                                self._summary_recovery_status["last_skip_reason"] = f"identity:{reason}"
                                logger.info(
                                    "[MemoryCompanion] 摘要恢复身份信息暂缺，等待来源补全后重试: session=%s batch=%s reason=%s delay=%ss",
                                    session_id,
                                    batch_id,
                                    reason,
                                    retry_delay,
                                )
                                continue
                            if batch_id:
                                await self.store.defer_summary_batch(
                                    batch_id, f"recovery_identity_quarantined:{reason}",
                                    quarantine=True, delay=0, only_if_due=True,
                                )
                                self._summary_recovery_status["last_skip_reason"] = f"identity:{reason}"
                                logger.warning(
                                    "[MemoryCompanion] 摘要恢复因身份校验失败而跳过: session=%s batch=%s reason=%s",
                                    session_id,
                                    batch_id,
                                    reason,
                                )
                            else:
                                conflict_count = unassigned_conflict_counts.get(window_key, 0) + 1
                                unassigned_conflict_counts[window_key] = conflict_count
                                backoff_multiplier = min(24, 2 ** min(conflict_count - 1, 5))
                                effective_delay = min(86400, retry_delay * backoff_multiplier)
                                unassigned_retry_at[window_key] = time.monotonic() + effective_delay
                                self._summary_recovery_status["last_skip_reason"] = f"identity:{reason}"
                                await self._record_unassigned_identity_conflict(
                                    session_id=session_id,
                                    scope=scope,
                                    reason=reason,
                                    window_rows=list(window.get("rows") or []),
                                    retry_delay=effective_delay,
                                )
                            continue
                        unassigned_conflict_counts.pop(window_key, None)
                        if not self._scope_feature_enabled(context, "capture"):
                            skipped += 1
                            delay = max(
                                poll_interval,
                                min(7 * 86400, self.config.int(
                                    "memory_summary.recovery_disabled_retry_seconds", 3600
                                )),
                            )
                            if batch_id:
                                await self.store.defer_summary_batch(
                                    batch_id, "recovery_capture_disabled",
                                    delay=delay, only_if_due=True,
                                )
                            else:
                                unassigned_retry_at[window_key] = time.monotonic() + delay
                            continue
                        worker = self._summary_workers.get(session_id)
                        if worker is not None and not worker.done():
                            skipped += 1
                            continue
                        task = self._spawn_background(
                            self._background_recover_summary_batch(context, batch_id),
                            label=f"summary_recovery:{batch_id[:16]}",
                            defer_during_grace=True,
                        )
                        if task is None:
                            skipped += 1
                            continue
                        self._summary_workers[session_id] = task
                        scheduled += 1
                    self._clear_maintenance_barrier_backoff("摘要恢复调度器")
                    self._summary_recovery_status.update(
                        state="running",
                        last_error="",
                        last_completed_at=utc_now(),
                        last_scheduled=scheduled,
                        last_skipped=skipped,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._is_maintenance_barrier_error(exc):
                        self._summary_recovery_status.update(state="scheduled", last_error="")
                        self._log_maintenance_barrier_backoff("摘要恢复调度器", exc)
                    else:
                        self._clear_maintenance_barrier_backoff("摘要恢复调度器")
                        message = self._describe_exception(exc)
                        self._summary_recovery_status.update(state="degraded", last_error=message)
                        logger.warning(
                            "[MemoryCompanion] 摘要恢复调度器本轮失败: error=%s",
                            message,
                            exc_info=True,
                        )
                await asyncio.sleep(poll_interval)
        except asyncio.CancelledError:
            self._summary_recovery_status.update(state="stopped")
            raise
        finally:
            if self._closing or self._closed:
                self._summary_recovery_status.update(state="stopped")

    async def _summary_recovery_context(
        self, batch: dict[str, Any]
    ) -> tuple[SessionContext | None, str]:
        """Rebuild context only from persisted, mutually consistent identity."""
        batch_id = clean_text(batch.get("id"), 160)
        batch_session = clean_text(batch.get("session_id"), 200)
        batch_scope = clean_text(batch.get("scope"), 40).lower()
        if not batch_id or not batch_session or batch_scope not in {"private", "group"}:
            return None, "batch_identity_invalid"
        persisted = await self.store.summary_batch_context(batch_id)
        if not persisted:
            return None, "batch_or_event_missing"
        if (persisted.get("session_id"), clean_text(persisted.get("scope"), 40).lower()) != (
            batch_session,
            batch_scope,
        ):
            return None, "batch_identity_changed"
        events = persisted.get("events") if isinstance(persisted.get("events"), list) else []
        if not events:
            return None, "batch_or_event_missing"
        if (all(event.get("summarized_at") for event in events)
                and await self.store.finish_already_summarized_batch(batch_id)):
            return None, "batch_already_summarized"
        batch_metadata = persisted.get("batch_metadata")
        return self._summary_context_from_sources(batch_session, batch_scope, batch_metadata, events)

    async def _record_unassigned_identity_conflict(
        self,
        *,
        session_id: str,
        scope: str,
        reason: str,
        window_rows: list[dict[str, Any]],
        retry_delay: int,
    ) -> str:
        """Persist conflict signature to summary_failures and dedupe WARNING logs across restarts."""
        start_id = clean_text(window_rows[0].get("id"), 120) if window_rows else ""
        end_id = clean_text(window_rows[-1].get("id"), 120) if window_rows else ""
        sig_payload = f"{session_id}|{scope}|{reason}|{end_id}"
        signature = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:24]

        previous_sig = ""
        get_failure = getattr(self.store, "get_summary_failure", None)
        if callable(get_failure):
            try:
                existing = await get_failure(session_id)
                if isinstance(existing, dict):
                    existing_meta = existing.get("metadata")
                    if isinstance(existing_meta, dict):
                        previous_sig = clean_text(existing_meta.get("conflict_signature"), 64)
            except Exception:
                previous_sig = ""

        seen_sigs = self.__dict__.setdefault("_logged_conflict_signatures", set())
        already_logged = (previous_sig == signature) or (signature in seen_sigs)
        seen_sigs.add(signature)

        next_retry_at = (datetime.now(timezone.utc) + timedelta(seconds=max(1, int(retry_delay)))).isoformat()
        record_failure = getattr(self.store, "record_summary_failure", None)
        if callable(record_failure):
            try:
                await record_failure(
                    session_id=session_id,
                    scope=scope,
                    start_timeline_id=start_id,
                    end_timeline_id=end_id,
                    error=reason,
                    metadata={
                        "conflict_signature": signature,
                        "next_retry_at": next_retry_at,
                        "unassigned_event_count": len(window_rows),
                    },
                )
            except Exception:
                logger.debug(
                    "[MemoryCompanion] 持久化未成批冲突签名失败: session=%s reason=%s",
                    session_id,
                    reason,
                    exc_info=True,
                )

        if already_logged:
            logger.debug(
                "[MemoryCompanion] 摘要恢复冲突未变化，沿用静默冷却: session=%s reason=%s sig=%s",
                session_id,
                reason,
                signature,
            )
        else:
            logger.warning(
                "[MemoryCompanion] 摘要恢复因身份校验失败而跳过: session=%s batch= reason=%s"
                "（同一冲突仅告警一次；请前往「记忆面板 → 维护与迁移 → 健康诊所」一键诊断与无损修复）",
                session_id,
                reason,
            )
        return signature

    def _summary_identity_retry_delay_seconds(self, poll_interval: int) -> int:
        return max(
            poll_interval,
            min(
                7 * 86400,
                self.config.int("memory_summary.recovery_identity_retry_seconds", 3600),
            ),
        )

    @staticmethod
    def _summary_sources_look_like_cron(sources: list[Any]) -> bool:
        """True when a source still carries AstrBot's synthetic scheduler identity."""
        for source in sources:
            if not isinstance(source, dict):
                continue
            platform = clean_text(source.get("platform"), 160)
            owners = {clean_text(source.get(key), 160) for key in ("bot_id", "owner_bot_id")}
            if owners - {""} == {"astrbot"}:
                return True
            if platform == "cron" and not (owners - {"astrbot"} - {""}):
                return True
        return False

    @staticmethod
    def _summary_events_metadata(events: list[Any]) -> list[dict[str, Any]]:
        sources: list[dict[str, Any]] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            metadata = event.get("metadata")
            if isinstance(metadata, str):
                metadata = json_loads(metadata, {})
            merged = dict(metadata) if isinstance(metadata, dict) else {}
            merged.setdefault("bot_id", event.get("bot_id"))
            sources.append(merged)
        return sources

    async def _summary_recovery_sources_look_like_cron(
        self, batch: dict[str, Any], window_rows: list[Any] | None = None
    ) -> bool:
        """Decide whether incomplete identity may still be verifiable from cron sources."""
        sources: list[Any] = []
        if window_rows is not None:
            sources = self._summary_events_metadata(window_rows)
        else:
            batch_id = clean_text(batch.get("id"), 160)
            persisted = await self.store.summary_batch_context(batch_id) if batch_id else None
            if not persisted:
                return False
            sources = [persisted.get("batch_metadata")]
            sources.extend(self._summary_events_metadata(list(persisted.get("events") or [])))
        return self._summary_sources_look_like_cron(sources)

    def _summary_context_from_sources(
        self, batch_session: str, batch_scope: str, batch_metadata: dict[str, Any], events: list[dict[str, Any]]
    ) -> tuple[SessionContext | None, str]:
        """Validate source identity equally for batches and unassigned originals."""
        if batch_scope not in {"private", "group"} or not events:
            return None, "source_identity_invalid"
        batch_metadata = batch_metadata if isinstance(batch_metadata, dict) else {}
        event_metadata = []
        for event in events:
            if not isinstance(event, dict):
                return None, "event_identity_invalid"
            if (
                clean_text(event.get("session_id"), 200),
                clean_text(event.get("scope"), 40).lower(),
            ) != (batch_session, batch_scope):
                return None, "event_session_or_scope_mismatch"
            metadata = event.get("metadata")
            if isinstance(metadata, str):
                metadata = json_loads(metadata, {})
            event_metadata.append(metadata if isinstance(metadata, dict) else {})

        # Older AstrBot cron events (<=4.29) had platform=="cron" & bot_id=="astrbot";
        # AstrBot 4.30+ AgentWakeupEvent carries the real adapter platform with
        # synthetic bot_id=="astrbot". Strip transport fields from purely synthetic
        # "astrbot" rows ONLY when the remaining sources agree on a single real bot_id.
        transport_keys = {"platform", "bot_id", "owner_bot_id"}

        def is_synthetic_astrbot_source(source: dict[str, Any]) -> bool:
            owners = {
                clean_text(source.get(key), 160).casefold()
                for key in ("bot_id", "owner_bot_id")
                if clean_text(source.get(key), 160)
            }
            if owners == {"astrbot"}:
                return True
            if clean_text(source.get("platform"), 160).casefold() == "cron" and not (owners - {"astrbot"}):
                return True
            return False

        def without_cron_transport(source: dict[str, Any]) -> dict[str, Any]:
            if is_synthetic_astrbot_source(source):
                return {key: value for key, value in source.items() if key not in transport_keys}
            return source

        sources = [batch_metadata, *event_metadata]
        metadata_sources = [without_cron_transport(source) for source in sources]

        def platform_type(value: str) -> str:
            # Normalize case and map historic/adapter OneBot aliases to the
            # canonical AstrBot adapter type so mixed rows (e.g. onebot_qq vs
            # aiocqhttp / napcat / llonebot / lagrange) do not deadlock recovery.
            lowered = clean_text(value, 160).casefold()
            if not lowered:
                return ""
            if lowered in {
                "aiocqhttp",
                "napcat",
                "onebot",
                "onebot_qq",
                "onebot11",
                "onebot_v11",
                "qq_onebot",
                "llonebot",
                "lagrange",
                "gocq",
                "go-cqhttp",
                "go_cqhttp",
            } or lowered.startswith(("onebot", "napcat", "llonebot", "lagrange")):
                return "aiocqhttp"
            return lowered

        def identity_value(
            keys: tuple[str, ...], *, required: bool = True, normalize=None
        ) -> tuple[str, str]:
            values = [
                clean_text(source.get(key), 160)
                for source in metadata_sources
                for key in keys
                if key in source and clean_text(source.get(key), 160)
            ]
            if normalize is not None:
                values = [normalize(value) for value in values]
            if len(set(values)) > 1:
                return "", "conflict"
            if not values:
                return "", "missing" if required else ""
            return values[0], ""

        platform, error = identity_value(("platform",), normalize=platform_type)
        if error == "conflict":
            # Compatibility fallback for custom-named OneBot UMO adapters:
            # if the session UMO is `<adapter>:FriendMessage:<id>` or
            # `<adapter>:GroupMessage:<id>` and the only observed platform
            # values are the UMO's own primary adapter prefix and `aiocqhttp`,
            # reconcile to `aiocqhttp` instead of permanently deadlocking.
            umo_parts = batch_session.split(":")
            umo_prefix = clean_text(umo_parts[0], 160).casefold() if len(umo_parts) >= 3 else ""
            umo_msg_kind = clean_text(umo_parts[1], 80).casefold() if len(umo_parts) >= 3 else ""
            raw_platforms = [
                platform_type(clean_text(source.get("platform"), 160))
                for source in metadata_sources
                if clean_text(source.get("platform"), 160)
            ]
            synthetic_prefixes = {
                "",
                "cron",
                "private",
                "group",
                "private_companion",
                "private_companion_v2",
                "together_companion",
                "external",
            }
            if (
                umo_prefix not in synthetic_prefixes
                and umo_msg_kind in {"friendmessage", "groupmessage"}
                and set(raw_platforms) == {platform_type(umo_prefix), "aiocqhttp"}
            ):
                platform, error = "aiocqhttp", ""
        if error or platform == "cron":
            return None, f"platform_{error or 'synthetic'}"
        bot_id, error = identity_value(("bot_id", "owner_bot_id"))
        if error or bot_id.casefold() in {"self", "bot", "bot_self", "unknown"}:
            return None, f"bot_{error or 'unstable'}"
        if any(cleaned is not source for cleaned, source in zip(metadata_sources, sources)) and not any(
            platform_type(clean_text(source.get("platform"), 160)) == platform
            and bot_id in {clean_text(source.get(key), 160) for key in ("bot_id", "owner_bot_id")}
            for source in metadata_sources
        ):
            return None, "cron_target_identity_missing"
        persona_id, error = identity_value(("persona_id",))
        if error:
            return None, f"persona_{error}"
        user_id = ""
        group_id = ""
        if batch_scope == "private":
            user_id, error = identity_value(("user_id", "participant_user_id"))
            if error:
                return None, f"user_{error}"
            group_value, group_error = identity_value(("group_id", "source_group_id"), required=False)
            if group_error or group_value:
                return None, "private_group_identity_conflict"
        else:
            group_id, error = identity_value(("group_id", "source_group_id"))
            if error == "conflict":
                return None, "group_conflict"
            if error == "missing":
                event_group_values = {
                    clean_text(event.get("group_id"), 120)
                    for event in events
                    if clean_text(event.get("group_id"), 120)
                }
                if len(event_group_values) > 1:
                    return None, "group_conflict"
                event_group = next(iter(event_group_values), "")
                umo_group = session_target_id(batch_session, expected_scope="group")
                if event_group and umo_group and event_group != umo_group:
                    return None, "group_conflict"
                group_id = event_group or umo_group
                if not group_id:
                    return None, "group_missing"
            elif error:
                return None, f"group_{error}"
            # Group batches can contain messages from many members. Participant
            # identity is event-level context, not the group session identity;
            # never bind the recovery worker to one member or reject a valid
            # group batch because members differ.
            user_id = ""

        for event, original, metadata in zip(events, event_metadata, metadata_sources[1:]):
            row_bot_id = clean_text(event.get("bot_id"), 120)
            if row_bot_id and row_bot_id != bot_id and not (
                is_synthetic_bot_id(row_bot_id) and metadata is not original
            ):
                return None, "event_bot_mismatch"
            event_bot_values = [
                clean_text(metadata.get(key), 120)
                for key in ("bot_id", "owner_bot_id")
                if clean_text(metadata.get(key), 120)
            ]
            if any(value.casefold() in {"self", "bot", "bot_self", "unknown"} for value in event_bot_values):
                return None, "event_bot_unstable"
            if any(value != bot_id for value in event_bot_values):
                return None, "event_bot_mismatch"
            event_persona = clean_text(metadata.get("persona_id"), 96)
            if event_persona and event_persona != persona_id:
                return None, "event_persona_mismatch"
            if batch_scope == "private":
                event_users = [
                    clean_text(metadata.get(key), 120)
                    for key in ("user_id", "participant_user_id")
                    if clean_text(metadata.get(key), 120)
                ]
                if any(value != user_id for value in event_users):
                    return None, "event_user_mismatch"
                if clean_text(event.get("object_id"), 120) != user_id:
                    return None, "private_target_mismatch"
                if (
                    clean_text(event.get("event_type"), 40) == "user_message"
                    and clean_text(event.get("subject_id"), 120) != user_id
                ):
                    return None, "private_subject_mismatch"
            else:
                # Per-message member fields can be absent or contradictory in
                # legacy imports. They do not identify the group session, so
                # the recovery context intentionally leaves them unused.
                event_groups = [
                    clean_text(metadata.get(key), 120)
                    for key in ("group_id", "source_group_id")
                    if clean_text(metadata.get(key), 120)
                ]
                if any(value != group_id for value in event_groups):
                    return None, "event_group_mismatch"
                if clean_text(event.get("object_id"), 120) != group_id:
                    return None, "group_target_mismatch"

        context = SessionContext(
            session_id=batch_session,
            scope=batch_scope,
            platform=platform,
            user_id=user_id,
            user_name=clean_text(
                batch_metadata.get("user_name")
                or batch_metadata.get("participant_user_name")
                or batch_metadata.get("sender_name")
                or next(
                    (
                        source.get("user_name")
                        or source.get("participant_user_name")
                        or source.get("sender_name")
                        for source in event_metadata
                        if source.get("user_name")
                        or source.get("participant_user_name")
                        or source.get("sender_name")
                    ),
                    "",
                ),
                80,
            ) if batch_scope == "private" else "",
            group_id=group_id,
            group_name=clean_text(
                batch_metadata.get("group_name")
                or batch_metadata.get("source_group_name")
                or next(
                    (
                        source.get("group_name") or source.get("source_group_name")
                        for source in event_metadata
                        if source.get("group_name") or source.get("source_group_name")
                    ),
                    "",
                ),
                80,
            ),
            bot_id=bot_id,
            persona_id=persona_id,
        )
        return context, ""

    async def _background_recover_summary_batch(self, ctx: SessionContext, batch_id: str) -> None:
        session_id = ctx.session_id
        current_task = asyncio.current_task()
        try:
            if self._scope_feature_enabled(ctx, "capture"):
                memory_id = await self.maybe_summarize_session(
                    ctx, recovery_batch_id=batch_id, recover_unassigned=not batch_id,
                )
                if memory_id:
                    logger.info(
                        "[MemoryCompanion] 已恢复静默会话摘要批次: session=%s batch=%s memory=%s",
                        session_id,
                        batch_id,
                        memory_id,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 静默会话摘要批次恢复失败: session=%s batch=%s error=%s",
                session_id,
                batch_id,
                self._describe_exception(exc),
                exc_info=True,
            )
        finally:
            if self._summary_workers.get(session_id) is current_task:
                self._summary_workers.pop(session_id, None)
            # A real message may have arrived while the recovery worker owned
            # this session. Hand that coalesced trigger back to the normal path.
            if session_id in self._summary_pending:
                pending_context = self._summary_pending_contexts.pop(session_id, ctx)
                pending_reason = self._summary_pending_reasons.pop(session_id, "coalesced_trigger")
                self._summary_pending.discard(session_id)
                if not self._closing and not self._closed:
                    self._schedule_session_summary(pending_context, reason=pending_reason)

    async def _background_summarize_session(self, ctx: SessionContext, reason: str) -> None:
        session_id = ctx.session_id
        current_ctx = ctx
        current_reason = reason
        if not self._scope_feature_enabled(ctx, "capture"):
            return
        try:
            while True:
                memory_id = await self.maybe_summarize_session(current_ctx)
                if memory_id:
                    logger.info(
                        "[MemoryCompanion] 后台阶段性总结完成: session=%s reason=%s memory=%s",
                        session_id,
                        current_reason,
                        memory_id,
                    )
                if session_id not in self._summary_pending:
                    break
                self._summary_pending.discard(session_id)
                current_ctx = self._summary_pending_contexts.pop(session_id, current_ctx)
                current_reason = self._summary_pending_reasons.pop(session_id, "coalesced_trigger")
                logger.debug(
                    "[MemoryCompanion] 开始阶段性总结补偿执行: session=%s reason=%s",
                    session_id,
                    current_reason,
                )
        finally:
            self._summary_pending.discard(session_id)
            self._summary_pending_contexts.pop(session_id, None)
            self._summary_pending_reasons.pop(session_id, None)
            current_task = asyncio.current_task()
            if self._summary_workers.get(session_id) is current_task:
                self._summary_workers.pop(session_id, None)
            logger.debug("[MemoryCompanion] 阶段性总结任务已结束: session=%s", session_id)

    def _cleanup_stale_summary_locks(self) -> None:
        """Remove summary locks that haven't been used in TTL seconds and aren't currently held."""
        now = time.monotonic()
        if (now - self._summary_lock_last_cleanup) < 60.0:
            return
        self._summary_lock_last_cleanup = now
        stale = [
            sid for sid, ts in self._summary_lock_ts.items()
            if (now - ts) > self._SUMMARY_LOCK_TTL
            and not self._summary_locks.get(sid, asyncio.Lock()).locked()
        ]
        for sid in stale:
            self._summary_locks.pop(sid, None)
            self._summary_lock_ts.pop(sid, None)
            self._summary_prefer_old.pop(sid, None)

    async def recover_transient_quarantined_batches(self, *, limit: int = 100) -> dict[str, Any]:
        """Unfreeze batches historically quarantined due to transient 5xx/429/timeout faults."""
        result = await self.store.release_transient_quarantined_batches(
            is_transient=self._summary_failure_is_transient,
            limit=max(1, int(limit or 100)),
        )
        released = int(result.get("released") or 0)
        if released > 0:
            logger.info(
                "[MemoryCompanion] 启动/恢复巡检已自动解冻因瞬时错误误隔离的阶段总结批次: "
                "released=%s retired_empty=%s scanned=%s",
                released,
                int(result.get("retired_empty") or 0),
                int(result.get("scanned") or 0),
            )
        return result

    @staticmethod
    def _summary_failure_is_transient(error: Any) -> bool:
        text = clean_text(error, 1000).lower()
        if not text or text.startswith("repair:"):
            return False
        markers = (
            "connection error",
            "connectionerror",
            "apiconnectionerror",
            "apitimeouterror",
            "timeoutexception",
            "connecterror",
            "connecttimeout",
            "connection reset",
            "connection refused",
            "connection aborted",
            "connection closed",
            "broken pipe",
            "remote end closed",
            "server disconnected",
            "remoteprotocolerror",
            "readerror",
            "readtimeout",
            "network error",
            "servererror",
            "internal server error",
            "internal_server_error",
            "bad gateway",
            "gateway timeout",
            "temporarily unavailable",
            "service unavailable",
            "service_unavailable",
            "overloaded",
            "timeout",
            "timed out",
            "rate limit",
            "rate_limit",
            "ratelimit",
            "too many requests",
            "payment required",
            "insufficient balance",
            "insufficient_balance",
            "insufficient quota",
            "insufficient_quota",
            "quota exceeded",
            "exceeded your current quota",
            "resource exhausted",
            "queue full",
            "当前无可用凭证",
            "无可用凭证",
            "无可用渠道",
            "连接错误",
            "连接失败",
            "连接超时",
            "连接中断",
            "网络错误",
            "网络异常",
            "网络中断",
            "暂时不可用",
            "服务繁忙",
            "服务过载",
            "队列已满",
            "余额不足",
            "额度不足",
            "配额不足",
        )
        if any(marker in text for marker in markers):
            return True
        if re.search(r"(?:^|\D)(?:402|429|502|503|504)(?:\D|$)", text):
            return True
        return bool(
            re.search(
                r"(?:server\s*error|internal\s+server\s+error|http(?:/\d(?:\.\d)?)?\s+500"
                r"|status(?:_code)?\s*[=:]\s*500|error\s*code\s*[=:]\s*500"
                r"|\b500\s+(?:internal|server|upstream|error|service|当前无可用))",
                text,
            )
        )

    @classmethod
    def _summary_exception_is_transient(cls, exc: BaseException, error_text: str = "") -> bool:
        if isinstance(exc, SummaryFormatError):
            return False
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
            return True
        status_code = getattr(exc, "status_code", None)
        if status_code is None:
            status_code = getattr(exc, "status", None)
        if status_code is None:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
        try:
            code = int(status_code) if status_code is not None else 0
        except (TypeError, ValueError):
            code = 0
        if code in {402, 429, 500, 502, 503, 504}:
            return True
        if code in {400, 401, 403, 404, 422}:
            return False
        return cls._summary_failure_is_transient(error_text or f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _parse_transient_retry_count(retry_reason: Any) -> int:
        text = clean_text(retry_reason, 80).lower()
        if text == "transient":
            return 1
        if text.startswith("transient:"):
            try:
                return max(0, int(text.split(":", 1)[1]))
            except (TypeError, ValueError):
                return 1
        return 0

    def _summary_transient_backoff_seconds(self, failure_count: int) -> int:
        base = self._summary_transient_cooldown_seconds()
        if base <= 0:
            return 0
        exponent = max(0, min(4, int(failure_count or 1) - 1))
        cap = max(base, 3600)
        return min(base * (2**exponent), cap)

    def _summary_failure_age_seconds(self, failure: dict[str, Any]) -> float:
        updated_at = self._parse_utc_datetime(str(failure.get("updated_at") or ""))
        if updated_at is None:
            return 0.0
        return max(0.0, (datetime.now(timezone.utc) - updated_at).total_seconds())

    def _summary_transient_cooldown_seconds(self) -> int:
        minutes = max(0, self.config.int("memory_summary.transient_retry_cooldown_minutes", 10))
        return minutes * 60

    def _summary_failure_cooldown_seconds(self, *, transient: bool) -> int:
        if transient:
            return self._summary_transient_cooldown_seconds()
        minutes = max(0, self.config.int("memory_summary.non_transient_retry_cooldown_minutes", 30))
        return minutes * 60

    def _summary_retry_backoff_seconds(self, retry_count: int) -> int:
        base = max(0, self.config.int("memory_summary.retry_backoff_seconds", 60))
        if base <= 0:
            return 0
        exponent = max(0, min(8, int(retry_count or 1) - 1))
        cooldown = self._summary_transient_cooldown_seconds()
        return min(base * (2**exponent), cooldown) if cooldown > 0 else base * (2**exponent)

    @staticmethod
    def _elapsed_seconds_since(timestamp_iso: str) -> float | None:
        raw = str(timestamp_iso or "").strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
        return (datetime.now(timezone.utc) - dt).total_seconds()

    def _group_coalesce_defer_seconds(
        self,
        window: dict[str, Any],
        *,
        scope: str,
        force: bool,
        allow_aged_backlog: bool = False,
    ) -> float:
        """Return >0 seconds to coalesce an active group burst before summarizing.

        When a high-activity group reaches ``trigger_event_count`` but has not
        yet filled ``max_events_per_summary`` and messages are still actively
        arriving (last message newer than ``group_coalesce_quiet_seconds``),
        deferring briefly lets incoming turns merge into one richer batch
        without dropping a single message.
        """
        if force or allow_aged_backlog or scope != "group":
            return 0.0
        quiet_seconds = max(
            0, self.config.int("memory_summary.group_coalesce_quiet_seconds", 180)
        )
        if quiet_seconds <= 0:
            return 0.0
        total = int(window.get("total") or 0)
        min_events = self.config.int("memory_summary.min_events", 20)
        trigger_count = max(min_events, self.config.int("memory_summary.trigger_event_count", 20))
        max_events = max(1, self.config.int("memory_summary.max_events_per_summary", 40))
        if total < trigger_count or total >= max_events:
            return 0.0
        first_ts = str(window.get("first_occurred_at") or "")
        trigger_minutes = self.config.int("memory_summary.trigger_interval_minutes", 60)
        if trigger_minutes > 0 and self.summarizer.interval_elapsed(first_ts, trigger_minutes):
            return 0.0
        last_ts = str(window.get("last_occurred_at") or "")
        if not last_ts:
            rows = window.get("rows")
            if isinstance(rows, list) and rows and isinstance(rows[-1], dict):
                last_ts = str(rows[-1].get("occurred_at") or rows[-1].get("created_at") or "")
        since_last = self._elapsed_seconds_since(last_ts)
        if since_last is None or since_last < 0.0 or since_last >= quiet_seconds:
            return 0.0
        max_wait = max(
            quiet_seconds,
            self.config.int("memory_summary.group_coalesce_max_wait_seconds", 600),
        )
        since_first = self._elapsed_seconds_since(first_ts)
        if since_first is not None and since_first >= max_wait:
            return 0.0
        remaining_quiet = max(1.0, float(quiet_seconds) - since_last)
        if since_first is not None and since_first >= 0.0:
            remaining_cap = max(1.0, float(max_wait) - since_first)
            return min(remaining_quiet, remaining_cap)
        return remaining_quiet

    def _cancel_group_coalesce_timer(self, session_id: str) -> None:
        timers = getattr(self, "_summary_coalesce_timers", None)
        if not isinstance(timers, dict):
            return
        task = timers.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_group_coalesce_flush(self, ctx: SessionContext, *, delay_seconds: float) -> None:
        if self._closing or self._closed or delay_seconds <= 0.0:
            return
        snapshot = self._snapshot_context(ctx)
        session_id = snapshot.session_id
        if not session_id:
            return
        timers = getattr(self, "_summary_coalesce_timers", None)
        if not isinstance(timers, dict):
            timers = {}
            self._summary_coalesce_timers = timers
        prev = timers.pop(session_id, None)
        if prev is not None and not prev.done():
            prev.cancel()

        async def _flush_after_quiet() -> None:
            current = asyncio.current_task()
            try:
                await asyncio.sleep(max(0.05, float(delay_seconds)))
                if not self._closing and not self._closed:
                    self._schedule_session_summary(snapshot, reason="group_coalesce_quiet_flush")
            except asyncio.CancelledError:
                raise
            finally:
                if timers.get(session_id) is current:
                    timers.pop(session_id, None)

        task = self._spawn_background(
            _flush_after_quiet(),
            label=f"summary:group_coalesce:{session_id}",
            defer_during_grace=True,
        )
        if task is not None:
            timers[session_id] = task

    def _summary_window_ready(
        self,
        window: dict[str, Any],
        *,
        force: bool,
        allow_aged_backlog: bool = False,
        scope: str = "",
    ) -> bool:
        total = int(window.get("total") or 0)
        # Old automatic work may relax the event threshold, but must keep
        # ordinary budgets, concurrency, cooldowns and quarantine boundaries.
        if allow_aged_backlog and total >= 2 and self.summarizer.interval_elapsed(
            str(window.get("first_occurred_at") or ""), 2 * 24 * 60,
        ):
            return True
        min_events = self.config.int("memory_summary.min_events", 20)
        if total < (1 if force else min_events):
            return False
        if force:
            return True
        trigger_count = self.config.int("memory_summary.trigger_event_count", 20)
        if total >= max(min_events, trigger_count):
            if self._group_coalesce_defer_seconds(
                window,
                scope=scope,
                force=force,
                allow_aged_backlog=allow_aged_backlog,
            ) > 0.0:
                return False
            return True
        return self.summarizer.interval_elapsed(
            str(window.get("first_occurred_at") or ""),
            self.config.int("memory_summary.trigger_interval_minutes", 60),
        )

    async def _summary_window_after_failure(
        self,
        ctx: SessionContext,
        failure: dict[str, Any],
    ) -> dict[str, Any]:
        """Return fresh work after a failed batch without discarding that batch."""
        return await self.store.unsummarized_timeline_window(
            session_id=ctx.session_id,
            scope=ctx.scope,
            limit=self.config.int("memory_summary.max_events_per_summary", 40),
            after_timeline_id=clean_text(failure.get("end_timeline_id"), 160),
            bot_id=ctx.bot_id,
        )

    async def _acquire_summary_call_slot(self, *, force: bool) -> bool:
        """Cap concurrent summary provider calls across sessions (#10).

        Background rounds wait up to ``call_queue_timeout_seconds`` for a
        global slot and skip the round on timeout (the worker is re-triggered
        by new messages); ``force=True`` manual runs bypass the queue.
        """
        if force:
            return True
        timeout = max(0, self.config.int("memory_summary.call_queue_timeout_seconds", 20))
        if timeout <= 0:
            await self._summary_call_semaphore.acquire()
            return True
        try:
            await asyncio.wait_for(self._summary_call_semaphore.acquire(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    @staticmethod
    def _warn_summary_batch_quarantined(
        ctx: SessionContext,
        batch_id: str,
        *,
        event_count: Any,
        reason: Any,
        calls: Any,
    ) -> None:
        """Report every summary freeze with the same fields.

        A batch can exhaust its quarantine counter during the retry loop or
        after the final response is validated. Both paths use the same log fields.
        """
        logger.warning(
            "[MemoryCompanion] 阶段总结批次已隔离，本批原始事件冻结等待复核释放: "
            "session=%s batch=%s event_count=%s reason=%s calls=%s",
            ctx.session_id,
            batch_id,
            int(event_count or 0),
            clean_text(reason, 300),
            int(calls or 0),
        )

    async def maybe_summarize_session(
        self,
        ctx: SessionContext,
        *,
        force: bool = False,
        recovery_batch_id: str = "",
        recover_unassigned: bool = False,
        allow_aged_backlog: bool = False,
    ) -> str:
        if not self._summary_admission.allows(recovery_batch_id, force=force):
            return ""
        if not force and not self.config.bool("memory_summary.enabled", True):
            return ""
        if not ctx.session_id:
            return ""

        lock = self._summary_locks.setdefault(ctx.session_id, asyncio.Lock())
        self._summary_lock_ts[ctx.session_id] = time.monotonic()
        self._cleanup_stale_summary_locks()
        if lock.locked():
            logger.debug(
                "[MemoryCompanion] 阶段性总结等待同会话现有任务: session=%s force=%s",
                ctx.session_id,
                force,
            )
        async with lock:
            if not self._summary_admission.allows(recovery_batch_id, force=force):
                return ""
            max_calls = max(1, self.config.int("memory_summary.max_retries", 5))
            configured_hourly_limit = self.config.int("memory_summary.max_calls_per_session_hour", 24)
            hourly_limit = 0 if configured_hourly_limit == 0 else max(1, configured_hourly_limit)
            if hourly_limit == 0:
                await self.store.release_summary_budget_deferrals()
            if not force and (
                self._summary_call_semaphore.locked()
                or not await self.store.summary_budget_available(ctx.session_id, hourly_limit)
            ):
                return ""
            recovery_id = clean_text(recovery_batch_id, 160)
            old_batch = None
            if recovery_id:
                # Recovery is deliberately exact and side-effect free with
                # respect to queue construction: it may consume only the
                # named, still-due batch selected by the dispatcher.
                batch = await self.store.get_due_summary_batch(
                    recovery_id,
                    session_id=ctx.session_id,
                    scope=ctx.scope,
                )
                if batch is None:
                    return ""
            else:
                legacy_failure = await self.store.get_summary_failure(ctx.session_id)
                if legacy_failure:
                    await self.store.migrate_summary_failure(
                        ctx.session_id, max_calls,
                        cooldown=self._summary_failure_cooldown_seconds(
                            transient=self._summary_failure_is_transient(legacy_failure.get("last_error")),
                        ),
                    )
                if not recover_unassigned:
                    old_batch = await self.store.next_summary_batch(ctx.session_id, force=force)
                batch = old_batch if force or self._summary_prefer_old.get(ctx.session_id, False) else None
                window = await self.store.unsummarized_timeline_window(
                    session_id=ctx.session_id, scope=ctx.scope,
                    limit=self.config.int("memory_summary.max_events_per_summary", 40),
                    exclude_assigned=True,
                    # The dispatcher checked an unfiltered recovery window. Read it again
                    # under the session lock, including any legacy scheduler events.
                    bot_id="" if recover_unassigned else ctx.bot_id,
                )
                # Alternate old batches and fresh windows when both are ready.
                window_ready = (
                    batch is None
                    and self._summary_window_ready(
                        window,
                        force=force,
                        allow_aged_backlog=allow_aged_backlog,
                        scope=ctx.scope,
                    )
                )
                if batch is None and not window_ready and not recover_unassigned:
                    defer_seconds = self._group_coalesce_defer_seconds(
                        window,
                        scope=ctx.scope,
                        force=force,
                        allow_aged_backlog=allow_aged_backlog,
                    )
                    if defer_seconds > 0.0:
                        self._schedule_group_coalesce_flush(ctx, delay_seconds=defer_seconds)
                if window_ready:
                    self._cancel_group_coalesce_timer(ctx.session_id)
                    window_rows = list(window.get("rows") or [])
                    if recover_unassigned:
                        confirmed, _ = self._summary_context_from_sources(
                            ctx.session_id, ctx.scope, {}, window_rows
                        )
                        if confirmed != ctx:
                            return ""
                    rows = self.summarizer.rows_for_prompt(window_rows)
                    if not rows:
                        return ""
                    batch_metadata = {
                        **self._cross_window_event_metadata(ctx),
                        "persona_id": clean_text(ctx.persona_id, 96),
                        "bot_id": clean_text(ctx.bot_id, 120),
                        "user_id": clean_text(ctx.user_id, 120),
                        "group_id": clean_text(ctx.group_id, 120),
                        "user_name": clean_text(ctx.user_name, 80),
                        "group_name": clean_text(ctx.group_name, 80),
                    }
                    batch_id = await self.store.create_summary_batch(
                        ctx.session_id,
                        ctx.scope,
                        rows,
                        metadata=batch_metadata,
                    )
                    batch = await self.store.get_summary_batch(batch_id)
                if batch is None:
                    batch = old_batch
            if batch is None:
                return ""
            batch_id = batch["id"]
            self._summary_prefer_old[ctx.session_id] = not bool(recovery_id or batch is old_batch)
            expected_session_revision = await self.store.get_session_revision(ctx.session_id)
            rows = await self.store.summary_batch_rows(batch_id)
            total = len(rows)
            if not rows:
                await self.store.finish_already_summarized_batch(batch_id)
                return ""
            summary_ctx, prompt_rows = await self._resolve_summary_speaker_context(ctx, rows)
            lease_token = secrets.token_urlsafe(24)
            leased_for_prescreen = False
            if (
                not force
                and total >= 2
                and self.config.bool("memory_summary.worthiness_gate_enabled", True)
            ):
                worthiness = assess_summary_batch_worthiness(rows)
                if worthiness.tier in {"skip_chatter", "borderline"}:
                    leased_for_prescreen = await self.store.acquire_summary_batch_lease(
                        batch_id,
                        lease_token=lease_token,
                        lease_seconds=60,
                        expected_session_revision=expected_session_revision,
                    )
                    if not leased_for_prescreen:
                        return ""
                    short_circuit_reason = ""
                    if worthiness.tier == "skip_chatter":
                        short_circuit_reason = f"lexical_gate:{worthiness.reason}"
                    else:
                        gate = self.__dict__.get("_summary_worthiness_gate_inst")
                        if not isinstance(gate, SummaryWorthinessGate):
                            gate = SummaryWorthinessGate()
                            self._summary_worthiness_gate_inst = gate
                        gate_verdict = await gate.judge_summary_batch_worthy(
                            context=getattr(self, "context", None),
                            config=self.config,
                            rows=rows,
                            session_label=ctx.label,
                            timeout_seconds=self._write_gate_async_timeout_seconds(),
                        )
                        if not gate_verdict.allow:
                            short_circuit_reason = f"{gate_verdict.source}:{gate_verdict.reason}"
                    if short_circuit_reason:
                        try:
                            await self.store.finish_summary_batch(
                                batch_id,
                                [str(row["id"]) for row in rows],
                                no_memory=True,
                                reason=short_circuit_reason,
                                lease_token=lease_token,
                                expected_session_revision=expected_session_revision,
                            )
                        except SummarySessionRevisionMismatchError as exc:
                            logger.info(
                                "[MemoryCompanion] 会话检查点已回滚，放弃过期预筛无记忆批次提交: session=%s batch=%s expected_rev=%s current_rev=%s",
                                ctx.session_id,
                                batch_id,
                                exc.expected_revision,
                                exc.current_revision,
                            )
                            return ""
                        except RuntimeError as exc:
                            logger.info(
                                "[MemoryCompanion] 摘要预筛结算前租约所有权已变更，放弃覆盖: session=%s batch=%s error=%s",
                                ctx.session_id,
                                batch_id,
                                exc,
                            )
                            return ""
                        logger.info(
                            "[MemoryCompanion] 摘要价值预筛短路无记忆批次: session=%s batch=%s reason=%s",
                            ctx.session_id,
                            batch_id,
                            short_circuit_reason,
                        )
                        return ""
            summary_attempts = await self._summary_provider_attempts(ctx)
            if not summary_attempts:
                if leased_for_prescreen:
                    await self.store.release_summary_batch_lease(batch_id, lease_token=lease_token)
                return ""
            slot_held = await self._acquire_summary_call_slot(force=force)
            if not slot_held:
                if leased_for_prescreen:
                    await self.store.release_summary_batch_lease(batch_id, lease_token=lease_token)
                return ""
            payload = None
            content = ""
            used_summary = {}
            previous_response = ""
            feedback = batch["last_error"][7:] if batch["last_error"].startswith("repair:") else ""
            repair = bool(feedback)
            attempt_index = 0
            # Manual runs get a bounded new round, without resetting automatic counters.
            round_calls = 0
            total_attempts = 0
            configured_max_attempts = self.config.int("memory_summary.max_total_attempts_per_run", 0)
            max_total_attempts = (
                max(1, configured_max_attempts)
                if configured_max_attempts > 0
                else max(4, max_calls + 2)
            )
            provider_timeout_seconds = max(
                5, self.config.int("memory_summary.provider_timeout_seconds", 300)
            )
            configured_total_budget = self.config.float(
                "memory_summary.run_total_budget_seconds", 0.0
            )
            total_budget_seconds = (
                max(0.05, float(configured_total_budget))
                if configured_total_budget > 0
                else min(180.0, max(30.0, float(provider_timeout_seconds) * 2.0))
            )
            run_deadline = time.monotonic() + total_budget_seconds
            provider_failed = False
            style_repair_attempted = False
            narrative_repair_attempted = False
            transient_failures = self._parse_transient_retry_count(batch.get("retry_reason"))
            best_valid_payload: dict[str, Any] | None = None
            best_valid_attempt: dict[str, Any] = {}
            owner_bot_id = self._bot_subject_id(ctx)
            batch_meta = batch.get("metadata") if isinstance(batch, dict) else None
            if isinstance(batch_meta, str):
                batch_meta = json_loads(batch_meta, {})
            effective_persona_id = normalize_persona_id(
                ctx.persona_id
                or (batch_meta.get("persona_id") if isinstance(batch_meta, dict) else "")
            )
            if effective_persona_id and not clean_text(ctx.persona_id, 96):
                ctx = replace(ctx, persona_id=effective_persona_id)
            active_open_loops: list[dict[str, Any]] = []
            if ctx.scope == "private":
                try:
                    active_open_loops = await self.store.list_active_open_loops(
                        session_id=ctx.session_id,
                        owner_bot_id=owner_bot_id,
                        scope=ctx.scope,
                        persona_id=effective_persona_id,
                        limit=8,
                    )
                except Exception:
                    active_open_loops = []
            speaker_ids = list(
                dict.fromkeys(
                    [
                        *[
                            clean_text(row.get("subject_id"), 120)
                            for row in rows
                            if clean_text(row.get("event_type"), 40).lower() == "user_message"
                            and clean_text(row.get("subject_id"), 120)
                            and clean_text(row.get("subject_id"), 120).lower() != "self"
                        ],
                        *(
                            [clean_text(ctx.user_id, 120)]
                            if ctx.scope == "private" and clean_text(ctx.user_id, 120)
                            else []
                        ),
                    ]
                )
            )
            active_assertions: list[dict[str, Any]] = []
            if speaker_ids and self.config.bool("memory_assertions.enabled", True):
                try:
                    active_assertions = await self.store.list_active_assertions_for_summary(
                        platform=ctx.platform,
                        scope=ctx.scope,
                        group_id=ctx.group_id,
                        visibility="group_public" if ctx.scope == "group" else "private_pair",
                        owner_bot_id=owner_bot_id,
                        persona_id=effective_persona_id,
                        subject_ids=speaker_ids,
                        limit=15,
                    )
                except Exception:
                    active_assertions = []
            try:
                while (
                    attempt_index < len(summary_attempts)
                    and round_calls < max_calls
                    and total_attempts < max_total_attempts
                ):
                    remaining_budget = run_deadline - time.monotonic()
                    if remaining_budget <= 0.0:
                        if best_valid_payload is not None:
                            payload = best_valid_payload
                            used_summary = best_valid_attempt
                            content = self.summarizer.compose_memory_content(payload)
                            break
                        transient_failures += 1
                        transient_delay = self._summary_transient_backoff_seconds(transient_failures)
                        await self.store.defer_summary_batch(
                            batch_id,
                            f"summary_run_budget_exhausted:{total_budget_seconds:.1f}s",
                            delay=transient_delay,
                            only_if_due=force,
                            lease_token=lease_token if not force else "",
                            preserve_lease=False,
                            retry_reason=f"{self.store.TRANSIENT_RETRY_REASON}:{transient_failures}",
                            refund_automatic_call=False,
                        )
                        return ""
                    attempt = summary_attempts[attempt_index]
                    await self._validate_summary_trial(batch, summary_attempts)
                    if not await self.store.reserve_summary_call(
                        batch_id, max_calls=max_calls, hourly_limit=hourly_limit,
                        repair=repair, force=force,
                        lease_seconds=max(240, provider_timeout_seconds + 60),
                        lease_token=lease_token,
                        preserve_lease=bool(
                            not force
                            and (payload or best_valid_payload)
                            and self.summarizer.compose_memory_content(payload or best_valid_payload or {})
                        ),
                        expected_session_revision=expected_session_revision,
                    ):
                        current_session_revision = await self.store.get_session_revision(ctx.session_id)
                        if current_session_revision != expected_session_revision:
                            logger.info(
                                "[MemoryCompanion] 会话检查点已回滚，取消过期的阶段总结预留: session=%s batch=%s expected_rev=%s current_rev=%s",
                                ctx.session_id,
                                batch_id,
                                expected_session_revision,
                                current_session_revision,
                            )
                            return ""
                        if best_valid_payload is not None:
                            payload = best_valid_payload
                            used_summary = best_valid_attempt
                            content = self.summarizer.compose_memory_content(payload)
                        break
                    round_calls += 1
                    total_attempts += 1
                    # Keep the last provider body while a repair attempt is in
                    # flight. If the follow-up provider fails, the original
                    # body can still be retained as a reviewable candidate.
                    provider_failed = False
                    try:
                        call_timeout = max(0.05, run_deadline - time.monotonic())
                        payload = await asyncio.wait_for(
                            self.summarizer.summarize_with_provider(
                                attempt["provider"], rows=prompt_rows, session_label=summary_ctx.label,
                                provider_id=attempt["provider_id"] or attempt["source"],
                                provider_source=clean_text(attempt.get("source"), 40),
                                usage_recorder=self._record_token_usage,
                                usage_task="memory_summary_repair" if repair else "memory_summary",
                                repair_feedback=feedback, previous_response=previous_response,
                                active_open_loops=active_open_loops,
                                active_assertions=active_assertions,
                            ),
                            timeout=call_timeout,
                        )
                        errors = self.summarizer.validation_errors(payload or {})
                        content = self.summarizer.compose_memory_content(payload or {})
                        used_summary = attempt
                        if not errors:
                            quality_now = self.summarizer.summary_quality(payload or {})
                            best_was_normal = (
                                best_valid_payload is not None
                                and self.summarizer.summary_quality(best_valid_payload) == "normal"
                            )
                            if best_valid_payload is not None and (
                                not content or (best_was_normal and quality_now != "normal")
                            ):
                                payload = best_valid_payload
                                used_summary = best_valid_attempt
                                content = self.summarizer.compose_memory_content(payload)
                                break
                            if content and quality_now != "no_memory":
                                transcript_excerpt = self._build_summary_transcript_excerpt(
                                    prompt_rows
                                )
                                narrative_decision = await self._write_gates().judge_summary_narrative_frame(
                                    context=getattr(self, "context", None),
                                    engine=self._write_gate_engine(),
                                    summary=content,
                                    transcript_excerpt=transcript_excerpt,
                                    canonical_summary=clean_text(
                                        (payload or {}).get("canonical_summary"), 600
                                    ),
                                    summary_epistemic_stance=clean_text(
                                        (payload or {}).get("_summary_raw_epistemic_stance")
                                        or (payload or {}).get("summary_epistemic_stance"),
                                        40,
                                    ),
                                    timeout_seconds=self._write_gate_async_timeout_seconds(),
                                )
                                if isinstance(payload, dict):
                                    payload["_narrative_frame_guard"] = narrative_decision.to_dict()
                                if (
                                    narrative_decision.needs_repair
                                    and not narrative_repair_attempted
                                    and round_calls < max_calls
                                ):
                                    best_valid_payload = payload
                                    best_valid_attempt = attempt
                                    narrative_repair_attempted = True
                                    repair = True
                                    feedback = (
                                        "请完全站在亲身经历这段对话的陪伴者第一人称（“我”）视角，"
                                        "严格依据原始消息重写 summary、canonical_summary、key_facts 与 self_experience："
                                        "像翻阅亲历的生活回忆一样温暖、如实地记下彼此聊过的话、做过的事与真实心意，"
                                        "仅保留对话原文中真实发生的生活内容，并将日常陪伴相处的 summary_epistemic_stance 设为 direct_fact。"
                                    )
                                    previous_response = json_dumps(payload or {})
                                    continue
                            style_repair = (
                                self.summarizer.repairable_style_warnings(payload or {})
                                if self.config.bool("memory_summary.enable_style_repair", False)
                                else []
                            )
                            if (
                                style_repair
                                and not style_repair_attempted
                                and round_calls < max_calls
                                and content
                                and quality_now == "normal"
                            ):
                                best_valid_payload = payload
                                best_valid_attempt = attempt
                                style_repair_attempted = True
                                repair = True
                                feedback = "; ".join(style_repair)
                                previous_response = json_dumps(payload or {})
                                continue
                            break
                        if best_valid_payload is not None:
                            # A lightweight style repair returned validation errors;
                            # keep the already-valid first payload instead of demoting.
                            payload = best_valid_payload
                            used_summary = best_valid_attempt
                            content = self.summarizer.compose_memory_content(payload)
                            break
                        feedback = "; ".join(errors)
                        previous_response = json_dumps(payload or {})
                    except SummaryFormatError as exc:
                        if best_valid_payload is not None:
                            payload = best_valid_payload
                            used_summary = best_valid_attempt
                            content = self.summarizer.compose_memory_content(payload)
                            break
                        provider_failed = True
                        feedback = self._describe_exception(exc)
                        previous_response = exc.response
                    except Exception as exc:
                        # A failed request has no model output to repair.
                        if await self.store.get_session_revision(ctx.session_id) != expected_session_revision:
                            break
                        request_error = self._describe_exception(exc)
                        has_usable_body = bool(payload and self.summarizer.compose_memory_content(payload))
                        if self._summary_exception_is_transient(exc, request_error):
                            can_continue_with_fallback = (
                                best_valid_payload is None
                                and attempt_index + 1 < len(summary_attempts)
                                and total_attempts < max_total_attempts
                                and time.monotonic() < run_deadline
                            )
                            transient_delay = 0
                            retry_reason = ""
                            if not can_continue_with_fallback:
                                transient_failures += 1
                                transient_delay = self._summary_transient_backoff_seconds(transient_failures)
                                retry_reason = f"{self.store.TRANSIENT_RETRY_REASON}:{transient_failures}"
                            if not await self.store.defer_summary_batch(
                                batch_id, request_error,
                                delay=transient_delay,
                                only_if_due=force,
                                lease_token=lease_token if not force else "",
                                preserve_lease=has_usable_body or can_continue_with_fallback,
                                retry_reason=retry_reason,
                                refund_automatic_call=not force,
                            ):
                                return ""
                            if best_valid_payload is not None:
                                payload = best_valid_payload
                                used_summary = best_valid_attempt
                                content = self.summarizer.compose_memory_content(payload)
                                break
                            if can_continue_with_fallback:
                                round_calls = max(0, round_calls - 1)
                                attempt_index += 1
                                continue
                            logger.warning(
                                "[MemoryCompanion] 阶段总结遇瞬时模型/网络故障，未计入隔离次数，"
                                "已按退避冷却延后重试: session=%s batch=%s transient_attempt=%s delay_s=%s reason=%s",
                                ctx.session_id,
                                batch_id,
                                transient_failures,
                                transient_delay,
                                clean_text(request_error, 300),
                            )
                            if has_usable_body:
                                break
                            return ""
                        if best_valid_payload is not None:
                            payload = best_valid_payload
                            used_summary = best_valid_attempt
                            content = self.summarizer.compose_memory_content(payload)
                            break
                        current = await self.store.get_summary_batch(batch_id)
                        exhausted = not force and current["automatic_calls"] >= max_calls
                        can_continue_with_fallback = (
                            attempt_index + 1 < len(summary_attempts)
                            and round_calls < max_calls
                            and total_attempts < max_total_attempts
                            and time.monotonic() < run_deadline
                            and not exhausted
                        )
                        await self.store.defer_summary_batch(
                            batch_id, request_error,
                            quarantine=exhausted and not has_usable_body,
                            delay=self._summary_retry_backoff_seconds(current["automatic_calls"]),
                            lease_token=lease_token if not force else "",
                            preserve_lease=has_usable_body or can_continue_with_fallback,
                        )
                        if exhausted and not has_usable_body:
                            self._warn_summary_batch_quarantined(
                                ctx, batch_id,
                                event_count=total,
                                reason=request_error,
                                calls=current["automatic_calls"],
                            )
                            return ""
                        if exhausted:
                            break
                        attempt_index += 1
                        continue
                    if await self.store.get_session_revision(ctx.session_id) != expected_session_revision:
                        break
                    current = await self.store.get_summary_batch(batch_id)
                    exhausted = not force and current["automatic_calls"] >= max_calls
                    if provider_failed:
                        # Only malformed model output reaches this repair path.
                        # Automatic retries must yield until their backoff is due;
                        # keep immediate repairs only for an explicit zero delay or
                        # a bounded manual round.
                        has_usable_body = bool(payload and self.summarizer.compose_memory_content(payload))
                        retry_delay = self._summary_retry_backoff_seconds(current["automatic_calls"])
                        retry_in_round = not (has_usable_body or exhausted) and (force or retry_delay == 0)
                        await self.store.defer_summary_batch(
                            batch_id, "repair:" + feedback,
                            quarantine=False if has_usable_body else exhausted,
                            delay=retry_delay,
                            lease_token=lease_token if not force else "",
                            preserve_lease=retry_in_round or has_usable_body,
                        )
                        if not retry_in_round:
                            break
                        repair = True
                        continue
                    # A citation problem is not a reason to freeze the window.
                    # Quarantining here kept owning the events forever, so the
                    # conversation never became memory and its timeline rows
                    # never became eligible for cleanup either.  Retry until the
                    # call budget is spent, then keep the body as a candidate.
                    provider_failed = False
                    has_usable_body = bool(payload and self.summarizer.compose_memory_content(payload))
                    retry_in_round = (
                        not exhausted
                        and round_calls < max_calls
                        and total_attempts < max_total_attempts
                        and time.monotonic() < run_deadline
                    )
                    await self.store.defer_summary_batch(
                        batch_id,
                        "repair:" + feedback,
                        quarantine=exhausted and not has_usable_body,
                        delay=0 if retry_in_round else self._summary_retry_backoff_seconds(current["automatic_calls"]),
                        lease_token=lease_token if not force else "",
                        preserve_lease=(not exhausted and retry_in_round) or has_usable_body,
                    )
                    if exhausted:
                        break
                    # Reuse the remaining batch budget with actionable feedback.
                    repair = True
            finally:
                if not force:
                    self._summary_call_semaphore.release()
            current_session_revision = await self.store.get_session_revision(ctx.session_id)
            if current_session_revision != expected_session_revision:
                await self.store.abort_stale_summary_batch(
                    batch_id,
                    expected_session_revision=expected_session_revision,
                    lease_token=lease_token if not force else "",
                )
                logger.info(
                    "[MemoryCompanion] 会话检查点已回滚，放弃过期阶段总结草稿: session=%s batch=%s expected_rev=%s current_rev=%s",
                    ctx.session_id,
                    batch_id,
                    expected_session_revision,
                    current_session_revision,
                )
                return ""
            if isinstance(payload, dict):
                guard_info = payload.get("_narrative_frame_guard")
                if isinstance(guard_info, dict) and guard_info.get("needs_repair"):
                    meta_warn = (
                        "视角门控检测到摘要偏离亲历者第一人称生活回忆视角，已降级为待复核候选以防影响长期记忆"
                    )
                    q_warnings = list(payload.get("_quality_warnings") or [])
                    if meta_warn not in q_warnings:
                        q_warnings.append(meta_warn)
                    payload["_quality_warnings"] = q_warnings
                    v_warnings = list(payload.get("_validation_warnings") or [])
                    if meta_warn not in v_warnings:
                        v_warnings.append(meta_warn)
                    payload["_validation_warnings"] = v_warnings
            if not payload or self.summarizer.validation_errors(payload):
                current = await self.store.get_summary_batch(batch_id)
                state = str((current or {}).get("state") or "")
                if state == "quarantined":
                    self._warn_summary_batch_quarantined(
                        ctx, batch_id,
                        event_count=total,
                        reason=feedback or str((current or {}).get("last_error") or ""),
                        calls=(current or {}).get("automatic_calls"),
                    )
                    return ""
                if self.summarizer.compose_memory_content(payload or {}):
                    # The model did return a body, so the conversation is worth
                    # keeping even when its citations do not hold up.
                    logger.warning(
                        "[MemoryCompanion] 阶段总结校验未通过，转为待复核候选保留本批内容: session=%s batch=%s error=%s",
                        ctx.session_id, batch_id, feedback,
                    )
                    return await self._store_summary_evidence_candidate(
                        summary_ctx,
                        batch_id,
                        prompt_rows,
                        payload,
                        feedback,
                        mark_timeline_summarized=(
                            not force
                            and int((current or {}).get("automatic_calls") or 0) >= max_calls
                        ),
                        lease_token=lease_token if not force else "",
                        expected_session_revision=expected_session_revision,
                    )
                spent = not force and int((current or {}).get("automatic_calls") or 0) >= max_calls
                if spent:
                    # Nothing usable came back and this batch is out of attempts,
                    # so freeze it instead of consuming events of unproven value.
                    logger.warning(
                        "[MemoryCompanion] 阶段总结无可用正文，批次隔离等待复核: session=%s batch=%s error=%s",
                        ctx.session_id, batch_id, feedback,
                    )
                    await self.store.defer_summary_batch(
                        batch_id, "repair:" + feedback, quarantine=True, delay=0,
                        lease_token=lease_token if not force else "",
                    )
                    return ""
                logger.warning(
                    "[MemoryCompanion] 阶段总结批次保留等待后续触发: session=%s batch=%s",
                    ctx.session_id, batch_id,
                )
                return ""


            consumed_ids = {
                clean_text(item, 160)
                for item in ((payload or {}).get("_consumed_event_ids") or [])
                if clean_text(item, 160)
            }
            if consumed_ids:
                rows = [row for row in rows if clean_text(row.get("id"), 160) in consumed_ids]
                prompt_rows = [row for row in prompt_rows if clean_text(row.get("id"), 160) in consumed_ids]
            if not rows:
                logger.warning("[MemoryCompanion] 阶段性总结没有可确认的已消费事件，拒绝标记时间线: session=%s", ctx.session_id)
                return ""

            if self.summarizer.summary_quality(payload) == "no_memory":
                try:
                    await self.store.finish_summary_batch(
                        batch_id, [str(row["id"]) for row in rows], no_memory=True,
                        reason=payload.get("no_memory_reason", ""),
                        lease_token=lease_token if not force else "",
                        expected_session_revision=expected_session_revision,
                    )
                except SummarySessionRevisionMismatchError as exc:
                    logger.info(
                        "[MemoryCompanion] 会话检查点已回滚，放弃过期无记忆批次提交: session=%s batch=%s expected_rev=%s current_rev=%s",
                        ctx.session_id,
                        batch_id,
                        exc.expected_revision,
                        exc.current_revision,
                    )
                    return ""
                logger.info("[MemoryCompanion] 批次已处理，无新增记忆，原文保留: batch=%s", batch_id)
                return ""

            visibility = "group_public" if ctx.scope == "group" else "private_pair"
            start_at = clean_text(rows[0].get("occurred_at") if rows else "", 80)
            end_at = clean_text(rows[-1].get("occurred_at") if rows else "", 80)
            start_at_local = self._local_time_label(start_at)
            end_at_local = self._local_time_label(end_at)
            evidence = "\n".join(
                clean_text(row.get("content"), 220)
                for row in rows[: self.config.int("memory_summary.evidence_events", 12)]
                if clean_text(row.get("content"), 220)
            )
            summary_quality = self.summarizer.summary_quality(payload or {})
            evidence_gate_passed = summary_quality == "normal"
            candidate_valid_days = max(1, self.config.int("memory_summary.candidate_valid_days", 30))
            candidate_valid_to = (
                (datetime.now(timezone.utc) + timedelta(days=candidate_valid_days)).isoformat(timespec="seconds")
                if not evidence_gate_passed
                else ""
            )
            summary_sensitivity = escalate_memory_sensitivity(
                (payload or {}).get("sensitivity"),
                f"{content}\n{evidence}",
                scope=ctx.scope,
                portrait_allow_owner_sensitivity_override=self._portrait_owner_sensitivity_override(
                    ctx.scope
                ),
            )
            batch_image_refs = self._collect_batch_image_refs(rows, payload)
            record = MemoryRecord(
                id=self.stable_id("summary_batch", batch_id),
                memory_type="conversation_summary",
                subject=self._bot_entity(summary_ctx) if summary_ctx.scope == "group" else EntityRef(kind="user", id=summary_ctx.user_id, name=summary_ctx.user_name, role="conversation_partner"),
                object=EntityRef(kind="group", id=summary_ctx.group_id, name=summary_ctx.group_name, role="group") if summary_ctx.scope == "group" else self._bot_entity(summary_ctx),
                scope=ctx.scope,
                session_id=ctx.session_id,
                platform=ctx.platform,
                group_id=ctx.group_id,
                visibility=visibility,
                sayability="direct",
                reality_level="llm_summary",
                lifecycle="stable_memory" if evidence_gate_passed else "short_term_candidate",
                content=content,
                evidence=evidence,
                confidence=0.72 if evidence_gate_passed else 0.42,
                importance=float((payload or {}).get("importance", 0.68) or 0.68),
                subject_person_id=ctx.subject_person_id,
                identity_assurance=ctx.identity_assurance,
                review_status="auto" if evidence_gate_passed else "pending",
                tags=[
                    "summary",
                    "long_term" if evidence_gate_passed else "evidence_candidate",
                    ctx.scope,
                ] + [clean_text(topic, 80) for topic in (payload or {}).get("topics", [])[:5]],
                owner_bot_id=self._bot_subject_id(ctx),
                valid_to=candidate_valid_to,
                occurred_at=end_at or start_at,
                durability="normal" if evidence_gate_passed else "short",
                sensitivity=summary_sensitivity,
                metadata={
                    "summary_batch_id": batch_id,
                    "summary_refs": payload.get("summary_refs", []),
                    **({"image_refs": batch_image_refs} if batch_image_refs else {}),
                    **aggregate_source_surface(rows, **self._source_surface_rules()),
                    "summary_event_count": len(rows),
                    "unsummarized_total": total,
                    "start_at": start_at,
                    "end_at": end_at,
                    "start_at_local": start_at_local,
                    "end_at_local": end_at_local,
                    "timezone": timezone_name(),
                    "summarizer": "companion_memory_schema_v1",
                    "summary_schema_version": "companion_memory_v1",
                    "owner_bot_id": self._bot_subject_id(ctx),
                    "persona_id": clean_text(ctx.persona_id, 96),
                    "summary_quality": summary_quality,
                    "evidence_gate_passed": evidence_gate_passed,
                    "raw_timeline_preserved": not evidence_gate_passed,
                    "quality_warnings": list((payload or {}).get("_quality_warnings") or []),
                    "style_warnings": self.summarizer.style_warnings(payload or {}),
                    "canonical_summary": clean_text((payload or {}).get("canonical_summary"), 2000),
                    "persona_summary": clean_text((payload or {}).get("persona_summary") or (payload or {}).get("summary"), 2000),
                    "topics": (payload or {}).get("topics", []),
                    "key_facts": (payload or {}).get("key_facts", []),
                    "key_facts_with_refs": (payload or {}).get("key_facts_with_refs", []),
                    "associations": (payload or {}).get("associations", []),
                    "routine_check_notes": (payload or {}).get("routine_check_notes", []),
                    "bot_self_fact_count": len((payload or {}).get("bot_self_facts", []) or []),
                    "participants": (payload or {}).get("participants", []),
                    "sentiment": clean_text((payload or {}).get("sentiment"), 20),
                    **self._extract_summary_emotion_metadata(payload),
                    **self._extract_summary_governance_metadata(payload, rows, ctx),
                    "summary_provider_id": clean_text(used_summary.get("provider_id"), 120),
                    "summary_provider_source": clean_text(used_summary.get("source"), 40),
                    "summary_boundary": clean_text(rows[-1].get("id") if rows else "", 160),
                    "source_event_ids": [
                        clean_text(row.get("id"), 160)
                        for row in rows
                        if clean_text(row.get("id"), 160)
                    ],
                    "policy_version": "memory_capture_v1",
                },
            )
            self.importance.calibrate(record, source="conversation_summary")
            _sum_stance = normalize_epistemic_stance(record.metadata.get("summary_epistemic_stance"))
            _is_transient_tool = bool(record.metadata.get("transient_tool_failure"))
            _is_speculative = _sum_stance == "hypothetical"
            if _is_transient_tool or _is_speculative:
                cap_imp = 0.45 if _is_transient_tool else 0.52
                cap_conf = 0.45 if _is_speculative else 0.55
                record.importance = min(float(record.importance or 0.0), cap_imp)
                record.confidence = min(float(record.confidence or 0.0), cap_conf)
                record.durability = "short"
                record.review_status = "pending"
                if not clean_text(record.valid_to, 80):
                    ttl_days = 14 if _is_transient_tool else 30
                    record.valid_to = (
                        datetime.now(timezone.utc) + timedelta(days=ttl_days)
                    ).isoformat(timespec="seconds")
                if _is_transient_tool and "transient_tool_failure" not in record.tags:
                    record.tags.append("transient_tool_failure")
                if _is_speculative and "speculative" not in record.tags:
                    record.tags.append("speculative")
            try:
                memory_id = await self.store.finish_summary_batch(
                    batch_id,
                    [str(row["id"]) for row in rows],
                    record=record,
                    lease_token=lease_token if not force else "",
                    expected_session_revision=expected_session_revision,
                )
            except SummarySessionRevisionMismatchError as exc:
                logger.info(
                    "[MemoryCompanion] 会话检查点已回滚，中止过期阶段性总结落库: session=%s batch=%s expected_rev=%s current_rev=%s",
                    ctx.session_id,
                    batch_id,
                    exc.expected_revision,
                    exc.current_revision,
                )
                return ""
            self._schedule_memory_embedding(memory_id, record)
            if (
                ctx.scope == "private"
                and evidence_gate_passed
                and active_open_loops
                and isinstance((payload or {}).get("resolved_open_loop_ids"), list)
                and (payload or {}).get("resolved_open_loop_ids")
            ):
                allowed_loop_ids = {
                    clean_text(item.get("memory_id"), 120)
                    for item in active_open_loops
                    if isinstance(item, dict) and clean_text(item.get("memory_id"), 120)
                }
                valid_row_ids = {
                    clean_text(row.get("id"), 160)
                    for row in rows
                    if clean_text(row.get("id"), 160)
                }
                checked_resolutions = [
                    item
                    for item in (payload or {}).get("resolved_open_loop_ids") or []
                    if isinstance(item, dict)
                    and clean_text(item.get("memory_id"), 120) in allowed_loop_ids
                    and isinstance(item.get("refs"), list)
                    and item["refs"]
                    and all(clean_text(ref, 160) in valid_row_ids for ref in item["refs"])
                ]
                if checked_resolutions:
                    try:
                        await self.store.resolve_open_loops(
                            checked_resolutions,
                            session_id=ctx.session_id,
                            owner_bot_id=owner_bot_id,
                            persona_id=effective_persona_id,
                            batch_id=batch_id,
                            summary_memory_id=memory_id,
                        )
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 自动闭合未完成事项失败，已跳过: session=%s error=%s",
                            ctx.session_id,
                            self._describe_exception(exc),
                        )
            await self._persist_assertions(
                summary_ctx,
                payload or {},
                memory_id,
                prompt_rows,
                active_assertions=active_assertions,
            )
            await self._persist_summary_interaction_events(summary_ctx, payload or {}, batch_id, rows)
            await self._apply_summary_memory_feedback(summary_ctx, payload or {}, batch_id, rows)
            await self._apply_summary_weight_adjustment(
                summary_ctx,
                payload or {},
                batch_id,
                rows,
                evidence_gate_passed=evidence_gate_passed,
            )
            self._schedule_person_weight_refresh(
                self._collect_summary_person_weight_keys(
                    summary_ctx, record, rows, payload or {}
                )
            )
            await self._record_verified_group_bot_self_facts(summary_ctx, rows, payload or {}, memory_id)
            await self._record_self_experience(summary_ctx, rows, payload or {}, memory_id)
            await self._index_summary_knowledge_graph(summary_ctx, record, payload or {}, memory_id)
            await self._bind_summary_image_assets(
                summary_ctx,
                rows,
                payload or {},
                memory_id,
                fallback_content=content,
            )
            marked = len(rows)
            logger.info(
                "[MemoryCompanion] 已生成阶段性长期记忆: session=%s memory=%s events=%s marked=%s",
                ctx.session_id,
                memory_id,
                len(rows),
                marked,
            )
            return memory_id

    async def _resolve_summary_speaker_context(
        self,
        ctx: SessionContext,
        rows: list[dict[str, Any]],
    ) -> tuple[SessionContext, list[dict[str, Any]]]:
        """Resolve preferred/fallback speaker names for summary prompts and KG indexing.

        - Private chats prefer explicit ``ctx.preferred_address`` or
          ``identities.profile.relation_address`` over raw platform nicknames/IDs,
          and fall back to ``identities.display_name`` when ``sender_name`` is missing.
        - Group chats NEVER inject private ``relation_address``; they only fall back
          to ``identities.display_name`` for rows whose ``sender_name`` is missing,
          a placeholder, or identical to ``subject_id``.
        """
        override_names: dict[str, str] = {}
        fallback_names: dict[str, str] = {}
        platform = clean_text(ctx.platform, 80)
        scope = clean_text(ctx.scope, 24).lower()
        is_private = scope == "private"

        missing_name_ids: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            event_type = clean_text(row.get("event_type"), 40)
            sid = clean_text(row.get("subject_id"), 120)
            if not sid or event_type == "bot_response" or sid.casefold() == "self":
                continue
            raw_meta = row.get("metadata")
            meta = raw_meta if isinstance(raw_meta, dict) else json_loads(raw_meta, {})
            meta = meta if isinstance(meta, dict) else {}
            current_name = clean_text(meta.get("sender_name"), 80)
            if not self.summarizer.is_usable_speaker_name(current_name, subject_id=sid):
                missing_name_ids.add(sid)

        effective_ctx = ctx
        if is_private and clean_text(ctx.user_id, 120):
            uid = clean_text(ctx.user_id, 120)
            preferred = sanitize_display_name(getattr(ctx, "preferred_address", ""), 80)
            if not self.summarizer.is_usable_speaker_name(preferred, subject_id=uid):
                preferred = ""
            if not preferred:
                try:
                    preferred = await self.store.resolve_identity_relation_address(
                        uid, platform=platform
                    )
                except Exception:
                    preferred = ""
            if preferred:
                override_names[uid] = preferred

            ctx_name = sanitize_display_name(ctx.user_name, 80)
            if not self.summarizer.is_usable_speaker_name(ctx_name, subject_id=uid):
                ctx_name = ""
            resolved_display = ctx_name
            if not resolved_display:
                try:
                    resolved_display = await self.store.resolve_identity_display_name(
                        "user", uid, platform=platform
                    )
                except Exception:
                    resolved_display = ""
            if resolved_display:
                fallback_names[uid] = resolved_display

            effective_partner_name = preferred or resolved_display or ctx.user_name
            if effective_partner_name != ctx.user_name:
                effective_ctx = replace(ctx, user_name=effective_partner_name)
            missing_name_ids.discard(uid)

        for sid in sorted(missing_name_ids):
            if sid in fallback_names or sid in override_names:
                continue
            try:
                resolved = await self.store.resolve_identity_display_name(
                    "user", sid, platform=platform
                )
            except Exception:
                resolved = ""
            if resolved:
                fallback_names[sid] = resolved

        resolved_rows = self.summarizer.apply_speaker_names(
            rows,
            override_names=override_names,
            fallback_names=fallback_names,
        )
        return effective_ctx, resolved_rows

    @staticmethod
    def _extract_summary_emotion_metadata(payload: dict[str, Any] | None) -> dict[str, Any]:
        """Persist optional LLM semantic signals/polarity/hurt flags only when validly present."""
        if not isinstance(payload, dict):
            return {}
        extra: dict[str, Any] = {}
        raw_signals = payload.get("signals")
        clean_signals: dict[str, Any] = {}
        if isinstance(raw_signals, dict):
            s_pol = clean_text(raw_signals.get("emotional_polarity"), 24).lower()
            if s_pol == "warm":
                s_pol = "positive"
            elif s_pol == "hurt":
                s_pol = "negative"
            if s_pol in {"positive", "neutral", "negative", "mixed"}:
                clean_signals["emotional_polarity"] = s_pol
            s_hurt = raw_signals.get("unresolved_hurt")
            if isinstance(s_hurt, bool):
                clean_signals["unresolved_hurt"] = s_hurt
            elif isinstance(s_hurt, str):
                cleaned_sh = clean_text(s_hurt, 16).lower()
                if cleaned_sh in {"true", "yes", "1"}:
                    clean_signals["unresolved_hurt"] = True
                elif cleaned_sh in {"false", "no", "0"}:
                    clean_signals["unresolved_hurt"] = False
            s_phase = clean_text(raw_signals.get("relationship_phase"), 40).lower()
            if s_phase in {"neutral", "closeness", "comfort", "conflict", "repair", "boundary", "promise", "sensitive"}:
                clean_signals["relationship_phase"] = s_phase
            if isinstance(raw_signals.get("dimensions"), list):
                valid_dims = {
                    "preference", "relationship", "promise", "open_loop",
                    "creative", "emotional", "self_continuity", "intimacy", "vulnerability",
                }
                dims = list(dict.fromkeys(
                    clean_text(d, 40).lower()
                    for d in raw_signals["dimensions"][:12]
                    if clean_text(d, 40).lower() in valid_dims
                ))[:6]
                clean_signals["dimensions"] = dims
            s_hint = clean_text(raw_signals.get("mention_hint"), 40).lower()
            if s_hint in {"direct", "soft_echo", "tone_only", "avoid_unless_asked"}:
                clean_signals["mention_hint"] = s_hint
        if clean_signals:
            extra["signals"] = clean_signals

        polarity = clean_signals.get("emotional_polarity") or clean_text(payload.get("emotional_polarity"), 24).lower()
        if polarity == "warm":
            polarity = "positive"
        elif polarity == "hurt":
            polarity = "negative"
        if polarity in {"positive", "neutral", "negative", "mixed"}:
            extra["emotional_polarity"] = polarity
        if "unresolved_hurt" in clean_signals:
            extra["unresolved_hurt"] = clean_signals["unresolved_hurt"]
        else:
            raw_hurt = payload.get("unresolved_hurt")
            if isinstance(raw_hurt, bool):
                extra["unresolved_hurt"] = raw_hurt
            elif isinstance(raw_hurt, str):
                cleaned_hurt = clean_text(raw_hurt, 16).lower()
                if cleaned_hurt in {"true", "yes", "1"}:
                    extra["unresolved_hurt"] = True
                elif cleaned_hurt in {"false", "no", "0"}:
                    extra["unresolved_hurt"] = False
        return extra

    @staticmethod
    def _build_summary_transcript_excerpt(
        rows: list[dict[str, Any]] | None,
        *,
        max_chars: int = 1200,
    ) -> str:
        """Render a compact head+tail raw-transcript excerpt for independent narrative-frame gating."""
        lines: list[str] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            body = clean_text(row.get("content"), 180)
            if not body:
                continue
            speaker = clean_text(
                row.get("subject_name") or row.get("subject_id") or row.get("event_type"),
                48,
            )
            lines.append(f"{speaker}: {body}" if speaker else body)
        if not lines:
            return ""
        joined = "\n".join(lines)
        if len(joined) <= max_chars:
            return joined
        head: list[str] = []
        tail: list[str] = []
        used = 5  # "\n...\n"
        left, right = 0, len(lines) - 1
        while left <= right:
            progressed = False
            if left <= right and used + len(lines[left]) + 1 <= max_chars:
                head.append(lines[left])
                used += len(lines[left]) + 1
                left += 1
                progressed = True
            if left <= right and used + len(lines[right]) + 1 <= max_chars:
                tail.append(lines[right])
                used += len(lines[right]) + 1
                right -= 1
                progressed = True
            if not progressed:
                break
        if not head and not tail:
            return joined[:max_chars]
        tail.reverse()
        parts = [*head, "...", *tail] if left <= right else [*head, *tail]
        return "\n".join(parts)[:max_chars]

    @staticmethod
    def _extract_summary_governance_metadata(
        payload: dict[str, Any] | None,
        rows: list[dict[str, Any]] | None,
        ctx: SessionContext,
    ) -> dict[str, Any]:
        """Extract P0-3/P0-5/P1-2 governance metadata (tier, sensitivity, epistemic stance, participant_user_ids)."""
        extra: dict[str, Any] = {}
        if isinstance(payload, dict):
            raw_meta_stance = clean_text(payload.get("_summary_raw_epistemic_stance"), 40)
            summary_stance = normalize_epistemic_stance(payload.get("summary_epistemic_stance"))
            if raw_meta_stance:
                extra["summary_epistemic_stance"] = raw_meta_stance
            elif summary_stance:
                extra["summary_epistemic_stance"] = summary_stance
            guard_info = payload.get("_narrative_frame_guard")
            if isinstance(guard_info, dict) and guard_info.get("source") in {"jev", "self_stance"}:
                frame = clean_text(guard_info.get("frame"), 32)
                if frame:
                    extra["narrative_frame"] = frame
                extra["narrative_frame_guard"] = {
                    "frame": frame,
                    "needs_repair": bool(guard_info.get("needs_repair")),
                    "confidence": guard_info.get("confidence"),
                    "source": clean_text(guard_info.get("source"), 24),
                    "reason": clean_text(guard_info.get("reason"), 80),
                }
            llm_tier = clean_text(payload.get("memory_tier"), 24).lower()
            if llm_tier in {"normal", "important", "imprint"}:
                extra["llm_memory_tier"] = llm_tier
            tier_reason = clean_text(payload.get("tier_reason"), 80)
            if tier_reason and llm_tier == "imprint":
                extra["memory_tier_reason"] = tier_reason
            llm_sens = clean_text(payload.get("sensitivity"), 24).lower()
            if llm_sens in {"internal", "private", "restricted"}:
                extra["llm_sensitivity"] = llm_sens
            if payload.get("transient_tool_failure") is True:
                extra["transient_tool_failure"] = True
            raw_affected_tools = payload.get("affected_tools")
            if isinstance(raw_affected_tools, list):
                cleaned_tools = [
                    clean_text(t, 80)
                    for t in raw_affected_tools
                    if clean_text(t, 80)
                ][:12]
                if cleaned_tools:
                    extra["affected_tools"] = cleaned_tools
            if payload.get("_open_loops_structured") is True:
                extra["open_loops_structured"] = True
                extra["open_loops"] = list(payload.get("open_loops") or [])
            elif isinstance(payload.get("open_loops"), list) and payload.get("open_loops"):
                extra["open_loops"] = list(payload.get("open_loops") or [])
            wa = normalize_weight_adjustment(payload.get("weight_adjustment"))
            if wa["action"] != "none":
                extra["weight_adjustment"] = wa
            elif payload.get("_weight_adjustment_structured") is True:
                extra["weight_adjustment_structured"] = True
            if payload.get("_llm_structured_authoritative") is True:
                extra["llm_structured_authoritative"] = True
            raw_imp = payload.get("importance")
            if payload.get("_llm_importance_explicit") is True or (
                raw_imp is not None and not isinstance(raw_imp, bool)
            ):
                try:
                    extra["llm_importance"] = round(max(0.0, min(1.0, float(raw_imp))), 3)
                except (TypeError, ValueError):
                    pass
        participant_ids: list[str] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if clean_text(row.get("event_type"), 40).lower() != "user_message":
                continue
            sid = clean_text(row.get("subject_id"), 120)
            if sid and sid != "self" and sid not in participant_ids:
                participant_ids.append(sid)
        if not participant_ids and ctx.scope == "private" and clean_text(ctx.user_id, 120):
            participant_ids.append(clean_text(ctx.user_id, 120))
        if participant_ids:
            extra["participant_user_ids"] = participant_ids[:24]
            if len(participant_ids) == 1:
                extra["participant_user_id"] = participant_ids[0]
        return extra

"""LLM request hooks, profiled stage orchestration, inbound message & group capture windows, observation queues, and summarizer health checks."""
from __future__ import annotations
import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable
from ..astrbot_compat import event_capture_observed_at, logger, remove_temp_text
from ..capture_runtime import (
    clear_incoming_capture_receipt,
    get_incoming_capture_receipt,
    get_incoming_capture_receipts,
)
from ..group_capture_window import (
    BufferedGroupMessage,
    GROUP_CAPTURE_MODE_ALL_ACTIVE,
    GROUP_CAPTURE_MODE_DIRECTED_ONLY,
    GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
    resolve_group_capture_mode,
)
from ..identity import event_looks_like_command, is_synthetic_wakeup_event
from ..injection import MEMORY_COMPANION_INJECTION_FOOTER, MEMORY_COMPANION_INJECTION_HEADER
from ..laya_turn_bundle import extract_raw_laya_turn_bundle
from ..models import EntityRef, MemoryRecord, SessionContext, clean_text, json_dumps, utc_now
from ..portrait import portrait_owner_sensitivity_override_enabled
from ..profile_quality import apply_write_salience_gate
from .common import (
    _HOOK_STAGE_TIMER,
    _HookStageTimer,
    _RECONSTRUCTION_DYNAMIC_FOOTER,
    _RECONSTRUCTION_DYNAMIC_HEADER,
    _TURN_RETRIEVAL_PATH_INFO,
    _TURN_TIMELINE_CACHE,
    extract_context_checkpoint_ids,
    extract_explicit_rollback_directive,
    extract_llm_checkpoint_id,
)


class ServiceIngestMixin:
    """LLM request hooks, profiled stage orchestration, inbound message & group capture windows, observation queues, and summarizer health checks."""

    async def handle_llm_request(self, event: Any, req: Any) -> None:
        if is_synthetic_wakeup_event(event, platform_name=await self._event_platform_name(event)):
            return
        event_capture_observed_at(event)
        # Clear per-turn retrieval telemetry so skipped or cancelled turns do
        # not inherit the previous turn's _last_retrieval_path_info.
        self._last_retrieval_path_info = None
        self._last_recall_gate_trace = {}
        remove_temp_text(req, MEMORY_COMPANION_INJECTION_HEADER, MEMORY_COMPANION_INJECTION_FOOTER)
        self._mark_memory_companion_injection_state(event, req, injected=False, conversation_memory=False, slot_map={})
        if bool(getattr(event, "private_companion_req036_denied", False)):
            # Companion owns the fixed-reply branch. Do not resolve identity,
            # read memory, write evidence, or enter any LLM path here.
            return
        if self._private_companion_internal_generation_event(event):
            # Internal Private Companion background generation (proactive drafts,
            # diaries, etc.) must exit before identity resolution, capture, and
            # relation-hint absorption so internal prompts never pollute memory.
            return
        stage_timer = _HookStageTimer(
            self.config.bool("memory_injection.debug_stage_timing_enabled", False)
        )
        turn_path_token = _TURN_RETRIEVAL_PATH_INFO.set(None)
        try:
            await self._handle_llm_request_scoped(event, req, stage_timer)
        finally:
            self.__dict__["_last_retrieval_path_info_fallback"] = _TURN_RETRIEVAL_PATH_INFO.get()
            _TURN_RETRIEVAL_PATH_INFO.reset(turn_path_token)

    async def _handle_llm_request_scoped(
        self,
        event: Any,
        req: Any,
        stage_timer: _HookStageTimer,
    ) -> None:

        ctx: SessionContext | None = None

        async def await_hook_stage(awaitable: Any, name: str) -> Any:
            try:
                return await self._await_profiled_stage(awaitable, stage_timer, name)
            except asyncio.CancelledError:
                self._emit_hook_stage_timing(
                    stage_timer, ctx, note=f"cancelled:{name}", force=True
                )
                raise
            except Exception:
                self._emit_hook_stage_timing(
                    stage_timer, ctx, note=f"failed:{name}", force=True
                )
                raise

        self._ensure_lifecycle_maintenance_dispatcher()
        self._ensure_core_consolidator_dispatcher()
        stage_timer.mark("ensure_lifecycle")
        self._ensure_wal_checkpoint_loop()
        stage_timer.mark("ensure_wal")
        self._ensure_acl_projection_reconcile_loop()
        stage_timer.mark("ensure_acl")
        ctx = await await_hook_stage(
            self.identity.resolve_event_context(event), "identity"
        )
        stage_timer.mark("identity")
        try:
            req._memory_companion_fallback_context = (id(event), ctx)
        except (AttributeError, TypeError):
            pass
        is_command_event = event_looks_like_command(event, ctx.message_text)
        checkpoint_id = extract_llm_checkpoint_id(event, req)
        context_checkpoints = extract_context_checkpoint_ids(req)
        rollback_hint = extract_explicit_rollback_directive(event)
        reconcile_result: dict[str, Any] | None = None
        store = getattr(self, "store", None)
        ctx_cp_checker = getattr(store, "session_has_context_checkpoints", None)
        has_context_checkpoint_signal = context_checkpoints is not None and (
            bool(context_checkpoints)
            or bool(checkpoint_id)
            or (
                bool(ctx_cp_checker(ctx.session_id))
                if callable(ctx_cp_checker)
                else callable(getattr(store, "reconcile_checkpoint_state", None))
            )
        )
        if (
            (checkpoint_id or has_context_checkpoint_signal or rollback_hint)
            and not self._private_companion_internal_generation_event(event)
            and not is_command_event
            and self._scope_feature_enabled(ctx, "capture")
        ):
            reconcile_result = await await_hook_stage(
                self._reconcile_turn_checkpoints(
                    ctx,
                    event=event,
                    req=req,
                    event_type="user_message",
                    content=ctx.message_text,
                    checkpoint_id=checkpoint_id,
                    context_checkpoints=context_checkpoints,
                    rollback_hint=rollback_hint,
                ),
                "checkpoint_reconcile",
            )
            stage_timer.mark("checkpoint_reconcile")
        capture_runtime = getattr(self, "capture", None)
        if capture_runtime is not None and not is_command_event:
            source_receipt = await await_hook_stage(
                capture_runtime.incoming(event, ctx), "capture_incoming"
            )
            raw_receipts = get_incoming_capture_receipts(event)
            receipt_list = (
                list(raw_receipts)
                if isinstance(raw_receipts, list) and raw_receipts
                else ([source_receipt] if source_receipt else [])
            )
            prior_event_rollback = getattr(event, "_mc_checkpoint_rollback_result", None)
            effective_reconcile = (
                reconcile_result
                if isinstance(reconcile_result, dict) and reconcile_result.get("rolled_back")
                else (prior_event_rollback if isinstance(prior_event_rollback, dict) else reconcile_result)
            )
            discarded_by_reconcile = set(
                (effective_reconcile or {}).get("discarded_ids") or ()
            )
            if (
                checkpoint_id
                and isinstance(effective_reconcile, dict)
                and effective_reconcile.get("rolled_back")
                and isinstance(source_receipt, dict)
                and source_receipt.get("status") == "conflict"
            ):
                # Edited/regenerated message kept the same message_id with a changed body:
                # clear the conflict receipt so _capture_async persists the edited turn under
                # the new llm_checkpoint_id instead of silently dropping it.
                try:
                    clear_incoming_capture_receipt(event)
                except Exception:
                    pass
                receipt_list = []
            if checkpoint_id:
                for item in receipt_list:
                    if not isinstance(item, dict) or item.get("status") != "committed":
                        continue
                    tl_id = str(item.get("source_ref") or "").removeprefix("timeline:")
                    if not tl_id:
                        continue
                    if item.get("source_state") == "current" or tl_id in discarded_by_reconcile:
                        await self.store.attach_timeline_checkpoint(
                            tl_id,
                            checkpoint_id,
                            restore_active=True,
                        )
            committed_receipts = [
                item
                for item in receipt_list
                if isinstance(item, dict)
                and item.get("status") == "committed"
                and item.get("source_state") == "current"
            ]
            if committed_receipts:
                from ..source_evidence import remember_source_reads
                remember_source_reads(event, ctx, committed_receipts)
            stage_timer.mark("capture_incoming")
        self._sanitize_session_context_message_text(ctx)
        if ctx.scope == "group" and ctx.group_id and ctx.user_id:
            try:
                self.group_roster.patch_member_from_context(
                    platform=ctx.platform,
                    bot_id=self._bot_subject_id(ctx),
                    group_id=ctx.group_id,
                    user_id=ctx.user_id,
                    card=ctx.group_card or ctx.user_name,
                    nickname=ctx.platform_nickname,
                )
            except Exception:
                pass
        self._apply_companion_relationship_projection(ctx, event=event, req=req)
        self._apply_companion_expression_decision(ctx, event=event, req=req)
        relation_started = time.perf_counter_ns()
        try:
            await self._absorb_relation_hints(ctx, req=req)
        except Exception as exc:  # 吸收失败绝不影响这一轮开口
            stage_timer.record_duration(
                "relation_hints_failed", time.perf_counter_ns() - relation_started
            )
            self._emit_hook_stage_timing(
                stage_timer, ctx, note="failed:relation_hints", force=True
            )
            logger.info(
                "[MemoryCompanion] 关系提示吸收失败（跳过本轮）: session=%s error=%s",
                getattr(ctx, "session_id", ""),
                exc,
            )
        stage_timer.mark("context_projection")
        self._ensure_reconstruction_turn_token(event, ctx)
        self._apply_private_companion_preferred_address(ctx, req=req, event=event)
        # Apply invariant static tool contracts and compact query-tool schema
        # projection BEFORE command short-circuiting and async retrieval I/O so
        # system_prompt and func_tool prefixes never drift on bare-mention,
        # command-like, or hook-budget-timeout turns.
        self._prune_disallowed_scope_tools(req, ctx)
        self._apply_remember_tool_contract(req)
        self._apply_core_memory_tool_contract(req)
        self._apply_memory_context_static_contract(req)
        self._apply_static_recall_contract(req, ctx, event=event)
        self._mark_request_static_prefix_applied(req, True)
        if is_command_event or event_looks_like_command(event, ctx.message_text):
            self._apply_core_memory_prefix_text(req, "")
            self._apply_group_regulars_prefix_text(req, "")
            remove_temp_text(req, MEMORY_COMPANION_INJECTION_HEADER, MEMORY_COMPANION_INJECTION_FOOTER)
            remove_temp_text(req, _RECONSTRUCTION_DYNAMIC_HEADER, _RECONSTRUCTION_DYNAMIC_FOOTER)
            self._mark_memory_companion_injection_state(event, req, injected=False, conversation_memory=False, slot_map={})
            if self.config.bool("memory_injection.debug_log_injection_enabled", False):
                logger.info(
                    "[MemoryCompanion] 当前消息为指令，跳过记忆注入和采集: session=%s message=%s",
                    ctx.session_id,
                    clean_text(ctx.message_text, 160),
                )
            self._emit_hook_stage_timing(stage_timer, ctx, note="command_skip")
            return

        stage_timer.mark("decorate")

        capture_enabled = self._scope_feature_enabled(ctx, "capture")
        stage_timer.mark("scope_gate")
        # note_identity（身份双写）已移入 _capture_async 后台执行，不阻塞请求关键路径。
        stage_timer.mark("note_identity")
        reply_chain = await await_hook_stage(
            self._reply_chain_for_event(event), "reply_chain"
        )
        stage_timer.mark("reply_chain")

        turn_cache_token = _TURN_TIMELINE_CACHE.set({})
        try:
            if capture_enabled:
                await await_hook_stage(
                    self._apply_user_reaction_feedback(ctx), "feedback"
                )
                self._update_address_evolution(
                    ctx,
                    ctx.message_text or "",
                    event=event,
                    req=req,
                )
            stage_timer.mark("feedback")

            timer_token = _HOOK_STAGE_TIMER.set(stage_timer)
            try:
                await await_hook_stage(
                    self.inject_memories(ctx, req, event=event), "memory_injection"
                )
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 记忆注入失败，已放行本轮 LLM 请求: session=%s error=%s",
                    ctx.session_id,
                    exc,
                    exc_info=True,
                )
            finally:
                _HOOK_STAGE_TIMER.reset(timer_token)
            stage_timer.mark("inject")

            self._apply_reconstruction_turn_hint(req, ctx, event=event)
        finally:
            _TURN_TIMELINE_CACHE.reset(turn_cache_token)

        if capture_enabled:
            pre_window_entries: list[BufferedGroupMessage] | None = None
            if ctx.scope == "group" and self._group_engaged_window_active(ctx):
                pre_window_entries = self._engage_group_capture_window(ctx)
            # 关于本轮回复的采集写入（写时间线、写关系、抽取事实、调度向量化等）
            # 对"本轮要不要出回复"毫无贡献，移入后台执行，不阻塞请求关键路径。
            # 对应 optimization_plan.md §3.2「把写操作移出请求关键路径」。
            # Register capture work so shutdown can cancel it before closing the
            # SQLite store.  An untracked task may otherwise continue writing
            # while the store is being torn down.
            self._spawn_background(
                self._capture_async(
                    ctx,
                    event,
                    req,
                    reply_chain,
                    pre_window_entries=pre_window_entries,
                ),
                label="capture-async",
                defer_during_grace=True,
            )
        stage_timer.mark("finalize")
        self._emit_hook_stage_timing(stage_timer, ctx, note="ok")

    @staticmethod
    async def _await_profiled_stage(
        awaitable: Any,
        stage_timer: _HookStageTimer | None,
        name: str,
    ) -> Any:
        started = time.perf_counter_ns() if stage_timer is not None else 0
        try:
            return await awaitable
        except asyncio.CancelledError:
            if stage_timer is not None:
                stage_timer.record_duration(
                    f"{name}_cancelled", time.perf_counter_ns() - started
                )
            raise
        except Exception:
            if stage_timer is not None:
                stage_timer.record_duration(
                    f"{name}_failed", time.perf_counter_ns() - started
                )
            raise

    async def _load_static_memory_context(
        self,
        ctx: SessionContext,
        stage_timer: _HookStageTimer | None,
        *,
        skip_core_memories: bool = False,
    ) -> tuple[list[MemoryRecord], str, str]:
        stages: list[tuple[str, Any]] = []
        if not skip_core_memories:
            stages.append(("core_memories", self._turn_core_memories(ctx)))
        stages.extend(
            (
                ("recent_fact", self._recent_fact_guard_context(ctx)),
                ("cross_window", self._recent_cross_window_context(ctx)),
            )
        )

        async def run_stage(name: str, awaitable: Any) -> Any:
            started = time.perf_counter_ns() if stage_timer is not None else None
            try:
                result = await self._await_profiled_stage(awaitable, None, name)
            except asyncio.CancelledError:
                if started is not None and stage_timer is not None:
                    stage_timer.record_duration(
                        f"{name}_cancelled", time.perf_counter_ns() - started
                    )
                raise
            except Exception:
                if started is not None and stage_timer is not None:
                    stage_timer.record_duration(
                        f"{name}_failed", time.perf_counter_ns() - started
                    )
                raise
            if started is not None and stage_timer is not None:
                stage_timer.record_duration(name, time.perf_counter_ns() - started)
            return result

        tasks = [
            asyncio.create_task(run_stage(name, awaitable), name=f"memory-hook-{name}")
            for name, awaitable in stages
        ]
        try:
            results = await asyncio.gather(*tasks)
            if skip_core_memories:
                if stage_timer is not None:
                    stage_timer.record_duration("core_memories", 0)
                return [], results[0], results[1]
            return results[0], results[1], results[2]
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            if stage_timer is not None:
                stage_timer.checkpoint()

    def _emit_hook_stage_timing(
        self,
        stage_timer: _HookStageTimer,
        ctx: Any,
        *,
        note: str = "",
        force: bool = False,
        retrieval_info: dict[str, Any] | None = None,
    ) -> None:
        if not stage_timer.enabled and not force:
            return
        if retrieval_info is None:
            turn_info = _TURN_RETRIEVAL_PATH_INFO.get()
            retrieval_info = dict(turn_info) if isinstance(turn_info, dict) else {}
        else:
            retrieval_info = dict(retrieval_info)
        retrieval_brief = {
            key: retrieval_info.get(key)
            for key in (
                "path", "mode", "candidate_count", "mmr_wall_ms", "cache", "reason",
                "ranking_cpu_ms", "candidate_load_ms", "candidate_bundle", "fts_candidates",
                "current_window_candidates", "keyword_candidates", "keyword_fallback_used",
                "filtered_candidate_count", "keyword_hit_too_weak_count",
                "bundle_lock_wait_ms", "bundle_queries_ms", "bundle_parse_ms", "bundle_inner_ms",
                "recall_gate",
            )
            if key in retrieval_info
        }
        logger.info(
            "[MemoryCompanion] hook stage timing: session=%s note=%s total=%sms | %s | retrieval=%s",
            getattr(ctx, "session_id", ""),
            note,
            stage_timer.total_ms(),
            stage_timer.summary(),
            json_dumps(retrieval_brief) if retrieval_brief else "{}",
        )

    async def _capture_async(
        self,
        ctx: SessionContext,
        event: Any,
        req: Any,
        reply_chain: list[dict[str, Any]] | None,
        *,
        pre_window_entries: list[BufferedGroupMessage] | None = None,
    ) -> None:
        """后台执行：采集写入链，不阻塞本轮 LLM 请求。

        包含：稳定事实抽取、时间线写入、关系边记录、画像捕获等。
        所有异常在此被捕获并记录日志，不会传播到请求路径。
        """
        observed_at = event_capture_observed_at(event)
        try:
            if self._event_is_stopped(event) or self._is_recently_withdrawn_message(ctx.session_id, ctx.message_id):
                return
            # 身份双写（user+group）合并单事务，随采集链一并移入后台，不阻塞请求关键路径。
            await self.note_identity(ctx)
            if not self.config.bool("memory_capture.enabled", True):
                return
            if not self.config.bool("memory_capture.capture_user_messages", True):
                return
            if event_looks_like_command(event, ctx.message_text):
                return
            if ctx.scope == "group" and self._group_engaged_window_active(ctx):
                if pre_window_entries is None:
                    pre_window_entries = self._engage_group_capture_window(ctx)
                if pre_window_entries:
                    await self._flush_engaged_pre_window_messages(
                        pre_window_entries,
                        trigger_ctx=ctx,
                    )
            record = self.classifier.from_user_message(ctx)
            parsed_forwards = await self._extract_event_forwards(event)
            raw_receipts = get_incoming_capture_receipts(event)
            capture_receipt = get_incoming_capture_receipt(event)
            if not record:
                if parsed_forwards is None:
                    return
                committed_ids = [
                    str(item.get("source_ref") or "").removeprefix("timeline:")
                    for item in (
                        raw_receipts
                        if isinstance(raw_receipts, list) and raw_receipts
                        else ([capture_receipt] if isinstance(capture_receipt, dict) else [])
                    )
                    if isinstance(item, dict)
                    and item.get("status") == "committed"
                    and item.get("source_state") == "current"
                    and str(item.get("source_ref") or "")
                ]
                if not committed_ids and capture_receipt is None:
                    committed_ids = await self._write_forward_timeline_entries(
                        ctx,
                        event,
                        parsed_forwards,
                        reply_chain=reply_chain or [],
                        own_text="",
                        source="llm_request",
                    )
                for tl_id in committed_ids:
                    if tl_id:
                        self._schedule_source_semantic_maintenance(ctx, tl_id)
                if committed_ids and not self.config.bool("memory_capture.capture_bot_responses", True):
                    self._schedule_session_summary(ctx, reason="after_user_message")
                return
            recent_timeline_rows: list[dict[str, Any]] | None = None
            if ctx.scope == "group":
                recent_timeline_rows = await self.store.recent_timeline(
                    limit=20,
                    scope=ctx.scope,
                    session_id=ctx.session_id,
                    entity_id=ctx.current_target_id,
                )
            if capture_receipt is not None and (capture_receipt.get("status") != "committed" or capture_receipt.get("source_state") != "current"):
                return
            checkpoint_id = extract_llm_checkpoint_id(event, req)
            observed_image_ids = self._event_observed_image_asset_ids(event)
            memory_id = (capture_receipt.get("source_ref", "").removeprefix("timeline:") if capture_receipt
                         else await self._existing_timeline_message_id(ctx, "user_message", recent_rows=recent_timeline_rows))
            if memory_id and checkpoint_id and capture_receipt is None:
                await self.store.attach_timeline_checkpoint(memory_id, checkpoint_id)
            if memory_id and observed_image_ids:
                await self.store.backfill_timeline_display_metadata(
                    memory_id,
                    {
                        "image_asset_ids": observed_image_ids,
                        "image_refs": observed_image_ids,
                    },
                )
            if not memory_id and parsed_forwards is not None:
                written_ids = await self._write_forward_timeline_entries(
                    ctx,
                    event,
                    parsed_forwards,
                    reply_chain=reply_chain or [],
                    own_text=clean_text(ctx.message_text, 2000),
                    source="llm_request",
                )
                memory_id = written_ids[-1] if written_ids else ""
            elif not memory_id:
                event_metadata = {
                    "memory_id": memory_id,
                    "sender_name": ctx.user_name,
                    "message_id": ctx.message_id,
                    "source": "llm_request",
                    "conversation_memory": ctx.scope == "group",
                }
                if observed_image_ids:
                    event_metadata["image_asset_ids"] = observed_image_ids
                    event_metadata["image_refs"] = observed_image_ids
                if checkpoint_id:
                    event_metadata["llm_checkpoint_id"] = checkpoint_id
                event_metadata.update(self._cross_window_event_metadata(ctx))
                event_metadata.update(self._reply_chain_metadata(reply_chain))
                if ctx.scope == "group":
                    event_metadata.update(await self._conversation_memory_metadata(
                        ctx,
                        source="llm_request",
                        recent_rows=recent_timeline_rows,
                    ))
                memory_id = await self.store.add_timeline_event(
                    event_type="user_message",
                    session_id=ctx.session_id,
                    scope=ctx.scope,
                    subject_id=ctx.user_id,
                    object_id=ctx.current_target_id,
                    content=self._timeline_content_with_reply_chain(
                        ctx.message_text, reply_chain
                    ),
                    metadata=event_metadata,
                    occurred_at=observed_at,
                )
            if not memory_id:
                return  # The original source was suppressed; no derived capture.
            if isinstance(raw_receipts, list) and len(raw_receipts) > 1:
                for item in raw_receipts:
                    if (
                        isinstance(item, dict)
                        and item.get("status") == "committed"
                        and item.get("source_state") == "current"
                    ):
                        tl_id = str(item.get("source_ref") or "").removeprefix("timeline:")
                        if tl_id and tl_id != memory_id:
                            self._schedule_source_semantic_maintenance(ctx, tl_id)
            self._schedule_source_semantic_maintenance(ctx, memory_id)
            # 采集写链收集为批量操作，合并单事务一次 commit，减少独立事务/fsync 次数。
            write_ops: list[dict[str, Any]] = []
            derived_jobs: list[tuple[int, MemoryRecord, str]] = []
            if self.config.bool("memory_capture.record_relationship_edges", True):
                if ctx.scope == "group" and ctx.user_id and ctx.group_id:
                    write_ops.append(
                        {
                            "kind": "relationship",
                            "source_memory_id": memory_id,
                            "params": {
                                "subject": EntityRef(
                                    kind="user",
                                    id=ctx.user_id,
                                    name=ctx.user_name,
                                    role="group_member",
                                ),
                                "object": EntityRef(
                                    kind="group",
                                    id=ctx.group_id,
                                    name=ctx.group_name,
                                    role="group",
                                ),
                                "relation_type": "member_of_group",
                                "scope": "group",
                                "session_id": ctx.session_id,
                                "group_id": ctx.group_id,
                                "visibility": "group_public",
                                "evidence": clean_text(ctx.message_text, 500),
                                "confidence": 0.8,
                                "review_status": "auto",
                                "metadata": {"observed_from": "group_message"},
                            },
                        }
                    )
            capture_mode, allow_regex_profile_extraction, high_precision_regex_only = (
                await self._hot_path_regex_extraction_policy(ctx)
            )
            if self.config.bool("memory_capture.extract_stable_facts", True) and (
                allow_regex_profile_extraction or capture_mode == "hybrid"
            ):
                # Hot-path regex profile/fact extraction has been retired in favor
                # of summarizer-authored assertions while preserving the gated call contract.
                derived_memories = self.classifier.derived_user_memories(
                    ctx,
                    source_memory_id=memory_id,
                    llm_summarizer_active=not allow_regex_profile_extraction,
                    rules_only=(capture_mode == "rules_only"),
                    high_precision_only=high_precision_regex_only,
                )
            else:
                derived_memories = []
            if not any(
                clean_text((item.metadata or {}).get("profile_dimension"), 80)
                for item in derived_memories
            ):
                rejection_reason = self.classifier.profile_rejection_reason(
                    ctx.message_text
                )
                if rejection_reason:
                    logger.info(
                        "[MemoryCompanion] 画像写入门禁: decision=rejected "
                        "reason=%s type=profile_candidate dimension= subject=%s source=%s",
                        rejection_reason,
                        clean_text(ctx.user_id, 120),
                        clean_text(memory_id, 160),
                    )
            demote_hybrid_regex = bool(
                capture_mode == "hybrid"
                and self.config.bool("memory_capture.hybrid_demote_regex_to_candidate", True)
            )
            salience_verdicts: list[Any] = [None] * len(derived_memories)
            write_engine = self._write_gate_engine()
            write_ctx = getattr(self, "context", None)
            if (
                derived_memories
                and write_engine != "rules_only"
                and write_ctx is not None
                and await self._write_gates().has_fast_decision_provider(write_ctx)
            ):
                gates = self._write_gates()
                sem = asyncio.Semaphore(3)

                async def _eval_derived_salience(item: Any) -> Any:
                    async with sem:
                        return await gates.judge_write_salience(
                            context=write_ctx,
                            engine=write_engine,
                            content=item.content,
                            memory_type=item.memory_type,
                            sink="derived_capture",
                            subject_id=ctx.user_id,
                            scope=ctx.scope,
                        )

                salience_verdicts = list(
                    await asyncio.gather(*(_eval_derived_salience(d) for d in derived_memories))
                )
            for idx_derived, derived in enumerate(derived_memories):
                derived.id = self.stable_id(
                    "derived", derived.memory_type, ctx.session_id, derived.content
                )
                self.importance.calibrate(derived, source="stable_fact_extraction")
                salience_verdict = salience_verdicts[idx_derived]
                if salience_verdict is not None and salience_verdict.source == "jev":
                    gated_meta, salience_action = apply_write_salience_gate(
                        derived.metadata if isinstance(derived.metadata, dict) else {},
                        salience_score=salience_verdict.score,
                        allow=salience_verdict.allow,
                        source=salience_verdict.source,
                        reason=salience_verdict.reason,
                    )
                    derived.metadata = gated_meta
                    if salience_action == "rejected":
                        self._log_profile_write_gate(
                            derived,
                            decision="rejected",
                            reason="low_write_salience",
                        )
                        continue
                write_mode, gate_reason = self._prepare_rule_profile_write(
                    derived, demote_to_candidate=demote_hybrid_regex
                )
                if write_mode == "reject":
                    self._log_profile_write_gate(
                        derived,
                        decision="rejected",
                        reason=gate_reason,
                    )
                    continue
                if write_mode == "profile":
                    write_ops.append({"kind": "profile", "record": derived})
                else:
                    if demote_hybrid_regex:
                        self._demote_hybrid_non_profile_record(derived)
                    write_ops.append({"kind": "memory", "record": derived})
                op_index = len(write_ops) - 1
                derived_jobs.append((op_index, derived, write_mode))
                relation_type = str(derived.metadata.get("relation_type") or "")
                if relation_type and self.config.bool(
                    "memory_capture.record_relationship_edges", True
                ):
                    write_ops.append(
                        {
                            "kind": "relationship",
                            "requires_ok": [op_index],
                            "source_memory_id_from": op_index,
                            "params": {
                                "subject": derived.subject,
                                "object": self._bot_entity(ctx),
                                "relation_type": relation_type,
                                "scope": ctx.scope,
                                "session_id": ctx.session_id,
                                "group_id": ctx.group_id,
                                "visibility": derived.visibility,
                                "evidence": derived.evidence,
                                "confidence": derived.confidence,
                                "review_status": derived.review_status,
                                "metadata": {"source": "relationship_claim"},
                            },
                        }
                    )
            batch_results = await self.store.capture_write_batch(write_ops)
            # 批量结果后处理：画像门禁日志与 embedding 调度。
            for op_index, derived, write_mode in derived_jobs:
                result = batch_results[op_index] if op_index < len(batch_results) else {}
                if write_mode == "profile":
                    if not result.get("ok"):
                        self._log_profile_write_gate(
                            derived,
                            decision="rejected",
                            reason=clean_text(result.get("code"), 120),
                        )
                        continue
                    derived_id = clean_text(result.get("memory_id"), 120)
                    gate_reason = clean_text(result.get("profile_status"), 40)
                    self._log_profile_write_gate(
                        derived,
                        decision="written",
                        reason=gate_reason,
                    )
                    if gate_reason == "active":
                        stored_profile = await self.store.get_memory(derived_id)
                        self._schedule_memory_embedding(
                            derived_id, stored_profile or derived
                        )
                else:
                    if not result.get("ok"):
                        logger.warning(
                            "[MemoryCompanion] 派生记忆批量写入失败: type=%s code=%s",
                            clean_text(derived.memory_type, 80),
                            clean_text(result.get("code"), 120),
                        )
                        continue
                    derived_id = clean_text(result.get("memory_id"), 120)
                    self._schedule_memory_embedding(derived_id, derived)
            if capture_mode != "explicit_only" and allow_regex_profile_extraction:
                if high_precision_regex_only:
                    await self.portraits.capture_user_message(
                        ctx, event=event, req=req, high_precision_only=True
                    )
                else:
                    await self.portraits.capture_user_message(ctx, event=event, req=req)
                self._ensure_portrait_daily_dispatcher()
            elif capture_mode != "explicit_only":
                self._ensure_portrait_daily_dispatcher()
            if not self.config.bool("memory_capture.capture_bot_responses", True):
                self._schedule_session_summary(ctx, reason="after_user_message")
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 后台采集写入失败: session=%s error=%s",
                ctx.session_id if hasattr(ctx, "session_id") else "?",
                exc,
                exc_info=True,
            )

    async def handle_group_message(self, event: Any) -> None:
        """群聊/私聊共用的消息观察入口（A2）。

        群聊默认按 ``conversation_memory.group_capture_mode`` 采集（默认
        ``engaged_window`` 互动前后滑窗，兼容旧布尔 ``group_capture_engagement_only``）：
        静默群仅在内存轻缓冲最近语境（0 落库、0 Token），一旦触发 @Bot/回复/
        唤醒前缀/关键词或 ``on_llm_request`` 即顺序去重冲刷前 5 分钟最多 8 条上下文，
        并开启 3 分钟最多 6 条的后向尾窗。私聊天然指向机器人，另有
        ``conversation_memory.capture_private_messages`` 开关可单独关闭。

        落库前统一用 message_id + 3 秒同文本去重（_timeline_already_has_message），
        因此私聊与群聊都不会被「观察入口」和 on_llm_request 采集链各写一条。

        持久化写入按 session_id 进入有界保序异步队列：若 SQLite 写锁繁忙或队列已有积压
        立即退让后台，否则在极短预算内等待完成；超时仅解除前台等待而不取消后台保序写入，
        避免写锁争用拖慢主对话链路。
        """
        if self._private_companion_internal_generation_event(event) or await self._event_platform_name(event) == "cron":
            return
        observed_at = self._event_source_occurred_at(event, event_capture_observed_at(event))
        if self._event_is_stopped(event):
            return
        self._ensure_lifecycle_maintenance_dispatcher()
        self._ensure_core_consolidator_dispatcher()
        self._ensure_wal_checkpoint_loop()
        self._ensure_acl_projection_reconcile_loop()
        if not self.config.bool("memory_capture.enabled", True):
            return
        if not self.config.bool("conversation_memory.enabled", True):
            return
        if is_synthetic_wakeup_event(event, platform_name=await self._event_platform_name(event)):
            return
        # 宿主人格回退可能读取整段会话，等消息通过采集门槛再解析。
        ctx = await self.identity.resolve_event_context(event, resolve_persona=False)
        if self._is_recently_withdrawn_message(ctx.session_id, ctx.message_id):
            return
        self._sanitize_session_context_message_text(ctx)

        scope = clean_text(ctx.scope, 40).lower()
        pre_window_entries: list[BufferedGroupMessage] = []
        group_capture_window_tag = ""
        parsed_forwards: Any = None
        forwards_extracted = False

        if scope == "group":
            if not self.config.bool("conversation_memory.capture_group_messages", True):
                return
            if not self._scope_feature_enabled(ctx, "capture"):
                return
            if ctx.bot_id and ctx.user_id and ctx.bot_id == ctx.user_id:
                return
            own_text = clean_text(ctx.message_text, 2000)
            if event_looks_like_command(event, own_text):
                return
            mode = self.resolve_group_capture_mode()
            if mode == GROUP_CAPTURE_MODE_DIRECTED_ONLY:
                if not self._message_is_directed_at_bot(ctx, event):
                    return
            elif mode == GROUP_CAPTURE_MODE_ENGAGED_WINDOW:
                if self._message_is_directed_at_bot(ctx, event):
                    pre_window_entries = self._engage_group_capture_window(ctx)
                    group_capture_window_tag = "engaged"
                else:
                    if self._group_capture_window.is_tail_active(ctx.session_id, bot_id=ctx.bot_id):
                        parsed_forwards = await self._extract_event_forwards(event)
                        forwards_extracted = True
                        if not own_text and parsed_forwards is None:
                            return
                        if self._group_capture_window.consume_tail_slot(ctx.session_id, bot_id=ctx.bot_id):
                            group_capture_window_tag = "tail"
                        else:
                            if own_text:
                                self._record_silent_group_window_message(
                                    ctx,
                                    event=event,
                                    message_text=own_text,
                                    observed_at=observed_at,
                                )
                            return
                    else:
                        if own_text:
                            self._record_silent_group_window_message(
                                ctx,
                                event=event,
                                message_text=own_text,
                                observed_at=observed_at,
                            )
                        return
        else:
            if not self._message_capture_allowed(ctx, event):
                return
            if not self._scope_feature_enabled(ctx, "capture"):
                return
            own_text = clean_text(ctx.message_text, 2000)
            if event_looks_like_command(event, own_text):
                return
            if ctx.bot_id and ctx.user_id and ctx.bot_id == ctx.user_id:
                return

        if not forwards_extracted:
            parsed_forwards = await self._extract_event_forwards(event)
        if not own_text and parsed_forwards is None:
            return
        if not ctx.persona_id:
            ctx.persona_id = await self.identity.resolve_persona_id(event)

        async def _work() -> None:
            if pre_window_entries:
                await self._flush_engaged_pre_window_messages(
                    pre_window_entries,
                    trigger_ctx=ctx,
                )
            await self._persist_observed_message(
                ctx,
                event,
                observed_at=observed_at,
                parsed_forwards=parsed_forwards,
                own_text=own_text,
                group_capture_window=group_capture_window_tag,
            )

        await self._enqueue_session_observation(ctx.session_id, _work)

    async def _enqueue_session_observation(
        self,
        session_id: str,
        work_factory: Callable[[], Any],
    ) -> None:
        """Enqueue an observation write onto a bounded per-session FIFO worker."""
        if getattr(self, "_closing", False) or getattr(self, "_closed", False):
            return
        queues = getattr(self, "_observe_queues", None)
        workers = getattr(self, "_observe_workers", None)
        if not isinstance(queues, dict) or not isinstance(workers, dict):
            await work_factory()
            return
        queue_key = clean_text(session_id, 200) or "__default__"
        max_pending = max(4, int(getattr(self, "_OBSERVE_QUEUE_MAX_PER_SESSION", 64)))
        queue = queues.get(queue_key)
        if queue is None:
            queue = asyncio.Queue(maxsize=max_pending)
            queues[queue_key] = queue
        already_queued = not queue.empty()
        worker = workers.get(queue_key)
        worker_active = worker is not None and not worker.done()
        loop = asyncio.get_running_loop()
        done_future: asyncio.Future[None] = loop.create_future()
        if queue.full():
            try:
                dropped_work, dropped_fut = queue.get_nowait()
                if not dropped_fut.done():
                    dropped_fut.set_result(None)
                queue.task_done()
                logger.warning(
                    "[MemoryCompanion] 消息观察队列已满，已丢弃最旧待写项以保护主对话: session=%s max=%s",
                    queue_key,
                    max_pending,
                )
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait((work_factory, done_future))
        except asyncio.QueueFull:
            logger.warning(
                "[MemoryCompanion] 消息观察队列背压丢弃新项: session=%s",
                queue_key,
            )
            return
        if not worker_active:
            task = asyncio.create_task(
                self._observe_session_worker(queue_key, queue),
                name=f"mc-observe-{queue_key[:24]}",
            )
            workers[queue_key] = task

        write_lock_busy_fn = getattr(self.store, "is_write_lock_busy", None)
        lock_busy = bool(callable(write_lock_busy_fn) and write_lock_busy_fn())
        if lock_busy or already_queued:
            return
        raw_budget = self.config.float(
            "conversation_memory.observe_inline_timeout_seconds",
            float(getattr(self, "_OBSERVE_INLINE_TIMEOUT_SECONDS", 0.04)),
        )
        inline_budget = max(0.0, min(0.15, float(raw_budget)))
        if inline_budget <= 0.0:
            return
        try:
            await asyncio.wait_for(asyncio.shield(done_future), timeout=inline_budget)
        except asyncio.TimeoutError:
            # Hand off cleanly to the per-session ordered background worker.
            return

    async def _observe_session_worker(
        self,
        queue_key: str,
        queue: asyncio.Queue[tuple[Any, asyncio.Future[None]]],
    ) -> None:
        workers = getattr(self, "_observe_workers", None)
        queues = getattr(self, "_observe_queues", None)
        try:
            while not getattr(self, "_closed", False):
                try:
                    work_factory, done_future = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                try:
                    await work_factory()
                except asyncio.CancelledError:
                    if not done_future.done():
                        done_future.cancel()
                    raise
                except Exception as exc:
                    logger.warning(
                        "[MemoryCompanion] 异步消息观察写入失败: session=%s error=%s",
                        queue_key,
                        exc,
                        exc_info=True,
                    )
                finally:
                    if not done_future.done():
                        done_future.set_result(None)
                    queue.task_done()
        finally:
            current = asyncio.current_task()
            if isinstance(workers, dict) and workers.get(queue_key) is current:
                workers.pop(queue_key, None)
            if isinstance(queues, dict) and queues.get(queue_key) is queue and queue.empty():
                queues.pop(queue_key, None)

    async def flush_observation_queues(self, timeout: float = 5.0) -> None:
        """Wait for all queued per-session observation writes to drain."""
        workers = getattr(self, "_observe_workers", None)
        if not isinstance(workers, dict) or not workers:
            return
        current = asyncio.current_task()
        active = [task for task in workers.values() if task is not current and not task.done()]
        if not active:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*active, return_exceptions=True),
                timeout=max(0.1, float(timeout)),
            )
        except asyncio.TimeoutError:
            pass

    async def _persist_observed_message(
        self,
        ctx: SessionContext,
        event: Any,
        *,
        observed_at: str,
        parsed_forwards: Any,
        own_text: str,
        group_capture_window: str = "",
    ) -> None:
        if parsed_forwards is not None:
            await self._observe_forward_message(ctx, event, parsed_forwards, own_text=own_text)
            return
        await self.note_identity(ctx)
        checkpoint_id = extract_llm_checkpoint_id(event)
        rollback_hint = extract_explicit_rollback_directive(event)
        if checkpoint_id or rollback_hint:
            await self._reconcile_turn_checkpoints(
                ctx,
                event=event,
                req=None,
                event_type="user_message",
                content=ctx.message_text,
                checkpoint_id=checkpoint_id,
                context_checkpoints=None,
                rollback_hint=rollback_hint,
            )
        reply_chain = await self._reply_chain_for_event(event)
        record = self.classifier.from_user_message(ctx)
        if not record:
            return
        recent_timeline_rows = await self.store.recent_timeline(
            limit=20,
            scope=ctx.scope,
            session_id=ctx.session_id,
            entity_id=ctx.current_target_id,
        )
        existing_id = await self._existing_timeline_message_id(
            ctx, "user_message", recent_rows=recent_timeline_rows
        )
        if existing_id:
            await self.store.backfill_timeline_display_metadata(
                existing_id,
                {
                    "sender_name": ctx.user_name,
                    **self._cross_window_event_metadata(ctx),
                    **self._reply_chain_metadata(reply_chain),
                },
            )
            if checkpoint_id:
                await self.store.attach_timeline_checkpoint(existing_id, checkpoint_id)
            return
        event_metadata = await self._conversation_memory_metadata(
            ctx,
            source="group_conversation_observer",
            recent_rows=recent_timeline_rows,
        )
        event_metadata.update(
            {
                "memory_id": "",
                "sender_name": ctx.user_name,
                "message_id": ctx.message_id,
            }
        )
        if group_capture_window:
            event_metadata["group_capture_window"] = group_capture_window
        if checkpoint_id:
            event_metadata["llm_checkpoint_id"] = checkpoint_id
        event_metadata.update(self._cross_window_event_metadata(ctx))
        event_metadata.update(self._reply_chain_metadata(reply_chain))
        captured_id = await self.store.add_timeline_event(
            event_type="user_message",
            session_id=ctx.session_id,
            scope=ctx.scope,
            subject_id=ctx.user_id,
            object_id=ctx.current_target_id,
            content=self._timeline_content_with_reply_chain(ctx.message_text, reply_chain),
            metadata=event_metadata,
            occurred_at=observed_at,
        )
        if not captured_id:
            return
        self._schedule_source_semantic_maintenance(ctx, captured_id)
        if self.config.bool("memory_capture.record_relationship_edges", True):
            await self.note_relationships(ctx)
        _obs_mode, allow_obs_regex, obs_hp = await self._hot_path_regex_extraction_policy(ctx)
        if _obs_mode != "explicit_only" and allow_obs_regex:
            if obs_hp:
                await self.portraits.capture_user_message(
                    ctx, event=event, high_precision_only=True
                )
            else:
                await self.portraits.capture_user_message(ctx, event=event)
        if _obs_mode != "explicit_only":
            self._ensure_portrait_daily_dispatcher()
        self._schedule_session_summary(ctx, reason="group_conversation")

    def resolve_group_capture_mode(self) -> str:
        """返回当前生效的群聊采集模式（兼容旧布尔 group_capture_engagement_only）。"""
        return resolve_group_capture_mode(self.config)

    def _group_engaged_window_active(self, ctx: SessionContext) -> bool:
        if clean_text(getattr(ctx, "scope", ""), 40).lower() != "group":
            return False
        if not self.config.bool("memory_capture.enabled", True):
            return False
        if not self.config.bool("conversation_memory.enabled", True):
            return False
        if not self.config.bool("conversation_memory.capture_group_messages", True):
            return False
        if self.resolve_group_capture_mode() != GROUP_CAPTURE_MODE_ENGAGED_WINDOW:
            return False
        return self._scope_feature_enabled(ctx, "capture")

    @staticmethod
    def _event_source_occurred_at(event: Any, fallback_observed_at: str) -> str:
        """与 CaptureRuntime 对齐：优先取宿主 message_obj.timestamp，缺失时回退首次观察时间。"""
        obj = getattr(event, "message_obj", None)
        stamp = getattr(obj, "timestamp", None)
        if stamp:
            try:
                return datetime.fromtimestamp(float(stamp), timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return fallback_observed_at

    def _record_silent_group_window_message(
        self,
        ctx: SessionContext,
        *,
        event: Any = None,
        message_text: str,
        observed_at: str,
    ) -> bool:
        window = getattr(self, "_group_capture_window", None)
        if window is None:
            return False
        return window.record_silent_message(
            session_id=ctx.session_id,
            platform=ctx.platform,
            bot_id=ctx.bot_id,
            group_id=ctx.group_id,
            group_name=ctx.group_name,
            user_id=ctx.user_id,
            user_name=ctx.user_name,
            message_id=ctx.message_id,
            message_text=message_text,
            observed_at=self._event_source_occurred_at(event, observed_at),
        )

    def _engage_group_capture_window(self, ctx: SessionContext) -> list[BufferedGroupMessage]:
        window = getattr(self, "_group_capture_window", None)
        if window is None:
            return []
        return window.engage(
            ctx.session_id,
            bot_id=ctx.bot_id,
            exclude_message_id=ctx.message_id,
            exclude_user_id=ctx.user_id,
            exclude_text=clean_text(ctx.message_text, 2000),
        )

    async def _flush_engaged_pre_window_messages(
        self,
        entries: list[BufferedGroupMessage],
        *,
        trigger_ctx: SessionContext,
    ) -> int:
        """按时间顺序去重冲刷前向滑窗缓存消息进入 timeline。"""
        if not entries or getattr(self, "_closing", False) or getattr(self, "_closed", False):
            return 0
        recent_timeline_rows = await self.store.recent_timeline(
            limit=20,
            scope="group",
            session_id=trigger_ctx.session_id,
            entity_id=trigger_ctx.current_target_id,
        )
        written = 0
        seen_ids: set[str] = set()
        record_relationships = self.config.bool("memory_capture.record_relationship_edges", True)
        for entry in entries:
            if entry.message_id and entry.message_id in seen_ids:
                continue
            if self._is_recently_withdrawn_message(entry.session_id, entry.message_id):
                continue
            entry_ctx = SessionContext(
                session_id=entry.session_id,
                scope="group",
                platform=entry.platform or trigger_ctx.platform,
                user_id=entry.user_id,
                user_name=entry.user_name,
                group_id=entry.group_id or trigger_ctx.group_id,
                group_name=entry.group_name or trigger_ctx.group_name,
                bot_id=entry.bot_id or trigger_ctx.bot_id,
                persona_id=trigger_ctx.persona_id,
                message_id=entry.message_id,
                message_text=entry.message_text,
            )
            if not self._scope_feature_enabled(entry_ctx, "capture"):
                continue
            if self.classifier.from_user_message(entry_ctx) is None:
                continue
            existing_id = await self._existing_timeline_message_id(
                entry_ctx, "user_message", recent_rows=recent_timeline_rows
            )
            if existing_id:
                if entry.message_id:
                    seen_ids.add(entry.message_id)
                continue
            await self.note_identity(entry_ctx)
            event_metadata = await self._conversation_memory_metadata(
                entry_ctx,
                source="group_engaged_window",
                recent_rows=recent_timeline_rows,
            )
            event_metadata.update(
                {
                    "memory_id": "",
                    "sender_name": entry_ctx.user_name,
                    "message_id": entry_ctx.message_id,
                    "group_capture_window": "pre",
                }
            )
            event_metadata.update(self._cross_window_event_metadata(entry_ctx))
            content = clean_text(entry.message_text, 1600)
            captured_id = await self.store.add_timeline_event(
                event_type="user_message",
                session_id=entry_ctx.session_id,
                scope="group",
                subject_id=entry_ctx.user_id,
                object_id=entry_ctx.current_target_id,
                content=content,
                metadata=event_metadata,
                occurred_at=entry.observed_at or utc_now(),
            )
            if not captured_id:
                continue
            written += 1
            if entry.message_id:
                seen_ids.add(entry.message_id)
            recent_timeline_rows.insert(
                0,
                {
                    "id": captured_id,
                    "event_type": "user_message",
                    "subject_id": entry_ctx.user_id,
                    "message_id": entry_ctx.message_id,
                    "content": content,
                    "occurred_at": entry.observed_at or utc_now(),
                    "created_at": entry.observed_at or utc_now(),
                    "metadata": event_metadata,
                },
            )
            self._schedule_source_semantic_maintenance(entry_ctx, captured_id)
            if record_relationships:
                await self.note_relationships(entry_ctx)
        if written > 0:
            self._schedule_session_summary(trigger_ctx, reason="group_conversation")
        return written

    def _message_capture_allowed(self, ctx: SessionContext, event: Any) -> bool:
        """A2：消息观察采集的统一门槛（群聊按 group_capture_mode，私聊另有开关）。"""
        scope = clean_text(ctx.scope, 40).lower()
        if scope == "private":
            return self.config.bool("conversation_memory.capture_private_messages", True)
        if scope != "group":
            return False
        if not self.config.bool("conversation_memory.capture_group_messages", True):
            return False
        mode = self.resolve_group_capture_mode()
        if mode == GROUP_CAPTURE_MODE_ALL_ACTIVE:
            return True
        if mode == GROUP_CAPTURE_MODE_DIRECTED_ONLY:
            return self._message_is_directed_at_bot(ctx, event)
        if self._message_is_directed_at_bot(ctx, event):
            return True
        window = getattr(self, "_group_capture_window", None)
        return bool(window is not None and window.is_tail_active(ctx.session_id, bot_id=ctx.bot_id))

    def _message_is_directed_at_bot(self, ctx: SessionContext, event: Any) -> bool:
        """A2：判断一条群消息是否「指向机器人」。

        不能用 event.is_at_or_wake_command：宿主的 WakingCheckStage 在**任何**插件
        handler 的 filter 通过时都会把它置 True，本插件这个 catch-all 观察 handler
        会让每条群消息都变成「已唤醒」。所以这里直接看原始消息段：At 机器人 /
        AtAll / 回复机器人消息，再看唤醒前缀与配置关键词。
        """
        self_id = ""
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            try:
                self_id = clean_text(getter() or "", 120)
            except Exception:  # pragma: no cover - 平台适配器差异
                self_id = ""
        self_id = self_id or clean_text(ctx.bot_id, 120)
        plain_parts: list[str] = []
        components: list[Any] = []
        get_messages = getattr(event, "get_messages", None)
        if callable(get_messages):
            try:
                components = list(get_messages() or [])
            except Exception:  # pragma: no cover - 平台适配器差异
                components = []
        for component in components:
            name = type(component).__name__
            if name == "At":
                target = clean_text(getattr(component, "qq", ""), 120)
                if target and self_id and target == self_id:
                    return True
            elif name == "AtAll":
                return True
            elif name == "Reply":
                sender = clean_text(getattr(component, "sender_id", ""), 120)
                if sender and self_id and sender == self_id:
                    return True
            elif name == "Plain":
                plain_parts.append(str(getattr(component, "text", "") or ""))
        raw_text = "".join(plain_parts).strip() or clean_text(ctx.message_text, 4000)
        for prefix in self._wake_prefixes():
            if prefix and raw_text.startswith(prefix):
                return True
        folded = raw_text.casefold()
        for keyword in self._group_capture_keywords():
            if keyword.casefold() in folded:
                return True
        return False

    def _wake_prefixes(self) -> list[str]:
        """读取宿主的唤醒前缀；上下文不可用时返回空列表，绝不抛错。"""
        context = getattr(self, "context", None)
        getter = getattr(context, "get_config", None)
        if not callable(getter):
            return []
        try:
            raw = getter()
        except Exception:  # pragma: no cover - 宿主上下文不可用
            return []
        values = raw.get("wake_prefix") if hasattr(raw, "get") else None
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            return []
        prefixes: list[str] = []
        for value in values:
            prefix = clean_text(value, 20)
            if prefix and prefix not in prefixes:
                prefixes.append(prefix)
        return prefixes

    def _group_capture_keywords(self) -> list[str]:
        """conversation_memory.group_capture_keywords：额外的「叫我」关键词。"""
        raw = self.config.get("conversation_memory.group_capture_keywords", [])
        if isinstance(raw, str):
            raw = [item for item in re.split(r"[,，;；\s]+", raw)]
        if not isinstance(raw, (list, tuple)):
            return []
        keywords: list[str] = []
        for item in raw:
            text = clean_text(item, 40)
            if text and text not in keywords:
                keywords.append(text)
        return keywords

    def _active_role_aliases(
        self,
        ctx: SessionContext | None = None,
        *,
        event: Any = None,
        req: Any = None,
    ) -> tuple[str, ...]:
        """Collect dynamic active role aliases (wake prefixes, group capture keywords, host metadata)."""
        generic = {"bot", "self", "assistant", "ai", "unknown", "none", "null"}
        aliases: list[str] = []

        def _add(raw_val: Any) -> None:
            if isinstance(raw_val, str):
                items: Any = [raw_val]
            elif isinstance(raw_val, (list, tuple, set)):
                items = raw_val
            else:
                return
            for item in items:
                cleaned = clean_text(item, 40)
                if cleaned and cleaned.casefold() not in generic and cleaned not in aliases:
                    aliases.append(cleaned)

        _add(self._wake_prefixes())
        _add(self._group_capture_keywords())
        if ctx is not None:
            _add(getattr(ctx, "bot_name", ""))
        for source in (event, req):
            if source is None:
                continue
            _add(getattr(source, "private_companion_role_aliases", None))
            _add(getattr(source, "role_aliases", None))
        return tuple(aliases[:16])

    def _portrait_owner_sensitivity_override(self, scope: Any) -> bool:
        return portrait_owner_sensitivity_override_enabled(self.config, scope=scope)

    @staticmethod
    def _extract_optional_laya_turn_bundle(event: Any = None, req: Any = None) -> Any:
        """Extract an authoritative shared Laya turn bundle via the single shared contract."""
        return extract_raw_laya_turn_bundle(event, req)

    @staticmethod
    def _is_canonical_chat_umo(session_id: str, scope: str, platform: str) -> bool:
        """Return True iff ``session_id`` is a canonical chat-window UMO matching ``scope`` and ``platform``."""
        sess = clean_text(session_id, 200)
        plat = clean_text(platform, 80)
        norm_scope = clean_text(scope, 40).lower()
        if not sess or not plat or norm_scope not in {"private", "group"}:
            return False
        sess_lower = sess.casefold()
        if sess_lower.startswith(
            ("private_companion:", "private_companion_v2:", "together_companion:", "external:")
        ):
            return False
        parts = sess.split(":", 2)
        if len(parts) != 3:
            return False
        umo_platform = parts[0].strip()
        umo_kind = parts[1].strip().casefold()
        umo_target = parts[2].strip()
        if not umo_platform or umo_platform.casefold() != plat.casefold():
            return False
        if not umo_kind or umo_kind in {"proactive", "synthetic", "journal", "internal", "unknown"}:
            return False
        if norm_scope == "private" and umo_kind == "groupmessage":
            return False
        if norm_scope == "group" and umo_kind == "friendmessage":
            return False
        placeholders = {"", "self", "bot", "bot_self", "unknown", "role", "none", "null"}
        if not umo_target or umo_target.casefold() in placeholders:
            return False
        return True

    async def _hot_path_regex_extraction_policy(self, ctx: SessionContext) -> tuple[str, bool, bool]:
        """Return ``(capture_mode, allow_regex_extraction, high_precision_only)``.

        When the LLM summarizer is active and healthy, hot-path regex profile and
        promise extraction is bypassed so Summarizer structured assertions and the
        ``remember`` tool remain authoritative. When the summarizer is explicitly
        disabled (outside ``rules_only``), only the high-precision subset runs.
        """
        capture_mode = clean_text(
            self.config.get("memory_capture.proposal_mode", "hybrid"), 32
        ).lower()
        if capture_mode not in {"hybrid", "summary_first", "explicit_only", "rules_only"}:
            capture_mode = "hybrid"
        if capture_mode in {"summary_first", "explicit_only"}:
            return capture_mode, False, False
        if capture_mode == "rules_only":
            return capture_mode, True, False
        llm_summarizer_healthy = await self._llm_summarizer_active_and_healthy(ctx)
        if llm_summarizer_healthy:
            return capture_mode, False, False
        summarizer_disabled = not self.config.bool("memory_summary.enabled", True)
        return capture_mode, True, summarizer_disabled

    async def _llm_summarizer_active_and_healthy(self, ctx: SessionContext) -> bool:
        """Return True when LLM summarization is enabled, healthy, and not in rules_only mode."""
        capture_mode = clean_text(
            self.config.get("memory_capture.proposal_mode", "hybrid"), 32
        ).lower()
        if capture_mode == "rules_only":
            return False
        if not self.config.bool("memory_summary.enabled", True):
            return False
        admission = getattr(self, "_summary_admission", None)
        if admission is not None and not admission.allows("", force=False):
            return False
        if bool(getattr(self, "_summary_provider_unhealthy", False)):
            return False
        raw_fallbacks = self.config.get("memory_summary.fallback_provider_ids")
        fallback_sig = (
            tuple(str(item) for item in raw_fallbacks)
            if isinstance(raw_fallbacks, (list, tuple))
            else str(raw_fallbacks or "")
        )
        cache_key = (
            clean_text(self.config.get("memory_summary.provider_id", ""), 160),
            fallback_sig,
            clean_text(ctx.session_id, 160),
            id(getattr(self, "context", None)),
        )
        cache = self.__dict__.get("_summary_provider_probe_cache")
        if not isinstance(cache, dict):
            cache = {}
            self._summary_provider_probe_cache = cache
        now = time.monotonic()
        cached = cache.get(cache_key)
        if cached is not None and (now - cached[0]) < 30.0:
            return cached[1]
        try:
            attempts = await self._summary_provider_attempts(ctx)
        except Exception:
            return False
        available = bool(attempts)
        if len(cache) >= 128:
            oldest_key = min(cache.items(), key=lambda entry: entry[1][0])[0]
            cache.pop(oldest_key, None)
        cache[cache_key] = (now, available)
        return available

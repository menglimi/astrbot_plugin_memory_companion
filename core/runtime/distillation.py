"""Post-summary persistence pipelines: interaction events, summary feedback, weight adjustment, evidence candidates, assertions, self experience, and knowledge graph indexing."""
from __future__ import annotations
import hashlib
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from ..assertions import (
    ASSERTION_MEMORY_TYPE,
    CROSS_SCENE_DIMENSIONS,
    MAX_ASSERTIONS_PER_BATCH,
    SITUATIONAL_ASSERTION_TTL_DAYS,
    assertion_is_promotable,
    assertion_is_short_term_visible,
    cardinality_for,
    normalize_assertion,
    normalize_epistemic_stance,
)
from ..astrbot_compat import logger
from ..emotion_event_contract import normalize_emotion_event
from ..first_person_verifier import (
    apply_first_person_verdict,
    is_durable_personal_assertion,
    verify_first_person_assertions,
)
from ..forward_extractor import timeline_row_has_forward
from ..models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clean_text,
    json_loads,
    stable_fingerprint,
    utc_now,
)
from ..portrait import (
    cross_scene_whitelisted_fact,
    escalate_memory_sensitivity,
    escalate_portrait_sensitivity,
)
from ..scope_envelope import ScopeEnvelope, normalize_persona_id
from ..source_surface import aggregate_source_surface
from ..summarizer import normalize_weight_adjustment
from ..summary_batches import SummarySessionRevisionMismatchError
from ..visibility import can_change_person_weight


class ServiceDistillationMixin:
    """Post-summary persistence pipelines: interaction events, summary feedback, weight adjustment, evidence candidates, assertions, self experience, and knowledge graph indexing."""

    async def _persist_summary_interaction_events(
        self,
        ctx: SessionContext,
        payload: dict[str, Any],
        batch_id: str,
        rows: list[dict[str, Any]],
    ) -> int:
        """Persist up to 2 grounded private-chat interaction_events into emotion_events."""
        if clean_text(ctx.scope, 24).lower() != "private" or not clean_text(ctx.user_id, 160):
            return 0
        raw_events = payload.get("interaction_events")
        if not isinstance(raw_events, list) or not raw_events:
            return 0
        row_by_id: dict[str, dict[str, Any]] = {}
        for row in rows or []:
            row_id = clean_text(row.get("id"), 160)
            event_type = clean_text(row.get("event_type"), 40)
            if not row_id or event_type == "bot_response" or row.get("subject_id") == "self":
                continue
            row_meta = json_loads(row.get("metadata"), {})
            if isinstance(row_meta, dict) and row_meta.get("forward_only"):
                continue
            row_by_id[row_id] = row
        if not row_by_id:
            return 0
        bot_id = self._bot_subject_id(ctx)
        safe_batch = clean_text(batch_id, 120) or "batch"
        stored = 0
        seen_types: set[str] = set()
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            event_type = clean_text(item.get("event_type"), 48).lower()
            if event_type not in self._SUMMARY_INTERACTION_EVENT_TYPES or event_type in seen_types:
                continue
            raw_refs = item.get("refs") or []
            if isinstance(raw_refs, str):
                raw_refs = [raw_refs]
            if not isinstance(raw_refs, list):
                continue
            cited = [row_by_id[clean_text(ref, 160)] for ref in raw_refs if clean_text(ref, 160) in row_by_id]
            if not cited:
                continue
            try:
                raw_intensity = float(item.get("intensity", 0.5))
                if isinstance(item.get("intensity"), bool) or not math.isfinite(raw_intensity):
                    raw_intensity = 0.5
            except (TypeError, ValueError):
                raw_intensity = 0.5
            norm_intensity = max(0.0, min(1.0, raw_intensity / 100.0 if raw_intensity > 1.0 else raw_intensity))
            try:
                raw_valence = float(item.get("valence", 0.0))
                if isinstance(item.get("valence"), bool) or not math.isfinite(raw_valence):
                    raw_valence = 0.0
            except (TypeError, ValueError):
                raw_valence = 0.0
            valence = max(-1.0, min(1.0, raw_valence))
            occurred_at = ""
            for cited_row in reversed(cited):
                occurred_at = clean_text(cited_row.get("occurred_at") or cited_row.get("created_at"), 80)
                if occurred_at:
                    break
            dedupe_key = f"summary:{safe_batch}:{event_type}"
            digest = hashlib.sha1(f"{ctx.session_id}|{dedupe_key}".encode("utf-8", errors="ignore")).hexdigest()[:20]
            event = normalize_emotion_event({
                "event_id": f"emo_{digest}",
                "trace_id": f"etr_{digest}",
                "producer_plugin": "memory_companion",
                "origin_kind": "summary_observation",
                "platform": ctx.platform,
                "bot_id": bot_id,
                "scope": "private",
                "session_id": ctx.session_id,
                "actor_ref": {"kind": "user", "id": ctx.user_id, "role": "speaker"},
                "target_ref": {"kind": "bot", "id": bot_id, "role": "bot_self"},
                "quoted_target_ref": {"kind": "unknown", "id": "", "role": ""},
                "event_type": event_type,
                "intensity": round(norm_intensity * 100.0, 2),
                "confidence": 0.78,
                "valence_hint": round(valence, 4),
                "arousal_hint": round(norm_intensity, 4),
                "vulnerability_hint": 0.5 if event_type in {"hurt", "comfort"} else 0.0,
                "source_rule": f"summary_observation:{event_type}",
                "occurred_at": occurred_at or utc_now(),
                "dedupe_key": dedupe_key,
                "privacy_level": "redacted",
                "status": "observed",
                "reason_codes": [event_type, "summary_observation"],
            }, producer_plugin="memory_companion")
            try:
                await self.store.upsert_emotion_event(event)
                seen_types.add(event_type)
                stored += 1
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 总结互动情绪事件写入失败（已跳过）: session=%s type=%s error=%s",
                    ctx.session_id, event_type, self._describe_exception(exc),
                )
            if stored >= 2:
                break
        return stored

    async def _apply_summary_memory_feedback(
        self,
        ctx: SessionContext,
        payload: dict[str, Any],
        batch_id: str,
        rows: list[dict[str, Any]],
    ) -> int:
        """Apply LLM-verified memory_feedback from summary batch under strict target & delta guardrails."""
        raw_feedback = payload.get("memory_feedback")
        if not isinstance(raw_feedback, list) or not raw_feedback:
            return 0
        allowed_targets: dict[str, str] = {}
        user_rows_by_id: dict[str, dict[str, Any]] = {}
        for row in rows or []:
            row_id = clean_text(row.get("id"), 160)
            event_type = clean_text(row.get("event_type"), 40)
            metadata = json_loads(row.get("metadata"), {})
            if event_type == "bot_response":
                state = metadata.get("memory_companion_injection_state") if isinstance(metadata, dict) else {}
                target_ids = state.get("feedback_target_memory_ids") if isinstance(state, dict) else []
                if isinstance(target_ids, list):
                    for mid in target_ids:
                        clean_mid = clean_text(mid, 120)
                        if clean_mid:
                            allowed_targets[clean_mid] = row_id or f"summary:{clean_text(batch_id, 80)}"
            elif row_id and row.get("subject_id") != "self":
                user_rows_by_id[row_id] = row
        if not allowed_targets or not user_rows_by_id:
            return 0
        valid_reactions = {"corrected", "denied", "awkward", "touched", "accepted", "comforted", "nostalgic"}
        updated = 0
        seen_memory_ids: set[str] = set()
        for item in raw_feedback[:4]:
            if not isinstance(item, dict):
                continue
            memory_id = clean_text(item.get("memory_id"), 120)
            reaction = clean_text(item.get("reaction"), 40).lower()
            if not memory_id or memory_id not in allowed_targets or memory_id in seen_memory_ids:
                continue
            if reaction not in valid_reactions:
                continue
            raw_refs = item.get("refs") or []
            if isinstance(raw_refs, str):
                raw_refs = [raw_refs]
            if not isinstance(raw_refs, list):
                continue
            cited_texts = [
                clean_text(user_rows_by_id[clean_text(ref, 160)].get("content"), 240)
                for ref in raw_refs
                if clean_text(ref, 160) in user_rows_by_id
            ]
            cited_texts = [text for text in cited_texts if text]
            if not cited_texts:
                continue
            deltas = self._reaction_feedback_deltas(reaction)
            try:
                ok = await self.store.update_memory_reaction_feedback(
                    memory_id,
                    reaction=reaction,
                    evidence="；".join(cited_texts[:2])[:400],
                    source_id=allowed_targets[memory_id],
                    mention_delta=deltas["mention"],
                    confidence_delta=deltas["confidence"],
                    emotional_delta=deltas["emotional"],
                )
                seen_memory_ids.add(memory_id)
                updated += int(bool(ok))
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 总结记忆反馈写入失败（已跳过）: session=%s memory=%s error=%s",
                    ctx.session_id, memory_id, self._describe_exception(exc),
                )
        return updated

    async def _apply_summary_weight_adjustment(
        self,
        ctx: SessionContext,
        payload: dict[str, Any],
        batch_id: str,
        rows: list[dict[str, Any]],
        *,
        evidence_gate_passed: bool = True,
    ) -> dict[str, Any]:
        """Apply LLM-verified Rule 29 ``weight_adjustment`` under H6, idempotency & group speaker guards."""
        if not evidence_gate_passed or not self.config.bool("persona_memory.weight_enabled", True):
            return {"ok": False, "applied": False, "action": "none", "code": "person_weight_disabled"}
        wa = normalize_weight_adjustment((payload or {}).get("weight_adjustment"))
        action = wa["action"]
        if action == "none":
            return {"ok": False, "applied": False, "action": "none", "code": "no_weight_adjustment"}
        clean_batch = clean_text(batch_id, 120)
        applied_batches = getattr(self, "_applied_weight_adjustment_batches", None)
        if not isinstance(applied_batches, set):
            applied_batches = set()
            self._applied_weight_adjustment_batches = applied_batches
        if clean_batch and clean_batch in applied_batches:
            return {"ok": False, "applied": False, "action": action, "code": "already_applied"}

        scope = clean_text(getattr(ctx, "scope", ""), 24).lower()
        user_id = clean_text(getattr(ctx, "user_id", ""), 120)
        if scope == "group":
            row_user_ids = {
                clean_text(row.get("subject_id"), 120)
                for row in (rows or [])
                if isinstance(row, dict)
                and clean_text(row.get("event_type"), 40).lower() == "user_message"
                and clean_text(row.get("subject_id"), 120) not in {"", "self"}
            }
            candidate_target = clean_text(wa.get("target"), 120)
            if candidate_target and candidate_target in row_user_ids:
                user_id = candidate_target
            elif len(row_user_ids) == 1 and candidate_target.lower() in {"", "speaker"}:
                user_id = next(iter(row_user_ids))
            else:
                return {
                    "ok": False,
                    "applied": False,
                    "action": action,
                    "code": "group_target_ambiguous_or_not_speaker",
                }
        if not user_id:
            return {"ok": False, "applied": False, "action": action, "code": "user_required"}

        platform = clean_text(getattr(ctx, "platform", ""), 40)
        bot_id = self._bot_subject_id(ctx)
        current = await self.store.person_weight(
            user_id=user_id,
            platform=platform,
            bot_id=bot_id,
        )
        try:
            current_weight = int(current.get("weight") or 0)
        except (TypeError, ValueError):
            current_weight = 0
        if action == "boost":
            op = "set"
            target_weight: int | None = min(95, max(current_weight + 8, 25))
        elif action == "demote":
            op = "set"
            target_weight = max(1, current_weight - 15) if current_weight > 1 else current_weight
        else:  # forget
            op = "reset"
            target_weight = None
        decision = can_change_person_weight(
            ctx,
            self.config,
            action=op,
            target_weight=target_weight,
            current_weight=current_weight,
            weight_adjustment=wa,
        )
        if not decision.allowed:
            return {
                "ok": False,
                "applied": False,
                "action": action,
                "code": decision.code,
                "message": decision.reason,
                "weight": current_weight,
            }
        try:
            if op == "reset":
                await self.store.set_person_weight(
                    user_id=user_id, correction=0, platform=platform, bot_id=bot_id
                )
                info = await self.store.person_weight(
                    user_id=user_id, platform=platform, bot_id=bot_id, max_age_seconds=0
                )
            else:
                info = await self.store.set_person_weight(
                    user_id=user_id,
                    weight=int(target_weight),
                    platform=platform,
                    bot_id=bot_id,
                )
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 总结结构化分量更新失败（已跳过）: session=%s action=%s error=%s",
                ctx.session_id, action, self._describe_exception(exc),
            )
            return {"ok": False, "applied": False, "action": action, "code": "weight_update_failed"}
        if clean_batch:
            if len(applied_batches) >= 512:
                applied_batches.clear()
            applied_batches.add(clean_batch)
        after_weight = int((info or {}).get("weight") or (0 if target_weight is None else target_weight))
        logger.info(
            "[MemoryCompanion] 总结结构化分量调整已应用: session=%s batch=%s user=%s action=%s %s->%s",
            ctx.session_id,
            clean_batch[:80],
            user_id,
            action,
            current_weight,
            after_weight,
        )
        return {
            "ok": True,
            "applied": True,
            "action": action,
            "wa_action": action,
            "before": current_weight,
            "after": after_weight,
            "target": user_id,
            "reason": wa.get("reason", ""),
            **self._weight_public(info),
            "correction": int((info or {}).get("correction") or 0),
        }

    async def _store_summary_evidence_candidate(
        self,
        ctx: SessionContext,
        batch_id: str,
        rows: list[dict[str, Any]],
        payload: dict[str, Any] | None,
        feedback: str,
        *,
        mark_timeline_summarized: bool = True,
        lease_token: str = "",
        expected_session_revision: int | None = None,
    ) -> str:
        """Keep a batch whose summary could not be validated instead of freezing it.

        Quarantine is the right answer only when the provider itself is broken.
        When the model did return a body, discarding it lost the conversation for
        good: the batch kept owning its events, so those messages could never
        reach memory and their timeline rows could never be cleaned up either.
        The batch is therefore stored as a pending evidence candidate -- visible
        in the panel and reviewable, but never injected as a stable memory.
        """
        body = self.summarizer.compose_memory_content(payload or {})
        candidate_occurred_at = clean_text(
            (rows[-1].get("occurred_at") if rows else "")
            or (rows[0].get("occurred_at") if rows else ""),
            80,
        )
        valid_days = max(
            1,
            self.config.int("memory_summary.candidate_valid_days", 30),
        )
        candidate_evidence = "\n".join(
            clean_text(row.get("content"), 220)
            for row in rows[: self.config.int("memory_summary.evidence_events", 12)]
            if clean_text(row.get("content"), 220)
        )
        candidate_sensitivity = escalate_memory_sensitivity(
            (payload or {}).get("sensitivity"),
            f"{body}\n{candidate_evidence}",
            scope=ctx.scope,
            portrait_allow_owner_sensitivity_override=self._portrait_owner_sensitivity_override(
                ctx.scope
            ),
        )
        batch_image_refs = self._collect_batch_image_refs(rows, payload)
        record = MemoryRecord(
            id=self.stable_id("summary_batch", batch_id),
            memory_type="conversation_summary",
            subject=self._bot_entity(ctx) if ctx.scope == "group" else EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="conversation_partner"),
            object=EntityRef(kind="group", id=ctx.group_id, name=ctx.group_name, role="group") if ctx.scope == "group" else self._bot_entity(ctx),
            scope=ctx.scope,
            session_id=ctx.session_id,
            platform=ctx.platform,
            group_id=ctx.group_id,
            visibility="group_public" if ctx.scope == "group" else "private_pair",
            sayability="direct",
            reality_level="llm_summary",
            lifecycle="short_term_candidate",
            content=body,
            evidence=candidate_evidence,
            confidence=0.4,
            importance=0.3,
            subject_person_id=ctx.subject_person_id,
            identity_assurance=ctx.identity_assurance,
            review_status="pending",
            tags=["summary", "evidence_candidate", "summary_validation_failed", ctx.scope],
            owner_bot_id=self._bot_subject_id(ctx),
            valid_to=(datetime.now(timezone.utc) + timedelta(days=valid_days)).isoformat(timespec="seconds"),
            occurred_at=candidate_occurred_at,
            durability="short",
            sensitivity=candidate_sensitivity,
            metadata={
                "summary_batch_id": batch_id,
                "summary_event_count": len(rows),
                **({"image_refs": batch_image_refs} if batch_image_refs else {}),
                **aggregate_source_surface(rows, **self._source_surface_rules()),
                "degraded_summary": True,
                "evidence_gate_passed": False,
                "summary_quality": "degraded",
                "summary_validation_error": clean_text(feedback, 1800),
                "quality_warnings": list(
                    (payload or {}).get("_quality_warnings")
                    or (payload or {}).get("_validation_warnings")
                    or []
                ),
                "summary_refs": (payload or {}).get("summary_refs", []),
                "key_facts_with_refs": (payload or {}).get("key_facts_with_refs", []),
                "topics": (payload or {}).get("topics", []),
                **self._extract_summary_emotion_metadata(payload),
                **self._extract_summary_governance_metadata(payload, rows, ctx),
                "raw_timeline_preserved": True,
                "owner_bot_id": self._bot_subject_id(ctx),
                "policy_version": "memory_capture_v1",
                "source_event_ids": [
                    clean_text(row.get("id"), 160)
                    for row in rows
                    if clean_text(row.get("id"), 160)
                ],
            },
        )
        try:
            memory_id = await self.store.finish_summary_batch(
                batch_id,
                [str(row["id"]) for row in rows],
                record=record,
                mark_timeline=mark_timeline_summarized,
                lease_token=lease_token,
                expected_session_revision=expected_session_revision,
            )
        except SummarySessionRevisionMismatchError as exc:
            logger.info(
                "[MemoryCompanion] 会话检查点已回滚，放弃过期候选总结提交: session=%s batch=%s expected_rev=%s current_rev=%s",
                ctx.session_id,
                batch_id,
                exc.expected_revision,
                exc.current_revision,
            )
            return ""
        await self._persist_assertions(ctx, payload or {}, memory_id, rows)
        self._schedule_person_weight_refresh(
            self._collect_summary_person_weight_keys(ctx, record, rows, payload or {})
        )
        await self._bind_summary_image_assets(
            ctx,
            rows,
            payload or {},
            memory_id,
            fallback_content=body,
        )
        logger.warning(
            "[MemoryCompanion] 阶段总结已降级为待复核候选: session=%s batch=%s memory=%s",
            ctx.session_id, batch_id, memory_id,
        )
        return memory_id

    async def _persist_assertions(
        self,
        ctx: SessionContext,
        payload: dict[str, Any],
        summary_memory_id: str,
        rows: list[dict[str, Any]],
        *,
        active_assertions: list[dict[str, Any]] | None = None,
    ) -> list[str]:
        """Store what this window says is true about the person, merged by slot.

        A summary records what was discussed; an assertion records what is
        true, which is the only part a later conversation can be answered from.
        Both come out of the single summary call, so this adds no latency and
        no extra model cost.

        Failures are contained on purpose: a summary that has already landed
        must never be retried or rolled back because one assertion could not be
        stored.
        """
        from ..first_person_verifier import (
            FirstPersonVerdict,
            VERDICT_DOWNGRADE_SITUATIONAL,
            apply_first_person_verdict,
            is_durable_personal_assertion,
            verify_first_person_assertions,
        )
        if not self.config.bool("memory_assertions.enabled", True):
            return []
        raw = payload.get("assertions")
        if not isinstance(raw, list) or not raw:
            return []
        limit = max(1, self.config.int("memory_assertions.max_per_batch", MAX_ASSERTIONS_PER_BATCH))
        row_by_id = {
            clean_text(row.get("id"), 160): row
            for row in rows
            if clean_text(row.get("id"), 160)
        }
        allowed_active_by_subject: dict[str, set[str]] = {}
        for active_item in active_assertions or []:
            if not isinstance(active_item, dict):
                continue
            aid = clean_text(active_item.get("memory_id") or active_item.get("id"), 120)
            asub = clean_text(active_item.get("subject_id"), 120)
            if aid and asub:
                allowed_active_by_subject.setdefault(asub, set()).add(aid)
        stored: list[str] = []
        promoted = 0
        portrait_batches: dict[str, tuple[SessionContext, list[dict[str, Any]]]] = {}
        assertion_weight_keys: list[tuple[str, str, str]] = []
        normalized_batch: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for item in raw[:limit]:
            assertion = normalize_assertion(item)
            if assertion:
                normalized_batch.append((item, assertion))
        if not normalized_batch:
            return []
        fp_verdicts: dict[int, Any] = {}
        needs_fp_check = any(is_durable_personal_assertion(a) for _, a in normalized_batch)
        if needs_fp_check:
            fp_provider = None
            fp_provider_id = ""
            distinct_speakers = {
                clean_text(r.get("subject_id"), 160)
                for r in rows
                if clean_text(r.get("event_type"), 40) == "user_message"
                and clean_text(r.get("subject_id"), 160)
            }
            if ctx.scope == "group" or len(distinct_speakers) > 1:
                try:
                    attempts = await self._summary_provider_attempts(ctx)
                    for att in attempts or ():
                        if isinstance(att, dict) and att.get("provider") is not None:
                            fp_provider = att.get("provider")
                            fp_provider_id = clean_text(att.get("provider_id"), 160)
                            break
                except Exception:
                    fp_provider = None
            try:
                fp_verdicts = await verify_first_person_assertions(
                    [a for _, a in normalized_batch],
                    rows,
                    is_group=(ctx.scope == "group"),
                    default_private_user_id=ctx.user_id if ctx.scope != "group" else "",
                    provider=fp_provider,
                    provider_id=fp_provider_id,
                    structured_output_mode=clean_text(
                        self.config.get("memory_summary.structured_output_mode", "auto"), 32
                    ),
                    usage_recorder=self._record_token_usage,
                )
            except Exception:
                # Fail-closed: never promote durable personal assertions when verification fails.
                fp_verdicts = {
                    idx: FirstPersonVerdict(
                        candidate_id=f"cand_{idx}",
                        verdict=VERDICT_DOWNGRADE_SITUATIONAL,
                        speaker_verified=False,
                        direct_quote="",
                        reason="核验异常保守降级",
                        source="fallback",
                    )
                    for idx, (_, a) in enumerate(normalized_batch)
                    if is_durable_personal_assertion(a)
                }
        for batch_idx, (item, assertion) in enumerate(normalized_batch):
            assertion = apply_first_person_verdict(assertion, fp_verdicts.get(batch_idx))
            cited = [row_by_id[ref] for ref in assertion["refs"] if ref in row_by_id]
            if not cited or any(ref not in row_by_id for ref in assertion["refs"]):
                continue
            if self.summarizer.citation_check(assertion["value"], cited)[0] != "supported":
                continue
            subject_ctx = self._assertion_subject_context(ctx, assertion, cited)
            if subject_ctx is None:
                continue
            evidence = [
                clean_text(row.get("content"), 2000)
                for row in cited
                if clean_text(row.get("content"), 2000)
            ]
            has_forward = any(
                timeline_row_has_forward(
                    row,
                    json_loads(row.get("metadata"), {})
                    if not isinstance(row.get("metadata"), dict)
                    else row.get("metadata"),
                )
                for row in cited
            )
            promotable = assertion_is_promotable(
                assertion, evidence, has_forward=has_forward
            )
            short_term_visible = (
                (not promotable)
                and assertion_is_short_term_visible(
                    assertion, evidence, has_forward=has_forward
                )
            )
            allowed_subject_ids = allowed_active_by_subject.get(
                clean_text(subject_ctx.user_id, 120), set()
            )
            if promotable and allowed_subject_ids:
                explicit_supersedes = [
                    sid
                    for sid in (assertion.get("supersedes_ids") or [])
                    if sid in allowed_subject_ids
                ][:4]
                raw_merge_id = clean_text(assertion.get("merges_with_id"), 120)
                explicit_merge_id = raw_merge_id if raw_merge_id in allowed_subject_ids else ""
            else:
                explicit_supersedes = []
                explicit_merge_id = ""
            cited_occurred_at = ""
            for row in reversed(cited):
                cited_occurred_at = clean_text(row.get("occurred_at") or row.get("created_at"), 80)
                if cited_occurred_at:
                    break
            record = self._assertion_record(
                subject_ctx,
                assertion,
                summary_memory_id,
                evidence,
                promotable,
                short_term_visible=short_term_visible,
                occurred_at=cited_occurred_at,
                summary_sensitivity=clean_text(payload.get("sensitivity"), 24),
                explicit_supersedes_ids=explicit_supersedes,
                explicit_merges_with_id=explicit_merge_id,
            )
            try:
                result = await self.store.upsert_assertion(record)
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 断言写入失败，已跳过该条: session=%s dimension=%s error=%s",
                    ctx.session_id, assertion["dimension"], self._describe_exception(exc),
                )
                continue
            if not result.get("ok"):
                continue
            stored_id = clean_text(result.get("memory_id"), 120)
            if stored_id:
                stored.append(stored_id)
                if clean_text(getattr(record.subject, "kind", ""), 24).lower() == "user":
                    assertion_uid = clean_text(getattr(record.subject, "id", ""), 120)
                    if assertion_uid and assertion_uid.casefold() != "self":
                        assertion_weight_keys.append(
                            (
                                clean_text(record.owner_bot_id, 120),
                                clean_text(record.platform, 40),
                                assertion_uid,
                            )
                        )
                if result.get("created") or result.get("semantic_merged") or result.get("content_changed"):
                    try:
                        stored_record = await self.store.get_memory(stored_id)
                    except Exception:
                        stored_record = None
                    self._schedule_memory_embedding(stored_id, stored_record or record)
            if promotable:
                promoted += 1
                batch_key = clean_text(subject_ctx.user_id, 120)
                if batch_key:
                    bucket = portrait_batches.setdefault(batch_key, (subject_ctx, []))
                    bucket[1].append({"assertion": assertion, "evidence": evidence})
        if portrait_batches and getattr(self, "portraits", None) is not None:
            for subject_ctx, verified_items in portrait_batches.values():
                try:
                    await self.portraits.record_verified_assertions(
                        subject_ctx,
                        verified_items,
                        summary_memory_id=summary_memory_id,
                    )
                except Exception as exc:
                    logger.warning(
                        "[MemoryCompanion] 断言同步画像失败，已跳过: session=%s user=%s error=%s",
                        ctx.session_id,
                        clean_text(subject_ctx.user_id, 120),
                        self._describe_exception(exc),
                    )
        if assertion_weight_keys:
            self._schedule_person_weight_refresh(assertion_weight_keys)
        if stored:
            logger.info(
                "[MemoryCompanion] 已提炼断言: session=%s stored=%s promoted=%s",
                ctx.session_id, len(stored), promoted,
            )
        return stored

    def _assertion_subject_context(
        self,
        ctx: SessionContext,
        assertion: dict[str, Any],
        cited: list[dict[str, Any]],
    ) -> SessionContext | None:
        """Bind a personal assertion to its cited speaker, including group turns."""
        about_who = clean_text(assertion.get("about_who"), 40).lower()
        if about_who and about_who != "speaker_self":
            return None
        subject = clean_text(assertion.get("subject"), 160).casefold()
        speakers: dict[str, str] = {}
        for row in cited:
            if clean_text(row.get("event_type"), 40) != "user_message":
                continue
            row_meta = row.get("metadata")
            if not isinstance(row_meta, dict):
                row_meta = json_loads(row_meta, {})
                if not isinstance(row_meta, dict):
                    row_meta = {}
            actor_id = clean_text(row.get("subject_id"), 160)
            actor_name = clean_text(
                row.get("subject_name") or row_meta.get("sender_name"),
                160,
            )
            # Older private timeline rows may omit the actor, but the pair still
            # identifies them. Group rows need an explicit speaker.
            if not actor_id and ctx.scope != "group":
                actor_id, actor_name = ctx.user_id, ctx.user_name
            if not actor_id:
                continue
            aliases = {actor_id.casefold(), actor_name.casefold()}
            raw_sender_name = clean_text(row_meta.get("raw_sender_name"), 160)
            if raw_sender_name:
                aliases.add(raw_sender_name.casefold())
            if actor_id == ctx.user_id:
                aliases.add(clean_text(ctx.user_name, 160).casefold())
            if subject in aliases and subject:
                if ctx.scope != "group" and actor_id != ctx.user_id:
                    continue
                if self.summarizer.citation_check(assertion["value"], [row])[0] == "supported":
                    speakers[actor_id] = actor_name or (ctx.user_name if actor_id == ctx.user_id else actor_id)
        if len(speakers) != 1:
            return None
        actor_id, actor_name = next(iter(speakers.items()))
        if actor_id != ctx.user_id:
            return replace(
                ctx,
                user_id=actor_id,
                user_name=actor_name,
                subject_person_id="",
                identity_assurance="",
            )
        return replace(ctx, user_id=actor_id, user_name=actor_name)

    def _assertion_record(
        self,
        ctx: SessionContext,
        assertion: dict[str, Any],
        summary_memory_id: str,
        evidence: list[str],
        promotable: bool,
        *,
        short_term_visible: bool = False,
        occurred_at: str = "",
        summary_sensitivity: str = "",
        explicit_supersedes_ids: list[str] | None = None,
        explicit_merges_with_id: str = "",
    ) -> MemoryRecord:
        """Build one assertion row, scoped exactly like the conversation it came from.

        Visibility mirrors the source window: a fact distilled from a private
        chat stays inside that private pair, so no later step can surface it in
        a group.  Only the already-whitelisted preference dimensions are marked
        cross-scene, and only for the user themselves.
        """
        dimension = assertion["dimension"]
        value = assertion["value"]
        qualifier = assertion["qualifier"]
        content = f"{qualifier}：{value}" if qualifier else value
        owner_sensitivity_override = self._portrait_owner_sensitivity_override(ctx.scope)
        portrait_sensitivity = escalate_portrait_sensitivity(
            assertion.get("sensitivity"),
            f"{value} {content}",
            scope=ctx.scope,
            portrait_allow_owner_sensitivity_override=owner_sensitivity_override,
        )
        strict_portrait_sensitivity = escalate_portrait_sensitivity(
            assertion.get("sensitivity"),
            f"{value} {content}",
            scope=ctx.scope,
            portrait_allow_owner_sensitivity_override=False,
        )
        llm_cross_scene = assertion.get("cross_scene_safe")
        if not isinstance(llm_cross_scene, bool):
            llm_cross_scene = None
        if ctx.scope == "group" or strict_portrait_sensitivity != "low" or llm_cross_scene is False:
            cross_scene = False
        elif dimension in CROSS_SCENE_DIMENSIONS:
            cross_scene = True
        elif llm_cross_scene is True:
            cross_scene = cross_scene_whitelisted_fact(
                dimension=dimension,
                claim_summary=content,
                sensitivity=strict_portrait_sensitivity,
                source_scope="private",
                llm_cross_scene_safe=llm_cross_scene,
            )
        else:
            cross_scene = False
        assertion_memory_floor = "private" if portrait_sensitivity == "high" else "internal"
        memory_sensitivity = escalate_memory_sensitivity(
            summary_sensitivity,
            f"{content}\n" + "\n".join(evidence[:3]),
            scope=ctx.scope,
            floor=assertion_memory_floor,
            portrait_allow_owner_sensitivity_override=owner_sensitivity_override,
        )
        short_term_auto = (not promotable) and bool(short_term_visible)
        visible_auto = promotable or short_term_auto
        valid_to = (
            (datetime.now(timezone.utc) + timedelta(days=SITUATIONAL_ASSERTION_TTL_DAYS)).isoformat(
                timespec="seconds"
            )
            if short_term_auto
            else ""
        )
        profile_state = (
            "active" if promotable else ("short_term_active" if short_term_auto else "candidate")
        )
        quality_score = 0.78 if promotable else (0.68 if short_term_auto else 0.5)
        extra_meta: dict[str, Any] = {
            "portrait_sensitivity": portrait_sensitivity,
        }
        if qualifier:
            extra_meta["assertion_qualifier"] = qualifier
        if assertion.get("epistemic_stance"):
            extra_meta["epistemic_stance"] = assertion["epistemic_stance"]
        if assertion.get("about_who"):
            extra_meta["about_who"] = assertion["about_who"]
        if llm_cross_scene is not None:
            extra_meta["llm_cross_scene_safe"] = llm_cross_scene
        if promotable and explicit_supersedes_ids:
            extra_meta["assertion_supersedes_ids"] = list(explicit_supersedes_ids)[:4]
        if promotable and explicit_merges_with_id:
            extra_meta["assertion_merges_with_id"] = clean_text(explicit_merges_with_id, 120)
        if short_term_auto:
            extra_meta["situational_ttl_days"] = SITUATIONAL_ASSERTION_TTL_DAYS
        persona_id = normalize_persona_id(getattr(ctx, "persona_id", ""))
        return MemoryRecord(
            id=self.stable_id(
                "assertion", self._bot_subject_id(ctx), ctx.platform, ctx.scope,
                ctx.session_id, ctx.user_id, dimension, assertion["polarity"],
                *([qualifier] if qualifier else []),
                *([f"persona:{persona_id}"] if persona_id else []),
                value, summary_memory_id,
            ),
            memory_type=ASSERTION_MEMORY_TYPE,
            subject=EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="assertion_subject"),
            object=self._bot_entity(ctx),
            scope=ctx.scope,
            session_id=ctx.session_id,
            platform=ctx.platform,
            group_id=ctx.group_id,
            visibility="private_pair" if ctx.scope != "group" else "group_public",
            sayability="direct",
            reality_level="llm_assertion",
            lifecycle="stable_memory" if promotable else "short_term_candidate",
            content=content,
            evidence="\n".join(evidence),
            confidence=quality_score,
            importance=0.6 if promotable else (0.55 if short_term_auto else 0.3),
            review_status="auto" if visible_auto else "pending",
            tags=[
                "assertion",
                dimension,
                assertion["polarity"],
                "long_term" if promotable else ("short_term_situational" if short_term_auto else "evidence_candidate"),
            ],
            owner_bot_id=self._bot_subject_id(ctx),
            subject_person_id=ctx.subject_person_id,
            identity_assurance=ctx.identity_assurance,
            valid_to=valid_to,
            occurred_at=occurred_at,
            durability="normal" if promotable else "short",
            sensitivity=memory_sensitivity,
            metadata={
                "profile_dimension": dimension,
                "profile_polarity": assertion["polarity"],
                "profile_value": value,
                "normalized_value": assertion["normalized_value"],
                "profile_cardinality": cardinality_for(dimension),
                "profile_state": profile_state,
                "assertion_durability": assertion["durability"],
                "assertion_evidence_refs": list(assertion["refs"]),
                "assertion_source_summary_id": summary_memory_id,
                "assertion_cross_scene": cross_scene,
                "assertion_extractor": "summary_assertion_v1",
                "extraction_quality_score": quality_score,
                "owner_bot_id": self._bot_subject_id(ctx),
                "persona_id": persona_id,
                "policy_version": "memory_assertion_v1",
                **extra_meta,
            },
        )

    async def _record_self_experience(
        self,
        ctx: SessionContext,
        rows: list[dict[str, Any]],
        payload: dict[str, Any],
        summary_memory_id: str,
    ) -> int:
        """把 Bot 视角的脱敏经历写成 bot_self 记忆，让她在别的会话里也能想起自己经历过什么。"""
        if not self.config.bool("memory_summary.self_experience_enabled", True):
            return 0
        if isinstance(payload, dict) and (
            payload.get("transient_tool_failure") is True
            or normalize_epistemic_stance(payload.get("summary_epistemic_stance")) == "hypothetical"
        ):
            return 0
        text = clean_text(
            (payload or {}).get("self_experience"),
            self.config.int("memory_summary.self_experience_max_chars", 200),
        )
        if len(text) < 8:
            return 0
        if self.summarizer._looks_like_prompt_injection(text):
            return 0
        current_bot_id = self._bot_subject_id(ctx)
        occurred_at = ""
        for row in reversed(rows or []):
            occurred_at = clean_text(row.get("occurred_at") or row.get("created_at"), 80)
            if occurred_at:
                break
        if ctx.scope == "group":
            target = EntityRef(kind="group", id=ctx.group_id, name=ctx.group_name, role="group")
        else:
            target = EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="user")
        record = MemoryRecord(
            id=self.stable_id("self_experience", ctx.session_id, summary_memory_id, text),
            memory_type="self_action",
            subject=self._bot_entity(ctx),
            object=target,
            scope=ctx.scope or "private",
            session_id=ctx.session_id,
            platform=ctx.platform,
            group_id=ctx.group_id,
            visibility="bot_self",
            sayability="indirect",
            reality_level="bot_action",
            lifecycle="stable_memory",
            content=text,
            evidence=text,
            confidence=0.8,
            importance=0.58,
            review_status="auto",
            tags=["self_experience", ctx.scope or "private"],
            metadata={
                "self_experience": True,
                "source_summary_id": summary_memory_id,
                "owner_bot_id": current_bot_id,
                "persona_id": clean_text(ctx.persona_id, 96),
                "origin_scope": ctx.scope,
            },
            occurred_at=occurred_at,
            source_plugin="memory_companion",
        )
        try:
            self.importance.calibrate(record, source="self_experience")
            memory_id = await self.store.insert_memory(record)
            self._schedule_memory_embedding(memory_id, record)
            return 1
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 自身经历写入失败: session=%s error=%s",
                ctx.session_id,
                exc,
            )
            return 0

    async def _record_verified_group_bot_self_facts(
        self,
        ctx: SessionContext,
        rows: list[dict[str, Any]],
        payload: dict[str, Any],
        summary_memory_id: str,
    ) -> int:
        if ctx.scope != "group":
            return 0
        facts = payload.get("bot_self_facts") if isinstance(payload, dict) else None
        if not isinstance(facts, list):
            return 0

        current_bot_id = self._bot_subject_id(ctx)
        bot_rows: dict[str, dict[str, Any]] = {}
        for row in rows:
            event_id = clean_text(row.get("id"), 160)
            event_type = clean_text(row.get("event_type"), 40).lower()
            subject_id = clean_text(row.get("subject_id"), 120)
            if not event_id or event_type != "bot_response":
                continue
            if subject_id and subject_id not in {"self", current_bot_id}:
                continue
            bot_rows[event_id] = row

        created = 0
        for item in facts[:4]:
            if not isinstance(item, dict):
                continue
            event_id = clean_text(item.get("event_id") or item.get("source_event_id"), 160)
            source_row = bot_rows.get(event_id)
            if source_row is None:
                continue
            fact = clean_text(item.get("fact") or item.get("content"), 220)
            if len(fact) < 4 or self.summarizer._looks_like_prompt_injection(fact):
                continue
            kind = clean_text(item.get("kind"), 24).lower()
            if kind not in {"schedule", "commitment", "action"}:
                kind = "schedule"
            memory_type = "schedule_fragment" if kind == "schedule" else "self_action"
            evidence = clean_text(source_row.get("content"), 700)
            if not evidence or not self.summarizer._bot_self_fact_supported_by_evidence(fact, evidence):
                continue
            record = MemoryRecord(
                id=self.stable_id("group_bot_self_fact", ctx.session_id, event_id, kind, fact),
                memory_type=memory_type,
                subject=self._bot_entity(ctx),
                object=EntityRef(kind="group", id=ctx.group_id, name=ctx.group_name, role="group"),
                scope="group",
                session_id=ctx.session_id,
                platform=ctx.platform,
                message_id=event_id,
                group_id=ctx.group_id,
                visibility="bot_self",
                sayability="direct",
                reality_level="bot_action",
                lifecycle="stable_memory",
                content=fact,
                evidence=evidence,
                confidence=0.55 if bool((payload or {}).get("transient_tool_failure")) else 0.86,
                importance=0.42 if bool((payload or {}).get("transient_tool_failure")) else 0.6,
                review_status="pending" if bool((payload or {}).get("transient_tool_failure")) else "auto",
                tags=(
                    ["bot_self_fact", "group_origin", kind, "transient_tool_failure"]
                    if bool((payload or {}).get("transient_tool_failure"))
                    else ["bot_self_fact", "group_origin", kind]
                ),
                metadata={
                    "verified_bot_self_fact": True,
                    "direct_bot_response": True,
                    "source_event_id": event_id,
                    "source_summary_id": summary_memory_id,
                    "group_origin": ctx.group_id,
                    "fact_kind": kind,
                    "owner_bot_id": current_bot_id,
                    **(
                        {
                            "transient_tool_failure": True,
                            "affected_tools": list((payload or {}).get("affected_tools") or [])[:12],
                        }
                        if bool((payload or {}).get("transient_tool_failure"))
                        else {}
                    ),
                },
                durability="short" if bool((payload or {}).get("transient_tool_failure")) else "normal",
                valid_to=(
                    (datetime.now(timezone.utc) + timedelta(days=14)).isoformat(timespec="seconds")
                    if bool((payload or {}).get("transient_tool_failure"))
                    else ""
                ),
                occurred_at=clean_text(source_row.get("occurred_at") or source_row.get("created_at"), 80),
                source_plugin="memory_companion",
            )
            try:
                self.importance.calibrate(record, source="verified_group_bot_fact")
                if bool((payload or {}).get("transient_tool_failure")):
                    record.importance = min(float(record.importance or 0.0), 0.42)
                    record.durability = "short"
                memory_id = await self.store.insert_memory(record)
                self._schedule_memory_embedding(memory_id, record)
                created += 1
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 群聊 Bot 自身事实写入失败: session=%s event=%s error=%s",
                    ctx.session_id,
                    event_id,
                    exc,
                )
        return created

    async def _index_summary_knowledge_graph(
        self,
        ctx: SessionContext,
        record: MemoryRecord,
        payload: dict[str, Any],
        memory_id: str,
    ) -> None:
        if not self.config.bool("knowledge_graph.enabled", True):
            return
        try:
            indexed = await self._index_summary_knowledge_graph_inner(ctx, record, payload, memory_id)
            if indexed:
                logger.info(
                    "[MemoryCompanion] 已写入知识图谱关联: session=%s memory=%s edges=%s",
                    ctx.session_id,
                    memory_id,
                    indexed,
                )
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 知识图谱关联写入失败: session=%s memory=%s error=%s",
                ctx.session_id,
                memory_id,
                exc,
                exc_info=True,
            )

    async def _index_summary_knowledge_graph_inner(
        self,
        ctx: SessionContext,
        record: MemoryRecord,
        payload: dict[str, Any],
        memory_id: str,
    ) -> int:
        topics = self._kg_list(payload.get("topics"), limit=8, item_limit=80)
        key_facts = self._kg_list(payload.get("key_facts"), limit=10, item_limit=180)
        participants = self._kg_list(payload.get("participants"), limit=12, item_limit=80)
        associations = self._kg_associations(payload.get("associations"))
        if ctx.scope == "private" and (ctx.user_name or ctx.user_id):
            participants = self._kg_unique([ctx.user_name or ctx.user_id, *participants], limit=12)
        if not topics and not key_facts and not participants and not associations:
            mark_fn = getattr(self.store, "mark_memory_kg_indexed", None)
            if callable(mark_fn) and memory_id:
                await mark_fn(memory_id, self.KG_INDEXED_VERSION)
            return 0

        scope = ctx.scope
        session_id = ctx.session_id
        group_id = ctx.group_id
        kg_env = ScopeEnvelope.from_record(record)
        ctx_env = ScopeEnvelope.from_context(ctx, owner_bot_id=self._bot_subject_id(ctx))
        kg_owner_bot_id = kg_env.owner_bot_id or ctx_env.owner_bot_id
        kg_persona_id = kg_env.persona_id or ctx_env.persona_id
        kg_visibility = kg_env.visibility or (
            "group_public" if scope == "group" else ("private_pair" if scope == "private" else "")
        )
        memory_label = clean_text(record.content, 120) or memory_id
        window_label = (
            f"群聊 {group_id}"
            if scope == "group"
            else f"私聊 {ctx.user_name or ctx.user_id or session_id}"
        )

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        node_seq = 0

        def add_node(
            *,
            node_type: str,
            label: str,
            confidence: float,
            metadata: dict[str, Any],
        ) -> str:
            nonlocal node_seq
            clean_type = clean_text(node_type, 40)
            clean_label = clean_text(label, 160)
            if not clean_type or not clean_label:
                return ""
            node_seq += 1
            ref = f"n{node_seq}"
            nodes.append(
                {
                    "ref": ref,
                    "node_type": clean_type,
                    "label": clean_label,
                    "scope": scope,
                    "session_id": session_id,
                    "group_id": group_id,
                    "owner_bot_id": kg_owner_bot_id,
                    "persona_id": kg_persona_id,
                    "visibility": kg_visibility,
                    "confidence": confidence,
                    "metadata": metadata,
                }
            )
            return ref

        def add_edge(
            source_ref: str,
            target_ref: str,
            relation_type: str,
            evidence: str,
            confidence: float,
            metadata: dict[str, Any] | None = None,
        ) -> None:
            if not source_ref or not target_ref or not relation_type:
                return
            edge_metadata = {"source": "summary_indexer_v1"}
            if isinstance(metadata, dict):
                edge_metadata.update(metadata)
            edges.append(
                {
                    "source_ref": source_ref,
                    "target_ref": target_ref,
                    "relation_type": relation_type,
                    "scope": scope,
                    "session_id": session_id,
                    "group_id": group_id,
                    "owner_bot_id": kg_owner_bot_id,
                    "persona_id": kg_persona_id,
                    "visibility": kg_visibility,
                    "source_memory_id": memory_id,
                    "evidence": evidence,
                    "confidence": confidence,
                    "review_status": "auto",
                    "metadata": edge_metadata,
                }
            )

        memory_ref_key = add_node(
            node_type="memory",
            label=memory_label,
            confidence=0.72,
            metadata={"memory_id": memory_id, "memory_type": record.memory_type},
        )
        window_ref_key = add_node(
            node_type="window",
            label=window_label,
            confidence=0.86,
            metadata={"session_id": session_id, "scope": scope},
        )
        if window_ref_key and memory_ref_key:
            add_edge(window_ref_key, memory_ref_key, "contains_memory", memory_label, 0.78)

        person_nodes: dict[str, str] = {}
        for participant in participants:
            node_type = "bot" if participant in {"我", "Bot", "我(Bot)", "bot", "BOT"} else "person"
            node_ref = add_node(
                node_type=node_type,
                label=participant,
                confidence=0.78,
                metadata={"source_memory_id": memory_id},
            )
            if not node_ref:
                continue
            person_nodes[participant] = node_ref
            add_edge(node_ref, memory_ref_key, "participated_in", record.content, 0.72)

        topic_nodes: list[tuple[str, str]] = []
        topic_nodes_by_label: dict[str, str] = {}
        for topic in topics:
            node_ref = add_node(
                node_type="topic",
                label=topic,
                confidence=0.74,
                metadata={"source_memory_id": memory_id},
            )
            if not node_ref:
                continue
            topic_nodes.append((topic, node_ref))
            topic_nodes_by_label[topic.casefold()] = node_ref
            add_edge(memory_ref_key, node_ref, "has_topic", topic, 0.74)

        fact_subject_ids: dict[str, list[str]] = {}
        for traced in payload.get("key_facts_with_refs") or []:
            if not isinstance(traced, dict):
                continue
            traced_fact = clean_text(traced.get("fact"), 180).casefold()
            sids = [
                clean_text(sid, 120)
                for sid in (traced.get("subject_ids") or [])
                if clean_text(sid, 120)
            ]
            if traced_fact and sids:
                fact_subject_ids[traced_fact] = list(dict.fromkeys(sids))[:4]
        referenced_subject_ids = {
            sid for sids in fact_subject_ids.values() for sid in sids
        }
        allowed_participant_ids = {
            clean_text(sid, 120)
            for sid in ((record.metadata or {}).get("participant_user_ids") or [])
            if clean_text(sid, 120)
        }
        person_nodes_by_id: dict[str, str] = {}
        private_partner_node = (
            person_nodes.get(ctx.user_name)
            if scope == "private" and ctx.user_id and ctx.user_name
            else ""
        )
        for sid in sorted(referenced_subject_ids):
            if allowed_participant_ids and sid not in allowed_participant_ids:
                continue
            if sid in person_nodes:
                person_nodes_by_id[sid] = person_nodes[sid]
                continue
            if scope == "private" and sid == ctx.user_id and private_partner_node:
                person_nodes_by_id[sid] = private_partner_node
                continue
            sid_ref = add_node(
                node_type="person",
                label=sid,
                confidence=0.78,
                metadata={"source_memory_id": memory_id, "user_id": sid},
            )
            if sid_ref:
                person_nodes_by_id[sid] = sid_ref

        fact_nodes_by_label: dict[str, str] = {}
        for fact in key_facts:
            fact_ref = add_node(
                node_type="fact",
                label=fact,
                confidence=0.68,
                metadata={"source_memory_id": memory_id},
            )
            if not fact_ref:
                continue
            fact_nodes_by_label[fact.casefold()] = fact_ref
            add_edge(memory_ref_key, fact_ref, "has_fact", fact, 0.68)
            linked_person_nodes: set[str] = set()
            explicit_sids = fact_subject_ids.get(fact.casefold()) or []
            for sid in explicit_sids:
                sid_ref = person_nodes_by_id.get(sid)
                if sid_ref and sid_ref not in linked_person_nodes:
                    linked_person_nodes.add(sid_ref)
                    add_edge(sid_ref, fact_ref, "mentioned_fact", fact, 0.72)
            if not linked_person_nodes:
                for name, person_ref in person_nodes.items():
                    if name and name in fact and person_ref not in linked_person_nodes:
                        linked_person_nodes.add(person_ref)
                        add_edge(person_ref, fact_ref, "mentioned_fact", fact, 0.64)
            for topic, topic_ref in topic_nodes:
                if topic and topic in fact:
                    add_edge(fact_ref, topic_ref, "about_topic", fact, 0.62)

        for association in associations:
            cue = association["cue"]
            tag = association["tag"]
            content = association["content"]
            layer = association["layer"]
            cue_ref = add_node(
                node_type="cue",
                label=cue,
                confidence=0.7,
                metadata={"source_memory_id": memory_id, "content_layer": layer},
            )
            if not cue_ref or not memory_ref_key:
                continue
            target_ref = fact_nodes_by_label.get(content.casefold())
            relation = "routes_to_fact"
            if not target_ref:
                target_ref = topic_nodes_by_label.get(content.casefold())
                relation = "routes_to_topic"
            if not target_ref:
                target_ref = memory_ref_key
                relation = "routes_to_memory"
            add_edge(
                cue_ref,
                target_ref,
                relation,
                content,
                0.7,
                metadata={
                    "source": "summary_association_v1",
                    "associative_tag": tag,
                    "content_layer": layer,
                    "association_fingerprint": stable_fingerprint(tag, content, layer)[:8],
                },
            )

        batch_fn = getattr(self.store, "upsert_knowledge_graph_batch", None)
        if callable(batch_fn):
            batch_result = await batch_fn(
                nodes=nodes,
                edges=edges,
                mark_summary_memory_id=memory_id,
                kg_indexed_version=self.KG_INDEXED_VERSION,
            )
            return int(batch_result.get("edges_written", 0) or 0)

        # Fallback for stub stores in tests that only implement single-row upsert.
        resolved_refs: dict[str, str] = {}
        for item in nodes:
            node_id = await self.store.upsert_knowledge_node(
                node_type=item["node_type"],
                label=item["label"],
                scope=item["scope"],
                session_id=item["session_id"],
                group_id=item["group_id"],
                confidence=item["confidence"],
                metadata=item["metadata"],
                owner_bot_id=item["owner_bot_id"],
                persona_id=item["persona_id"],
                visibility=item["visibility"],
            )
            if node_id:
                resolved_refs[item["ref"]] = node_id
        edge_count = 0
        for edge in edges:
            src_id = resolved_refs.get(edge["source_ref"], "")
            dst_id = resolved_refs.get(edge["target_ref"], "")
            if not src_id or not dst_id:
                continue
            edge_count += await self._kg_edge(
                src_id,
                dst_id,
                edge["relation_type"],
                ctx,
                edge["source_memory_id"],
                edge["evidence"],
                edge["confidence"],
                metadata=edge["metadata"],
                owner_bot_id=edge["owner_bot_id"],
                persona_id=edge["persona_id"],
                visibility=edge["visibility"],
            )
        return edge_count

    async def _kg_edge(
        self,
        source_node_id: str,
        target_node_id: str,
        relation_type: str,
        ctx: SessionContext,
        memory_id: str,
        evidence: str,
        confidence: float,
        metadata: dict[str, Any] | None = None,
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
    ) -> int:
        edge_metadata = {"source": "summary_indexer_v1"}
        if isinstance(metadata, dict):
            edge_metadata.update(metadata)
        ctx_env = ScopeEnvelope.from_context(ctx, owner_bot_id=self._bot_subject_id(ctx))
        edge_id = await self.store.upsert_knowledge_edge(
            source_node_id=source_node_id,
            target_node_id=target_node_id,
            relation_type=relation_type,
            scope=ctx.scope,
            session_id=ctx.session_id,
            group_id=ctx.group_id,
            owner_bot_id=owner_bot_id or ctx_env.owner_bot_id,
            persona_id=persona_id or ctx_env.persona_id,
            visibility=visibility or (
                "group_public" if ctx.scope == "group" else ("private_pair" if ctx.scope == "private" else "")
            ),
            source_memory_id=memory_id,
            evidence=evidence,
            confidence=confidence,
            review_status="auto",
            metadata=edge_metadata,
        )
        return 1 if edge_id else 0

    def _kg_list(self, value: Any, *, limit: int, item_limit: int) -> list[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        return self._kg_unique([clean_text(item, item_limit) for item in value], limit=limit)

    def _kg_associations(self, value: Any) -> list[dict[str, str]]:
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list):
            return []
        result: list[dict[str, str]] = []
        seen: set[tuple[str, str, str, str]] = set()
        for item in value:
            if not isinstance(item, dict):
                continue
            cue = clean_text(item.get("cue"), 80)
            tag = clean_text(item.get("tag"), 80)
            content = clean_text(item.get("content"), 240)
            layer = clean_text(item.get("layer"), 24).casefold()
            if not cue or not tag or not content or layer not in {"episodic", "semantic", "abstraction"}:
                continue
            key = (cue.casefold(), tag.casefold(), content.casefold(), layer)
            if key in seen:
                continue
            seen.add(key)
            result.append({"cue": cue, "tag": tag, "content": content, "layer": layer})
            if len(result) >= 12:
                break
        return result

    @staticmethod
    def _kg_unique(values: list[str], *, limit: int) -> list[str]:
        result: list[str] = []
        for value in values:
            text = clean_text(value, 180)
            if text and text not in result:
                result.append(text)
            if len(result) >= limit:
                break
        return result

    async def _refresh_stale_episodic_summaries(
        self,
        ctx: SessionContext,
        stale_summary_ids: list[str],
    ) -> dict[str, Any]:
        """Re-queue backing summary batches for stale summaries and wake the summary worker."""
        requeued: list[str] = []
        requeue_fn = getattr(self.store, "requeue_summary_batches_for_memories", None)
        if callable(requeue_fn) and stale_summary_ids:
            try:
                requeued = await requeue_fn(stale_summary_ids)
            except Exception:
                requeued = []
        if requeued:
            sched = getattr(self, "_schedule_session_summary", None)
            if callable(sched):
                try:
                    sched(ctx, reason="fuzzy_correction_stale_refresh")
                except Exception:
                    pass
        inv_ret = getattr(self, "invalidate_retrieval_cache", None)
        if callable(inv_ret):
            inv_ret()
        return {
            "ok": True,
            "requeued_batch_ids": requeued,
            "stale_summary_ids": list(stale_summary_ids),
        }

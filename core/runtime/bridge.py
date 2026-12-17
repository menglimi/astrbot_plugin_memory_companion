"""External event/memory ingestion, bot-personal archive & profile reads, user summary reads, bridge search/context composition, and cross-window emotion event queue."""
from __future__ import annotations
import hashlib
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from ..astrbot_compat import logger
from ..bot_personal_dto import (
    BotPersonalArchiveDTO,
    BotPersonalValidationError,
    bot_personal_payload_fingerprint,
    build_bot_personal_archive,
    sanitize_bot_personal_value,
)
from ..bridge import serialize_memory
from ..emotion_event_contract import normalize_emotion_event
from ..emotion_targeting import memory_emotion_refs
from ..identity import session_target_id
from ..injection import DEFAULT_CORE_MEMORY_CHARS, DEFAULT_MAX_ITEM_CHARS, MAX_INJECTION_CHARS
from ..laya_turn_bundle import evaluate_shared_recall_bundle
from ..local_time import local_tz
from ..memory_lifecycle import is_open_loop_candidate, is_open_loop_resolved, open_loop_expired
from ..models import EntityRef, MemoryRecord, SearchResult, SessionContext, clean_text
from ..profile_api import build_profile_result
from .common import (
    USER_MEMORY_SUMMARY_VERSION,
    _USER_MEMORY_CONVERSATION_TYPES,
    _USER_MEMORY_PREFERENCE_TYPES,
    _USER_MEMORY_PROFILE_TYPES,
    _USER_MEMORY_RELATIONSHIP_TYPES,
)


class ServiceBridgeMixin:
    """External event/memory ingestion, bot-personal archive & profile reads, user summary reads, bridge search/context composition, and cross-window emotion event queue."""

    async def record_external_event(self, **kwargs: Any) -> str:
        if not self.config.bool("private_companion_bridge.accept_external_records", True):
            raise RuntimeError("外部记忆写入已关闭")

        explicit_id = clean_text(kwargs.pop("memory_id", "") or kwargs.pop("id", ""), 120)
        record = self.classifier.external_record(**kwargs)
        if explicit_id:
            record.id = explicit_id
        elif not record.id:
            record.id = self.stable_id(
                kwargs.get("source_plugin", "external"),
                kwargs.get("session_id", ""),
                kwargs.get("content", ""),
            )
        self.importance.calibrate(record, source="external_bridge")

        memory_id = await self.store.insert_memory(record)
        self._schedule_memory_embedding(memory_id, record)
        if record.reality_level == "bot_action":
            timeline_content = ""
            rec_meta = record.metadata if isinstance(record.metadata, dict) else {}
            if rec_meta:
                timeline_content = self._sanitize_visible_timeline_text(
                    rec_meta.get("clean_visible_text")
                    or rec_meta.get("visible_text")
                    or rec_meta.get("response_text")
                )
            if not timeline_content:
                timeline_content = self._sanitize_visible_timeline_text(record.content)
            rec_meta = dict(record.metadata) if isinstance(record.metadata, dict) else {}
            placeholders = {"", "self", "bot", "bot_self", "unknown", "none", "null"}
            platform_val = clean_text(record.platform or rec_meta.get("platform"), 80)
            owner_bot_id = clean_text(
                record.owner_bot_id
                or rec_meta.get("owner_bot_id")
                or rec_meta.get("bot_id"),
                120,
            )
            if owner_bot_id.casefold() in placeholders:
                owner_bot_id = ""
            persona_id = clean_text(rec_meta.get("persona_id"), 120)
            if persona_id.casefold() in placeholders:
                persona_id = ""
            target_user_id = clean_text(
                (record.object.id if record.object.kind == "user" else "")
                or rec_meta.get("user_id"),
                120,
            )
            if target_user_id.casefold() in placeholders:
                target_user_id = ""
            target_user_name = clean_text(
                (record.object.name if record.object.kind == "user" else "")
                or rec_meta.get("user_name"),
                80,
            )
            if target_user_name.casefold() in placeholders:
                target_user_name = ""
            timeline_meta: dict[str, Any] = {
                "memory_id": memory_id,
                "source_plugin": record.source_plugin,
            }
            bot_display_name = clean_text(
                (record.subject.name if record.subject.kind == "bot" else "")
                or rec_meta.get("bot_name")
                or rec_meta.get("sender_name"),
                80,
            )
            if bot_display_name and bot_display_name.casefold() not in placeholders:
                timeline_meta["sender_name"] = bot_display_name
                timeline_meta["bot_name"] = bot_display_name
            external_msg_id = clean_text(
                rec_meta.get("message_id")
                or rec_meta.get("contact_id")
                or rec_meta.get("delivery_id")
                or f"external:{memory_id}",
                120,
            )
            if external_msg_id:
                timeline_meta["message_id"] = external_msg_id
            if platform_val:
                timeline_meta["platform"] = platform_val
            if owner_bot_id:
                timeline_meta["bot_id"] = owner_bot_id
                timeline_meta["owner_bot_id"] = owner_bot_id
            if persona_id:
                timeline_meta["persona_id"] = persona_id
            if target_user_id:
                timeline_meta["user_id"] = target_user_id
            if target_user_name:
                timeline_meta["user_name"] = target_user_name
            for key in ("user_id", "participant_user_id", "group_id", "source_group_id"):
                if key in timeline_meta:
                    continue
                val = clean_text(rec_meta.get(key), 120)
                if val:
                    timeline_meta[key] = val
            mem_type_lower = clean_text(record.memory_type, 80).lower()
            session_lower = clean_text(record.session_id, 200).casefold()
            is_verified_chat_proactive = (
                mem_type_lower == "proactive_message"
                and record.scope in {"private", "group"}
                and self._is_canonical_chat_umo(record.session_id, record.scope, platform_val)
                and bool(
                    platform_val
                    and platform_val.casefold() != "cron"
                    and owner_bot_id
                    and persona_id
                )
            )
            is_settled_external_mirror = (
                mem_type_lower in {"persona_life", "qzone_action", "schedule_fragment"}
                or (mem_type_lower == "proactive_message" and not is_verified_chat_proactive)
                or session_lower.startswith(
                    ("private_companion:", "private_companion_v2:", "together_companion:", "external:")
                )
                or record.scope not in {"private", "group"}
            )
            has_valid_summary_identity = bool(
                platform_val
                and platform_val.casefold() != "cron"
                and owner_bot_id
                and persona_id
                and not is_settled_external_mirror
            )
            timeline_summarized = "" if has_valid_summary_identity else f"external:{memory_id}"
            await self.store.add_timeline_event(
                event_type=record.memory_type,
                session_id=record.session_id,
                scope=record.scope,
                subject_id=owner_bot_id or record.subject.id or "self",
                object_id=target_user_id or record.object.id,
                content=timeline_content or record.content,
                metadata=timeline_meta,
                occurred_at=record.occurred_at,
                summarized_at=timeline_summarized,
            )
        return memory_id

    async def record_external_memory(
        self,
        *,
        user_id: str = "",
        content: str = "",
        summary: str = "",
        payload: Mapping[str, Any] | None = None,
        memory_type: str = "external_memory",
        source_plugin: str = "external",
        occurred_at: str = "",
        idempotency_key: str = "",
        memory_id: str = "",
        importance: float = 0.62,
        confidence: float = 0.82,
        tags: list[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        long_term: bool = True,
    ) -> dict[str, Any]:
        """Store a user-scoped memory supplied by another plugin or app.

        This is deliberately narrower than ``record_external_event``: callers
        do not choose a group/session scope, and the record is always attached
        to the supplied user so it can be recalled from that user's private
        conversations.  High-frequency integrations can pass ``long_term``
        false until they have produced a useful summary.
        """
        result = {
            "ok": False,
            "state": "rejected",
            "memory_id": "",
            "deduplicated": False,
            "long_term": bool(long_term),
            "scope": "private",
            "visibility": "private_pair",
            "error_code": None,
        }
        if not self.config.bool("private_companion_bridge.accept_external_records", True):
            return {**result, "error_code": "external_records_disabled"}

        normalized_user_id = clean_text(user_id, 160)
        if not normalized_user_id:
            return {**result, "error_code": "user_id_required"}

        normalized_source = clean_text(source_plugin, 100) or "external"
        normalized_type = clean_text(memory_type, 80) or "external_memory"
        normalized_content = clean_text(content or summary, 4000)
        if payload is not None and not isinstance(payload, Mapping):
            return {**result, "error_code": "payload_invalid"}
        if metadata is not None and not isinstance(metadata, Mapping):
            return {**result, "error_code": "metadata_invalid"}
        try:
            supplied_payload = dict(payload) if isinstance(payload, Mapping) else {}
            supplied_metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        except (TypeError, ValueError):
            return {**result, "error_code": "metadata_invalid"}
        if not normalized_content and supplied_payload:
            # A summary is still required for durable recall; accepting the
            # common aliases makes small integrations less verbose without
            # turning arbitrary telemetry into a long-term memory sentence.
            for key in ("summary", "content", "text", "label"):
                candidate = clean_text(supplied_payload.get(key), 4000)
                if candidate:
                    normalized_content = candidate
                    break
        if not normalized_content:
            return {**result, "error_code": "content_required"}

        try:
            safe_metadata = sanitize_bot_personal_value(supplied_metadata, path="metadata")
            safe_payload = sanitize_bot_personal_value(supplied_payload, path="payload") if supplied_payload else {}
        except BotPersonalValidationError as exc:
            return {**result, "error_code": clean_text(exc.error_code, 80) or "metadata_invalid"}
        if not isinstance(safe_metadata, dict) or not isinstance(safe_payload, dict):
            return {**result, "error_code": "metadata_invalid"}

        normalized_key = clean_text(idempotency_key, 180)
        normalized_occurred_at = clean_text(occurred_at, 80)
        stable_memory_id = clean_text(memory_id, 120)
        if not stable_memory_id:
            stable_memory_id = self.stable_id(
                "external_memory",
                normalized_source,
                normalized_user_id,
                normalized_key or normalized_content,
                normalized_occurred_at,
            )
        existing = None
        getter = getattr(self.store, "get_memory", None)
        if callable(getter):
            try:
                existing = await getter(stable_memory_id)
            except Exception:
                existing = None

        safe_tags: list[str] = []
        for tag in tags or []:
            normalized_tag = clean_text(tag, 60)
            if normalized_tag and normalized_tag not in safe_tags:
                safe_tags.append(normalized_tag)
        if not safe_tags:
            safe_tags = ["external", normalized_type]
        if bool(long_term) and "long_term" not in safe_tags:
            safe_tags.append("long_term")

        safe_metadata.update({
            "external_memory": True,
            "source_plugin": normalized_source,
            "idempotency_key": normalized_key,
            "long_term": bool(long_term),
            "memory_type": normalized_type,
            "owner_user_id": normalized_user_id,
        })
        if safe_payload:
            safe_metadata.setdefault("structured_data", safe_payload)

        record = self.classifier.external_record(
            content=normalized_content,
            memory_type=normalized_type,
            subject=EntityRef(kind="user", id=normalized_user_id, role="external_memory_owner"),
            object=EntityRef.bot_self(),
            # Keep this independent of the source platform so a memory
            # reported by an app can be recalled in QQ, web, or phone chats.
            scope="private",
            session_id=f"external:{normalized_source}:{normalized_user_id}",
            platform="",
            visibility="private_pair",
            sayability="direct",
            reality_level="external_observation",
            lifecycle="stable_memory" if bool(long_term) else "raw_event",
            confidence=confidence,
            importance=importance,
            review_status="auto" if bool(long_term) else "pending",
            tags=safe_tags,
            metadata=safe_metadata,
            source_plugin=normalized_source,
            occurred_at=normalized_occurred_at,
        )
        record.id = stable_memory_id
        self.importance.calibrate(record, source="external_memory")
        stored_id = await self.store.insert_memory(record)
        self._schedule_memory_embedding(stored_id, record)
        deduplicated = bool(existing is not None or stored_id != stable_memory_id)
        return {
            **result,
            "ok": True,
            "state": "deduplicated" if deduplicated else "stored",
            "memory_id": stored_id,
            "deduplicated": deduplicated,
        }

    async def lookup_bot_personal_archive(self, envelope: BotPersonalArchiveDTO | dict[str, Any]) -> dict[str, Any]:
        """Reconcile an expected archive version without writing or returning its payload."""
        base = {"ok": False, "record_id": "", "deduplicated": False, "version": 0,
                "error_code": None, "state": "degraded"}
        try:
            dto = build_bot_personal_archive(envelope)
        except Exception as exc:
            return {**base, "state": "invalid", "error_code": getattr(exc, "error_code", "invalid")}
        try:
            existing = await self.store.get_memory(dto.record_id)
        except Exception:
            return {**base, "error_code": "store_unavailable"}
        base["record_id"] = dto.record_id
        if existing is None:
            return {**base, "state": "missing", "error_code": "archive_not_found"}
        metadata = existing.metadata if isinstance(existing.metadata, dict) else {}
        old_version = int(metadata.get("version") or 0)
        base["version"] = old_version
        if old_version > dto.version:
            return {**base, "state": "stale_version", "error_code": "stale_version"}
        if old_version < dto.version:
            return {**base, "state": "missing", "error_code": "archive_version_not_found"}
        if metadata.get("payload_fingerprint") != bot_personal_payload_fingerprint(dto):
            return {**base, "state": "version_conflict", "error_code": "version_conflict"}
        return {**base, "ok": True, "deduplicated": True, "state": "deduplicated"}

    async def record_bot_personal_archive(self, envelope: BotPersonalArchiveDTO | dict[str, Any]) -> dict[str, Any]:
        """Persist one Bot Personal envelope in its isolated memory domain."""
        result = {
            "ok": False, "record_id": "", "deduplicated": False, "version": 0,
            "error_code": None, "state": "degraded",
        }
        try:
            dto = build_bot_personal_archive(envelope)
        except BotPersonalValidationError as exc:
            return {**result, "state": "invalid", "error_code": exc.error_code, "field": exc.field}
        except Exception:
            return {**result, "state": "invalid", "error_code": "invalid"}

        store = getattr(self, "store", None)
        getter = getattr(store, "get_memory", None)
        inserter = getattr(store, "insert_memory", None)
        if not callable(inserter):
            return {**result, "error_code": "store_unavailable", "state": "degraded"}
        fingerprint = bot_personal_payload_fingerprint(dto)
        existing = None
        if callable(getter):
            try:
                existing = await getter(dto.record_id)
            except Exception:
                return {**result, "record_id": dto.record_id, "error_code": "store_unavailable", "state": "degraded"}
        if existing is not None:
            metadata = existing.metadata if isinstance(existing.metadata, dict) else {}
            old_version = int(metadata.get("version") or 0)
            old_fingerprint = str(metadata.get("payload_fingerprint") or "")
            if old_version > dto.version:
                return {**result, "record_id": dto.record_id, "version": old_version, "error_code": "stale_version", "state": "stale_version"}
            if old_version == dto.version:
                if old_fingerprint == fingerprint:
                    return {**result, "ok": True, "record_id": dto.record_id, "deduplicated": True, "version": old_version, "state": "deduplicated"}
                return {**result, "record_id": dto.record_id, "version": old_version, "error_code": "version_conflict", "state": "version_conflict"}

        payload = dict(dto.payload)
        # The raw payload stays in the isolated Bot domain for future internal use;
        # Profile readers below deliberately expose only a safe reference.
        metadata = {
            "bot_personal": True,
            "memory_domain": dto.memory_domain,
            "subject": dto.subject,
            "date": dto.date,
            "window": dto.window,
            "occurred_at": dto.occurred_at,
            "source_kind": dto.source_kind,
            "source_refs": list(dto.source_refs),
            "certainty": dto.certainty,
            "evidence_level": dto.evidence_level,
            "status": dto.status,
            "version": dto.version,
            "idempotency_key": dto.idempotency_key,
            "payload_schema_version": dto.payload_schema_version,
            "payload_fingerprint": fingerprint,
            "payload": payload,
            "canonical_schema_version": dto.canonical_schema_version,
            "window_date": getattr(dto, "window_date", "") or dto.date,
            "created_at": getattr(dto, "created_at", ""),
            "updated_at": getattr(dto, "updated_at", ""),
            "temporal_phase": getattr(dto, "temporal_phase", ""),
            "evidence_kind": dto.evidence_kind,
            "canonical_evidence_level": dto.canonical_evidence_level,
            "archive_evidence_level": dto.archive_evidence_level,
            "evidence_level_mapping": deepcopy(dto.evidence_level_mapping or {}),
            "authority_kind": dto.authority_kind,
            "commitment_level": dto.commitment_level,
            "epistemic_status": dto.epistemic_status,
            "content_granularity": dto.content_granularity,
            "materialization_state": dto.materialization_state,
            "fact_eligibility": dto.fact_eligibility,
            "actor_type": dto.actor_type,
            "subject_actor_id": dto.subject_actor_id,
            "object_actor_id": dto.object_actor_id,
            "source_actor_id": dto.source_actor_id,
            "target_user_id": dto.target_user_id,
            "participant_roles": deepcopy(dto.participant_roles or []),
            "runtime_origin_refs": list(dto.runtime_origin_refs or []),
            "expires_at": dto.expires_at,
            "decision_trace": deepcopy(dto.decision_trace or []),
            "owner_bot_id": dto.owner_bot_id,
            "persona_id": dto.persona_id,
            "legacy_namespace": dto.canonical_schema_version < 3,
        }
        reality_level = {
            "planned": "planned",
            "observed": "observed_activity",
            "reconciled": "reconciled",
            "projection": "window_projection",
            "subjective": "subjective",
            "creative": "creative_work",
            "media": "media_index",
            "shared": "shared_activity",
            "detail": "detail_fragment",
            "calendar": "calendar_event",
            "proactive": "proactive_action",
        }.get(dto.source_kind, dto.source_kind)
        namespace_digest = hashlib.sha256(
            f"{dto.owner_bot_id or 'legacy'}|{dto.persona_id}".encode("utf-8")
        ).hexdigest()[:20]
        record = MemoryRecord(
            id=dto.record_id,
            memory_type=dto.memory_type,
            subject=EntityRef(kind="bot", id=dto.subject, role="subject"),
            object=EntityRef(kind="bot", id=dto.subject, role="object"),
            scope="private",
            session_id=f"bot_personal:{namespace_digest}",
            visibility="bot_self",
            sayability="indirect",
            reality_level=reality_level,
            lifecycle="planned_projection" if dto.status == "planned" else "stable_memory",
            content=f"Bot Personal archive reference [{dto.memory_type}]",
            evidence="; ".join(dto.source_refs),
            confidence=dto.certainty,
            importance=0.55,
            review_status="auto",
            tags=["bot_personal", dto.memory_type, dto.source_kind],
            metadata=metadata,
            source_plugin="bot_personal_bridge",
            occurred_at=dto.occurred_at,
            owner_bot_id=dto.owner_bot_id,
            valid_to=dto.expires_at,
            durability="ephemeral" if dto.expires_at else "normal",
            sensitivity="private",
            canonical_key=(
                f"bot_personal|{dto.owner_bot_id or 'legacy'}|{dto.persona_id}|"
                f"{dto.memory_type}|{dto.idempotency_key}"
            ),
            # MemoryStore's generic content dedupe intentionally ignores the
            # metadata payload.  Bot Personal records therefore need a stable
            # key-derived fingerprint or different agenda keys would merge
            # into one row merely because their display reference is similar.
            content_fingerprint=hashlib.sha256(
                (
                    f"bot_personal|{dto.owner_bot_id or 'legacy'}|{dto.persona_id}|"
                    f"{dto.memory_type}|{dto.idempotency_key}"
                ).encode("utf-8")
            ).hexdigest(),
        )
        try:
            atomic_writer = getattr(store, "upsert_bot_personal_archive", None)
            if callable(atomic_writer):
                receipt = await atomic_writer(record)
                if not receipt.get("ok") or receipt.get("deduplicated"):
                    return receipt
                memory_id = receipt["record_id"]
            else:
                memory_id = await inserter(record)
            scheduler = getattr(self, "_schedule_memory_embedding", None)
            if callable(scheduler):
                try:
                    scheduler(memory_id, record)
                except Exception:
                    pass
        except Exception:
            return {**result, "record_id": dto.record_id, "version": dto.version, "error_code": "store_write_failed", "state": "degraded"}
        return {**result, "ok": True, "record_id": dto.record_id, "version": dto.version, "state": "sent"}

    async def record_bot_personal_memory(self, *, memory_type: str, payload: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        try:
            dto = build_bot_personal_archive(memory_type=memory_type, payload=payload or {}, **kwargs)
        except BotPersonalValidationError as exc:
            return {"ok": False, "record_id": "", "deduplicated": False, "version": 0, "error_code": exc.error_code, "state": "invalid"}
        return await self.record_bot_personal_archive(dto)

    async def read_bot_personal_profile(
        self,
        query: str = "",
        *,
        limit: int = 10,
        owner_bot_id: str = "",
        persona_id: str = "",
    ) -> dict[str, Any]:
        """Read safe references from exactly one Bot/persona namespace.

        Calls without namespace parameters are compatibility reads and can see
        legacy unowned rows only; current v3 rows never cross that boundary.
        """
        store = getattr(self, "store", None)
        lister = getattr(store, "list_memories", None)
        if not callable(lister):
            return {"ok": False, "read_only": True, "state": "degraded", "degraded": True, "pending": True, "items": [], "error_code": "store_unavailable"}
        try:
            records = await lister(
                limit=max(1, min(100, int(limit or 10) * 3)),
                include_pending=False,
                query="",
                scope="private",
                visibility="bot_self",
            )
        except Exception:
            return {"ok": False, "read_only": True, "state": "degraded", "degraded": True, "pending": True, "items": [], "error_code": "store_unavailable"}
        query_text = clean_text(query, 240).lower()
        items: list[dict[str, Any]] = []
        for record in records:
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            if clean_text(metadata.get("memory_domain"), 80) != "bot_self_schedule":
                continue
            record_bot_id = clean_text(metadata.get("owner_bot_id") or record.owner_bot_id, 120)
            record_persona_id = clean_text(metadata.get("persona_id"), 96)
            if owner_bot_id or persona_id:
                if (
                    record_bot_id != clean_text(owner_bot_id, 120)
                    or record_persona_id != clean_text(persona_id, 96)
                ):
                    continue
            elif record_bot_id or record_persona_id not in {"", "legacy"}:
                continue
            source_refs: list[str] = []
            raw_source_refs = metadata.get("source_refs")
            if isinstance(raw_source_refs, (list, tuple)):
                for raw_reference in raw_source_refs:
                    if not isinstance(raw_reference, str):
                        continue
                    try:
                        safe_reference = sanitize_bot_personal_value(
                            raw_reference,
                            path="source_refs",
                        )
                    except BotPersonalValidationError:
                        continue
                    source_refs.append(clean_text(safe_reference, 240))
            searchable = " ".join([
                clean_text(record.memory_type, 80), clean_text(metadata.get("date"), 20),
                clean_text(metadata.get("window"), 40), clean_text(metadata.get("source_kind"), 40),
                clean_text((metadata.get("payload") or {}).get("summary"), 240)
                if isinstance(metadata.get("payload"), dict) else "",
                clean_text((metadata.get("payload") or {}).get("title"), 240)
                if isinstance(metadata.get("payload"), dict) else "",
                clean_text((metadata.get("payload") or {}).get("activity"), 240)
                if isinstance(metadata.get("payload"), dict) else "",
            ]).lower()
            if query_text and query_text not in searchable:
                continue
            items.append({
                "record_id": record.id,
                "memory_domain": "bot_self_schedule",
                "memory_type": record.memory_type,
                "subject": "bot_self",
                "date": clean_text(metadata.get("date"), 20),
                "window": clean_text(metadata.get("window"), 40),
                "occurred_at": clean_text(record.occurred_at, 80),
                "source_kind": clean_text(metadata.get("source_kind"), 40),
                "source_refs": source_refs[:8],
                "evidence_level": clean_text(metadata.get("evidence_level"), 8),
                "status": clean_text(metadata.get("status"), 40),
                "version": int(metadata.get("version") or 0),
                "summary": f"Bot Personal archive reference [{record.memory_type}]",
            })
        return {"ok": True, "read_only": True, "state": "ready", "degraded": False, "pending": False, "items": items[:max(1, min(100, int(limit or 10)))]}

    async def read_user_memory_summary(
        self,
        user_id: str,
        *,
        session_id: str = "",
        limit: int = 6,
    ) -> dict[str, Any]:
        """Return a bounded, content-free Memory workspace projection for one user.

        Companion remains the authority for relationship and interaction state.
        This method only reports exact-user Memory categories and opaque, redacted
        anchors that can be used to open the Memory workspace.
        """

        identity = clean_text(user_id, 120)
        requested_session = clean_text(session_id, 200)
        base = self._user_memory_summary_base(identity, requested_session)
        if not identity:
            return {**base, "error_code": "missing_user_id"}
        if requested_session and session_target_id(requested_session, "private") != identity:
            return {**base, "error_code": "session_identity_mismatch"}
        try:
            bridge_enabled = self.config.bool("private_companion_bridge.enabled", True)
        except Exception:
            return {**base, "error_code": "bridge_config_unavailable"}
        if bridge_enabled is not True:
            return {**base, "error_code": "bridge_disabled"}
        store = getattr(self, "store", None)
        reader = getattr(store, "read_user_memory_summary_records", None)
        if not callable(reader):
            return {**base, "error_code": "store_unavailable"}
        try:
            safe_limit = max(1, min(8, int(limit or 6)))
        except (TypeError, ValueError, OverflowError):
            safe_limit = 6
        try:
            raw = await reader(identity, session_id=requested_session, limit=safe_limit)
        except Exception:
            return {**base, "error_code": "store_query_failed"}
        if not isinstance(raw, dict):
            return {**base, "error_code": "invalid_store_response"}

        type_counts = raw.get("type_counts") if isinstance(raw.get("type_counts"), dict) else {}
        counts = {"profile": 0, "preference": 0, "relationship": 0, "private_conversation": 0, "other": 0, "total": 0}
        for memory_type, value in type_counts.items():
            try:
                count = max(0, int(value))
            except (TypeError, ValueError, OverflowError):
                continue
            counts[self._user_memory_category(memory_type)] += count
            counts["total"] += count

        summaries: list[dict[str, Any]] = []
        records = raw.get("records") if isinstance(raw.get("records"), list) else []
        for record in records[:safe_limit]:
            if not isinstance(record, MemoryRecord):
                continue
            memory_type = clean_text(record.memory_type, 80)
            category = self._user_memory_category(memory_type)
            summaries.append(
                {
                    "category": category,
                    "memory_type": memory_type,
                    "occurred_at": clean_text(record.occurred_at or record.created_at, 80),
                    "summary": f"{self._user_memory_category_label(category)}（内容已脱敏）",
                    "content_redacted": True,
                    "truncated": True,
                }
            )
        return {
            **base,
            "ok": True,
            "state": "ready",
            "degraded": False,
            "pending": False,
            "counts": counts,
            "summaries": summaries,
            "memory_revision": (
                raw["memory_revision"]
                if type(raw.get("memory_revision")) is int and raw["memory_revision"] >= 0
                else None
            ),
        }

    @staticmethod
    def _user_memory_summary_base(user_id: str, session_id: str) -> dict[str, Any]:
        return {
            "contract": USER_MEMORY_SUMMARY_VERSION,
            "ok": False,
            "read_only": True,
            "state": "degraded",
            "degraded": True,
            "pending": True,
            "user_id": user_id,
            "session_id": session_id,
            "counts": {"profile": 0, "preference": 0, "relationship": 0, "private_conversation": 0, "other": 0, "total": 0},
            "summaries": [],
            "workspace": {
                "kind": "memory_user_workspace",
                "route_hint": "user_memory",
                "user_id": user_id,
            },
        }

    @staticmethod
    def _user_memory_category(memory_type: Any) -> str:
        normalized = clean_text(memory_type, 80).lower()
        if normalized in _USER_MEMORY_PROFILE_TYPES:
            return "profile"
        if normalized in _USER_MEMORY_PREFERENCE_TYPES:
            return "preference"
        if normalized in _USER_MEMORY_RELATIONSHIP_TYPES:
            return "relationship"
        if normalized in _USER_MEMORY_CONVERSATION_TYPES:
            return "private_conversation"
        return "other"

    @staticmethod
    def _user_memory_category_label(category: str) -> str:
        return {
            "profile": "用户画像记忆",
            "preference": "用户偏好记忆",
            "relationship": "关系线索记忆",
            "private_conversation": "私聊连续性记忆",
        }.get(category, "其他用户记忆")

    async def read_bot_profile(
        self,
        profile: str,
        query: str = "",
        *,
        limit: int = 10,
        current_date: str = "",
        current_window: str = "",
        authorized: bool = False,
    ) -> dict[str, Any]:
        """Read a C4 Bot Profile after hard domain and storage filtering."""

        store = getattr(self, "store", None)
        lister = getattr(store, "list_memories", None)
        if not callable(lister):
            return {
                "ok": False,
                "read_only": True,
                "state": "degraded",
                "degraded": True,
                "pending": True,
                "profile": clean_text(profile, 80),
                "items": [],
                "warnings": ["store_unavailable"],
            }
        try:
            safe_limit = max(1, min(100, int(limit or 10)))
        except (TypeError, ValueError):
            safe_limit = 10
        try:
            records = await lister(
                # The profile filter is applied again in profile_api; this
                # bounded overscan leaves room for malformed or other-domain
                # rows without scanning the whole database.
                limit=min(300, max(24, safe_limit * 3)),
                include_pending=False,
                query="",
                scope="private",
                visibility="bot_self",
            )
        except Exception:
            return {
                "ok": False,
                "read_only": True,
                "state": "degraded",
                "degraded": True,
                "pending": True,
                "profile": clean_text(profile, 80),
                "items": [],
                "warnings": ["store_unavailable"],
            }
        if not clean_text(current_date, 20) or not clean_text(current_window, 40):
            now = datetime.now(local_tz())
            current_date = current_date or now.strftime("%Y-%m-%d")
            current_window = current_window or self._bot_personal_window_for_datetime(now)
        return build_profile_result(
            records,
            profile,
            query=query,
            limit=safe_limit,
            current_date=current_date,
            current_window=current_window,
            authorized=authorized,
        )

    @staticmethod
    def _bot_personal_window_for_datetime(value: datetime) -> str:
        minutes = value.hour * 60 + value.minute
        try:
            from ..bot_personal_contract import window_for_minutes

            return window_for_minutes(minutes)
        except Exception:
            return ""

    async def bridge_search(
        self,
        query: str,
        *,
        session_context: SessionContext | dict[str, Any] | None = None,
        top_k: int | None = None,
        p5_attestation: Any = None,
        p5_attestation_consumer: Any = None,
    ) -> list[dict[str, Any]]:
        gate = await self._p5_gate(
            sink="bridge_serialization",
            attestation=p5_attestation,
            consumer=p5_attestation_consumer,
        )
        if not gate.get("ok"):
            return []
        ctx = self.session_context_from_bridge(session_context)
        results = await self.search(query, ctx, top_k or self.config.int("memory_injection.top_k", 4))
        serialized = [serialize_memory(item.memory, item.score, item.reason) for item in results]
        snapshot = gate.get("snapshot")
        if snapshot is not None:
            await self._p5_record_observed([item.memory.id for item in results], snapshot)
        return serialized

    async def bridge_compose_injection(
        self,
        query: str,
        *,
        session_context: SessionContext | dict[str, Any] | None = None,
        top_k: int | None = None,
        max_chars: int | None = None,
        companion_bot_mood: str = "",
        companion_bot_energy: float = 0.0,
        p5_attestation: Any = None,
        p5_attestation_consumer: Any = None,
        laya_turn_bundle: Any = None,
        turn_intent_bundle: Any = None,
        _p5_gate_passed: bool = False,
    ) -> str:
        if not _p5_gate_passed:
            gate = await self._p5_gate(
                sink="bridge_serialization",
                attestation=p5_attestation,
                consumer=p5_attestation_consumer,
            )
            if not gate.get("ok"):
                return ""
        ctx = self.session_context_from_bridge(session_context)
        query_text = clean_text(query or ctx.message_text, 1400)
        if not query_text:
            return ""
        bundle_eval = evaluate_shared_recall_bundle(
            laya_turn_bundle=laya_turn_bundle,
            turn_intent_bundle=turn_intent_bundle,
            sources=(session_context,),
            text=query_text,
            config=self.config,
        )
        if bundle_eval.handled and not bundle_eval.allow:
            return ""
        effective_top_k = top_k or self.config.int("memory_injection.top_k", 4)
        if bundle_eval.handled:
            if bundle_eval.recall_need == "light":
                effective_top_k = max(1, min(effective_top_k, max(2, int(round(effective_top_k * 0.6)))))
            elif bundle_eval.recall_need == "deep":
                effective_top_k = max(effective_top_k, int(round(effective_top_k * 1.25)))
        return await self._compose_memory_injection(
            ctx,
            explicit_query=query_text,
            top_k=effective_top_k,
            max_chars=max_chars or self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
            note="bridge_injection",
            write_log=False,
            companion_bot_mood=companion_bot_mood,
            companion_bot_energy=companion_bot_energy,
        )

    async def bridge_compose_context(
        self,
        *,
        query: str = "",
        session_context: SessionContext | dict[str, Any] | None = None,
        top_k: int | None = None,
        max_chars: int | None = None,
        companion_bot_mood: str = "",
        companion_bot_energy: float = 0.0,
        retrieval_profile: str = "",
        p5_attestation: Any = None,
        p5_attestation_consumer: Any = None,
        laya_turn_bundle: Any = None,
        turn_intent_bundle: Any = None,
    ) -> str:
        gate = await self._p5_gate(
            sink="bridge_serialization",
            attestation=p5_attestation,
            consumer=p5_attestation_consumer,
        )
        if not gate.get("ok"):
            return ""
        profile = clean_text(retrieval_profile, 40).lower()
        fast_profile_enabled = {
            "schedule_fast": self.config.bool(
                "private_companion_bridge.schedule_fast_context_enabled",
                True,
            ),
            "outfit_fast": self.config.bool(
                "private_companion_bridge.outfit_fast_context_enabled",
                True,
            ),
        }
        if profile in fast_profile_enabled and fast_profile_enabled[profile]:
            return await self._bridge_compose_schedule_fast_context(
                query=query,
                session_context=session_context,
                top_k=top_k,
                max_chars=max_chars,
                companion_bot_mood=companion_bot_mood,
                companion_bot_energy=companion_bot_energy,
                context_kind="outfit" if profile == "outfit_fast" else "schedule",
            )
        return await self.bridge_compose_injection(
            query,
            session_context=session_context,
            top_k=top_k,
            max_chars=max_chars,
            companion_bot_mood=companion_bot_mood,
            companion_bot_energy=companion_bot_energy,
            laya_turn_bundle=laya_turn_bundle,
            turn_intent_bundle=turn_intent_bundle,
            _p5_gate_passed=True,
        )

    async def _bridge_compose_schedule_fast_context(
        self,
        *,
        query: str,
        session_context: SessionContext | dict[str, Any] | None,
        top_k: int | None,
        max_chars: int | None,
        companion_bot_mood: str,
        companion_bot_energy: float,
        context_kind: str = "schedule",
    ) -> str:
        started = time.monotonic()
        ctx = self._normalized_session_context(self.session_context_from_bridge(session_context))
        query_text = clean_text(query or ctx.message_text, 1400)
        if not query_text:
            return ""
        core_memories = await self.core_memories_for_context(ctx)
        core_memory_max_chars = self.config.int("core_memory.max_chars", DEFAULT_CORE_MEMORY_CHARS)
        limit = max(1, min(8, int(top_k or 6)))
        outfit_focus = clean_text(context_kind, 40).lower() == "outfit"
        fast_path = "outfit_fast_local" if outfit_focus else "schedule_fast_local"
        skip_reason = "skipped_outfit_fast" if outfit_focus else "skipped_schedule_fast"
        records = await self.store.list_schedule_context_memories(
            session_id=ctx.session_id,
            user_id=ctx.user_id,
            bot_id=ctx.bot_id,
            limit=max(72, limit * 12) if outfit_focus else max(24, limit * 6),
            strict_session_only=ctx.strict_session_only,
        )
        policy = self.visibility_policy()
        visible = [record for record in records if policy.is_visible(record, ctx)[0]]
        if not visible:
            self._last_retrieval_path_info = {
                "mode": "basic",
                "path": fast_path,
                "reason": "no_outfit_context" if outfit_focus else "no_schedule_context",
                "candidate_count": len(records),
                "embedding_reason": skip_reason,
            }
            return self.injection.compose(
                ctx,
                [],
                max_chars or self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
                core_memories=core_memories,
                core_memory_max_chars=core_memory_max_chars,
                max_item_chars=min(220, self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS)),
            )

        schedule_types = {"schedule_fragment", "persona_life", "companion_note"}
        profile_types = {"user_profile", "user_preference", "relationship_claim"}
        selected: list[tuple[str, MemoryRecord]] = []

        def record_text(record: MemoryRecord) -> str:
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            metadata_parts: list[str] = []
            for key in ("query_anchors", "topics", "keywords", "summary"):
                value = metadata.get(key)
                if isinstance(value, list):
                    metadata_parts.extend(clean_text(item, 120) for item in value if clean_text(item, 120))
                elif clean_text(value, 400):
                    metadata_parts.append(clean_text(value, 400))
            return clean_text(
                " ".join([record.content, record.evidence, " ".join(record.tags or []), *metadata_parts]),
                6000,
            ).lower()

        def profile_can_influence_fast_context(record: MemoryRecord) -> bool:
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            return clean_text(metadata.get("mention_policy"), 60).lower() != "avoid_unless_asked"

        if outfit_focus:
            outfit_tags = {"daily_outfit", "outfit", "clothing", "今日穿搭", "每日穿搭", "衣服颜色"}
            clothing_terms = ("穿搭", "衣服", "服装", "颜色", "配色", "裙", "外套", "上衣", "裤", "鞋", "饰品", "自拍", "造型")
            outfit_schedule_terms = (
                "天气", "气温", "降温", "下雨", "下雪", "出门", "外出", "室外", "运动",
                "上班", "工作", "聚会", "约会", "散步", "旅行", "正式场合",
            )
            relevant_image_terms = (
                "自拍", "穿搭", "衣服", "服装", "全身照", "半身照", "镜子", "造型",
            )

            def is_outfit_history(record: MemoryRecord) -> bool:
                tags = {clean_text(tag, 80).lower() for tag in (record.tags or []) if clean_text(tag, 80)}
                content = clean_text(record.content, 2000)
                return (
                    bool(tags & outfit_tags)
                    or clean_text(record.id, 160).startswith("private_companion_daily_outfit_")
                    or "每日穿搭图" in content
                    or "穿搭提示摘要" in content
                )

            outfit_records = [record for record in visible if is_outfit_history(record)]
            schedule_records = [
                record for record in visible
                if record.memory_type in schedule_types
                and not is_outfit_history(record)
                and any(term in record_text(record) for term in outfit_schedule_terms)
            ]
            profile_records = [
                record for record in visible
                if record.memory_type in profile_types
                and profile_can_influence_fast_context(record)
                and any(term in record_text(record) for term in clothing_terms)
            ]
            image_records = [
                record for record in visible
                if record.memory_type == "image_action"
                and any(term in record_text(record) for term in relevant_image_terms)
            ]
            seen: set[str] = set()

            def append_records(records_to_add: list[MemoryRecord], count: int, slot: str) -> None:
                added = 0
                for record in records_to_add:
                    if len(selected) >= limit or added >= count:
                        break
                    record_key = clean_text(record.id, 160) or f"object:{id(record)}"
                    if record_key in seen:
                        continue
                    seen.add(record_key)
                    selected.append((slot, record))
                    added += 1

            append_records(schedule_records, 1, "self_timeline")
            append_records(outfit_records, 2, "self_timeline")
            append_records(profile_records, 1, "user_profile")
            append_records(image_records, 1, "self_timeline")
            for records_to_add, slot in (
                (outfit_records, "self_timeline"),
                (schedule_records, "self_timeline"),
                (profile_records, "user_profile"),
                (image_records, "self_timeline"),
            ):
                append_records(records_to_add, limit, slot)
        else:
            schedule_profile_terms = (
                "日程", "安排", "提醒", "催", "主动", "打扰", "联系", "作息", "睡", "起床",
                "吃饭", "饮食", "工作", "上班", "下班", "学习", "运动", "时间", "早上", "晚上",
            )
            schedule_records = [record for record in visible if record.memory_type in schedule_types]
            activity_records = [
                record
                for record in visible
                if record.memory_type not in schedule_types and record.memory_type not in profile_types
            ]
            profile_records = [
                record for record in visible
                if record.memory_type in profile_types
                and profile_can_influence_fast_context(record)
                and any(term in record_text(record) for term in schedule_profile_terms)
            ]
            selected.extend(("self_timeline", record) for record in schedule_records[:2])
            selected.extend(("self_timeline", record) for record in activity_records[: max(0, limit - len(selected) - 1)])
            if profile_records and len(selected) < limit:
                selected.append(("user_profile", profile_records[0]))
            seen = {record.id for _slot, record in selected if record.id}
            allowed_profile_objects = {id(record) for record in profile_records}
            for record in visible:
                if len(selected) >= limit:
                    break
                if record.memory_type in profile_types and id(record) not in allowed_profile_objects:
                    continue
                if record.id and record.id in seen:
                    continue
                slot = "user_profile" if record.memory_type in profile_types else "self_timeline"
                selected.append((slot, record))
                if record.id:
                    seen.add(record.id)

        if not selected:
            self._last_retrieval_path_info = {
                "mode": "basic",
                "path": fast_path,
                "reason": "no_relevant_outfit_context" if outfit_focus else "no_schedule_context",
                "candidate_count": len(records),
                "embedding_reason": skip_reason,
            }
            return self.injection.compose(
                ctx,
                [],
                max_chars or self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
                core_memories=core_memories,
                core_memory_max_chars=core_memory_max_chars,
                max_item_chars=min(220, self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS)),
            )

        slot_map: dict[str, list[SearchResult]] = {"self_timeline": [], "user_profile": []}
        results: list[SearchResult] = []
        for index, (slot, record) in enumerate(selected):
            # Fast profiles already perform a narrow, intent-specific selection.
            # Mark usable facts as mention; tone now intentionally carries no raw text.
            expression = "mention"
            result = SearchResult(
                memory=record,
                score=max(0.1, 1.0 - index * 0.05),
                reason=f"{fast_path};slot={slot};expression={expression}",
            )
            slot_map[slot].append(result)
            results.append(result)
        slot_map = {slot: items for slot, items in slot_map.items() if items}
        self._last_retrieval_path_info = {
            "mode": "basic",
            "path": fast_path,
            "reason": "local_readonly_snapshot",
            "candidate_count": len(records),
            "selected_count": len(results),
            "embedding_reason": skip_reason,
            "provider_id": "",
        }
        if outfit_focus:
            intent_context = (
                "- 每日穿搭参考近期穿搭、日程、服装偏好和图片；历史穿搭不代表今天已穿，未知款式不补猜。"
            )
        else:
            intent_context = (
                "- 当前为日程连续性快速上下文；只参考近期 Bot 自我日程、行动和当前对象的稳定边界。\n"
                "- 本次未执行向量检索或重排；没有直接记录时保持不确定，不补造当前状态。"
            )
        injection = self.injection.compose(
            ctx,
            results,
            max_chars or self.config.int("memory_injection.max_chars", MAX_INJECTION_CHARS),
            intent_context=intent_context,
            slot_sections=self._slot_sections(slot_map),
            compact_memory=True,
            emotional_tone="neutral",
            companion_bot_mood=companion_bot_mood,
            companion_bot_energy=companion_bot_energy,
            time_of_day="" if outfit_focus else self._compute_time_of_day(),
            address_hint="" if outfit_focus else self._address_hint_for_injection(ctx),
            core_memories=core_memories,
            core_memory_max_chars=core_memory_max_chars,
            max_item_chars=min(220, self.config.int("memory_injection.max_item_chars", DEFAULT_MAX_ITEM_CHARS)),
        )
        logger.info(
            "[MemoryCompanion] %s快速上下文已生成: session=%s candidates=%s selected=%s chars=%s elapsed_ms=%s",
            "穿搭" if outfit_focus else "日程",
            ctx.session_id,
            len(records),
            len(results),
            len(injection),
            int((time.monotonic() - started) * 1000),
        )
        return injection

    def bridge_get_emotional_events(self, *, session_id: str = "", limit: int = 5) -> list[dict[str, Any]]:
        """Consume a redacted exact-window queue during the capability migration."""

        self._cleanup_emotional_event_queue()

        try:
            compatibility_enabled = self.config.bool(
                "private_companion_bridge.legacy_emotion_compatibility_enabled",
                True,
            )
        except Exception:
            compatibility_enabled = False
        if compatibility_enabled is not True:
            return []
        safe_session = clean_text(session_id, 220)
        if not safe_session or ":" not in safe_session:
            return []
        try:
            bounded_limit = max(1, min(20, int(limit or 5)))
        except (TypeError, ValueError):
            bounded_limit = 5
        now = time.time()
        reset_wall_ts = self._window_reset_wall_ts(safe_session)
        queue = self._emotional_event_queue.get(safe_session, [])
        fresh: list[dict[str, Any]] = []
        for item in queue:
            if not isinstance(item, dict):
                continue
            try:
                item_ts = float(item.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            if reset_wall_ts is not None and item_ts <= reset_wall_ts:
                continue
            age = now - item_ts
            if 0.0 <= age < self._EMOTIONAL_EVENT_TTL:
                fresh.append(item)
        self._emotional_event_queue[safe_session] = fresh
        selected = sorted(fresh, key=lambda item: float(item.get("ts") or 0.0), reverse=True)[:bounded_limit]
        consumed = {clean_text(item.get("id") or item.get("event_id"), 96) for item in selected}
        if consumed:
            self._emotional_event_queue[safe_session] = [
                item
                for item in fresh
                if clean_text(item.get("id") or item.get("event_id"), 96) not in consumed
            ]
        return [
            {
                "id": clean_text(item.get("id") or item.get("event_id"), 96),
                "event_type": clean_text(item.get("event_type"), 48),
                "energy_delta": float(item.get("energy_delta") or item.get("applied_energy_delta") or 0.0),
                "mood_hint": clean_text(item.get("mood_hint"), 40),
                "ts": float(item.get("ts") or 0.0),
            }
            for item in selected
        ]

    async def _recently_injected_memory_ids(
        self,
        *,
        session_id: str,
        scope: str,
        now: datetime | None = None,
    ) -> set[str]:
        if not session_id:
            return set()
        reader = getattr(getattr(self, "store", None), "recent_injection_logs", None)
        if not callable(reader):
            return set()
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff = current - timedelta(days=3)
        try:
            logs = await reader(limit=48, scope=scope, session_id=session_id)
        except Exception:
            return set()
        selected: set[str] = set()
        for row in logs or []:
            created = clean_text(row.get("created_at"), 96)
            try:
                logged_at = datetime.fromisoformat(created.replace("Z", "+00:00"))
                if logged_at.tzinfo is None:
                    logged_at = logged_at.replace(tzinfo=timezone.utc)
                logged_at = logged_at.astimezone(timezone.utc)
            except (TypeError, ValueError):
                continue
            if not cutoff <= logged_at <= current:
                continue
            ids = row.get("selected_memory_ids")
            if isinstance(ids, (list, tuple)):
                selected.update(clean_text(memory_id, 160) for memory_id in ids if clean_text(memory_id, 160))
        return selected

    async def bridge_search_open_loops(self, *, session_id: str = "", limit: int = 3) -> list[dict[str, Any]]:
        """Search for unresolved open-loop / promise memories for proactive companionship."""
        ctx = SessionContext(session_id=session_id or "", scope="private")
        now = time.time()
        recently_injected = await self._recently_injected_memory_ids(
            session_id=session_id, scope="private",
        )
        open_loops: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _append_candidate(memory: MemoryRecord) -> bool:
            if memory.id in seen_ids or memory.id in recently_injected:
                return False
            if clean_text(memory.sensitivity, 24).lower() == "restricted":
                return False
            metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
            try:
                open_loop_w = float(metadata.get("open_loop_weight") or 0.0)
                promise_w = float(metadata.get("promise_weight") or 0.0)
                emotional_debt_w = float(metadata.get("emotional_debt_weight") or 0.0)
            except Exception:
                open_loop_w = promise_w = emotional_debt_w = 0.0
            if max(open_loop_w, promise_w, emotional_debt_w) < 0.30 and not is_open_loop_candidate(memory):
                return False
            if is_open_loop_resolved(memory) or open_loop_expired(memory):
                return False
            occurred = clean_text(memory.occurred_at or memory.created_at, 40)
            age_days = None
            if occurred:
                dt = self._parse_iso(occurred)
                if dt is not None:
                    age_days = (
                        datetime.fromtimestamp(now, tz=timezone.utc) - dt
                    ).total_seconds() / 86400.0
            if age_days is not None and age_days < 0.5:
                return False
            seen_ids.add(memory.id)
            open_loops.append({
                "memory_id": memory.id,
                "content": clean_text(memory.content, 300),
                "session_id": memory.session_id,
                "occurred_at": occurred,
                "age_days": round(age_days, 1) if age_days is not None else None,
                "open_loop_weight": round(open_loop_w, 3),
                "promise_weight": round(promise_w, 3),
                "memory_reason": clean_text(metadata.get("memory_reason"), 200),
                "open_loops": list(metadata.get("open_loops") or []) if isinstance(metadata.get("open_loops"), list) else [],
            })
            return True

        if session_id:
            try:
                structured_rows = await self.store.list_active_open_loops(
                    session_id=session_id,
                    scope="private",
                    limit=max(limit * 2, 6),
                )
            except Exception:
                structured_rows = []
            for item in structured_rows:
                mid = clean_text(item.get("memory_id"), 120)
                if not mid or mid in seen_ids:
                    continue
                memory = await self.store.get_memory(mid)
                if memory is not None:
                    _append_candidate(memory)
                    if len(open_loops) >= limit:
                        return open_loops

        try:
            results = await self.search(
                "约定 承诺 下次 没完成 待续 还没 回头 提醒",
                ctx,
                top_k=max(limit * 3, 6),
            )
        except Exception:
            return open_loops
        for item in results:
            _append_candidate(item.memory)
            if len(open_loops) >= limit:
                break
        return open_loops

    @classmethod
    def _is_genuine_scar_memory(
        cls,
        memory: Any,
        metadata: dict[str, Any],
        scar_w: float,
    ) -> bool:
        """Guard against playful/positive/reconciled rows carrying stale or noisy scar_weight."""
        _ = memory
        if scar_w < 0.55:
            return False
        signals = metadata.get("signals") if isinstance(metadata.get("signals"), dict) else {}
        unresolved_hurt = signals.get("unresolved_hurt") if "unresolved_hurt" in signals else metadata.get("unresolved_hurt")
        if unresolved_hurt is False:
            return False
        raw_polarity = clean_text(
            signals.get("emotional_polarity") or metadata.get("emotional_polarity"),
            40,
        ).lower()
        if raw_polarity in {"positive", "warm"}:
            return False
        if unresolved_hurt is True:
            return True
        sentiment = clean_text(metadata.get("sentiment"), 40).lower()
        if sentiment == "positive":
            return False
        phase = clean_text(
            signals.get("relationship_phase") or metadata.get("relationship_phase"),
            40,
        ).lower()
        if phase in {"closeness", "promise", "repair", "comfort", "neutral"}:
            return False
        if phase == "sensitive" and sentiment != "negative":
            return False
        return True

    def _collect_and_queue_emotional_events(
        self,
        ctx: SessionContext,
        results: list[Any],
        *,
        companion_bot_mood: str = "",
        companion_bot_energy: float = 0.0,
        emotional_tone: str = "neutral",
    ) -> list[dict[str, Any]]:
        """Detect emotional signals from recalled memories, queue them in memory, and return fresh events."""
        if not results:
            return []
        now = time.time()
        cooldown_seconds = max(60.0, float(getattr(self, "_MEMORY_RECALL_EMOTION_COOLDOWN_SECONDS", 21600.0)))
        cooldown_map = self.__dict__.setdefault("_memory_recall_emotion_cooldown", {})
        cooldown_bucket = int(now // cooldown_seconds)
        session_key = clean_text(ctx.session_id, 200)
        events: list[dict[str, Any]] = []
        pending_cooldown_keys: list[tuple[str, str, str]] = []
        seen_in_call: set[tuple[str, str, str]] = set()
        for item in results:
            memory = getattr(item, "memory", None)
            if memory is None:
                continue
            metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
            try:
                scar_w = float(metadata.get("scar_weight") or 0.0)
                emotional_w = float(metadata.get("emotional_weight") or 0.0)
                relationship_w = float(metadata.get("relationship_weight") or 0.0)
                vulnerability_w = float(metadata.get("vulnerability_weight") or 0.0)
            except Exception:
                scar_w = emotional_w = relationship_w = vulnerability_w = 0.0
            event_type = ""
            energy_delta = 0.0
            mood_hint = ""
            if self._is_genuine_scar_memory(memory, metadata, scar_w):
                event_type = "scar_touched"
                energy_delta = -min(8.0, scar_w * 10.0)
                mood_hint = "低落"
            elif emotional_w >= 0.50 and relationship_w >= 0.40:
                event_type = "warm_memory"
                energy_delta = min(5.0, emotional_w * 6.0)
                mood_hint = "微暖"
            elif vulnerability_w >= 0.50 and emotional_tone in ("vulnerable", "warm", "nostalgic"):
                event_type = "vulnerable_resonance"
                energy_delta = -min(4.0, vulnerability_w * 5.0)
                mood_hint = "柔软"
            if not event_type:
                continue
            memory_key = clean_text(getattr(memory, "id", ""), 120)
            cooldown_key = (session_key, memory_key, event_type)
            if cooldown_key in seen_in_call:
                continue
            last_emitted_at = cooldown_map.get(cooldown_key)
            if isinstance(last_emitted_at, (int, float)) and 0.0 <= (now - float(last_emitted_at)) < cooldown_seconds:
                continue
            refs = memory_emotion_refs(memory, ctx)
            if refs is None:
                continue
            # Mood resonance check: if Bot is already in a contrasting mood, dampen the drift
            if companion_bot_mood:
                mood_lower = companion_bot_mood.strip().lower()
                if event_type == "warm_memory" and any(kw in mood_lower for kw in ("难过", "伤心", "累", "疲惫")):
                    energy_delta *= 0.5
                if event_type == "scar_touched" and any(kw in mood_lower for kw in ("开心", "愉快", "兴奋")):
                    energy_delta *= 0.6
            dedupe_key = f"{ctx.session_id}|recall:{cooldown_bucket}|{memory.id}|{event_type}"
            event_id = hashlib.sha1(
                dedupe_key.encode("utf-8", errors="ignore")
            ).hexdigest()[:20]
            event = normalize_emotion_event({
                "event_id": f"emo_{event_id}",
                "trace_id": f"etr_{event_id}",
                "producer_plugin": "memory_companion",
                "origin_kind": "memory_recall",
                "platform": ctx.platform,
                "bot_id": ctx.bot_id,
                "scope": ctx.scope,
                "session_id": ctx.session_id,
                **refs,
                "event_type": event_type,
                "intensity": max(scar_w, emotional_w, vulnerability_w) * 100.0,
                "confidence": max(0.5, min(1.0, getattr(item, "score", 0.5))),
                "valence_hint": 0.35 if event_type == "warm_memory" else -0.45 if event_type == "scar_touched" else -0.1,
                "arousal_hint": min(1.0, max(scar_w, emotional_w)),
                "vulnerability_hint": max(vulnerability_w, 0.6 if event_type == "vulnerable_resonance" else 0.0),
                "source_rule": event_type,
                "occurred_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds"),
                "dedupe_key": dedupe_key,
                "payload_hash": hashlib.sha256(memory.id.encode("utf-8", errors="ignore")).hexdigest(),
                "privacy_level": "redacted",
                "applied_energy_delta": round(energy_delta, 2),
                "status": "observed",
                "reason_codes": [event_type, "memory_recall_resonance"],
            }, producer_plugin="memory_companion")
            event.update({
                "id": event["event_id"],
                "ts": now,
                "memory_id": memory.id,
                "energy_delta": round(energy_delta, 2),
                "mood_hint": mood_hint,
                "scar_weight": round(scar_w, 3),
                "emotional_weight": round(emotional_w, 3),
            })
            seen_in_call.add(cooldown_key)
            pending_cooldown_keys.append(cooldown_key)
            events.append(event)
        if not events:
            return []
        self._cleanup_emotional_event_queue(now=now)
        queue = self._emotional_event_queue.setdefault(ctx.session_id, [])
        existing_ids = {clean_text(item.get("id"), 80) for item in queue if isinstance(item, dict)}
        fresh_events: list[dict[str, Any]] = []
        for event, cooldown_key in zip(events, pending_cooldown_keys):
            if clean_text(event.get("id"), 80) not in existing_ids:
                fresh_events.append(event)
                cooldown_map[cooldown_key] = now
        if len(cooldown_map) > self._MEMORY_RECALL_EMOTION_COOLDOWN_MAX:
            overflow = len(cooldown_map) - self._MEMORY_RECALL_EMOTION_COOLDOWN_MAX
            for stale_key, _ts in sorted(cooldown_map.items(), key=lambda pair: float(pair[1] or 0.0))[:overflow]:
                cooldown_map.pop(stale_key, None)
        queue.extend(fresh_events)
        # Trim old events
        queue[:] = [e for e in queue if (now - e.get("ts", 0)) < self._EMOTIONAL_EVENT_TTL]
        if len(queue) > self._EMOTIONAL_EVENT_MAX_PER_SESSION:
            queue[:] = queue[-self._EMOTIONAL_EVENT_MAX_PER_SESSION:]
        return fresh_events

    async def _detect_and_queue_emotional_events(
        self,
        ctx: SessionContext,
        results: list[Any],
        *,
        companion_bot_mood: str = "",
        companion_bot_energy: float = 0.0,
        emotional_tone: str = "neutral",
    ) -> None:
        """Detect emotional signals from recalled memories and persist drift events."""
        fresh_events = self._collect_and_queue_emotional_events(
            ctx,
            results,
            companion_bot_mood=companion_bot_mood,
            companion_bot_energy=companion_bot_energy,
            emotional_tone=emotional_tone,
        )
        for event in fresh_events:
            await self.store.upsert_emotion_event(event)

    def _cleanup_emotional_event_queue(self, *, now: float | None = None) -> None:
        """Drop expired session buckets so long-lived processes do not retain old keys."""

        current = time.time() if now is None else float(now)
        if now is None and current - self._emotional_event_last_cleanup < 60.0:
            return
        self._emotional_event_last_cleanup = current
        for session_id, queue in list(self._emotional_event_queue.items()):
            if not isinstance(queue, list):
                self._emotional_event_queue.pop(session_id, None)
                continue
            fresh: list[dict[str, Any]] = []
            for item in queue:
                if not isinstance(item, dict):
                    continue
                try:
                    age = current - float(item.get("ts") or 0.0)
                except (TypeError, ValueError):
                    continue
                if 0.0 <= age < self._EMOTIONAL_EVENT_TTL:
                    fresh.append(item)
            if fresh:
                self._emotional_event_queue[session_id] = fresh[-self._EMOTIONAL_EVENT_MAX_PER_SESSION:]
            elif session_id in self._emotional_event_queue:
                self._emotional_event_queue.pop(session_id, None)
        cooldown_map = self.__dict__.get("_memory_recall_emotion_cooldown")
        if isinstance(cooldown_map, dict) and cooldown_map:
            cooldown_seconds = max(60.0, float(getattr(self, "_MEMORY_RECALL_EMOTION_COOLDOWN_SECONDS", 21600.0)))
            for cooldown_key, ts in list(cooldown_map.items()):
                try:
                    age = current - float(ts or 0.0)
                except (TypeError, ValueError):
                    cooldown_map.pop(cooldown_key, None)
                    continue
                if age < 0.0 or age >= cooldown_seconds:
                    cooldown_map.pop(cooldown_key, None)

    @staticmethod
    def _same_private_emotion_domain(event: Any, ctx: SessionContext) -> bool:
        if not isinstance(event, dict):
            return False
        actor = event.get("actor_ref") if isinstance(event.get("actor_ref"), dict) else {}
        target = event.get("target_ref") if isinstance(event.get("target_ref"), dict) else {}
        bot_id = clean_text(ctx.bot_id, 160)
        platform = clean_text(ctx.platform, 80)
        user_id = clean_text(ctx.user_id, 160)
        return (
            bool(bot_id and platform and user_id)
            and clean_text(ctx.scope, 24).lower() == "private"
            and clean_text(event.get("bot_id"), 160) == bot_id
            and clean_text(event.get("scope"), 24).lower() == "private"
            and clean_text(event.get("platform"), 80) == platform
            and clean_text(actor.get("kind"), 24) == "user"
            and clean_text(actor.get("id"), 160) == user_id
            and clean_text(target.get("kind"), 24) == "bot"
            and clean_text(target.get("id"), 160) == bot_id
        )

    def _get_cross_window_emotional_hint(self, ctx: SessionContext) -> str:
        """Generate a subtle hint about emotional residue from other chat windows.

        This creates cross-window emotional continuity: if the bot recently touched
        scar or warm memories in another session, a faint residue influences the
        current session's atmosphere without leaking private content.
        """
        if not self.config.bool("private_companion_bridge.cross_window_emotional_continuity_enabled", False):
            return ""
        now = time.time()
        current_session = clean_text(ctx.session_id, 220)
        if not current_session:
            return ""
        # Collect recent events from OTHER sessions (within last 30 minutes)
        recent_window = 1800.0  # 30 minutes
        current_reset_ts = self._window_reset_wall_ts(current_session)
        other_events: list[dict[str, Any]] = []
        for session_id, queue in self._emotional_event_queue.items():
            if session_id == current_session:
                continue
            other_reset_ts = self._window_reset_wall_ts(session_id)
            reset_floor = max(current_reset_ts or 0.0, other_reset_ts or 0.0)
            for event in queue:
                try:
                    event_ts = float(event.get("ts") or 0.0)
                except (TypeError, ValueError):
                    continue
                if reset_floor > 0.0 and event_ts <= reset_floor:
                    continue
                age = now - event_ts
                if (
                    0.0 <= age < recent_window
                    and self._same_private_emotion_domain(event, ctx)
                ):
                    other_events.append(event)
        if not other_events:
            return ""
        # Categorize
        scar_count = sum(1 for e in other_events if e.get("event_type") == "scar_touched")
        warm_count = sum(1 for e in other_events if e.get("event_type") == "warm_memory")
        vulnerable_count = sum(1 for e in other_events if e.get("event_type") == "vulnerable_resonance")
        # Build hint without leaking content
        hints: list[str] = []
        if scar_count >= 2:
            hints.append("你刚刚在别处想起了一些沉重的事，此刻心里还有点闷；这不会影响你对当前对话的回应，但语气可能会不自觉柔和一些。")
        elif scar_count == 1:
            hints.append("你刚才在另一个对话里触碰到了一点旧事，心里还有一丝余波；自然回应就好，不需要刻意掩饰。")
        if warm_count >= 2:
            hints.append("你最近在别的对话里感受到了不少温暖，此刻心情底色偏暖；可以更自然地用这份温度回应当前的人。")
        elif warm_count == 1:
            hints.append("你刚才在别处想起了一些温暖的事，心里还带着一点柔软；这会让你的回应更自然地带着温度。")
        if vulnerable_count >= 1:
            hints.append("你刚刚在另一个窗口感受到了一些脆弱共鸣，此刻对对方的情绪可能更敏感一些。")
        if not hints:
            return ""
        return " ".join(hints)

    def _get_cross_window_emotional_state(
        self,
        *,
        exclude_session_id: str = "",
        window_seconds: float = 1800.0,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Deprecated unscoped aggregate; callers must use a delivery context."""
        _ = (exclude_session_id, window_seconds, limit)
        return {
            "enabled": False,
            "state": "migration_required",
            "error_code": "delivery_context_required",
            "total": 0,
            "scar_count": 0,
            "warm_count": 0,
            "vulnerable_count": 0,
        }

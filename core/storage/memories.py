"""Core memory CRUD, reaction feedback, cascade delete, person erasure, review queue, livingmemory repair, visibility, lifecycle, and heat decay."""
from __future__ import annotations
import math
import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from ..astrbot_compat import logger
from ..memory_atom import (
    DURABILITY_LEVELS,
    SENSITIVITY_LEVELS,
    clamp_score,
    normalize_durability,
    normalize_sensitivity,
    normalize_validity_status,
    row_value,
)
from ..memory_lifecycle import (
    REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
    REINFORCEMENT_HEAT_ZERO_EPSILON,
    compute_decayed_reinforcement,
)
from ..memory_revision import (
    MemoryRevisionError,
    correction_owner,
    correction_scope,
    current_memory,
    digest,
    memory_ref,
    revised_memory,
)
from ..memory_tier import apply_tier_to_record
from ..models import (
    MemoryRecord,
    clean_text,
    json_dumps,
    json_loads,
    new_id,
    normalize_explicit_person_binding,
    utc_now,
)
from ..scope_envelope import (
    ScopeEnvelope,
    can_dedup_merge,
    is_active_validity,
    max_sensitivity,
)
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value


class StoreMemoriesMixin:
    """Core memory CRUD, reaction feedback, cascade delete, person erasure, review queue, livingmemory repair, visibility, lifecycle, and heat decay."""

    DEFAULT_ACCESS_REINFORCEMENT_STEP = 0.01
    _COUNTER_BATCH_CHUNK_SIZE = 500
    _HEAT_DECAY_CURSOR_KEY = "reinforcement_heat_decay_cursor"
    _HEAT_DECAY_CYCLE_START_KEY = "reinforcement_heat_decay_cycle_started_at"
    _HEAT_DECAY_LAST_AT_KEY = "reinforcement_heat_last_decayed_at"

    @staticmethod
    def _memory_atom_record_for_row(
        row: sqlite3.Row,
        *,
        reset_semantic_keys: bool = False,
        **changes: Any,
    ) -> MemoryRecord:
        payload = dict(row)
        payload.update(changes)
        if reset_semantic_keys:
            payload["canonical_key"] = ""
            payload["content_fingerprint"] = ""
        return MemoryRecord.from_row(payload)

    async def insert_memory(self, record: MemoryRecord, review_reason: str = "") -> str:
        return await self._run_recoverable_database_operation(
            self._insert_memory_sync,
            record,
            review_reason,
        )

    async def upsert_bot_personal_archive(self, record: MemoryRecord) -> dict[str, Any]:
        """Commit the archive version check and row update in one transaction."""
        return await self._run_recoverable_database_operation(self._upsert_bot_personal_archive_sync, record)

    def _upsert_bot_personal_archive_sync(self, record: MemoryRecord) -> dict[str, Any]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        version = metadata.get("version")
        fingerprint = metadata.get("payload_fingerprint")
        if metadata.get("bot_personal") is not True or type(version) is not int or version < 1 or not fingerprint:
            raise ValueError("invalid_bot_personal_archive_record")
        receipt = {"ok": False, "record_id": record.id, "version": version,
                   "deduplicated": False, "error_code": None, "state": "sent"}
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT metadata FROM memories WHERE id=?", (record.id,)).fetchone()
            if row is not None:
                previous = json_loads(row["metadata"], {})
                old_version = int(previous.get("version") or 0)
                if old_version > version:
                    return {**receipt, "version": old_version, "state": "stale_version", "error_code": "stale_version"}
                if old_version == version:
                    if previous.get("payload_fingerprint") == fingerprint:
                        return {**receipt, "ok": True, "state": "deduplicated", "deduplicated": True}
                    return {**receipt, "state": "version_conflict", "error_code": "version_conflict"}
            stored_id = self._insert_memory_sync(record, _commit=False)
            if stored_id != record.id:
                raise RuntimeError("archive_identity_conflict")
        return {**receipt, "ok": True}

    def _insert_memory_sync(
        self,
        record: MemoryRecord,
        review_reason: str = "",
        _commit: bool = True,
        _source_event_ids: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        # _commit=False 用于批量写链：由外层事务统一提交，避免逐次 fsync。
        record.ensure_defaults()
        # 写进来的那一刻就分好轻重：刻骨的留住原文，日常的照常衰减。
        apply_tier_to_record(record)
        data = record.to_db()
        columns = ", ".join(data.keys())
        placeholders = ", ".join(f":{key}" for key in data.keys())
        updates = ", ".join(f"{key}=excluded.{key}" for key in data.keys() if key != "id")
        incoming_env = ScopeEnvelope.from_record(record)
        with self._lock:
            duplicate = None
            if record.content_fingerprint and not incoming_env.has_attribution_conflict:
                fp_candidates = self._conn.execute(
                    """
                    SELECT id, importance, confidence, merged_count, evidence, metadata,
                           subject_person_id, identity_assurance,
                           scope, visibility, group_id, session_id, platform, owner_bot_id,
                           sensitivity, validity_status, lifecycle, valid_to
                    FROM memories
                    WHERE content_fingerprint=? AND id<>? AND lifecycle!='archived'
                      AND COALESCE(validity_status, 'active') = 'active'
                      AND COALESCE(scope, '') = ?
                      AND COALESCE(visibility, '') = ?
                      AND COALESCE(group_id, '') = ?
                      AND subject_person_id IN ('', ?)
                    ORDER BY merged_count DESC, updated_at DESC
                    LIMIT 20
                    """,
                    (
                        record.content_fingerprint,
                        record.id,
                        record.scope,
                        record.visibility,
                        record.group_id,
                        record.subject_person_id,
                    ),
                ).fetchall()
                for cand in fp_candidates:
                    if not is_active_validity(
                        cand["validity_status"], cand["lifecycle"], cand["valid_to"]
                    ):
                        continue
                    cand_env = ScopeEnvelope.from_row(cand)
                    if can_dedup_merge(
                        cand_env,
                        incoming_env,
                        existing_sensitivity=row_value(cand, "sensitivity", "internal"),
                        incoming_sensitivity=record.sensitivity or "internal",
                        existing_validity=row_value(cand, "validity_status", "active"),
                        incoming_validity=record.validity_status or "active",
                    ).allowed:
                        duplicate = cand
                        break
            if duplicate is None and record.subject and record.memory_type:
                duplicate = self._person_duplicate_sync(record, incoming_env=incoming_env)
            if duplicate:
                dup_before_row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?",
                    (duplicate["id"],),
                ).fetchone()
                duplicate_person_id, duplicate_assurance = normalize_explicit_person_binding(
                    duplicate["subject_person_id"],
                    duplicate["identity_assurance"],
                )
                merged_person_id = duplicate_person_id or record.subject_person_id
                merged_assurance = duplicate_assurance or record.identity_assurance
                merged_sensitivity = max_sensitivity(
                    row_value(duplicate, "sensitivity", ""),
                    record.sensitivity,
                    default=record.sensitivity or "internal",
                )
                merged_metadata = json_loads(duplicate["metadata"], {})
                if not isinstance(merged_metadata, dict):
                    merged_metadata = {}
                incoming_metadata = record.metadata if isinstance(record.metadata, dict) else {}
                merged_metadata.setdefault("merged_from", [])
                merged_from = merged_metadata.get("merged_from")
                if isinstance(merged_from, list) and record.id not in merged_from:
                    merged_from.append(record.id)
                merged_metadata["last_merge_source"] = record.source_plugin
                for key, value in incoming_metadata.items():
                    if key in {
                        "persona_importance",
                        "relationship_weight",
                        "emotional_weight",
                        "promise_weight",
                        "open_loop_weight",
                        "creative_weight",
                        "preference_weight",
                        "self_continuity_weight",
                        "freshness_weight",
                        "scar_weight",
                        "emotional_debt_weight",
                    }:
                        try:
                            merged_metadata[key] = max(float(merged_metadata.get(key) or 0.0), float(value or 0.0))
                        except Exception:
                            merged_metadata.setdefault(key, value)
                    elif key in {
                        "memory_reason",
                        "relationship_phase",
                        "decay_mode",
                        "last_emotional_touch_at",
                        "importance_evaluator",
                        "importance_source",
                    }:
                        if value:
                            merged_metadata[key] = value
                    elif key == "mention_policy":
                        incoming_policy = clean_text(value, 60)
                        existing_policy = clean_text(merged_metadata.get(key), 60)
                        policy_rank = {
                            "direct": 0,
                            "soft_echo": 1,
                            "tone_only": 2,
                            "avoid_unless_asked": 3,
                        }
                        if incoming_policy and policy_rank.get(incoming_policy, 1) > policy_rank.get(existing_policy, -1):
                            merged_metadata[key] = incoming_policy
                    elif key == "mentionability_score":
                        try:
                            incoming_score = float(value or 0.5)
                            existing_score = float(merged_metadata.get(key, 0.5) or 0.5)
                            merged_metadata[key] = round(min(incoming_score, existing_score), 3)
                        except Exception:
                            merged_metadata.setdefault(key, value)
                    elif key == "mention_policy_source":
                        merged_metadata.setdefault(key, value)
                    elif key == "persona_dimensions" and isinstance(value, list):
                        old_dimensions = merged_metadata.get("persona_dimensions")
                        if not isinstance(old_dimensions, list):
                            old_dimensions = []
                        merged_metadata[key] = list(dict.fromkeys([*old_dimensions, *value]))
                if "sensitivity" in merged_metadata or merged_sensitivity != row_value(duplicate, "sensitivity", ""):
                    merged_metadata["sensitivity"] = merged_sensitivity
                merged_metadata["last_merged_at"] = utc_now()
                if record.session_id:
                    merged_sessions = merged_metadata.get("merged_sessions")
                    if not isinstance(merged_sessions, list):
                        merged_sessions = []
                    session_key = clean_text(record.session_id, 120)
                    if session_key and session_key not in merged_sessions:
                        merged_sessions.append(session_key)
                    merged_metadata["merged_sessions"] = merged_sessions[-8:]
                evidence = duplicate["evidence"] or record.evidence
                if record.evidence and record.evidence not in evidence:
                    evidence = clean_text(f"{evidence}\n---\n{record.evidence}", 4000)
                self._conn.execute(
                    """
                    UPDATE memories
                    SET subject_person_id=?, identity_assurance=?,
                        importance=max(importance, ?),
                        confidence=max(confidence, ?),
                        sensitivity=?,
                        evidence=?,
                        metadata=?,
                        merged_count=COALESCE(merged_count, 1) + 1,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        merged_person_id,
                        merged_assurance,
                        record.importance,
                        record.confidence,
                        merged_sensitivity,
                        evidence,
                        json_dumps(merged_metadata),
                        utc_now(),
                        duplicate["id"],
                    ),
                )
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (duplicate["id"],)).fetchone()
                self._upsert_memory_fts_row(row)
                self._sync_memory_person_links_in_tx_sync(
                    row, source_event_ids=_source_event_ids
                )
                if dup_before_row is not None:
                    try:
                        from ..mutation_ledger import (
                            OP_KIND_DEDUP_MERGE,
                            record_mutation_batch_sync,
                            serialize_memory_row_sync,
                        )

                        dup_snap = serialize_memory_row_sync(self._conn, dup_before_row)
                        if dup_snap:
                            dup_id_str = str(duplicate["id"])
                            if self._conn.in_transaction:
                                with self._transaction_sync():
                                    record_mutation_batch_sync(
                                        self,
                                        op_kind=OP_KIND_DEDUP_MERGE,
                                        actor="auto_dedup",
                                        before_rows=[dup_snap],
                                        after_ids=[dup_id_str],
                                        affected_count=1,
                                        summary_text="去重合并了 1 条重复记忆",
                                        metadata={
                                            "kept_id": dup_id_str,
                                            "merged_from_id": str(record.id),
                                            "duplicates_archived": 1,
                                            "kept_count": 1,
                                        },
                                        _conn=self._conn,
                                    )
                            else:
                                record_mutation_batch_sync(
                                    self,
                                    op_kind=OP_KIND_DEDUP_MERGE,
                                    actor="auto_dedup",
                                    before_rows=[dup_snap],
                                    after_ids=[dup_id_str],
                                    affected_count=1,
                                    summary_text="去重合并了 1 条重复记忆",
                                    metadata={
                                        "kept_id": dup_id_str,
                                        "merged_from_id": str(record.id),
                                        "duplicates_archived": 1,
                                        "kept_count": 1,
                                    },
                                    _conn=self._conn,
                                )
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 记录去重合并时光机账本失败，不影响主写入: %s",
                            exc,
                        )
                merged_is_core = self._row_is_core_memory(row)
                if _commit:
                    self._conn.commit()
                result_id = str(duplicate["id"])
                if _commit and merged_is_core and clean_text(record.source_plugin, 80) != "memory_companion_core_auto":
                    notify_core_reason = "insert_memory_merge_core"
                else:
                    notify_core_reason = ""
            else:
                self._conn.execute(
                    f"INSERT INTO memories ({columns}) VALUES ({placeholders}) "
                    f"ON CONFLICT(id) DO UPDATE SET {updates}",
                    data,
                )
                if record.review_status == "pending" or review_reason:
                    self._upsert_review_sync(record.id, review_reason or "待人工确认")
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (record.id,)).fetchone()
                self._upsert_memory_fts_row(row)
                self._sync_memory_person_links_in_tx_sync(
                    row, source_event_ids=_source_event_ids
                )
                inserted_is_core = self._row_is_core_memory(row)
                if _commit:
                    self._conn.commit()
                result_id = record.id
                if _commit and inserted_is_core and clean_text(record.source_plugin, 80) != "memory_companion_core_auto":
                    notify_core_reason = "insert_core_memory"
                else:
                    notify_core_reason = ""
        if notify_core_reason:
            self._notify_core_memory_mutation_sync(reason=notify_core_reason)
        return result_id

    def _person_duplicate_sync(
        self,
        record: MemoryRecord,
        *,
        incoming_env: ScopeEnvelope | None = None,
    ) -> Any:
        """同域跨会话去重：仅允许完全相同 ScopeEnvelope（含 scope/visibility/group/platform_family/bot/persona）且 active 的记录合并。"""
        subject = getattr(record, "subject", None)
        subject_id = clean_text(getattr(subject, "id", ""), 120)
        content = clean_text(record.content, 8000)
        if not subject_id or not content or len(content) < 8:
            return None
        # 带幂等键的记录是「别人点名要写进去的第 N 件事」，键不同就代表本来就该是两行
        # （bot 自我记忆 / 外部插件写入都靠这个键区分），不能被内容相同合并掉。
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        if clean_text(metadata.get("idempotency_key"), 200):
            return None
        # 规则抽取的档案记忆（用户档案/偏好/习惯）一条一个证据来源：同样一句「喜欢宝宝」
        # 从两个会话抽出来是两条独立证据，合并会丢掉来源，也会把档案修复计划打残。
        if record.memory_type in self.PROFILE_MEMORY_TYPES:
            return None
        if clean_text(metadata.get("extractor"), 40) or clean_text(
            metadata.get("source_memory_id"), 120
        ):
            return None
        env = incoming_env or ScopeEnvelope.from_record(record)
        if env.has_attribution_conflict:
            return None
        subject_kind = clean_text(getattr(subject, "kind", ""), 40) or "user"
        rows = self._conn.execute(
            """
            SELECT id, importance, confidence, merged_count, evidence, metadata,
                   subject_person_id, identity_assurance,
                   scope, visibility, group_id, session_id, platform, owner_bot_id,
                   sensitivity, validity_status, lifecycle, valid_to
            FROM memories
            WHERE subject_kind=?
              AND subject_id=?
              AND memory_type=?
              AND COALESCE(owner_bot_id, '')=?
              AND COALESCE(scope, '')=?
              AND COALESCE(visibility, '')=?
              AND COALESCE(group_id, '')=?
              AND lifecycle!='archived'
              AND COALESCE(validity_status, 'active') = 'active'
              AND content=?
              AND id<>?
              AND subject_person_id IN ('', ?)
              AND COALESCE(
                  CASE WHEN json_valid(metadata)
                       THEN json_extract(metadata, '$.idempotency_key')
                       ELSE '' END, ''
              ) = ''
              AND COALESCE(
                  CASE WHEN json_valid(metadata)
                       THEN json_extract(metadata, '$.persona_id')
                       ELSE '' END, ''
              ) = ?
            ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
            LIMIT 20
            """,
            (
                subject_kind,
                subject_id,
                record.memory_type,
                clean_text(record.owner_bot_id, 120),
                record.scope,
                record.visibility,
                record.group_id,
                content,
                record.id,
                record.subject_person_id,
                env.persona_id,
            ),
        ).fetchall()
        for cand in rows:
            if not is_active_validity(
                cand["validity_status"], cand["lifecycle"], cand["valid_to"]
            ):
                continue
            cand_env = ScopeEnvelope.from_row(cand)
            if can_dedup_merge(
                cand_env,
                env,
                existing_sensitivity=row_value(cand, "sensitivity", "internal"),
                incoming_sensitivity=record.sensitivity or "internal",
                existing_validity=row_value(cand, "validity_status", "active"),
                incoming_validity=record.validity_status or "active",
            ).allowed:
                return cand
        return None

    def _upsert_review_sync(self, memory_id: str, reason: str) -> None:
        now = utc_now()
        self._conn.execute(
            """
            INSERT INTO review_queue(id, memory_id, reason, status, created_at, updated_at)
            VALUES(:id, :memory_id, :reason, 'pending', :created_at, :updated_at)
            ON CONFLICT(memory_id, reason) DO UPDATE SET updated_at=excluded.updated_at
            """,
            {
                "id": new_id("review"),
                "memory_id": memory_id,
                "reason": clean_text(reason, 500),
                "created_at": now,
                "updated_at": now,
            },
        )

    async def get_memory(self, memory_id: str) -> MemoryRecord | None:
        return await self._run_recoverable_database_operation(self._get_memory_sync, memory_id)

    def _get_memory_sync(self, memory_id: str) -> MemoryRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return MemoryRecord.from_row(row) if row else None

    async def get_memories_by_ids(self, memory_ids: list[str]) -> dict[str, MemoryRecord]:
        return await self._run_recoverable_database_operation(self._get_memories_by_ids_sync, memory_ids)

    def _get_memories_by_ids_sync(self, memory_ids: list[str]) -> dict[str, MemoryRecord]:
        ids = [clean_text(mid, 120) for mid in memory_ids if clean_text(mid, 120)]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        return {row["id"]: MemoryRecord.from_row(row) for row in rows}

    async def update_memory_owner_bot(self, memory_id: str, owner_bot_id: str) -> bool:
        """Update the Memory Atom owner and its mirrored metadata field."""
        return await self._run_recoverable_database_operation(
            self._update_memory_owner_bot_sync,
            memory_id,
            owner_bot_id,
        )

    def _update_memory_owner_bot_sync(self, memory_id: str, owner_bot_id: str) -> bool:
        memory_id = clean_text(memory_id, 120)
        owner_bot_id = clean_text(owner_bot_id, 120)
        if not memory_id or not owner_bot_id or owner_bot_id.casefold() in {"self", "bot", "bot_self"}:
            return False
        updated = False
        was_core = False
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                if not row:
                    return False
                was_core = self._row_is_core_memory(row)
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["owner_bot_id"] = owner_bot_id
                atom = self._memory_atom_record_for_row(
                    row,
                    metadata=json_dumps(metadata),
                    owner_bot_id=owner_bot_id,
                )
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET owner_bot_id=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        owner_bot_id,
                        json_dumps(metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        memory_id,
                    ),
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
                updated = cur.rowcount > 0
        if updated and was_core:
            self._notify_core_memory_mutation_sync(reason="update_memory_owner_bot")
        return updated

    async def correct_user_memory(self, ctx, *, action="correct", memory_id="", expected_version="",
                                  correction_id="", content="", profile_value="", profile_polarity="", trace_id=""):
        return await self._run_recoverable_database_operation(
            self._correct_user_memory_sync, ctx, action, memory_id, expected_version,
            correction_id, content, profile_value, profile_polarity, trace_id,
        )

    def _correct_user_memory_sync(self, ctx, action, memory_id, expected_version,
                                 correction_id, content, profile_value, profile_polarity, trace_id):
        if action not in {"correct", "lookup"} or not correction_id or len(correction_id) > 120:
            raise MemoryRevisionError("invalid_correction_request")
        scope_ref = correction_scope(ctx)
        request_hash = digest([memory_id, expected_version, content, profile_value, profile_polarity, ctx.message_id, ctx.message_text])
        with self._lock, self._transaction_sync():
            existing = self._conn.execute(
                "SELECT * FROM memory_correction_receipts WHERE scope_ref=? AND correction_id=?",
                (scope_ref, correction_id),
            ).fetchone()
            if existing:
                if action != "lookup" and existing["request_hash"] != request_hash:
                    raise MemoryRevisionError("idempotency_conflict")
                return {**json_loads(existing["receipt"], {}), "deduplicated": True}
            if action == "lookup":
                return {"ok": False, "reason_code": "correction_receipt_missing"}
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            old = MemoryRecord.from_row(row) if row else None
            if old is None or not correction_owner(ctx, old):
                raise MemoryRevisionError("memory_not_owned")
            if memory_ref(old)["version"] != expected_version or not current_memory(old):
                raise MemoryRevisionError("memory_revision_conflict")
            correction_ref = "correction:" + digest([scope_ref, correction_id])
            replacement = revised_memory(
                old, ctx, content=content, profile_value=profile_value,
                profile_polarity=profile_polarity,
                correction_ref=correction_ref, new_id="mem_" + digest([scope_ref, correction_id])[:32],
            )
            old_ref = memory_ref(old)
            old.validity_status, old.lifecycle, old.updated_at = "superseded", "archived", utc_now()
            old.metadata = {**old.metadata, "superseded_by": replacement.id, "correction_ref": correction_ref}
            if old.memory_type in self.PROFILE_MEMORY_TYPES:
                old.metadata.update(profile_state="superseded", profile_status="superseded")
            self._write_memory_record_sync(old)
            if self._profile_single_value_domain_conflict_sync(replacement):
                raise MemoryRevisionError("profile_revision_conflict")
            self._write_memory_record_sync(replacement)
            receipt = {
                "ok": True, "status": "succeeded", "effect_state": "committed", "deduplicated": False,
                "correction_id": correction_id, "correction_ref": correction_ref, "trace_id": trace_id,
                "old_ref": old_ref, "new_ref": memory_ref(replacement), "committed_at": replacement.created_at,
                "source_message_id": ctx.message_id,
            }
            self._conn.execute(
                "INSERT INTO memory_correction_receipts(scope_ref, correction_id, request_hash, receipt) VALUES(?,?,?,?)",
                (scope_ref, correction_id, request_hash, json_dumps(receipt)),
            )
            corrected_core = (
                clean_text(old.memory_type, 80).lower() == "core_memory"
                or bool((old.metadata if isinstance(old.metadata, dict) else {}).get("core_memory"))
            )
        if corrected_core:
            self._notify_core_memory_mutation_sync(reason="correct_user_memory")
        return receipt

    async def update_memory_payload(
        self,
        memory_id: str,
        *,
        memory_type: str | None = None,
        content: str | None = None,
        evidence: str | None = None,
        importance: Any | None = None,
        confidence: Any | None = None,
        visibility: str | None = None,
        sayability: str | None = None,
        lifecycle: str | None = None,
        review_status: str | None = None,
        metadata: dict[str, Any] | None = None,
        validity_status: str | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        salience: Any | None = None,
        durability: str | None = None,
        sensitivity: str | None = None,
    ) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_memory_payload_sync,
            memory_id,
            memory_type,
            content,
            evidence,
            importance,
            confidence,
            visibility,
            lifecycle,
            review_status,
            metadata,
            validity_status,
            valid_from,
            valid_to,
            salience,
            durability,
            sensitivity,
            sayability,
        )

    def _update_memory_payload_sync(
        self,
        memory_id: str,
        memory_type: str | None,
        content: str | None,
        evidence: str | None,
        importance: Any | None,
        confidence: Any | None,
        visibility: str | None,
        lifecycle: str | None,
        review_status: str | None,
        metadata: dict[str, Any] | None,
        validity_status: str | None,
        valid_from: str | None,
        valid_to: str | None,
        salience: Any | None,
        durability: str | None,
        sensitivity: str | None,
        sayability: str | None = None,
    ) -> bool:
        memory_id = clean_text(memory_id, 120)
        updated = False
        notify_core = False
        notify_memory_id = ""
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                if not row:
                    return False
                was_core = self._row_is_core_memory(row)
                old_visibility = clean_text(row["visibility"], 40)
                old_lifecycle = clean_text(row["lifecycle"], 40)
                old_review_status = clean_text(row["review_status"], 40)
                next_type = clean_text(memory_type if memory_type is not None else row["memory_type"], 80) or row["memory_type"]
                next_content = clean_text(
                    redact_sensitive_text(content if content is not None else row["content"]),
                    4000,
                )
                next_evidence = clean_text(
                    redact_sensitive_text(evidence if evidence is not None else row["evidence"]),
                    4000,
                )
                next_visibility = clean_text(visibility if visibility is not None else row["visibility"], 40) or row["visibility"]
                raw_sayability = clean_text(
                    sayability if sayability is not None else row["sayability"],
                    40,
                ).lower()
                next_sayability = raw_sayability if raw_sayability in {"direct", "indirect"} else (clean_text(row["sayability"], 40) or "indirect")
                next_lifecycle = clean_text(lifecycle if lifecycle is not None else row["lifecycle"], 40) or row["lifecycle"]
                next_review_status = clean_text(
                    review_status if review_status is not None else row["review_status"],
                    40,
                ) or row["review_status"]
                next_metadata = metadata if isinstance(metadata, dict) else json_loads(row["metadata"], {})
                if not isinstance(next_metadata, dict):
                    next_metadata = {}
                next_metadata = redact_sensitive_value(next_metadata)
                prospective = MemoryRecord.from_row(row)
                prospective.memory_type = next_type
                prospective.visibility = next_visibility
                prospective.lifecycle = next_lifecycle
                prospective.review_status = next_review_status
                prospective.metadata = dict(next_metadata)
                current = MemoryRecord.from_row(row)
                if (
                    self._profile_single_value_invariant_signature(current)
                    != self._profile_single_value_invariant_signature(prospective)
                    and self._profile_single_value_domain_conflict_sync(prospective)
                ):
                    return False
                try:
                    next_importance = max(0.0, min(1.0, float(importance if importance is not None else row["importance"])))
                except Exception:
                    next_importance = float(row["importance"] or 0.3)
                try:
                    next_confidence = max(0.0, min(1.0, float(confidence if confidence is not None else row["confidence"])))
                except Exception:
                    next_confidence = float(row["confidence"] or 0.5)
                current_validity = normalize_validity_status(row["validity_status"])
                if validity_status is None:
                    next_validity = current_validity
                    if lifecycle is not None and next_lifecycle == "archived":
                        next_validity = "archived"
                    elif lifecycle is not None and current_validity == "archived" and next_lifecycle != "archived":
                        next_validity = "active"
                else:
                    requested_validity = clean_text(validity_status, 24).lower()
                    next_validity = normalize_validity_status(requested_validity, current_validity)
                if next_lifecycle == "archived" or next_validity == "archived":
                    next_lifecycle = "archived"
                    next_validity = "archived"
                next_valid_from = clean_text(
                    valid_from if valid_from is not None else row["valid_from"],
                    80,
                )
                next_valid_to = clean_text(
                    valid_to if valid_to is not None else row["valid_to"],
                    80,
                )
                next_salience = clamp_score(
                    salience if salience is not None else row["salience"],
                    float(row["salience"] or next_importance),
                )
                requested_durability = clean_text(
                    durability if durability is not None else row["durability"],
                    24,
                ).lower()
                next_durability = normalize_durability(
                    requested_durability,
                    clean_text(row["durability"], 24) if row["durability"] in DURABILITY_LEVELS else "normal",
                )
                requested_sensitivity = clean_text(
                    sensitivity if sensitivity is not None else row["sensitivity"],
                    24,
                ).lower()
                next_sensitivity = normalize_sensitivity(
                    requested_sensitivity,
                    clean_text(row["sensitivity"], 24) if row["sensitivity"] in SENSITIVITY_LEVELS else "private",
                )
                atom = self._memory_atom_record_for_row(
                    row,
                    reset_semantic_keys=memory_type is not None or content is not None,
                    memory_type=next_type,
                    content=next_content,
                    evidence=next_evidence,
                    visibility=next_visibility,
                    lifecycle=next_lifecycle,
                    review_status=next_review_status,
                    metadata=json_dumps(next_metadata),
                    importance=next_importance,
                    confidence=next_confidence,
                )
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET memory_type=?,
                        content=?,
                        evidence=?,
                        importance=?,
                        confidence=?,
                        visibility=?,
                        sayability=?,
                        lifecycle=?,
                        validity_status=?,
                        valid_from=?,
                        valid_to=?,
                        salience=?,
                        durability=?,
                        sensitivity=?,
                        review_status=?,
                        metadata=?,
                        canonical_key=?,
                        content_fingerprint=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        next_type,
                        next_content,
                        next_evidence,
                        next_importance,
                        next_confidence,
                        next_visibility,
                        next_sayability,
                        next_lifecycle,
                        next_validity,
                        next_valid_from,
                        next_valid_to,
                        next_salience,
                        next_durability,
                        next_sensitivity,
                        next_review_status,
                        json_dumps(next_metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        memory_id,
                    ),
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
                updated = cur.rowcount > 0
                is_core = self._row_is_core_memory(refreshed)
                if updated and (was_core or is_core):
                    notify_core = True
                    scope_or_state_changed = (
                        not was_core
                        or not is_core
                        or next_visibility != old_visibility
                        or next_lifecycle != old_lifecycle
                        or next_review_status != old_review_status
                    )
                    notify_memory_id = "" if scope_or_state_changed else memory_id
        if notify_core:
            self._notify_core_memory_mutation_sync(
                reason="update_memory_payload",
                memory_id=notify_memory_id,
            )
        return updated

    async def update_memory_reaction_feedback(
        self,
        memory_id: str,
        *,
        reaction: str,
        evidence: str,
        source_id: str = "",
        mention_delta: float = 0.0,
        confidence_delta: float = 0.0,
        emotional_delta: float = 0.0,
    ) -> bool:
        return await self._run_sync(
            self._update_memory_reaction_feedback_sync,
            memory_id,
            reaction,
            evidence,
            source_id,
            mention_delta,
            confidence_delta,
            emotional_delta,
        )

    def _update_memory_reaction_feedback_sync(
        self,
        memory_id: str,
        reaction: str,
        evidence: str,
        source_id: str,
        mention_delta: float,
        confidence_delta: float,
        emotional_delta: float,
    ) -> bool:
        memory_id = clean_text(memory_id, 120)
        reaction = clean_text(reaction, 60)
        evidence = clean_text(redact_sensitive_text(evidence), 500)
        updated = False
        was_core = False
        with self._lock:
            row = self._conn.execute("SELECT memory_type, metadata, confidence FROM memories WHERE id=?", (memory_id,)).fetchone()
            if not row:
                return False
            was_core = self._row_is_core_memory(row)
            metadata = json_loads(row["metadata"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            feedback = metadata.get("mention_feedback")
            if not isinstance(feedback, dict):
                feedback = {}
            source_id = clean_text(source_id, 120)
            applied_sources = feedback.get("applied_sources")
            if not isinstance(applied_sources, list):
                applied_sources = []
            if source_id and source_id in applied_sources:
                return False
            if source_id:
                applied_sources.append(source_id)
                feedback["applied_sources"] = applied_sources[-12:]
            count_key = f"{reaction}_count"
            try:
                feedback[count_key] = int(feedback.get(count_key) or 0) + 1
            except Exception:
                feedback[count_key] = 1
            now = utc_now()
            feedback["last_reaction"] = reaction
            feedback["last_reaction_at"] = now
            if evidence:
                feedback["last_evidence"] = evidence
            metadata["mention_feedback"] = feedback
            try:
                mentionability = float(metadata.get("mentionability_score", 0.5) or 0.5)
            except Exception:
                mentionability = 0.5
            mentionability = max(0.0, min(1.0, mentionability + float(mention_delta or 0.0)))
            metadata["mentionability_score"] = round(mentionability, 3)
            if reaction in {"awkward", "denied"} and mentionability <= 0.35:
                metadata["mention_policy"] = "avoid_unless_asked"
            elif reaction in {"accepted", "comforted", "touched", "nostalgic"} and mentionability >= 0.62:
                metadata["mention_policy"] = "soft_echo"
            if reaction == "corrected" and evidence:
                metadata["user_correction"] = {
                    "text": evidence,
                    "created_at": now,
                }
                metadata["mention_policy"] = "avoid_unless_asked"
            try:
                confidence = max(0.0, min(1.0, float(row["confidence"] or 0.5) + float(confidence_delta or 0.0)))
            except Exception:
                confidence = float(row["confidence"] or 0.5)
            if emotional_delta:
                try:
                    emotional = float(metadata.get("emotional_weight") or 0.0)
                except Exception:
                    emotional = 0.0
                metadata["emotional_weight"] = round(max(0.0, min(1.0, emotional + float(emotional_delta or 0.0))), 3)
            cur = self._conn.execute(
                """
                UPDATE memories
                SET metadata=?,
                    confidence=?,
                    updated_at=?
                WHERE id=?
                """,
                (json_dumps(metadata), confidence, now, memory_id),
            )
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            self._upsert_memory_fts_row(row)
            self._conn.commit()
            updated = cur.rowcount > 0
        if updated and was_core:
            self._notify_core_memory_mutation_sync(
                reason="update_memory_reaction_feedback",
                memory_id=memory_id,
            )
        return updated

    async def delete_memory(self, memory_id: str, *, purge_sources: bool = False) -> bool:
        return await self._run_recoverable_database_operation(
            self._delete_memory_sync, memory_id, purge_sources=purge_sources
        )

    async def delete_memory_report(
        self, memory_id: str, *, purge_sources: bool = True
    ) -> dict[str, int]:
        """删除一条记忆并返回各表清理明细（面板/命令用它说明「删干净了」）。"""
        memory_id = clean_text(memory_id, 120)
        if not memory_id:
            return {}
        return await self._run_sync(
            self._delete_memory_report_sync, memory_id, purge_sources
        )

    def _delete_memory_report_sync(
        self, memory_id: str, purge_sources: bool = True
    ) -> dict[str, int]:
        was_core = False
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT memory_type, metadata FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return {}
                was_core = clean_text(row["memory_type"], 80).lower() == "core_memory" or '"core_memory"' in str(row["metadata"] or "")
                result = self._delete_memory_cascade_sync(
                    [memory_id], purge_sources=purge_sources
                )
        if was_core:
            self._notify_core_memory_mutation_sync(reason="delete_memory_report", memory_id=memory_id)
        return result

    async def erase_person_data(
        self, *, user_id: str, platform: str = "", bot_id: str = ""
    ) -> dict[str, Any]:
        """按人擦除（被遗忘权）：记忆、原话、人卡、分量、情绪、画像、注入日志一起清。"""
        result = await self._run_sync(
            self._erase_person_data_sync, user_id, platform, bot_id
        )
        self.invalidate_registered_caches(reason="erase_person_data")
        return result

    @staticmethod
    def _timeline_ids_in_metadata(value: Any) -> set[str]:
        refs: set[str] = set()
        if isinstance(value, dict):
            for item in value.values():
                refs.update(StoreMemoriesMixin._timeline_ids_in_metadata(item))
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                refs.update(StoreMemoriesMixin._timeline_ids_in_metadata(item))
        elif isinstance(value, str):
            ref = value.strip()
            if ref.startswith("timeline:"):
                ref = ref[len("timeline:"):]
            if ref.startswith("tl_") and len(ref) <= 160:
                refs.add(ref)
        return refs

    def _timeline_reference_memories_sync(
        self, event_ids: set[str]
    ) -> list[tuple[str, dict[str, Any]]]:
        if not event_ids:
            return []
        matches: list[tuple[str, dict[str, Any]]] = []
        # S5：先在 SQL 侧把「metadata 里根本没有 tl_ 引用」的行滤掉，只对可能的行
        # 做 json 解析。老库/只读快照没有生成列时退回全表，行为不变。
        if self._memory_timeline_ref_available_sync():
            query = "SELECT id, metadata FROM memories WHERE has_timeline_ref = 1"
        else:
            query = "SELECT id, metadata FROM memories"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        for row in rows:
            metadata = json_loads(row["metadata"], {})
            if not isinstance(metadata, dict):
                continue
            if event_ids.intersection(self._timeline_ids_in_metadata(metadata)):
                matches.append((clean_text(row["id"], 120), metadata))
        return matches

    def _mark_timeline_sources_expired_sync(self, event_ids: list[str]) -> int:
        targets = {
            clean_text(value, 160)
            for value in event_ids
            if clean_text(value, 160).startswith("tl_")
        }
        if not targets:
            return 0
        changed = 0
        now = utc_now()
        with self._lock:
            for memory_id, metadata in self._timeline_reference_memories_sync(targets):
                previous = metadata.get("source_expired_event_ids")
                expired = [
                    clean_text(value, 160)
                    for value in previous
                    if clean_text(value, 160)
                ] if isinstance(previous, list) else []
                matching = targets.intersection(self._timeline_ids_in_metadata(metadata))
                merged = list(dict.fromkeys([*expired, *sorted(matching)]))
                if merged == expired:
                    continue
                metadata["source_expired_event_ids"] = merged
                self._conn.execute(
                    "UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                    (json_dumps(metadata), now, memory_id),
                )
                changed += 1
        return changed

    def _delete_memories_referencing_timeline_ids_sync(self, event_ids: list[str]) -> int:
        targets = {
            clean_text(value, 160)
            for value in event_ids
            if clean_text(value, 160).startswith("tl_")
        }
        if not targets:
            return 0
        with self._lock:
            memory_ids = [
                memory_id
                for memory_id, _metadata in self._timeline_reference_memories_sync(targets)
            ]
            if memory_ids:
                self._scrub_knowledge_nodes_for_memories_sync(memory_ids)
            for memory_id in memory_ids:
                self._conn.execute("DELETE FROM review_queue WHERE memory_id=?", (memory_id,))
                self._conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                self._conn.execute("DELETE FROM relationship_edges WHERE source_memory_id=?", (memory_id,))
                self._delete_memory_fts_row(memory_id)
                self._conn.execute("DELETE FROM memories WHERE id=?", (memory_id,))
        return len(memory_ids)

    def _table_exists_sync(
        self,
        table: str,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        target = conn or self._conn
        row = target.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)
        ).fetchone()
        return row is not None

    def _scrub_correction_receipts_sync(self, user_id: str, memory_ids: list[str]) -> int:
        """P0-2：纠正回执里带着 old_ref/new_ref（记忆 id），擦除后不能留。"""
        if not self._table_exists_sync("memory_correction_receipts"):
            return 0
        patterns = [clean_text(user_id, 120)]
        patterns.extend(clean_text(value, 120) for value in memory_ids)
        patterns = [value for value in dict.fromkeys(patterns) if len(value) >= 3]
        if not patterns:
            return 0
        conditions = " OR ".join("scope_ref LIKE ? OR receipt LIKE ?" for _ in patterns)
        params: list[Any] = []
        for value in patterns:
            params.extend([f"%{value}%", f"%{value}%"])
        return int(
            self._conn.execute(
                f"DELETE FROM memory_correction_receipts WHERE {conditions}", params
            ).rowcount or 0
        )

    def _scrub_memory_from_injection_logs_sync(self, memory_id: str) -> int:
        """把已删除的记忆从注入日志的选中清单里摘掉；日志本身保留，审计记录不被伪造。"""
        if not self._table_exists_sync("injection_logs"):
            return 0
        changed = 0
        rows = self._conn.execute(
            "SELECT id, selected_memory_ids FROM injection_logs WHERE selected_memory_ids LIKE ?",
            (f"%{memory_id}%",),
        ).fetchall()
        for row in rows:
            raw = json_loads(row["selected_memory_ids"], [])
            if not isinstance(raw, list):
                continue
            kept = [item for item in raw if clean_text(item, 120) != memory_id]
            if len(kept) == len(raw):
                continue
            self._conn.execute(
                "UPDATE injection_logs SET selected_memory_ids=? WHERE id=?",
                (json_dumps(kept), row["id"]),
            )
            changed += 1
        return changed

    def _delete_memory_cascade_sync(
        self, memory_ids: list[str], *, purge_sources: bool = False
    ) -> dict[str, int]:
        """把一条记忆在所有表里的残留一起清掉。

        P0-2：旧版只删 6 张表，timeline / injection_logs / portraits / person_weights
        等还留着同一件事的痕迹，等于「删了但没被遗忘」。这里按引用关系逐表清理：
        embeddings / fts / review_queue / 关系边 / 知识边 / 生活源监听 / 导入段引用 /
        摘要批次引用 / 注入日志选中清单。purge_sources=True 时再清正文来源（timeline），
        但只清「没有别的记忆还在引用、且没被摘要批次占用」的事件，避免摘要队列断链。
        """
        deleted: dict[str, int] = {}
        ids = [clean_text(value, 120) for value in memory_ids if clean_text(value, 120)]
        if not ids:
            return deleted
        timeline_ids: set[str] = set()
        for chunk_start in range(0, len(ids), 400):
            chunk = ids[chunk_start:chunk_start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT id, metadata FROM memories WHERE id IN ({placeholders})", chunk
            ).fetchall():
                metadata = json_loads(row["metadata"], {})
                if isinstance(metadata, dict):
                    timeline_ids.update(self._timeline_ids_in_metadata(metadata))
        self._delete_many_by_ids("review_queue", "memory_id", ids, deleted)
        self._delete_many_by_ids("memory_embeddings", "memory_id", ids, deleted)
        if self._table_exists_sync("memory_person_links"):
            self._delete_many_by_ids("memory_person_links", "memory_id", ids, deleted)
        if self._table_exists_sync("memory_person_link_suppressions"):
            self._delete_many_by_ids("memory_person_link_suppressions", "memory_id", ids, deleted)
        self._delete_many_by_ids("relationship_edges", "source_memory_id", ids, deleted)
        for table, count in self._scrub_knowledge_nodes_for_memories_sync(ids).items():
            deleted[table] = deleted.get(table, 0) + count
        if self._table_exists_sync("life_source_watches"):
            self._delete_many_by_ids("life_source_watches", "memory_id", ids, deleted)
        if self._table_exists_sync("chat_import_segments"):
            for chunk_start in range(0, len(ids), 400):
                chunk = ids[chunk_start:chunk_start + 400]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE chat_import_segments SET summary_memory_id='' "
                    f"WHERE summary_memory_id IN ({placeholders})",
                    chunk,
                )
        if self._table_exists_sync("summary_batches"):
            for chunk_start in range(0, len(ids), 400):
                chunk = ids[chunk_start:chunk_start + 400]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE summary_batches SET memory_id='' WHERE memory_id IN ({placeholders})",
                    chunk,
                )
        for memory_id in ids:
            self._delete_memory_fts_row(memory_id)
            self._scrub_memory_from_injection_logs_sync(memory_id)
        if purge_sources and timeline_ids:
            skipped = 0
            for timeline_id in sorted(timeline_ids):
                if self._table_exists_sync("summary_batch_events"):
                    busy = self._conn.execute(
                        "SELECT 1 FROM summary_batch_events WHERE event_id=? LIMIT 1",
                        (timeline_id,),
                    ).fetchone()
                    if busy is not None:
                        skipped += 1
                        continue
                if self._timeline_reference_memories_sync({timeline_id}):
                    skipped += 1
                    continue
                self._delete_many_by_ids("timeline", "id", [timeline_id], deleted)
            deleted["timeline_skipped"] = deleted.get("timeline_skipped", 0) + skipped
        self._delete_many_by_ids("memories", "id", ids, deleted)
        return deleted

    def _delete_memory_sync(self, memory_id: str, *, purge_sources: bool = False) -> bool:
        memory_id = clean_text(memory_id, 120)
        if not memory_id:
            return False
        was_core = False
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT memory_type, metadata FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return False
                was_core = clean_text(row["memory_type"], 80).lower() == "core_memory" or '"core_memory"' in str(row["metadata"] or "")
                self._delete_memory_cascade_sync([memory_id], purge_sources=purge_sources)
        if was_core:
            self._notify_core_memory_mutation_sync(reason="delete_memory", memory_id=memory_id)
        return True

    def _erase_person_data_sync(
        self, user_id: str, platform: str = "", bot_id: str = ""
    ) -> dict[str, Any]:
        """按人擦除：把某个人在这台 bot 上的全部痕迹清掉（被遗忘权）。"""
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        if not user_id:
            return {"ok": False, "code": "user_required", "deleted": {}}
        now = utc_now()
        deleted: dict[str, int] = {}
        with self._lock:
            with self._transaction_sync():
                clauses = [
                    "(subject_kind='user' AND subject_id=?) OR (object_kind='user' AND object_id=?)"
                ]
                params: list[Any] = [user_id, user_id]
                if platform:
                    clauses.append("platform=?")
                    params.append(platform)
                if filter_by_bot:
                    clauses.append("COALESCE(owner_bot_id, '')=?")
                    params.append(target_bot_id)
                memory_where = " AND ".join(f"({clause})" for clause in clauses)
                memory_ids = [
                    row["id"]
                    for row in self._conn.execute(
                        f"SELECT id FROM memories WHERE {memory_where}", params
                    ).fetchall()
                ]
                deleted.update(
                    self._delete_memory_cascade_sync(memory_ids, purge_sources=True)
                )
                if not filter_by_bot:
                    for table, count in self._scrub_person_knowledge_nodes_sync(
                        user_id, platform
                    ).items():
                        deleted[table] = deleted.get(table, 0) + count
                receipts_removed = self._scrub_correction_receipts_sync(
                    user_id, memory_ids
                )
                if receipts_removed:
                    deleted["memory_correction_receipts"] = (
                        deleted.get("memory_correction_receipts", 0) + receipts_removed
                    )
                timeline_where = "(subject_id=? OR object_id=?)"
                timeline_params: list[Any] = [user_id, user_id]
                if filter_by_bot:
                    timeline_where += " AND COALESCE(bot_id, '')=?"
                    timeline_params.append(target_bot_id)
                timeline_ids = [
                    row["id"]
                    for row in self._conn.execute(
                        f"SELECT id FROM timeline WHERE {timeline_where}", timeline_params
                    ).fetchall()
                ]
                for chunk_start in range(0, len(timeline_ids), 400):
                    chunk = timeline_ids[chunk_start:chunk_start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    if self._table_exists_sync("summary_batch_events"):
                        self._conn.execute(
                            f"DELETE FROM summary_batch_events WHERE event_id IN ({placeholders})",
                            chunk,
                        )
                self._delete_many_by_ids("timeline", "id", timeline_ids, deleted)
                deleted["identities"] = 0
                if not filter_by_bot:
                    identity_params: list[Any] = [user_id]
                    identity_where = "entity_kind='user' AND entity_id=?"
                    if platform:
                        identity_where += " AND platform=?"
                        identity_params.append(platform)
                    deleted["identities"] = self._delete_where(
                        "identities", identity_where, identity_params
                    )
                if self._table_exists_sync("memory_image_assets"):
                    img_params: list[Any] = [user_id]
                    img_where = "user_id=?"
                    if filter_by_bot:
                        img_where += " AND COALESCE(owner_bot_id, '')=?"
                        img_params.append(target_bot_id)
                    deleted["memory_image_assets"] = self._delete_where(
                        "memory_image_assets", img_where, img_params
                    )
                if self._table_exists_sync("identity_relations"):
                    rel_params: list[Any] = [user_id]
                    rel_where = "entity_kind='user' AND entity_id=?"
                    if platform:
                        rel_where += " AND platform=?"
                        rel_params.append(platform)
                    if filter_by_bot:
                        rel_where += " AND COALESCE(owner_bot_id, '')=?"
                        rel_params.append(target_bot_id)
                    deleted["identity_relations"] = self._delete_where(
                        "identity_relations", rel_where, rel_params
                    )
                weight_params: list[Any] = [user_id]
                weight_where = "user_id=?"
                if platform:
                    weight_where += " AND platform=?"
                    weight_params.append(platform)
                if filter_by_bot:
                    weight_where += " AND COALESCE(bot_id, '')=?"
                    weight_params.append(target_bot_id)
                deleted["person_weights"] = self._delete_where(
                    "person_weights", weight_where, weight_params
                )
                # 保留每条共享摘要的屏蔽标记，避免回溯重新关联。擦除明文人物编号。
                if self._table_exists_sync("memory_person_links"):
                    scope_clause = ""
                    scope_params: list[Any] = [user_id]
                    if platform:
                        scope_clause += " AND m.platform=?"
                        scope_params.append(platform)
                    if filter_by_bot:
                        scope_clause += " AND COALESCE(m.owner_bot_id, '')=?"
                        scope_params.append(target_bot_id)
                    shared = self._conn.execute(
                        f"""
                        SELECT l.memory_id, l.bot_id
                        FROM memory_person_links l JOIN memories m ON m.id=l.memory_id
                        WHERE l.user_id=?{scope_clause}
                        UNION
                        SELECT l.memory_id, l.bot_id
                        FROM memory_person_link_suppressions l JOIN memories m ON m.id=l.memory_id
                        WHERE l.user_id=?{scope_clause}
                        """,
                        [*scope_params, *scope_params],
                    ).fetchall()
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO memory_person_link_suppressions "
                        "(memory_id, user_id, bot_id, reason, created_at) VALUES (?, ?, ?, 'person_erased', ?)",
                        [
                            (row["memory_id"], self._erased_person_link_key(row["memory_id"], user_id),
                             row["bot_id"], now)
                            for row in shared
                        ],
                    )
                    for table in ("memory_person_links", "memory_person_link_suppressions"):
                        deleted[table] = self._delete_where(
                            table,
                            f"user_id=? AND memory_id IN (SELECT m.id FROM memories m WHERE 1=1{scope_clause})",
                            scope_params,
                        )
                if not filter_by_bot and self._table_exists_sync("message_source_tombstones"):
                    deleted["message_source_tombstones"] = self._delete_where(
                        "message_source_tombstones", "subject_id=?", [user_id]
                    )
                if not filter_by_bot and self._table_exists_sync("chat_import_batches"):
                    deleted["chat_import_batches"] = self._delete_where(
                        "chat_import_batches", "user_id=?", [user_id]
                    )
                if not filter_by_bot and self._table_exists_sync("emotion_events"):
                    event_rows = self._conn.execute(
                        "SELECT event_id FROM emotion_events "
                        "WHERE actor_ref LIKE ? OR target_ref LIKE ? OR quoted_target_ref LIKE ?",
                        (f"%{user_id}%", f"%{user_id}%", f"%{user_id}%"),
                    ).fetchall()
                    event_ids = [row["event_id"] for row in event_rows]
                    if event_ids:
                        self._delete_many_by_ids(
                            "emotion_event_deliveries", "event_id", event_ids, deleted
                        )
                        self._delete_many_by_ids(
                            "emotion_events", "event_id", event_ids, deleted
                        )
                portrait_tables = (
                    "portrait_people",
                    "portrait_facts",
                    "portrait_evidence",
                    "portrait_daily_runs",
                    "portrait_learning_queue",
                    "portrait_suppressions",
                    "portrait_scope_capabilities",
                )
                candidate_ids = {
                    user_id,
                    f"{platform}:{user_id}" if platform else user_id,
                    f"user:{platform}:{user_id}" if platform else user_id,
                }
                if not filter_by_bot:
                    for table in portrait_tables:
                        if not self._table_exists_sync(table):
                            continue
                        placeholders = ",".join("?" for _ in candidate_ids)
                        cur = self._conn.execute(
                            f"DELETE FROM {table} WHERE person_id IN ({placeholders})",
                            list(candidate_ids),
                        )
                        deleted[table] = deleted.get(table, 0) + int(cur.rowcount or 0)
                if not filter_by_bot and self._table_exists_sync("injection_logs"):
                    # P0-2：只按 session_id LIKE 会漏掉（也会误伤）别人——
                    # 先按 user_id 精确删；老数据没有 user_id（''）时再退回 session 匹配。
                    columns = {
                        row["name"]
                        for row in self._conn.execute(
                            "PRAGMA table_info(injection_logs)"
                        ).fetchall()
                    }
                    if "user_id" in columns:
                        cur = self._conn.execute(
                            "DELETE FROM injection_logs "
                            "WHERE (user_id<>'' AND user_id=?) OR session_id LIKE ?",
                            (user_id, f"%{user_id}%"),
                        )
                    else:  # pragma: no cover - 老库没有迁移列时的兜底
                        cur = self._conn.execute(
                            "DELETE FROM injection_logs WHERE session_id LIKE ?",
                            (f"%{user_id}%",),
                        )
                    deleted["injection_logs"] = deleted.get("injection_logs", 0) + int(
                        cur.rowcount or 0
                    )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        self._notify_core_memory_mutation_sync(reason="erase_person_data")
        reported_bot_id = ""
        if filter_by_bot:
            reported_bot_id = target_bot_id or self.EMPTY_BOT_ID_SENTINEL
        return {
            "ok": True,
            "user_id": user_id,
            "platform": platform,
            "bot_id": reported_bot_id,
            "deleted": deleted,
        }

    async def update_review_status(self, memory_id: str, status: str) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_review_status_sync, memory_id, status
        )

    def _update_review_status_sync(self, memory_id: str, status: str) -> bool:
        from ..profile_quality import normalize_profile_value
        memory_id = clean_text(memory_id, 120)
        now = utc_now()
        review_status = (
            "auto"
            if clean_text(status, 24).lower() in {"approve", "approved", "auto"}
            else "rejected"
        )
        lifecycle = "archived" if review_status == "rejected" else "stable_memory"
        was_core = False
        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return False
                was_core = self._row_is_core_memory(row)

                record = MemoryRecord.from_row(row)
                metadata = (
                    dict(record.metadata) if isinstance(record.metadata, dict) else {}
                )
                extractor = clean_text(metadata.get("extractor"), 40).lower()
                dimension = clean_text(
                    metadata.get("profile_dimension"), 80
                ).lower()
                is_rule_profile = bool(
                    record.memory_type in self.PROFILE_MEMORY_TYPES
                    and extractor in self.PROFILE_RULE_EXTRACTORS
                )
                if not is_rule_profile:
                    self._conn.execute(
                        "UPDATE memories SET review_status=?, lifecycle=?, validity_status=?, updated_at=? WHERE id=?",
                        (
                            review_status,
                            lifecycle,
                            "archived" if lifecycle == "archived" else "active",
                            now,
                            memory_id,
                        ),
                    )
                    self._conn.execute(
                        "UPDATE review_queue SET status=?, updated_at=? WHERE memory_id=?",
                        (review_status, now, memory_id),
                    )
                    refreshed_non_rule = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?", (memory_id,)
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed_non_rule)
                    non_rule_done = True
                else:
                    non_rule_done = False
                if not non_rule_done:
                    if review_status == "rejected":
                        metadata["profile_state"] = "rejected"
                        metadata["profile_status"] = "rejected"
                        metadata["profile_archive_reason"] = "manual_rejected"
                        metadata["profile_status_updated_at"] = now
                        metadata["quality_gate_passed"] = False
                        record.metadata = metadata
                        record.lifecycle = "archived"
                        record.validity_status = "archived"
                        record.review_status = "rejected"
                        record.updated_at = now
                        self._write_memory_record_sync(record)
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?", (record.id,)
                        )
                        self._conn.execute(
                            "UPDATE review_queue SET status='rejected', updated_at=? WHERE memory_id=?",
                            (now, record.id),
                        )
                        self._embedding_candidate_cache.clear()
                        self._embedding_candidate_cache_revision = ""
                        return True
        if non_rule_done:
            if was_core:
                self._notify_core_memory_mutation_sync(reason="update_review_status")
            return True
        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return False
                record = MemoryRecord.from_row(row)
                metadata = (
                    dict(record.metadata) if isinstance(record.metadata, dict) else {}
                )
                dimension = clean_text(
                    metadata.get("profile_dimension"), 80
                ).lower()

                profile_value = clean_text(metadata.get("profile_value"), 240)
                normalized_value = normalize_profile_value(
                    metadata.get("normalized_value")
                )
                if (
                    not dimension
                    or not profile_value
                    or not normalized_value
                    or normalize_profile_value(profile_value) != normalized_value
                ):
                    return False

                domain_rows = self._profile_domain_rows_sync(record)
                try:
                    quality_score = float(
                        metadata.get("extraction_quality_score") or 0.0
                    )
                except (TypeError, ValueError):
                    quality_score = 0.0
                if not math.isfinite(quality_score):
                    quality_score = 0.0
                metadata["profile_state"] = "active"
                metadata["profile_status"] = "active"
                metadata["extraction_quality"] = "confirmed"
                metadata["extraction_quality_score"] = round(
                    max(0.95, min(1.0, quality_score)), 4
                )
                metadata["evidence_strength"] = "user_confirmed"
                metadata["quality_gate_passed"] = True
                metadata["required_evidence_count"] = 1
                metadata["profile_confirmation_source"] = "manual_review"
                metadata["profile_status_updated_at"] = now
                metadata["profile_cardinality"] = (
                    "single"
                    if dimension in self.PROFILE_SINGLE_VALUE_DIMENSIONS
                    else clean_text(metadata.get("profile_cardinality"), 20).lower()
                    or "multi"
                )
                record.metadata = metadata
                record.confidence = max(float(record.confidence or 0.0), 0.95)
                record.lifecycle = "stable_memory"
                record.validity_status = "active"
                record.review_status = "auto"
                record.updated_at = now
                self._write_memory_record_sync(record)

                cardinality = metadata["profile_cardinality"]
                if cardinality == "single":
                    for domain_row in domain_rows:
                        other = MemoryRecord.from_row(domain_row)
                        if other.id == record.id or self._profile_state(other) != "active":
                            continue
                        other_metadata = (
                            dict(other.metadata)
                            if isinstance(other.metadata, dict)
                            else {}
                        )
                        if (
                            clean_text(
                                other_metadata.get("profile_dimension"), 80
                            ).lower()
                            != dimension
                        ):
                            continue
                        other_metadata["profile_state"] = "superseded"
                        other_metadata["profile_status"] = "superseded"
                        other_metadata["profile_superseded_by"] = record.id
                        other_metadata["profile_status_updated_at"] = now
                        other.metadata = other_metadata
                        other.lifecycle = "archived"
                        other.validity_status = "superseded"
                        other.review_status = "auto"
                        other.supersedes_id = record.id
                        other.updated_at = now
                        self._write_memory_record_sync(other)
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?",
                            (other.id,),
                        )
                        self._conn.execute(
                            "UPDATE review_queue SET status='superseded', updated_at=? WHERE memory_id=?",
                            (now, other.id),
                        )

                self._conn.execute(
                    "UPDATE review_queue SET status='auto', updated_at=? WHERE memory_id=?",
                    (now, record.id),
                )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
                return True

    async def approve_livingmemory_imports(self) -> dict[str, Any]:
        return await self._run_sync(self._approve_livingmemory_imports_sync)

    def _approve_livingmemory_imports_sync(self) -> dict[str, Any]:
        now = utc_now()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id
                FROM memories
                WHERE source_plugin='livingmemory' AND review_status='pending'
                """
            ).fetchall()
            ids = [row["id"] for row in rows]
            if not ids:
                return {"updated": 0, "review_queue_updated": 0}
            placeholders = ",".join("?" for _ in ids)
            memory_cur = self._conn.execute(
                f"""
                UPDATE memories
                SET review_status='auto',
                    lifecycle='stable_memory',
                    updated_at=?
                WHERE id IN ({placeholders})
                """,
                [now] + ids,
            )
            queue_cur = self._conn.execute(
                f"""
                UPDATE review_queue
                SET status='auto',
                    updated_at=?
                WHERE memory_id IN ({placeholders}) AND status='pending'
                """,
                [now] + ids,
            )
            self._conn.commit()
        return {
            "updated": int(memory_cur.rowcount or 0),
            "review_queue_updated": int(queue_cur.rowcount or 0),
        }

    async def list_livingmemory_content_repair_candidates(self) -> list[dict[str, Any]]:
        return await self._run_sync(self._list_livingmemory_content_repair_candidates_sync)

    def _list_livingmemory_content_repair_candidates_sync(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, content, evidence, metadata
                FROM memories
                WHERE source_plugin='livingmemory'
                """
            ).fetchall()
        candidates = []
        for row in rows:
            content = clean_text(row["content"], 80)
            if content.isdigit():
                candidates.append(dict(row))
        return candidates

    async def update_livingmemory_import_payload(self, memory_id: str, payload: dict[str, Any]) -> bool:
        return await self._run_sync(self._update_livingmemory_import_payload_sync, memory_id, payload)

    def _update_livingmemory_import_payload_sync(self, memory_id: str, payload: dict[str, Any]) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE memories
                SET content=?,
                    evidence=?,
                    metadata=?,
                    scope=?,
                    session_id=?,
                    group_id=?,
                    visibility=?,
                    object_kind=?,
                    object_id=?,
                    object_role=?,
                    occurred_at=COALESCE(NULLIF(?, ''), occurred_at),
                    content_fingerprint='',
                    updated_at=?
                WHERE id=? AND source_plugin='livingmemory'
                """,
                (
                    clean_text(redact_sensitive_text(payload.get("content")), 4000),
                    clean_text(redact_sensitive_text(payload.get("evidence")), 4000),
                    json_dumps(redact_sensitive_value(payload.get("metadata") or {})),
                    clean_text(payload.get("scope"), 40),
                    clean_text(payload.get("session_id"), 200),
                    clean_text(payload.get("group_id"), 120),
                    clean_text(payload.get("visibility"), 40),
                    clean_text(payload.get("object_kind"), 40),
                    clean_text(payload.get("object_id"), 120),
                    clean_text(payload.get("object_role"), 80),
                    clean_text(payload.get("occurred_at"), 80),
                    utc_now(),
                    clean_text(memory_id, 120),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def update_memory_visibility(self, memory_id: str, visibility: str) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_memory_visibility_sync, memory_id, visibility
        )

    def _update_memory_visibility_sync(self, memory_id: str, visibility: str) -> bool:
        memory_id = clean_text(memory_id, 120)
        visibility = clean_text(visibility, 40)
        now = utc_now()
        updated = False
        was_core = False
        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return False
                was_core = self._row_is_core_memory(row)
                record = MemoryRecord.from_row(row)
                target = deepcopy(record)
                target.visibility = visibility
                if self._profile_single_value_domain_conflict_sync(target):
                    return False
                cur = self._conn.execute(
                    "UPDATE memories SET visibility=?, updated_at=? WHERE id=?",
                    (visibility, now, memory_id),
                )
                if cur.rowcount:
                    self._embedding_candidate_cache.clear()
                    self._embedding_candidate_cache_revision = ""
                updated = cur.rowcount > 0
        if updated and was_core:
            self._notify_core_memory_mutation_sync(reason="update_memory_visibility")
        return updated

    async def update_memory_lifecycle(self, memory_id: str, lifecycle: str) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_memory_lifecycle_sync, memory_id, lifecycle
        )

    def _update_memory_lifecycle_sync(self, memory_id: str, lifecycle: str) -> bool:
        memory_id = clean_text(memory_id, 120)
        lifecycle = clean_text(lifecycle, 40)
        updated = False
        was_core = False
        with self._lock:
            row = self._conn.execute(
                "SELECT memory_type, metadata FROM memories WHERE id=?",
                (memory_id,),
            ).fetchone()
            was_core = self._row_is_core_memory(row)
            cur = self._conn.execute(
                "UPDATE memories SET lifecycle=?, validity_status=?, updated_at=? WHERE id=?",
                (
                    lifecycle,
                    "archived" if lifecycle == "archived" else "active",
                    utc_now(),
                    memory_id,
                ),
            )
            if cur.rowcount:
                refreshed = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                self._upsert_memory_fts_row(refreshed)
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
            self._conn.commit()
            updated = cur.rowcount > 0
        if updated and was_core:
            self._notify_core_memory_mutation_sync(
                reason="update_memory_lifecycle",
                memory_id=memory_id if lifecycle == "archived" else "",
            )
        return updated

    async def list_review_queue(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self._run_sync(self._list_review_queue_sync, limit)

    def _list_review_queue_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                """
                SELECT
                    rq.id,
                    rq.memory_id,
                    rq.reason,
                    rq.status,
                    rq.created_at,
                    m.memory_type,
                    m.subject_id,
                    m.subject_name,
                    m.object_id,
                    m.object_name,
                    m.scope,
                    m.session_id,
                    m.group_id,
                    m.visibility,
                    m.sayability,
                    m.reality_level,
                    m.lifecycle,
                    m.content,
                    m.evidence,
                    m.confidence,
                    m.importance,
                    m.tags,
                    m.metadata,
                    m.source_plugin,
                    m.import_batch_id,
                    m.occurred_at
                FROM review_queue rq
                LEFT JOIN memories m ON m.id = rq.memory_id
                WHERE rq.status = 'pending'
                ORDER BY rq.created_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

    async def fade_memories(self, updates: list[dict[str, Any]]) -> int:
        """把一批记忆「淡化」一档：只降 salience、记下淡到第几步，不删行。"""

        return await self._run_sync(self._fade_memories_sync, updates)

    def _fade_memories_sync(self, updates: list[dict[str, Any]]) -> int:
        items: list[dict[str, Any]] = []
        for item in updates or []:
            if not isinstance(item, dict):
                continue
            memory_id = clean_text(item.get("id"), 120)
            if not memory_id:
                continue
            items.append(item)
        if not items:
            return 0
        timestamp = utc_now()
        with self._lock:
            with self._transaction_sync():
                for item in items:
                    memory_id = clean_text(item.get("id"), 120)
                    row = self._conn.execute(
                        "SELECT importance, salience, metadata FROM memories WHERE id=?",
                        (memory_id,),
                    ).fetchone()
                    if not row:
                        continue
                    try:
                        salience = float(item.get("salience"))
                    except (TypeError, ValueError):
                        salience = 0.0
                    salience = max(0.0, min(1.0, salience))
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    metadata["fade_level"] = max(0, int(item.get("fade_level") or 0))
                    metadata["faded_at"] = timestamp
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET salience=?, metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (salience, json_dumps(metadata), timestamp, memory_id),
                    )
            self._conn.commit()
        return len(items)

    @staticmethod
    def _parse_utc_timestamp(value: Any) -> datetime | None:
        text = clean_text(value, 96)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    async def mark_accessed(
        self,
        memory_ids: list[str],
        when: str = "",
        *,
        reinforcement_delta: float = DEFAULT_ACCESS_REINFORCEMENT_STEP,
    ) -> int:
        """Record active tool recall / deep read and increment reinforcement cleanly."""
        return await self._run_sync(
            self._mark_accessed_sync,
            memory_ids,
            when,
            reinforcement_delta=reinforcement_delta,
        )

    def _mark_accessed_sync(
        self,
        memory_ids: list[str],
        when: str = "",
        *,
        reinforcement_delta: float = DEFAULT_ACCESS_REINFORCEMENT_STEP,
    ) -> int:
        ids = list(
            dict.fromkeys(
                clean_text(memory_id, 120)
                for memory_id in (memory_ids or [])
                if clean_text(memory_id, 120)
            )
        )
        if not ids:
            return 0
        try:
            delta = float(reinforcement_delta)
        except (TypeError, ValueError):
            delta = self.DEFAULT_ACCESS_REINFORCEMENT_STEP
        if not math.isfinite(delta):
            delta = self.DEFAULT_ACCESS_REINFORCEMENT_STEP
        delta = max(0.0, min(1.0, delta))
        timestamp = clean_text(when, 80) or utc_now()
        updated = 0
        with self._lock:
            with self._transaction_sync():
                for start in range(0, len(ids), self._COUNTER_BATCH_CHUNK_SIZE):
                    chunk = ids[start : start + self._COUNTER_BATCH_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = self._conn.execute(
                        f"""
                        UPDATE memories
                        SET access_count = access_count + 1,
                            last_accessed_at = ?,
                            reinforcement_score = min(1.0, reinforcement_score + ?)
                        WHERE id IN ({placeholders})
                        """,
                        [timestamp, delta, *chunk],
                    )
                    updated += max(0, int(cur.rowcount or 0))
        return updated

    async def mark_injected(self, memory_ids: list[str], when: str = "") -> int:
        """Record passive injection telemetry without inflating active recall reinforcement.

        Updates only ``injection_count`` and ``last_injected_at`` for memories
        that reached the final injected prompt context.  ``access_count``,
        ``last_accessed_at``, and ``reinforcement_score`` remain reserved for
        genuine active tool recalls / deep reads (``mark_accessed``).
        """
        return await self._run_sync(self._mark_injected_sync, memory_ids, when)

    def _mark_injected_sync(self, memory_ids: list[str], when: str = "") -> int:
        ids = list(
            dict.fromkeys(
                clean_text(memory_id, 120)
                for memory_id in memory_ids or []
                if clean_text(memory_id, 120)
            )
        )
        if not ids:
            return 0
        timestamp = clean_text(when, 80) or utc_now()
        updated = 0
        with self._lock:
            with self._transaction_sync():
                for start in range(0, len(ids), self._COUNTER_BATCH_CHUNK_SIZE):
                    chunk = ids[start : start + self._COUNTER_BATCH_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = self._conn.execute(
                        f"""
                        UPDATE memories
                        SET injection_count = injection_count + 1,
                            last_injected_at = ?
                        WHERE id IN ({placeholders})
                        """,
                        [timestamp, *chunk],
                    )
                    updated += max(0, int(cur.rowcount or 0))
        return updated

    async def decay_reinforcement_heat(
        self,
        *,
        half_life_days: float = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
        min_interval_hours: float = 24.0,
        floor_zero_epsilon: float = REINFORCEMENT_HEAT_ZERO_EPSILON,
        max_rows: int = 5000,
        now: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Apply bounded, timestamp-guarded half-life decay to active reinforcement heat."""
        return await self._run_recoverable_database_operation(
            self._decay_reinforcement_heat_sync,
            half_life_days=half_life_days,
            min_interval_hours=min_interval_hours,
            floor_zero_epsilon=floor_zero_epsilon,
            max_rows=max_rows,
            now=now,
            force=force,
        )

    def _decay_reinforcement_heat_sync(
        self,
        *,
        half_life_days: float = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
        min_interval_hours: float = 24.0,
        floor_zero_epsilon: float = REINFORCEMENT_HEAT_ZERO_EPSILON,
        max_rows: int = 5000,
        now: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        try:
            hl_days = float(half_life_days)
        except (TypeError, ValueError):
            hl_days = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS
        if not math.isfinite(hl_days) or hl_days < 1.0:
            hl_days = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS

        try:
            min_hours = float(min_interval_hours)
        except (TypeError, ValueError):
            min_hours = 24.0
        if not math.isfinite(min_hours) or min_hours < 0.0:
            min_hours = 24.0

        try:
            epsilon = float(floor_zero_epsilon)
        except (TypeError, ValueError):
            epsilon = REINFORCEMENT_HEAT_ZERO_EPSILON
        if not math.isfinite(epsilon) or epsilon < 0.0:
            epsilon = REINFORCEMENT_HEAT_ZERO_EPSILON
        epsilon = min(0.1, epsilon)

        try:
            limit_rows = max(1, int(max_rows))
        except (TypeError, ValueError):
            limit_rows = 5000

        current_dt = self._parse_utc_timestamp(now) or datetime.now(timezone.utc)
        now_iso = current_dt.isoformat(timespec="seconds")

        with self._lock:
            with self._transaction_sync():
                last_decayed_raw = self._schema_meta_get_sync(self._HEAT_DECAY_LAST_AT_KEY)
                cursor_id = self._schema_meta_get_sync(self._HEAT_DECAY_CURSOR_KEY)
                cycle_started_raw = self._schema_meta_get_sync(self._HEAT_DECAY_CYCLE_START_KEY)
                last_decayed_dt = self._parse_utc_timestamp(last_decayed_raw)
                cycle_started_dt = self._parse_utc_timestamp(cycle_started_raw)

                if not cursor_id and last_decayed_dt is not None:
                    elapsed_hours = (current_dt - last_decayed_dt).total_seconds() / 3600.0
                    if elapsed_hours < 0.0:
                        return {
                            "ok": True,
                            "skipped": "clock_skew",
                            "scanned": 0,
                            "updated": 0,
                            "zeroed": 0,
                            "truncated": False,
                            "half_life_days": hl_days,
                            "min_interval_hours": min_hours,
                            "last_decayed_at": last_decayed_raw,
                        }
                    if not force and elapsed_hours < min_hours:
                        return {
                            "ok": True,
                            "skipped": "interval_not_elapsed",
                            "scanned": 0,
                            "updated": 0,
                            "zeroed": 0,
                            "truncated": False,
                            "half_life_days": hl_days,
                            "min_interval_hours": min_hours,
                            "last_decayed_at": last_decayed_raw,
                        }

                cycle_now_dt = cycle_started_dt if (cursor_id and cycle_started_dt is not None) else current_dt
                cycle_now_iso = cycle_now_dt.isoformat(timespec="seconds")
                cycle_elapsed_days: float | None = None
                if last_decayed_dt is not None:
                    cycle_elapsed_days = max(
                        0.0,
                        (cycle_now_dt - last_decayed_dt).total_seconds() / 86400.0,
                    )

                rows = self._conn.execute(
                    """
                    SELECT id, reinforcement_score, last_accessed_at, occurred_at, created_at
                    FROM memories
                    WHERE lifecycle != 'archived'
                      AND reinforcement_score > 0
                      AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (cursor_id, limit_rows + 1),
                ).fetchall()
                has_more = len(rows) > limit_rows
                page = rows[:limit_rows]

                updates: list[tuple[float, str]] = []
                zeroed = 0
                for row in page:
                    row_id = clean_text(row["id"], 120)
                    if not row_id:
                        continue
                    try:
                        old_score = float(row["reinforcement_score"] or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(old_score) or old_score <= 0.0:
                        continue
                    ref_dt = (
                        self._parse_utc_timestamp(row["last_accessed_at"])
                        or self._parse_utc_timestamp(row["occurred_at"])
                        or self._parse_utc_timestamp(row["created_at"])
                    )
                    if ref_dt is not None:
                        idle_days = max(0.0, (cycle_now_dt - ref_dt).total_seconds() / 86400.0)
                    else:
                        idle_days = cycle_elapsed_days if cycle_elapsed_days is not None else hl_days

                    # Freshly recalled memories stay warm until at least min_interval_hours idle.
                    if not force and idle_days * 24.0 < min_hours:
                        continue
                    if cycle_elapsed_days is not None:
                        effective_days = min(cycle_elapsed_days, idle_days)
                    else:
                        effective_days = min(hl_days * 2.0, idle_days)
                    if effective_days <= 0.0:
                        continue
                    new_score = compute_decayed_reinforcement(
                        old_score,
                        elapsed_days=effective_days,
                        half_life_days=hl_days,
                        zero_epsilon=epsilon,
                    )
                    if abs(new_score - old_score) >= 1e-7 or (old_score > 0.0 and new_score == 0.0):
                        updates.append((new_score, row_id))
                        if new_score == 0.0:
                            zeroed += 1

                for start in range(0, len(updates), self._COUNTER_BATCH_CHUNK_SIZE):
                    chunk = updates[start : start + self._COUNTER_BATCH_CHUNK_SIZE]
                    self._conn.executemany(
                        "UPDATE memories SET reinforcement_score = ? WHERE id = ?",
                        chunk,
                    )

                if has_more and page:
                    next_cursor = clean_text(page[-1]["id"], 120)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CURSOR_KEY, next_cursor, now_iso)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CYCLE_START_KEY, cycle_now_iso, now_iso)
                else:
                    self._schema_meta_set_sync(self._HEAT_DECAY_LAST_AT_KEY, cycle_now_iso, now_iso)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CURSOR_KEY, "", now_iso)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CYCLE_START_KEY, "", now_iso)

        return {
            "ok": True,
            "skipped": "",
            "scanned": len(page),
            "updated": len(updates),
            "zeroed": zeroed,
            "truncated": has_more,
            "half_life_days": hl_days,
            "min_interval_hours": min_hours,
            "decayed_at": cycle_now_iso,
        }

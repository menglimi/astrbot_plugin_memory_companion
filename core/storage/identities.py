"""Identity records, relationships, person snapshots, group people views, person cards, and name resolution."""
from __future__ import annotations
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Sequence
from ..absorb import RELATION_SOURCE_USER
from ..astrbot_compat import logger
from ..identity import (
    clean_group_display_name,
    is_bloated_group_name_dump,
    sanitize_display_name,
    sanitize_group_name,
)
from ..memory_tier import tier_of
from ..models import EntityRef, clean_text, json_dumps, json_loads, new_id, utc_now
from ..person_weight import BAND_LABELS, band_of, clamp_weight, compute_person_weight
from ..scope_envelope import (
    QQ_PLATFORM_ALIASES,
    ScopeEnvelope,
    is_active_validity,
    normalize_platform_family,
)
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value
from .common import _PERSON_RELATION_FIELDS


class StoreIdentitiesMixin:
    """Identity records, relationships, person snapshots, group people views, person cards, and name resolution."""

    async def upsert_identity(
        self,
        *,
        platform: str,
        entity: EntityRef,
        aliases: list[str] | None = None,
        profile: dict[str, Any] | None = None,
        confidence: float = 0.6,
    ) -> str:
        return await self._run_sync(
            self._upsert_identity_sync,
            platform,
            entity,
            aliases or [],
            profile or {},
            confidence,
        )

    async def upsert_identities(
        self, identities: list[dict[str, Any]]
    ) -> list[str]:
        """批量写入多条身份记录，合并为单事务提交（减少独立 commit）。"""
        return await self._run_sync(
            self._upsert_identities_sync,
            identities,
        )

    def _upsert_identity_row_locked(
        self,
        platform: str,
        entity: EntityRef,
        aliases: list[str],
        profile: dict[str, Any],
        confidence: float,
    ) -> str:
        """写入单行身份记录；调用方须已持有 ``self._lock`` 且处于事务中。"""
        now = utc_now()
        entity_id = clean_text(entity.id, 120)
        if not entity_id:
            entity_id = "unknown"
        row_id = f"{platform or 'unknown'}:{entity.kind}:{entity_id}"
        cleaner = (
            clean_group_display_name
            if entity.kind == "group"
            else sanitize_display_name
        )
        sanitized_name = cleaner(entity.name)
        aliases = [
            cleaned
            for alias in aliases
            if (cleaned := cleaner(alias))
        ]
        if sanitized_name and sanitized_name not in aliases:
            aliases.append(sanitized_name)
        old = self._conn.execute(
            "SELECT display_name, aliases, profile, created_at FROM identities WHERE id=?",
            (row_id,),
        ).fetchone()
        created_at = now
        if old:
            created_at = old["created_at"] or now
            old_display_name = cleaner(old["display_name"])
            if not sanitized_name and old_display_name:
                sanitized_name = old_display_name
            old_aliases = [
                cleaned
                for alias in json_loads(old["aliases"], [])
                if (cleaned := cleaner(alias))
            ]
            merged_aliases = list(dict.fromkeys(old_aliases + aliases))
            merged_profile = json_loads(old["profile"], {})
            if not isinstance(merged_profile, dict):
                merged_profile = {}
            self._merge_identity_profile_fields(merged_profile, profile, now=now)
        else:
            merged_aliases = list(dict.fromkeys(aliases))
            merged_profile = {}
            self._merge_identity_profile_fields(merged_profile, profile, now=now)
        self._conn.execute(
            """
            INSERT INTO identities(
                id, platform, entity_kind, entity_id, display_name, role, aliases,
                profile, confidence, created_at, updated_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(platform, entity_kind, entity_id) DO UPDATE SET
                display_name=CASE
                    WHEN excluded.display_name!='' THEN excluded.display_name
                    ELSE identities.display_name
                END,
                role=excluded.role,
                aliases=excluded.aliases,
                profile=excluded.profile,
                confidence=max(identities.confidence, excluded.confidence),
                updated_at=excluded.updated_at
            """,
            (
                row_id,
                platform,
                entity.kind,
                entity_id,
                sanitized_name,
                clean_text(entity.role, 80),
                json_dumps(merged_aliases),
                json_dumps(merged_profile),
                confidence,
                created_at,
                now,
            ),
        )
        return row_id

    @staticmethod
    def _merge_identity_profile_fields(
        target: dict[str, Any],
        incoming: dict[str, Any],
        *,
        now: str,
    ) -> None:
        """Merge identity profile while deep-merging per-group cards/aliases safely."""
        if not isinstance(incoming, dict):
            return
        for key, value in incoming.items():
            if key == "group_names":
                if not isinstance(value, dict):
                    continue
                existing_groups = target.get("group_names")
                merged_groups = dict(existing_groups) if isinstance(existing_groups, dict) else {}
                for raw_gid, raw_entry in value.items():
                    gid = clean_text(raw_gid, 120)
                    if not gid:
                        continue
                    if isinstance(raw_entry, dict):
                        gname = sanitize_display_name(raw_entry.get("name"), 80)
                        updated = clean_text(raw_entry.get("updated_at"), 80) or now
                    else:
                        gname = sanitize_display_name(raw_entry, 80)
                        updated = now
                    if gname:
                        merged_groups[gid] = {"name": gname, "updated_at": updated}
                if len(merged_groups) > 64:
                    ordered = sorted(
                        merged_groups.items(),
                        key=lambda item: clean_text(
                            item[1].get("updated_at") if isinstance(item[1], dict) else "", 80
                        ),
                        reverse=True,
                    )[:64]
                    merged_groups = dict(ordered)
                target["group_names"] = merged_groups
            elif key == "group_aliases":
                if not isinstance(value, dict):
                    continue
                existing_ga = target.get("group_aliases")
                merged_ga = dict(existing_ga) if isinstance(existing_ga, dict) else {}
                for raw_gid, raw_names in value.items():
                    gid = clean_text(raw_gid, 120)
                    if not gid or not isinstance(raw_names, (list, tuple)):
                        continue
                    prev_list = merged_ga.get(gid)
                    combined: list[str] = [
                        cleaned
                        for item in (prev_list if isinstance(prev_list, list) else [])
                        if (cleaned := sanitize_display_name(item, 80))
                    ]
                    for item in raw_names:
                        cleaned = sanitize_display_name(item, 80)
                        if cleaned and cleaned not in combined:
                            combined.append(cleaned)
                    if combined:
                        merged_ga[gid] = combined[-8:]
                if len(merged_ga) > 64:
                    keep_keys = list(merged_ga.keys())[-64:]
                    merged_ga = {k: merged_ga[k] for k in keep_keys}
                target["group_aliases"] = merged_ga
            elif key == "platform_nickname":
                cleaned_nick = sanitize_display_name(value, 80)
                if cleaned_nick:
                    target["platform_nickname"] = cleaned_nick
            else:
                target[key] = value

    def _upsert_identity_sync(
        self,
        platform: str,
        entity: EntityRef,
        aliases: list[str],
        profile: dict[str, Any],
        confidence: float,
    ) -> str:
        with self._lock:
            row_id = self._upsert_identity_row_locked(
                platform, entity, aliases, profile, confidence
            )
            self._conn.commit()
        return row_id

    def _upsert_identities_sync(
        self, identities: list[dict[str, Any]]
    ) -> list[str]:
        """批量身份写入：单事务（BEGIN IMMEDIATE + 一次 commit）。"""
        if not identities:
            return []
        with self._lock:
            with self._transaction_sync():
                return [
                    self._upsert_identity_row_locked(
                        platform=identity.get("platform") or "",
                        entity=identity.get("entity") or EntityRef(kind="user", id="unknown"),
                        aliases=identity.get("aliases") or [],
                        profile=identity.get("profile") or {},
                        confidence=float(identity.get("confidence") or 0.0),
                    )
                    for identity in identities
                ]

    async def list_identities(self, limit: int = 1000, *, offset: int = 0) -> list[dict[str, Any]]:
        return await self._run_sync(self._list_identities_sync, limit, offset)

    def _list_identities_sync(self, limit: int, offset: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM identities ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["aliases"] = json_loads(item.get("aliases"), [])
            item["profile"] = json_loads(item.get("profile"), {})
            result.append(item)
        return result

    async def upsert_relationship(
        self,
        *,
        subject: EntityRef,
        object: EntityRef,
        relation_type: str,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        visibility: str = "internal",
        evidence: str = "",
        confidence: float = 0.6,
        review_status: str = "auto",
        source_memory_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await self._run_tracked_operation(
            self._upsert_relationship_sync,
            subject,
            object,
            relation_type,
            scope,
            session_id,
            group_id,
            visibility,
            evidence,
            confidence,
            review_status,
            source_memory_id,
            metadata or {},
            closed_result="",
        )

    def _upsert_relationship_sync(
        self,
        subject: EntityRef,
        object: EntityRef,
        relation_type: str,
        scope: str,
        session_id: str,
        group_id: str,
        visibility: str,
        evidence: str,
        confidence: float,
        review_status: str,
        source_memory_id: str,
        metadata: dict[str, Any],
        _commit: bool = True,
    ) -> str:
        now = utc_now()
        row_id = new_id("rel")
        evidence = redact_sensitive_text(evidence)
        metadata = redact_sensitive_value(metadata)
        with self._lock:
            old = self._conn.execute(
                """
                SELECT id, metadata, created_at FROM relationship_edges
                WHERE subject_kind=? AND subject_id=? AND object_kind=? AND object_id=?
                  AND relation_type=? AND scope=? AND session_id=?
                """,
                (
                    subject.kind,
                    subject.id,
                    object.kind,
                    object.id,
                    clean_text(relation_type, 80),
                    clean_text(scope, 40),
                    clean_text(session_id, 200),
                ),
            ).fetchone()
            if old:
                row_id = old["id"]
                merged_metadata = json_loads(old["metadata"], {})
                merged_metadata.update(metadata)
            else:
                merged_metadata = metadata
            self._conn.execute(
                """
                INSERT INTO relationship_edges(
                    id, subject_kind, subject_id, subject_name, object_kind, object_id,
                    object_name, relation_type, scope, session_id, group_id, visibility,
                    evidence, confidence, review_status, source_memory_id, metadata,
                    created_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(subject_kind, subject_id, object_kind, object_id, relation_type, scope, session_id)
                DO UPDATE SET
                    subject_name=excluded.subject_name,
                    object_name=excluded.object_name,
                    visibility=excluded.visibility,
                    evidence=excluded.evidence,
                    confidence=max(relationship_edges.confidence, excluded.confidence),
                    review_status=excluded.review_status,
                    source_memory_id=excluded.source_memory_id,
                    metadata=excluded.metadata,
                    updated_at=excluded.updated_at
                """,
                (
                    row_id,
                    clean_text(subject.kind, 40),
                    clean_text(subject.id, 120),
                    clean_text(subject.name, 80),
                    clean_text(object.kind, 40),
                    clean_text(object.id, 120),
                    clean_text(object.name, 80),
                    clean_text(relation_type, 80),
                    clean_text(scope, 40),
                    clean_text(session_id, 200),
                    clean_text(group_id, 120),
                    clean_text(visibility, 40),
                    clean_text(evidence, 1000),
                    max(0.0, min(1.0, float(confidence or 0.0))),
                    clean_text(review_status, 40),
                    clean_text(source_memory_id, 120),
                    json_dumps(merged_metadata),
                    now,
                    now,
                ),
            )
            if _commit:
                self._conn.commit()
        return row_id

    async def capture_write_batch(
        self, ops: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """批量执行采集写链，合并为单事务一次 commit。

        ops 为有序写操作描述列表，元素形如：
          - {"kind": "relationship", "source_memory_id": str,
             "params": {详见 _upsert_relationship_sync 关键字参数}}
          - {"kind": "profile", "record": MemoryRecord}
          - {"kind": "memory", "record": MemoryRecord}
        可附加字段：
          - "requires_ok": list[int] 仅当这些索引对应的 op 均成功才执行
          - "source_memory_id_from": int 从该索引 op 的结果中取 memory_id
        profile 项内部已含 SAVEPOINT（_transaction_sync），在外层事务中自动降级嵌套；
        memory 项通过 _commit=False 复用内部无 commit 变体。
        返回与 ops 等长的结果列表；单项失败被 SAVEPOINT 隔离，不拖累整批。
        """
        return await self._run_sync(
            self._capture_write_batch_sync,
            ops,
        )

    def _capture_write_batch_sync(
        self, ops: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not ops:
            return results
        with self._lock:
            with self._transaction_sync():
                for index, op in enumerate(ops):
                    kind = "unknown"
                    try:
                        if not isinstance(op, dict):
                            raise TypeError("batch operation must be a mapping")
                        kind = clean_text(op.get("kind"), 40) or "unknown"
                        required_indexes = op.get("requires_ok") or []
                        if any(
                            not isinstance(i, int)
                            or i < 0
                            or i >= len(results)
                            or not results[i].get("ok")
                            for i in required_indexes
                        ):
                            results.append(
                                {"ok": False, "code": "skip_required_op_failed"}
                            )
                            continue
                        with self._transaction_sync():  # 单项 SAVEPOINT 隔离失败
                            if kind == "relationship":
                                params = dict(op["params"])
                                if op.get("source_memory_id_from") is not None:
                                    src_index = op["source_memory_id_from"]
                                    src = (
                                        results[src_index].get("memory_id") or ""
                                        if src_index < len(results)
                                        else ""
                                    )
                                    params["source_memory_id"] = src
                                elif op.get("source_memory_id"):
                                    params["source_memory_id"] = op["source_memory_id"]
                                elif "source_memory_id" not in params:
                                    params["source_memory_id"] = ""
                                row_id = self._upsert_relationship_sync(
                                    _commit=False, **params
                                )
                                results.append({"ok": True, "row_id": row_id})
                            elif kind == "profile":
                                results.append(
                                    self._upsert_profile_candidate_sync(op["record"])
                                )
                            elif kind == "memory":
                                memory_id = self._insert_memory_sync(
                                    op["record"],
                                    op.get("review_reason") or "",
                                    _commit=False,
                                )
                                results.append({"ok": True, "memory_id": memory_id})
                            else:
                                results.append(
                                    {"ok": False, "code": f"unknown_batch_op:{kind}"}
                                )
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 批量写入单项失败 index=%s kind=%s error=%s",
                            index,
                            kind,
                            exc,
                            exc_info=True,
                        )
                        results.append(
                            {
                                "ok": False,
                                "code": "batch_op_error",
                                "error": clean_text(str(exc), 300),
                            }
                        )
        return results

    async def list_relationships(
        self,
        limit: int = 20,
        entity_id: str = "",
        memory_types: list[str] | tuple[str, ...] | None = None,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        *,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._list_relationships_sync,
            limit,
            entity_id,
            memory_types,
            scope,
            session_id,
            group_id,
            offset,
        )

    def _list_relationships_sync(
        self,
        limit: int,
        entity_id: str,
        memory_types: list[str] | tuple[str, ...] | None,
        scope: str,
        session_id: str,
        group_id: str,
        offset: int,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if entity_id:
            where += " AND (subject_id=? OR object_id=?)"
            params.extend([entity_id, entity_id])
        if scope:
            where += " AND scope=?"
            params.append(scope)
        if session_id:
            where += " AND session_id=?"
            params.append(session_id)
        if group_id:
            where += " AND group_id=?"
            params.append(group_id)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM relationship_edges
                WHERE {where}
                ORDER BY updated_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [max(1, int(limit)), max(0, int(offset))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def upsert_identity_relation(
        self,
        *,
        platform: str,
        entity: EntityRef,
        envelope: ScopeEnvelope,
        profile: dict[str, Any],
    ) -> None:
        """Persist relationship fields strictly bucketed by ``(bot_id, persona_id, scope, group_id)``."""
        await self._run_sync(
            self._upsert_identity_relation_sync,
            platform,
            entity,
            envelope,
            dict(profile or {}),
        )

    def _upsert_identity_relation_sync(
        self,
        platform: str,
        entity: EntityRef,
        envelope: ScopeEnvelope,
        profile: dict[str, Any],
    ) -> None:
        entity_id = clean_text(getattr(entity, "id", ""), 120) or "unknown"
        kind = clean_text(getattr(entity, "kind", "user"), 40) or "user"
        clean_platform = clean_text(platform or envelope.platform, 40)
        owner_bot_id, persona_id, scope, group_id = envelope.relation_bucket_tuple()
        label = clean_text(redact_sensitive_text(profile.get("relation_label")), 60)
        address = clean_text(redact_sensitive_text(profile.get("relation_address")), 60)
        note = clean_text(redact_sensitive_text(profile.get("relation_note")), 120)
        source = clean_text(profile.get("relation_source"), 24)
        seen_at = clean_text(profile.get("relation_seen_at"), 64)
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO identity_relations(
                    platform, entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id,
                    relation_label, relation_address, relation_note, relation_source,
                    relation_seen_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(platform, entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id)
                DO UPDATE SET
                    relation_label=excluded.relation_label,
                    relation_address=excluded.relation_address,
                    relation_note=excluded.relation_note,
                    relation_source=excluded.relation_source,
                    relation_seen_at=excluded.relation_seen_at,
                    updated_at=excluded.updated_at
                """,
                (
                    clean_platform,
                    kind,
                    entity_id,
                    owner_bot_id,
                    persona_id,
                    scope,
                    group_id,
                    label,
                    address,
                    note,
                    source,
                    seen_at or now,
                    now,
                ),
            )
            self._conn.commit()

    async def identity_relation(
        self,
        *,
        platform: str,
        entity: EntityRef,
        envelope: ScopeEnvelope,
    ) -> dict[str, Any]:
        """Read relationship fields strictly for ``(bot_id, persona_id, scope, group_id)``."""
        return await self._run_sync(
            self._identity_relation_sync, platform, entity, envelope
        )

    def _identity_relation_sync(
        self,
        platform: str,
        entity: EntityRef,
        envelope: ScopeEnvelope,
    ) -> dict[str, Any]:
        entity_id = clean_text(getattr(entity, "id", ""), 120) or "unknown"
        kind = clean_text(getattr(entity, "kind", "user"), 40) or "user"
        clean_platform = clean_text(platform or envelope.platform, 40)
        owner_bot_id, persona_id, scope, group_id = envelope.relation_bucket_tuple()
        with self._read_conn_sync() as conn:
            row = conn.execute(
                """
                SELECT relation_label, relation_address, relation_note,
                       relation_source, relation_seen_at
                FROM identity_relations
                WHERE platform=? AND entity_kind=? AND entity_id=?
                  AND owner_bot_id=? AND persona_id=? AND scope=? AND group_id=?
                LIMIT 1
                """,
                (clean_platform, kind, entity_id, owner_bot_id, persona_id, scope, group_id),
            ).fetchone()
            if row is not None:
                return {
                    key: clean_text(row[key], 120)
                    for key in self._IDENTITY_RELATION_KEYS
                    if clean_text(row[key], 120)
                }
            # 群聊永远不回退到全局 identities.profile，彻底切断私聊关系泄露。
            if envelope.is_group:
                return {}
            # 仅兼容升级前单人格私聊旧库（persona_id 为空时才可读取历史全局关系字段）。
            if envelope.is_private and not persona_id:
                legacy_row = conn.execute(
                    "SELECT profile FROM identities "
                    "WHERE platform=? AND entity_kind=? AND entity_id=? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (clean_platform, kind, entity_id),
                ).fetchone()
                if legacy_row is not None:
                    legacy_profile = json_loads(legacy_row["profile"], {})
                    if isinstance(legacy_profile, dict):
                        return {
                            key: clean_text(legacy_profile.get(key), 120)
                            for key in self._IDENTITY_RELATION_KEYS
                            if clean_text(legacy_profile.get(key), 120)
                        }
        return {}

    async def identity_profile(
        self,
        *,
        platform: str,
        entity: EntityRef,
        envelope: ScopeEnvelope | None = None,
    ) -> dict[str, Any]:
        """读这个人已有的身份档案（profile 字典）；带 ``envelope`` 时严格按作用域隔离。

        只读，不建行：这里被每轮请求调用，读不到不该顺手写一条空档案。
        """
        return await self._run_sync(self._identity_profile_sync, platform, entity, envelope)

    def _identity_profile_sync(
        self,
        platform: str,
        entity: EntityRef,
        envelope: ScopeEnvelope | None = None,
    ) -> dict[str, Any]:
        entity_id = clean_text(getattr(entity, "id", ""), 120) or "unknown"
        kind = clean_text(getattr(entity, "kind", "user"), 40) or "user"
        clean_platform = clean_text(platform or (envelope.platform if envelope else ""), 40)
        if envelope is not None:
            scoped_relation = self._identity_relation_sync(clean_platform, entity, envelope)
            if envelope.is_group:
                return scoped_relation
            with self._read_conn_sync() as conn:
                row = conn.execute(
                    "SELECT profile FROM identities "
                    "WHERE platform=? AND entity_kind=? AND entity_id=? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (clean_platform, kind, entity_id),
                ).fetchone()
            base_profile = json_loads(row["profile"], {}) if row else {}
            if not isinstance(base_profile, dict):
                base_profile = {}
            merged = dict(base_profile)
            if envelope.persona_id or scoped_relation:
                for rel_key in self._IDENTITY_RELATION_KEYS:
                    merged.pop(rel_key, None)
            merged.update(scoped_relation)
            return merged

        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT profile FROM identities "
                "WHERE platform=? AND entity_kind=? AND entity_id=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (clean_platform, kind, entity_id),
            ).fetchone()
            rel_row = conn.execute(
                """
                SELECT relation_label, relation_address, relation_note,
                       relation_source, relation_seen_at
                FROM identity_relations
                WHERE platform=? AND entity_kind=? AND entity_id=?
                  AND scope IN ('private', '')
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_platform, kind, entity_id),
            ).fetchone()
        base_profile = json_loads(row["profile"], {}) if row else {}
        if not isinstance(base_profile, dict):
            base_profile = {}
        merged = dict(base_profile)
        if rel_row is not None:
            rel_dict = {
                key: clean_text(rel_row[key], 120)
                for key in self._IDENTITY_RELATION_KEYS
                if clean_text(rel_row[key], 120)
            }
            if rel_dict:
                if clean_text(merged.get("relation_source"), 24) != RELATION_SOURCE_USER or clean_text(
                    rel_dict.get("relation_source"), 24
                ) == RELATION_SOURCE_USER:
                    merged.update(rel_dict)
        return merged

    @staticmethod
    def _bot_scope_clause(
        column: str,
        value: str,
        *,
        allow_all_when_empty: bool = False,
    ) -> tuple[str, list[Any]]:
        """S13 / P0-8：bot 归属的统一口径 —— 有 bot_id 的行只归该 bot，'' 是旧数据。

        默认 fail-closed：当 ``value`` 为空且未显式声明 ``allow_all_when_empty=True``
        时，强制返回 ``AND COALESCE(<column>, '')=''``，绝不放通其他 Bot 的行。
        """
        column_name = clean_text(column, 40)
        bot = clean_text(value, 120)
        if not column_name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", column_name):
            return "", []
        if not bot:
            if allow_all_when_empty:
                return "", []
            return f" AND COALESCE({column_name}, '')=''", []
        return f" AND ({column_name}=? OR {column_name}='')", [bot]

    @staticmethod
    def _platform_family_sql_values(platform: str) -> tuple[str, ...]:
        """Return lowercase platform values allowed for a platform family (plus legacy placeholders)."""
        raw = clean_text(platform, 80).casefold()
        family = normalize_platform_family(raw)
        values = {"", "unknown", "default"}
        if family == "qq":
            values.update(QQ_PLATFORM_ALIASES)
        elif family:
            values.add(family)
            if raw:
                values.add(raw)
        return tuple(sorted(values))

    async def person_snapshot(
        self,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        limit: int = 12,
        scope: str = "",
        group_id: str = "",
        hide_pending: bool = True,
        include_raw_events: bool = False,
        allow_group_public_in_private: bool = False,
        persona_id: str = "",
        session_id: str = "",
        strict_session_only: bool = False,
        enable_acl_rules: bool = True,
        include_legacy_persona: bool = False,
        envelope: ScopeEnvelope | None = None,
    ) -> dict[str, Any]:
        """一个人在她这里留下了什么：身份卡 + 关于这个人的记忆（刻骨的排前面）。"""
        return await self._run_sync(
            self._person_snapshot_sync,
            user_id,
            platform,
            bot_id,
            limit,
            scope,
            group_id,
            hide_pending,
            include_raw_events,
            allow_group_public_in_private,
            persona_id,
            session_id,
            strict_session_only,
            enable_acl_rules,
            include_legacy_persona,
            envelope,
        )

    @staticmethod
    def _person_snapshot_visibility_sql(
        scope: str,
        group_id: str,
        allow_group_public_in_private: bool = False,
        person_id: str = "",
    ) -> tuple[str, list[Any]]:
        # The rule lives in core/visibility.py now (visibility_prefilter_sql),
        # so the person card and VisibilityPolicy.is_visible cannot disagree.
        # L14 was exactly that disagreement: the private card ignored
        # allow_group_public_in_private and leaked other groups public rows.
        from ..visibility import visibility_prefilter_sql

        return visibility_prefilter_sql(
            scope,
            group_id,
            allow_group_public_in_private=allow_group_public_in_private,
            person_id=person_id,
        )

    def _person_snapshot_sync(
        self,
        user_id: str,
        platform: str,
        bot_id: str,
        limit: int,
        scope: str = "",
        group_id: str = "",
        hide_pending: bool = True,
        include_raw_events: bool = False,
        allow_group_public_in_private: bool = False,
        persona_id: str = "",
        session_id: str = "",
        strict_session_only: bool = False,
        enable_acl_rules: bool = True,
        include_legacy_persona: bool = False,
        envelope: ScopeEnvelope | None = None,
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        empty = {"identity": None, "memories": [], "total": 0, "imprint_count": 0}
        if not user_id:
            return empty
        env = envelope or ScopeEnvelope.from_fields(
            owner_bot_id=bot_id,
            persona_id=persona_id,
            scope=scope,
            platform=platform,
            group_id=group_id,
            session_id=session_id,
            user_id=user_id,
            strict_session_only=strict_session_only,
        )
        if env.has_attribution_conflict:
            return empty
        platform = clean_text(platform or env.platform, 40)
        bot_id = clean_text(bot_id or env.owner_bot_id, 120)
        scope = clean_text(scope or env.scope, 40)
        group_id = clean_text(group_id or env.group_id, 120)
        with self._read_conn_sync() as conn:
            identity_sql = (
                "SELECT * FROM identities WHERE entity_kind='user' AND entity_id=?"
            )
            identity_params: list[Any] = [user_id]
            if platform:
                identity_sql += " AND platform=?"
                identity_params.append(platform)
            identity_sql += " ORDER BY confidence DESC, updated_at DESC LIMIT 1"
            identity_row = conn.execute(identity_sql, identity_params).fetchone()

            if env.strict_session_only and not env.session_id:
                return {
                    "identity": dict(identity_row) if identity_row else None,
                    "memories": [],
                    "total": 0,
                    "imprint_count": 0,
                }

            visibility_sql, visibility_params = self._person_snapshot_visibility_sql(
                scope, group_id, allow_group_public_in_private, user_id
            )
            # 和 VisibilityPolicy / MemoryLifecycle 同口径：严格仅取 active、非 restricted、
            # 同平台家族、同 persona、遵循私聊 session_id / strict_session_only、bot 归属与 ACL deny。
            where = (
                "subject_id=? AND lifecycle!='archived' "
                "AND COALESCE(validity_status, 'active') = 'active' "
                "AND COALESCE(sensitivity, 'internal') != 'restricted' "
                f"AND ({visibility_sql})"
            )
            if hide_pending:
                where += " AND COALESCE(review_status, '') != 'pending'"
            if not include_raw_events:
                where += " AND COALESCE(lifecycle, '') != 'raw_event'"
            params: list[Any] = [user_id, *visibility_params]
            plat_values = self._platform_family_sql_values(platform or env.platform_family)
            plat_marks = ",".join("?" for _ in plat_values)
            where += f" AND LOWER(COALESCE(platform, '')) IN ({plat_marks})"
            params.extend(plat_values)
            if env.strict_session_only and env.session_id:
                where += " AND session_id=?"
                params.append(env.session_id)
            elif env.is_private and env.session_id:
                where += " AND (COALESCE(visibility, '') != 'private_pair' OR session_id=?)"
                params.append(env.session_id)
            bot_clause, bot_params = self._bot_scope_clause("owner_bot_id", bot_id)
            if bot_clause:
                # 两个 bot 是两个人：谁的记忆归谁，绝不串；空 bot_id 仅可读无归属旧行。
                where += bot_clause
                params.extend(bot_params)
            persona_clause, persona_params = self._metadata_persona_clause(
                env.persona_id, include_legacy_persona=include_legacy_persona
            )
            where += persona_clause
            params.extend(persona_params)
            if enable_acl_rules and self._table_exists_sync("memory_acl_rules", conn=conn):
                reader: tuple[str, str] | None = None
                if env.is_group and env.group_id:
                    reader = ("group", env.group_id)
                elif env.is_private and user_id:
                    reader = ("private", user_id)
                if reader is not None:
                    deny_rows = conn.execute(
                        """
                        SELECT owner_scope, owner_id
                        FROM memory_acl_rules
                        WHERE enabled=1
                          AND lower(effect)='deny'
                          AND reader_scope=?
                          AND reader_id=?
                        """,
                        reader,
                    ).fetchall()
                    for deny_row in deny_rows:
                        d_scope = clean_text(deny_row["owner_scope"], 40).casefold()
                        d_id = clean_text(deny_row["owner_id"], 160)
                        if not d_scope or not d_id or (d_scope, d_id) == reader:
                            continue
                        if d_scope == "group":
                            where += " AND NOT (COALESCE(scope, '')='group' AND COALESCE(group_id, '')=?)"
                            params.append(d_id)
                        elif d_scope == "private":
                            where += " AND NOT (COALESCE(scope, '')='private' AND COALESCE(subject_id, '')=?)"
                            params.append(d_id)
            fetch_limit = max(1, int(limit or 1))
            sql_limit = min(max(fetch_limit * 3, fetch_limit), 200)
            rows = conn.execute(
                f"""
                SELECT id, content, memory_type, importance, durability, metadata, tags,
                       scope, visibility, sensitivity, validity_status, valid_to, lifecycle,
                       group_id, session_id, platform, owner_bot_id, occurred_at, created_at,
                       subject_kind, subject_id
                FROM memories
                WHERE {where}
                ORDER BY CASE COALESCE(durability, 'normal')
                            WHEN 'pinned' THEN 3
                            WHEN 'durable' THEN 2
                            ELSE 1
                         END DESC,
                         importance DESC,
                         COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                LIMIT ?
                """,
                params + [sql_limit],
            ).fetchall()
            total_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM memories WHERE {where}", params
            ).fetchone()
            expired_valid_to = 0
            valid_to_rows = conn.execute(
                f"SELECT valid_to, validity_status, lifecycle FROM memories WHERE {where} AND COALESCE(valid_to, '') != ''",
                params,
            ).fetchall()
            for vt_row in valid_to_rows:
                if not is_active_validity(
                    vt_row["validity_status"], vt_row["lifecycle"], vt_row["valid_to"]
                ):
                    expired_valid_to += 1

            # 群聊人物卡（ScopeEnvelope 严格同群隔离）：仅在 env.is_group 且同 group_id 时
            # 补充最近最多 3 条 fact_subject 事实；严禁跨群泄露，严禁污染私聊人卡。
            group_fact_rows: list[sqlite3.Row] = []
            if (
                env.is_group
                and env.group_id
                and self._table_exists_sync("memory_person_links", conn=conn)
            ):
                gf_where = (
                    "mpl.user_id=? AND mpl.link_role='fact_subject' "
                    "AND mpl.scope='group' AND mpl.group_id=? AND mpl.fact_excerpt!='' "
                    "AND m.scope='group' AND m.group_id=? "
                    "AND COALESCE(m.visibility, '') IN ('group_public', 'shareable') "
                    "AND m.lifecycle!='archived' "
                    "AND COALESCE(m.validity_status, 'active') = 'active' "
                    "AND COALESCE(m.sensitivity, 'internal') != 'restricted'"
                )
                gf_params: list[Any] = [user_id, env.group_id, env.group_id]
                if hide_pending:
                    gf_where += " AND COALESCE(m.review_status, '') != 'pending'"
                if not include_raw_events:
                    gf_where += " AND COALESCE(m.lifecycle, '') != 'raw_event'"
                gf_where += f" AND LOWER(COALESCE(m.platform, '')) IN ({plat_marks})"
                gf_params.extend(plat_values)
                if env.strict_session_only and env.session_id:
                    gf_where += " AND m.session_id=?"
                    gf_params.append(env.session_id)
                gf_bot_clause, gf_bot_params = self._bot_scope_clause("m.owner_bot_id", bot_id)
                if gf_bot_clause:
                    gf_where += gf_bot_clause
                    gf_params.extend(gf_bot_params)
                gf_persona_clause, gf_persona_params = self._metadata_persona_clause(
                    env.persona_id, include_legacy_persona=include_legacy_persona
                )
                if gf_persona_clause:
                    gf_where += gf_persona_clause.replace("metadata", "m.metadata")
                    gf_params.extend(gf_persona_params)
                group_fact_rows = conn.execute(
                    f"""
                    SELECT m.id, m.content, m.memory_type, m.importance, m.durability, m.metadata, m.tags,
                           m.scope, m.visibility, m.sensitivity, m.validity_status, m.valid_to, m.lifecycle,
                           m.group_id, m.session_id, m.platform, m.owner_bot_id, m.occurred_at, m.created_at,
                           m.subject_kind, m.subject_id,
                           mpl.link_role, mpl.fact_excerpt
                    FROM memory_person_links mpl
                    JOIN memories m ON m.id = mpl.memory_id
                    WHERE {gf_where}
                    ORDER BY mpl.occurred_at DESC
                    LIMIT 9
                    """,
                    gf_params,
                ).fetchall()
        memories = []
        seen_memory_ids: set[str] = set()
        for row in rows:
            if not is_active_validity(row["validity_status"], row["lifecycle"], row["valid_to"]):
                continue
            row_env = ScopeEnvelope.from_row(row)
            if row_env.has_attribution_conflict:
                continue
            if not env.persona_matches(
                row_env.persona_id,
                allow_legacy_empty=include_legacy_persona,
            ):
                continue
            item = dict(row)
            memories.append(item)
            seen_memory_ids.add(clean_text(item.get("id"), 120))
            if len(memories) >= fetch_limit:
                break
        group_facts_added = 0
        if group_fact_rows and len(memories) < fetch_limit:
            max_group_facts = min(3, fetch_limit - len(memories))
            for row in group_fact_rows:
                if group_facts_added >= max_group_facts:
                    break
                mid = clean_text(row["id"], 120)
                if not mid or mid in seen_memory_ids:
                    continue
                if not is_active_validity(row["validity_status"], row["lifecycle"], row["valid_to"]):
                    continue
                row_env = ScopeEnvelope.from_row(row)
                if row_env.has_attribution_conflict:
                    continue
                if not env.persona_matches(
                    row_env.persona_id,
                    allow_legacy_empty=include_legacy_persona,
                ):
                    continue
                item = dict(row)
                excerpt = clean_text(item.get("fact_excerpt"), 280)
                if excerpt:
                    item["content"] = excerpt
                memories.append(item)
                seen_memory_ids.add(mid)
                group_facts_added += 1
        total_count = max(
            len(memories),
            int(total_row["total"] or 0) - expired_valid_to + group_facts_added,
        ) if total_row else len(memories)
        imprint_count = sum(
            1
            for row in memories
            if tier_of(row) == "imprint"
            or str(row.get("durability") or "") == "pinned"
        )
        return {
            "identity": dict(identity_row) if identity_row else None,
            "memories": memories,
            "total": total_count,
            "imprint_count": imprint_count,
        }

    @classmethod
    def _normalize_person_bot_filter(cls, bot_id: str) -> tuple[bool, str]:
        """解析人物面板的 bot_id 筛选值：返回 (是否按 bot 过滤, 目标 bot_id)。

        - "" 或 "__all__" -> (False, "")：不过滤，展示全部机器人合并视图（向后兼容旧调用）
        - "__empty__" -> (True, "")：明确只看 bot_id='' 的未归属历史记录
        - 其他非空字符串 -> (True, bot_id)：只看指定机器人
        """
        cleaned = clean_text(bot_id, 120)
        if not cleaned or cleaned == cls.ALL_BOTS_SENTINEL:
            return False, ""
        if cleaned == cls.EMPTY_BOT_ID_SENTINEL:
            return True, ""
        return True, cleaned

    def _has_group_records_sync(self) -> bool:
        """索引探针：判断库内是否存在任一群聊时间线或群聊记忆记录。"""
        with self._read_conn_sync() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM timeline WHERE scope='group' LIMIT 1"
                ).fetchone()
                is not None
            ):
                return True
            if (
                conn.execute(
                    "SELECT 1 FROM memories WHERE scope='group' LIMIT 1"
                ).fetchone()
                is not None
            ):
                return True
        return False

    async def has_group_records(self) -> bool:
        """判断库内是否存在任一群聊记录（走 scope 覆盖索引，O(log N)）。"""
        return await self._run_sync(self._has_group_records_sync)

    async def list_person_cards(
        self,
        *,
        bot_id: str = "",
        query: str = "",
        limit: int = 24,
        offset: int = 0,
        sort: str = "weight",
    ) -> dict[str, Any]:
        """人物面板目录：一个人一张卡，带分量、称呼和最近记得的事。"""
        return await self._run_sync(
            self._list_person_cards_sync, bot_id, query, limit, offset, sort
        )

    async def list_group_people(
        self,
        *,
        bot_id: str = "",
        group_id: str,
        platform: str = "",
        session_id: str = "",
        exclude_user_ids: Sequence[str] = (),
        limit: int = 20,
        offset: int = 0,
        sort: str = "familiarity",
        query: str = "",
        active_window_days: int = 30,
    ) -> dict[str, Any]:
        """Pure-SQLite strictly group-public regular/people query (<20ms on large DBs).

        Strict zero-leakage guarantee:
        - Aggregates ONLY memories in ``group_id`` with ``visibility='group_public'``,
          ``scope != 'private'``, ``lifecycle != 'archived'``, and active validity.
        - NEVER reads ``person_weights`` (which include private-chat weights) and
          NEVER loads private tags, private remarks, private aliases, or identities
          for users who have zero public evidence in ``group_id``.
        """
        return await self._run_sync(
            self._list_group_people_sync,
            bot_id,
            group_id,
            platform,
            session_id,
            tuple(exclude_user_ids or ()),
            limit,
            offset,
            sort,
            query,
            active_window_days,
        )

    @staticmethod
    def _group_familiarity_label(score: int) -> str:
        if score >= 65:
            return "熟识"
        if score >= 40:
            return "熟悉"
        if score >= 20:
            return "熟面孔"
        return "认识"

    @staticmethod
    def _group_recent_status(
        recent_active_days_30d: int,
        days_since_last: float | None,
        total_active_days: int,
    ) -> str:
        if recent_active_days_30d >= 5 or (
            days_since_last is not None and days_since_last <= 14.0 and total_active_days >= 3
        ):
            return "常驻"
        if recent_active_days_30d >= 1 or (days_since_last is not None and days_since_last <= 14.0):
            return "近期活跃"
        return "近期少见"

    def _list_group_people_sync(
        self,
        bot_id: str,
        group_id: str,
        platform: str,
        session_id: str,
        exclude_user_ids: tuple[str, ...],
        limit: int,
        offset: int,
        sort: str,
        query: str,
        active_window_days: int,
    ) -> dict[str, Any]:
        clean_gid = clean_text(group_id, 120)
        if not clean_gid:
            return {"group_id": "", "items": [], "total": 0, "has_more": False}
        clean_bot = clean_text(bot_id, 120)
        clean_plat = clean_text(platform, 40)
        clean_sid = clean_text(session_id, 200)
        clean_query = clean_text(query, 120).casefold()
        page_limit = max(1, min(100, int(limit or 20)))
        page_offset = max(0, int(offset or 0))
        sort_mode = clean_text(sort, 40).casefold() or "familiarity"
        window_days = max(1, min(90, int(active_window_days or 30)))

        excluded = {"", "self", "bot", "bot_self", "*", "unknown"}
        if clean_bot:
            excluded.add(clean_bot)
        for uid in exclude_user_ids:
            val = clean_text(uid, 120)
            if val:
                excluded.add(val)

        where_parts = [
            "mpl.group_id = ?",
            "mpl.user_id != ''",
            self._MPL_HIGHEST_ROLE_EXISTS_SQL,
            "m.lifecycle != 'archived'",
            "COALESCE(m.validity_status, 'active') = 'active'",
            "COALESCE(m.visibility, '') = 'group_public'",
            "COALESCE(m.scope, '') != 'private'",
        ]
        params: list[Any] = [clean_gid]
        if clean_bot:
            where_parts.append("mpl.bot_id IN (?, '')")
            params.append(clean_bot)
            where_parts.append("COALESCE(m.owner_bot_id, '') IN (?, '', 'self')")
            params.append(clean_bot)
        match_platforms = self._person_weight_platform_match_values(clean_plat)
        if match_platforms:
            marks = ",".join("?" for _ in match_platforms)
            where_parts.append(f"mpl.platform IN ({marks})")
            params.extend(match_platforms)

        sql = f"""
            SELECT mpl.user_id,
                   COUNT(*) AS raw_memory_count,
                   SUM(CASE WHEN mpl.link_role='subject' THEN 1 ELSE 0 END) AS subject_count,
                   SUM(CASE WHEN mpl.link_role='fact_subject' THEN 1 ELSE 0 END) AS fact_subject_count,
                   SUM(CASE WHEN mpl.link_role='participant' THEN 1 ELSE 0 END) AS participant_count,
                   SUM(CASE WHEN m.durability='pinned' THEN 1 ELSE 0 END) AS imprint_count,
                   SUM(CASE WHEN m.durability='durable' THEN 1 ELSE 0 END) AS important_count,
                   COUNT(DISTINCT substr(COALESCE(NULLIF(mpl.occurred_at, ''), NULLIF(m.occurred_at, ''), m.created_at), 1, 10)) AS active_days,
                   MIN(COALESCE(NULLIF(mpl.occurred_at, ''), NULLIF(m.occurred_at, ''), m.created_at)) AS first_at,
                   MAX(COALESCE(NULLIF(mpl.occurred_at, ''), NULLIF(m.occurred_at, ''), m.created_at)) AS last_at
            FROM memory_person_links mpl
            JOIN memories m ON m.id = mpl.memory_id
            WHERE {' AND '.join(where_parts)}
            GROUP BY mpl.user_id
        """

        cutoff_iso = datetime.fromtimestamp(
            time.time() - window_days * 86400, timezone.utc
        ).isoformat()
        with self._read_conn_sync() as conn:
            agg_rows = conn.execute(sql, params).fetchall()
            # Optional 30-day group timeline activity (strictly scoped to this group).
            tl_stats: dict[str, tuple[int, int, str]] = {}
            try:
                if clean_sid:
                    tl_rows = conn.execute(
                        """
                        SELECT subject_id,
                               COUNT(*) AS msg_cnt,
                               COUNT(DISTINCT substr(COALESCE(NULLIF(occurred_at, ''), created_at), 1, 10)) AS active_days,
                               MAX(COALESCE(NULLIF(occurred_at, ''), created_at)) AS last_at
                        FROM timeline
                        WHERE scope='group'
                          AND session_id=?
                          AND object_id=?
                          AND event_type='user_message'
                          AND COALESCE(NULLIF(occurred_at, ''), created_at) >= ?
                        GROUP BY subject_id
                        """,
                        (clean_sid, clean_gid, cutoff_iso),
                    ).fetchall()
                else:
                    tl_rows = conn.execute(
                        """
                        SELECT subject_id,
                               COUNT(*) AS msg_cnt,
                               COUNT(DISTINCT substr(COALESCE(NULLIF(occurred_at, ''), created_at), 1, 10)) AS active_days,
                               MAX(COALESCE(NULLIF(occurred_at, ''), created_at)) AS last_at
                        FROM timeline
                        WHERE scope='group'
                          AND object_id=?
                          AND event_type='user_message'
                          AND COALESCE(NULLIF(occurred_at, ''), created_at) >= ?
                        GROUP BY subject_id
                        """,
                        (clean_gid, cutoff_iso),
                    ).fetchall()
                for t_row in tl_rows:
                    t_uid = clean_text(t_row["subject_id"], 120)
                    if t_uid and t_uid not in excluded:
                        tl_stats[t_uid] = (
                            int(t_row["msg_cnt"] or 0),
                            int(t_row["active_days"] or 0),
                            clean_text(t_row["last_at"], 80),
                        )
            except sqlite3.OperationalError:
                tl_stats = {}

            matched_uids = [
                uid
                for row in agg_rows
                if (uid := clean_text(row["user_id"], 120)) and uid not in excluded
            ]
            if not matched_uids:
                return {"group_id": clean_gid, "items": [], "total": 0, "has_more": False}

            # Strictly group-public member_of_group names observed in this group.
            edge_names: dict[str, str] = {}
            try:
                for e_row in conn.execute(
                    """
                    SELECT subject_id, subject_name
                    FROM relationship_edges
                    WHERE relation_type='member_of_group'
                      AND group_id=?
                      AND COALESCE(visibility, '')='group_public'
                    ORDER BY updated_at DESC
                    """,
                    (clean_gid,),
                ).fetchall():
                    e_uid = clean_text(e_row["subject_id"], 120)
                    e_name = sanitize_display_name(e_row["subject_name"], 80)
                    if e_uid and e_name and e_uid not in edge_names:
                        edge_names[e_uid] = e_name
            except sqlite3.OperationalError:
                edge_names = {}

            # Load identity name tracks ONLY for members already proven to have
            # group_public evidence in clean_gid.
            identity_map = self._person_identity_rows_sync(conn, matched_uids)

        items: list[dict[str, Any]] = []
        canon_plat = self._canonical_weight_platform(clean_plat)
        for row in agg_rows:
            uid = clean_text(row["user_id"], 120)
            if not uid or uid in excluded:
                continue
            raw_count = int(row["raw_memory_count"] or 0)
            subject_count = int(row["subject_count"] or 0)
            fact_subject_count = int(row["fact_subject_count"] or 0)
            participant_count = int(row["participant_count"] or 0)
            imprint_count = int(row["imprint_count"] or 0)
            important_count = int(row["important_count"] or 0)
            mem_active_days = int(row["active_days"] or 0)
            first_at = clean_text(row["first_at"], 80)
            last_mem_at = clean_text(row["last_at"], 80)

            tl_msg_30d, tl_days_30d, last_tl_at = tl_stats.get(uid, (0, 0, ""))
            last_seen_at = max(last_mem_at, last_tl_at) if (last_mem_at or last_tl_at) else ""
            total_active_days = max(mem_active_days, tl_days_30d)
            days_since_first = self._days_since(first_at)
            days_since_last = self._days_since(last_seen_at)

            effective_memories = (
                subject_count * 1.0
                + fact_subject_count * 0.55
                + min(30.0, participant_count * 0.25)
            )
            base_eval = compute_person_weight(
                memory_count=max(1, int(round(effective_memories))),
                imprint_count=imprint_count,
                important_count=important_count,
                active_days=total_active_days,
                days_since_first=days_since_first,
                days_since_last=days_since_last,
            )
            # Group-only presence bonus from raw group memory breadth & 30d activity.
            breadth_bonus = min(1.0, math.log1p(raw_count) / math.log1p(250.0)) * 8.0
            recency_bonus = min(1.0, tl_days_30d / 14.0) * 8.0
            familiarity = clamp_weight(float(base_eval.get("weight") or 0.0) + breadth_bonus + recency_bonus)
            if raw_count > 0:
                familiarity = max(1, familiarity)
            band = band_of(familiarity)
            fam_label = self._group_familiarity_label(familiarity)
            recent_status = self._group_recent_status(tl_days_30d, days_since_last, total_active_days)

            # Extract strictly group-safe name tracks (zero private relation_address/label/note).
            id_rows = identity_map.get(uid, [])
            group_card = ""
            platform_nick = ""
            group_aliases: list[str] = []
            legacy_display = ""
            legacy_aliases: list[str] = []
            private_scrub_values: set[str] = set()
            for id_row in id_rows:
                row_plat = clean_text(id_row["platform"], 40)
                row_family = self._canonical_weight_platform(row_plat)
                if canon_plat and row_family and row_family != canon_plat:
                    continue
                prof = json_loads(id_row["profile"], {})
                if not isinstance(prof, dict):
                    prof = {}
                # Collect any private relation fields strictly to scrub them from legacy aliases.
                for priv_key in ("relation_address", "relation_label", "relation_note", "relation"):
                    priv_val = sanitize_display_name(prof.get(priv_key), 80)
                    if priv_val:
                        private_scrub_values.add(priv_val.casefold())
                gnames = prof.get("group_names")
                if isinstance(gnames, dict) and clean_gid in gnames and not group_card:
                    entry = gnames.get(clean_gid)
                    cand_card = (
                        sanitize_display_name(entry.get("name"), 80)
                        if isinstance(entry, dict)
                        else sanitize_display_name(entry, 80)
                    )
                    if cand_card:
                        group_card = cand_card
                if not platform_nick:
                    cand_nick = sanitize_display_name(prof.get("platform_nickname"), 80)
                    if cand_nick:
                        platform_nick = cand_nick
                galiases = prof.get("group_aliases")
                if isinstance(galiases, dict) and isinstance(galiases.get(clean_gid), list):
                    for raw_a in galiases[clean_gid]:
                        cleaned_a = sanitize_display_name(raw_a, 80)
                        if cleaned_a and cleaned_a not in group_aliases:
                            group_aliases.append(cleaned_a)
                if not legacy_display:
                    cand_disp = sanitize_display_name(id_row["display_name"], 80)
                    if cand_disp:
                        legacy_display = cand_disp
                raw_row_aliases = json_loads(id_row["aliases"], [])
                if isinstance(raw_row_aliases, list):
                    for raw_a in raw_row_aliases:
                        cleaned_a = sanitize_display_name(raw_a, 80)
                        if cleaned_a and cleaned_a not in legacy_aliases:
                            legacy_aliases.append(cleaned_a)

            edge_name = edge_names.get(uid, "")
            # Prefer per-group card -> group relationship edge name -> platform nickname -> legacy display
            display_name = group_card or edge_name or platform_nick or legacy_display or uid
            safe_aliases: list[str] = []
            source_alias_pool = group_aliases if group_aliases else legacy_aliases
            for cand in [group_card, edge_name, platform_nick, *source_alias_pool]:
                cleaned = sanitize_display_name(cand, 80)
                if not cleaned or cleaned == display_name:
                    continue
                if cleaned.casefold() in private_scrub_values:
                    continue
                if cleaned not in safe_aliases:
                    safe_aliases.append(cleaned)
                if len(safe_aliases) >= 6:
                    break

            if clean_query:
                haystacks = [
                    uid.casefold(),
                    display_name.casefold(),
                    group_card.casefold(),
                    platform_nick.casefold(),
                    *(a.casefold() for a in safe_aliases),
                ]
                if not any(clean_query in h for h in haystacks if h):
                    continue

            items.append(
                {
                    "user_id": uid,
                    "display_name": display_name,
                    "group_card": group_card or edge_name,
                    "platform_nickname": platform_nick,
                    "aliases": safe_aliases,
                    "group_familiarity": familiarity,
                    "familiarity_band": band,
                    "familiarity_label": fam_label,
                    "recent_status": recent_status,
                    "group_memory_count": raw_count,
                    "recent_active_days_30d": tl_days_30d,
                    "recent_msg_count_30d": tl_msg_30d,
                    "first_seen_at": first_at,
                    "last_seen_at": last_seen_at,
                }
            )

        if sort_mode in {"recent", "recent_active"}:
            items.sort(
                key=lambda x: (
                    x["last_seen_at"],
                    x["recent_active_days_30d"],
                    x["group_familiarity"],
                    x["group_memory_count"],
                    x["user_id"],
                ),
                reverse=True,
            )
        elif sort_mode == "memories":
            items.sort(
                key=lambda x: (
                    x["group_memory_count"],
                    x["group_familiarity"],
                    x["last_seen_at"],
                    x["user_id"],
                ),
                reverse=True,
            )
        else:
            items.sort(
                key=lambda x: (
                    x["group_familiarity"],
                    x["recent_active_days_30d"],
                    x["group_memory_count"],
                    x["last_seen_at"],
                    x["user_id"],
                ),
                reverse=True,
            )

        total = len(items)
        page = items[page_offset : page_offset + page_limit]
        return {
            "group_id": clean_gid,
            "items": page,
            "total": total,
            "has_more": (page_offset + len(page)) < total,
        }

    async def get_group_person_memories(
        self,
        *,
        bot_id: str = "",
        group_id: str,
        user_id: str,
        platform: str = "",
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Fetch strictly group_public memories in ``group_id`` linked to ``user_id``."""
        return await self._run_sync(
            self._get_group_person_memories_sync,
            bot_id,
            group_id,
            user_id,
            platform,
            limit,
        )

    def _get_group_person_memories_sync(
        self,
        bot_id: str,
        group_id: str,
        user_id: str,
        platform: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        clean_gid = clean_text(group_id, 120)
        clean_uid = clean_text(user_id, 120)
        if not clean_gid or not clean_uid:
            return []
        clean_bot = clean_text(bot_id, 120)
        clean_plat = clean_text(platform, 40)
        cap = max(1, min(10, int(limit or 3)))
        where_parts = [
            "mpl.group_id = ?",
            "mpl.user_id = ?",
            self._MPL_HIGHEST_ROLE_EXISTS_SQL,
            "m.lifecycle != 'archived'",
            "COALESCE(m.validity_status, 'active') = 'active'",
            "COALESCE(m.visibility, '') = 'group_public'",
            "COALESCE(m.scope, '') != 'private'",
        ]
        params: list[Any] = [clean_gid, clean_uid]
        if clean_bot:
            where_parts.append("mpl.bot_id IN (?, '')")
            params.append(clean_bot)
            where_parts.append("COALESCE(m.owner_bot_id, '') IN (?, '', 'self')")
            params.append(clean_bot)
        match_platforms = self._person_weight_platform_match_values(clean_plat)
        if match_platforms:
            marks = ",".join("?" for _ in match_platforms)
            where_parts.append(f"mpl.platform IN ({marks})")
            params.extend(match_platforms)
        params.append(cap)
        sql = f"""
            SELECT m.id, m.memory_type, m.content, m.durability,
                   COALESCE(NULLIF(m.occurred_at, ''), m.created_at) AS occurred_at,
                   mpl.link_role
            FROM memory_person_links mpl
            JOIN memories m ON m.id = mpl.memory_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY
                CASE WHEN mpl.link_role = 'subject' THEN 2 WHEN mpl.link_role = 'fact_subject' THEN 1 ELSE 0 END DESC,
                CASE WHEN m.durability = 'pinned' THEN 2 WHEN m.durability = 'durable' THEN 1 ELSE 0 END DESC,
                occurred_at DESC
            LIMIT ?
        """
        with self._read_conn_sync() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": clean_text(r["id"], 120),
                "type": clean_text(r["memory_type"], 40),
                "content": clean_text(r["content"], 180),
                "date": clean_text(r["occurred_at"], 40)[:10],
            }
            for r in rows
            if clean_text(r["content"], 180)
        ]

    @staticmethod
    def _chunk_ids(values: list[str], size: int = 400) -> list[list[str]]:
        return [values[index : index + size] for index in range(0, len(values), size)]

    def _person_identity_rows_sync(
        self, conn: sqlite3.Connection, user_ids: list[str]
    ) -> dict[str, list[sqlite3.Row]]:
        identities: dict[str, list[sqlite3.Row]] = {}
        for chunk in self._chunk_ids(user_ids):
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                "SELECT platform, entity_id, display_name, aliases, profile FROM identities "
                f"WHERE entity_kind='user' AND entity_id IN ({placeholders}) "
                "ORDER BY updated_at DESC, platform",
                chunk,
            ):
                identities.setdefault(row["entity_id"], []).append(row)
        return identities

    @staticmethod
    def _person_panel_identity(rows: list[sqlite3.Row], platform: str) -> dict[str, Any]:
        if not rows:
            return {}
        named = next((row for row in rows if row["display_name"]), rows[0])
        scoped = None
        if platform:
            scoped = next((row for row in rows if row["platform"] == platform), None)
        identity = scoped if scoped is not None else named
        aliases = json_loads(identity["aliases"], [])
        if not aliases and not identity["display_name"]:
            aliases = json_loads(named["aliases"], [])
        if not isinstance(aliases, list):
            aliases = []
        profile = json_loads(identity["profile"], {})
        if not isinstance(profile, dict):
            profile = {}
        if scoped is None:
            # 合并卡从各平台取关系字段，优先用户填写的跨平台档案。空字符串是明确清空。
            candidates = []
            for row in rows:
                other = json_loads(row["profile"], {})
                if not isinstance(other, dict) or not any(
                    key in other for key in _PERSON_RELATION_FIELDS
                ):
                    continue
                priority = 0
                if other.get("relation_source") == RELATION_SOURCE_USER:
                    priority = 1 if row["platform"] else 2
                candidates.append((priority, other))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                relation: dict[str, Any] = {}
                for _, other in candidates:
                    for key in _PERSON_RELATION_FIELDS:
                        if key in other:
                            relation.setdefault(key, other[key])
                preferred = candidates[0][1]
                for key in ("relation_source", "relation_seen_at"):
                    profile.pop(key, None)
                    if key in preferred:
                        relation[key] = preferred[key]
                profile.update(relation)
        clean_display = sanitize_display_name(
            identity["display_name"] or named["display_name"], 80
        )
        if not clean_display:
            for row in rows:
                candidate = sanitize_display_name(row["display_name"], 80)
                if candidate:
                    clean_display = candidate
                    break
        clean_aliases = list(
            dict.fromkeys(
                cleaned
                for alias in aliases
                if (cleaned := sanitize_display_name(alias, 40))
            )
        )
        return {
            "platform": identity["platform"],
            "display_name": clean_display,
            "aliases": clean_aliases,
            "profile": profile,
        }

    async def set_person_panel_relation(
        self, *, user_id: str, platform: str, fields: dict[str, str]
    ) -> bool:
        """保存面板里明确提交的关系字段，保留同一身份行上的其他资料。"""
        return await self._run_sync(
            self._set_person_panel_relation_sync, user_id, platform, fields
        )

    def _set_person_panel_relation_sync(
        self, user_id: str, platform: str, fields: dict[str, str]
    ) -> bool:
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        changes = {key: fields[key] for key in _PERSON_RELATION_FIELDS if key in fields}
        if not user_id or not changes:
            return False
        with self._lock, self._transaction_sync():
            row = self._conn.execute(
                "SELECT id, profile FROM identities "
                "WHERE entity_kind='user' AND entity_id=? AND platform=?",
                (user_id, platform),
            ).fetchone()
            profile = json_loads(row["profile"], {}) if row is not None else {}
            if not isinstance(profile, dict):
                profile = {}
            if row is None and platform:
                # 导入来源可能只有分量行。首次编辑时带上详情原先显示的关系字段。
                rows = self._person_identity_rows_sync(self._conn, [user_id]).get(user_id, [])
                fallback = self._person_panel_identity(rows, "").get("profile", {})
                profile = {key: fallback[key] for key in _PERSON_RELATION_FIELDS if key in fallback}
            if profile.get("relation_source") == RELATION_SOURCE_USER and all(
                profile.get(key) == value for key, value in changes.items()
            ):
                return False
            now = utc_now()
            profile.update(changes, relation_source=RELATION_SOURCE_USER, relation_seen_at=now)
            if row is None:
                self._upsert_identity_row_locked(
                    platform, EntityRef(kind="user", id=user_id), [], profile, 0.9
                )
            else:
                self._conn.execute(
                    "UPDATE identities SET profile=?, updated_at=? WHERE id=?",
                    (json_dumps(profile), now, row["id"]),
                )
            return True

    def _person_memory_stats_sync(
        self, user_ids: list[str]
    ) -> dict[tuple[str, str], dict[str, Any]]:
        stats: dict[tuple[str, str], dict[str, Any]] = {}
        with self._read_conn_sync() as conn:
            for chunk in self._chunk_ids(user_ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT subject_id AS user_id,
                           COALESCE(owner_bot_id, '') AS bot_id,
                           COUNT(*) AS memory_count,
                           SUM(CASE WHEN COALESCE(durability, 'normal') = 'pinned'
                                    THEN 1 ELSE 0 END) AS imprint_count,
                           MAX(COALESCE(NULLIF(occurred_at, ''),
                                        NULLIF(created_at, ''), updated_at)) AS last_at
                    FROM memories
                    WHERE subject_kind='user' AND lifecycle!='archived'
                      AND COALESCE(validity_status, 'active') NOT IN
                          ('archived', 'deleted', 'superseded', 'quarantined')
                      AND subject_id IN ({placeholders})
                    GROUP BY subject_id, COALESCE(owner_bot_id, '')
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    item = dict(row)
                    stats[
                        (
                            clean_text(item.get("bot_id"), 120),
                            clean_text(item.get("user_id"), 120),
                        )
                    ] = item
        return stats

    def _person_top_memories_sync(
        self, user_id: str, bot_id: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        where = (
            "subject_kind='user' AND subject_id=? AND lifecycle!='archived' "
            "AND COALESCE(validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'quarantined')"
        )
        params: list[Any] = [user_id]
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        if filter_by_bot:
            if target_bot_id == "":
                where += " AND COALESCE(owner_bot_id, '')=''"
            else:
                where += (
                    " AND (COALESCE(owner_bot_id, '')=? OR COALESCE(owner_bot_id, '')='')"
                )
                params.append(target_bot_id)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT id, content, memory_type, importance, durability, metadata,
                       tags, scope, occurred_at, created_at
                FROM memories
                WHERE {where}
                ORDER BY CASE COALESCE(durability, 'normal')
                             WHEN 'pinned' THEN 3
                             WHEN 'durable' THEN 2
                             ELSE 1
                         END DESC,
                         importance DESC,
                         COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        return [dict(row) for row in rows]

    def _resolve_group_display_names_sync(
        self, conn: sqlite3.Connection, group_ids: list[str] | set[str]
    ) -> dict[str, str]:
        """批量解析群显示名称（走 identities 唯一索引，0 N+1 查询，自动清洗脏群名）。"""
        cleaned_ids = sorted({clean_text(gid, 120) for gid in (group_ids or []) if clean_text(gid, 120)})
        if not cleaned_ids:
            return {}
        names: dict[str, str] = {}
        for chunk in self._chunk_ids(cleaned_ids, 400):
            marks = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"""
                SELECT entity_id, display_name
                FROM identities
                WHERE entity_kind='group' AND entity_id IN ({marks})
                ORDER BY updated_at DESC
                """,
                chunk,
            ).fetchall():
                gid = clean_text(row["entity_id"], 120)
                if not gid or gid in names:
                    continue
                raw_name = clean_text(row["display_name"], 120)
                if not raw_name or is_bloated_group_name_dump(raw_name):
                    continue
                nice = clean_text(
                    clean_group_display_name(raw_name) or sanitize_group_name(raw_name),
                    48,
                )
                if nice:
                    names[gid] = nice
        return names

    def _person_top_memories_batch_sync(
        self,
        conn: sqlite3.Connection,
        user_ids: list[str],
        bot_id: str,
        limit: int = 3,
    ) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        if not user_ids:
            return grouped
        safe_limit = max(1, int(limit))
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        group_ids: set[str] = set()
        for chunk in self._chunk_ids(user_ids):
            placeholders = ",".join("?" for _ in chunk)
            where = (
                f"mpl.user_id IN ({placeholders}) "
                f"AND {self._MPL_HIGHEST_ROLE_EXISTS_SQL} "
                "AND m.lifecycle!='archived' "
                "AND COALESCE(m.validity_status, 'active') NOT IN "
                "('archived', 'deleted', 'superseded', 'quarantined')"
            )
            params: list[Any] = list(chunk)
            if filter_by_bot:
                if target_bot_id == "":
                    where += " AND mpl.bot_id=''"
                else:
                    where += " AND mpl.bot_id IN (?, '')"
                    params.append(target_bot_id)
            rows = conn.execute(
                f"""
                WITH ranked AS (
                    SELECT mpl.user_id,
                           m.id, m.content, m.memory_type, m.importance, m.durability,
                           m.metadata, m.tags, m.scope, m.group_id, m.occurred_at, m.created_at,
                           mpl.link_role, mpl.fact_excerpt, mpl.occurred_at AS link_occurred_at,
                           ROW_NUMBER() OVER (
                               PARTITION BY mpl.user_id
                               ORDER BY CASE mpl.link_role
                                            WHEN 'subject' THEN 3
                                            WHEN 'fact_subject' THEN 2
                                            ELSE 1
                                        END DESC,
                                        CASE COALESCE(m.durability, 'normal')
                                            WHEN 'pinned' THEN 3
                                            WHEN 'durable' THEN 2
                                            ELSE 1
                                        END DESC,
                                        m.importance DESC,
                                        mpl.occurred_at DESC
                           ) AS rn
                    FROM memory_person_links mpl
                    JOIN memories m ON m.id = mpl.memory_id
                    WHERE {where}
                )
                SELECT user_id, id, content, memory_type, importance, durability,
                       metadata, tags, scope, group_id, occurred_at, created_at,
                       link_role, fact_excerpt, link_occurred_at
                FROM ranked
                WHERE rn <= ?
                ORDER BY user_id, rn
                """,
                params + [safe_limit],
            ).fetchall()
            for row in rows:
                item = dict(row)
                uid = clean_text(item.pop("user_id", ""), 120)
                gid = clean_text(item.get("group_id"), 120)
                if gid:
                    group_ids.add(gid)
                if uid:
                    grouped.setdefault(uid, []).append(item)
        if group_ids:
            group_names = self._resolve_group_display_names_sync(conn, group_ids)
            for items in grouped.values():
                for item in items:
                    gid = clean_text(item.get("group_id"), 120)
                    item["group_name"] = group_names.get(gid, "") if gid else ""
        return grouped

    def _list_person_cards_sync(
        self, bot_id: str, query: str, limit: int, offset: int, sort: str
    ) -> dict[str, Any]:
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        needle = clean_text(query, 120).casefold()
        try:
            limit = max(1, min(120, int(limit)))
        except (TypeError, ValueError):
            limit = 24
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        sort = clean_text(sort, 20) or "weight"
        has_auto_zero = False
        with self._read_conn_sync() as conn:
            has_auto_zero = (
                conn.execute(
                    "SELECT 1 FROM person_weights "
                    "WHERE weight <= 0 AND correction = 0 "
                    "AND COALESCE(NULLIF(TRIM(source), ''), 'auto') = 'auto' "
                    "LIMIT 1"
                ).fetchone()
                is not None
            )
        if has_auto_zero:
            self._prune_ghost_person_weights_sync(bot_ids=None, dry_run=False)
        with self._read_conn_sync() as conn:
            # 始终按全量 person_weights 统计下拉选项，避免选中单个 bot 后其余选项消失导致无法切回。
            bots: dict[str, int] = {}
            for bot_row in conn.execute(
                "SELECT bot_id, COUNT(DISTINCT user_id) AS people "
                "FROM person_weights WHERE TRIM(user_id) != '' GROUP BY bot_id"
            ).fetchall():
                people_count = int(bot_row["people"] or 0)
                if people_count <= 0:
                    continue
                bots[clean_text(bot_row["bot_id"], 120)] = people_count
            bot_summary = [
                {"bot_id": key, "people": value}
                for key, value in sorted(bots.items(), key=lambda kv: (-kv[1], kv[0]))
            ]
            sql = (
                "SELECT bot_id, platform, user_id, weight, correction, band, source, "
                "updated_at FROM person_weights"
            )
            params: list[Any] = []
            if filter_by_bot:
                sql += " WHERE bot_id=?"
                params.append(target_bot_id)
            sql += " ORDER BY weight DESC, updated_at DESC LIMIT 4000"
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
            if not rows:
                return {"items": [], "total": 0, "bots": bot_summary, "state": "empty"}
            user_ids = sorted(
                {
                    clean_text(row.get("user_id"), 120)
                    for row in rows
                    if clean_text(row.get("user_id"), 120)
                }
            )
            identities = self._person_identity_rows_sync(conn, user_ids)
            stats: dict[tuple[str, str], dict[str, Any]] = {}
            stats_bot_clause = ""
            stats_bot_params: list[Any] = []
            if filter_by_bot:
                if target_bot_id == "":
                    stats_bot_clause = " AND mpl.bot_id=''"
                else:
                    stats_bot_clause = " AND mpl.bot_id IN (?, '')"
                    stats_bot_params = [target_bot_id]
            for chunk in self._chunk_ids(user_ids):
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"""
                    SELECT mpl.user_id,
                           mpl.bot_id,
                           COUNT(DISTINCT mpl.memory_id) AS memory_count,
                           COUNT(DISTINCT CASE WHEN mpl.link_role='subject'
                                               THEN mpl.memory_id END) AS direct_memory_count,
                           COUNT(DISTINCT CASE WHEN mpl.link_role!='subject'
                                               THEN mpl.memory_id END) AS group_memory_count,
                           COUNT(DISTINCT CASE WHEN mpl.link_role='subject'
                                                AND COALESCE(m.durability, 'normal') = 'pinned'
                                               THEN mpl.memory_id END) AS imprint_count,
                           MAX(mpl.occurred_at) AS last_at
                    FROM memory_person_links mpl
                    JOIN memories m ON m.id = mpl.memory_id
                    WHERE mpl.user_id IN ({placeholders})
                      {stats_bot_clause}
                      AND m.lifecycle!='archived'
                      AND COALESCE(m.validity_status, 'active') NOT IN
                          ('archived', 'deleted', 'superseded', 'quarantined')
                    GROUP BY mpl.user_id, mpl.bot_id
                    """,
                    [*chunk, *stats_bot_params],
                ).fetchall():
                    item = dict(row)
                    stats[
                        (
                            clean_text(item.get("bot_id"), 120),
                            clean_text(item.get("user_id"), 120),
                        )
                    ] = item
            # 卡片是按人给的，所以「记得多少件事」也要按人合计：同一份记忆按
            # (bot_id, platform) 各占一个桶，只取其中一个会少算，和卡片下面列出的
            # 最近记忆对不上。按 bot 筛选时仍只看这个 bot 的桶，和筛选语义一致。
            person_stats: dict[str, dict[str, Any]] = {}
            if not filter_by_bot:
                for (_, stat_user), item in stats.items():
                    acc = person_stats.setdefault(
                        stat_user,
                        {
                            "memory_count": 0,
                            "direct_memory_count": 0,
                            "group_memory_count": 0,
                            "imprint_count": 0,
                            "last_at": "",
                        },
                    )
                    acc["memory_count"] += int(item.get("memory_count") or 0)
                    acc["direct_memory_count"] += int(item.get("direct_memory_count") or 0)
                    acc["group_memory_count"] += int(item.get("group_memory_count") or 0)
                    acc["imprint_count"] += int(item.get("imprint_count") or 0)
                    stat_last = clean_text(item.get("last_at"), 40)
                    if stat_last > acc["last_at"]:
                        acc["last_at"] = stat_last
            groups: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                user_id = clean_text(row.get("user_id"), 120)
                if not user_id:
                    continue
                groups.setdefault(user_id, []).append(row)
            cards: list[dict[str, Any]] = []
            for user_id, group in groups.items():
                # 同一个人可能因为 bot / 平台不同被记成多行（空 bot_id、QQ、飞书、导入来源），
                # 面板按人只给一张卡：取分量最高的那行当主卡，其余只用来合并平台。
                row = max(group, key=lambda item: clamp_weight(item.get("weight")))
                row_bot = clean_text(row.get("bot_id"), 120)
                platforms: list[str] = []
                bot_ids: list[str] = []
                for item in group:
                    platform = clean_text(item.get("platform"), 40)
                    if platform and platform not in platforms:
                        platforms.append(platform)
                    item_bot = clean_text(item.get("bot_id"), 120)
                    if item_bot and item_bot not in bot_ids:
                        bot_ids.append(item_bot)
                # 与人物卡打开详情时的范围一致。
                identity_platform = (
                    platforms[0] if len(platforms) == 1 and len(bot_ids) <= 1 else ""
                )
                identity = self._person_panel_identity(
                    identities.get(user_id, []), identity_platform
                )
                profile = identity.get("profile", {})
                if filter_by_bot:
                    if target_bot_id == "":
                        stat = stats.get(("", user_id)) or {}
                    else:
                        stat = (
                            stats.get((row_bot, user_id))
                            or stats.get(("", user_id))
                            or {}
                        )
                else:
                    stat = person_stats.get(user_id) or {}
                display_name = clean_text(identity.get("display_name"), 80)
                address = clean_text(profile.get("relation_address"), 40)
                relation = clean_text(profile.get("relation_label"), 40)
                note = clean_text(profile.get("relation_note"), 80)
                weight = clamp_weight(row.get("weight"))
                band = clean_text(row.get("band"), 20) or band_of(weight)
                aliases = identity.get("aliases") or []
                haystack = " ".join(
                    value.casefold()
                    for value in (
                        display_name,
                        address,
                        relation,
                        note,
                        user_id,
                        " ".join(aliases),
                    )
                    if value
                )
                if needle and needle not in haystack:
                    continue
                memory_count = int(stat.get("memory_count") or 0)
                direct_memory_count = int(stat.get("direct_memory_count") or 0)
                group_memory_count = int(stat.get("group_memory_count") or 0)
                imprint_count = int(stat.get("imprint_count") or 0)
                last_at = clean_text(stat.get("last_at"), 40)
                days_since = self._days_since(last_at)
                cards.append(
                    {
                        "user_id": user_id,
                        "platform": platforms[0] if platforms else "",
                        "platforms": platforms,
                        "bot_id": row_bot,
                        "bot_ids": bot_ids,
                        "display_name": display_name or address or user_id,
                        "address": address,
                        "relation_label": relation,
                        "relation_note": note,
                        "aliases": aliases,
                        "weight": weight,
                        "band": band,
                        "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
                        "source": clean_text(row.get("source"), 20) or "auto",
                        "correction": int(row.get("correction") or 0),
                        "memory_count": memory_count,
                        "direct_memory_count": direct_memory_count,
                        "group_memory_count": group_memory_count,
                        "imprint_count": imprint_count,
                        "last_seen": last_at,
                        "days_since_last": round(days_since, 1) if days_since is not None else None,
                    }
                )
            if sort == "recent":
                cards.sort(key=lambda card: card.get("last_seen") or "", reverse=True)
            elif sort == "name":
                cards.sort(key=lambda card: (card.get("display_name") or "").casefold())
            elif sort == "memory":
                cards.sort(key=lambda card: card.get("memory_count") or 0, reverse=True)
            else:
                cards.sort(key=lambda card: card.get("weight") or 0, reverse=True)
            total = len(cards)
            page_items = cards[max(0, offset) :][:limit]
            # 批量一次拉取本页全部人物的 Top-3 记忆，彻底消除 24× N+1 查询往返。
            top_by_bot: dict[str, list[str]] = {}
            for card in page_items:
                if filter_by_bot:
                    scope_bot = (
                        self.EMPTY_BOT_ID_SENTINEL
                        if target_bot_id == ""
                        else card["bot_id"]
                    )
                else:
                    scope_bot = ""
                top_by_bot.setdefault(scope_bot, []).append(card["user_id"])
            top_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for scope_bot, uids in top_by_bot.items():
                batched = self._person_top_memories_batch_sync(conn, uids, scope_bot, 3)
                for uid, items in batched.items():
                    top_map[(scope_bot, uid)] = items
        for card in page_items:
            if filter_by_bot:
                scope_bot = (
                    self.EMPTY_BOT_ID_SENTINEL
                    if target_bot_id == ""
                    else card["bot_id"]
                )
            else:
                scope_bot = ""
            top_rows = top_map.get((scope_bot, card["user_id"]), ())
            card["top"] = [
                {
                    "id": clean_text(item.get("id"), 120),
                    "content": clean_text(
                        item.get("fact_excerpt")
                        if clean_text(item.get("link_role"), 24) == "fact_subject"
                        and clean_text(item.get("fact_excerpt"), 280)
                        else item.get("content"),
                        400,
                    ),
                    "fact_excerpt": clean_text(item.get("fact_excerpt"), 280),
                    "link_role": clean_text(item.get("link_role"), 24) or "subject",
                    "scope": clean_text(item.get("scope"), 20),
                    "group_id": clean_text(item.get("group_id"), 120),
                    "group_name": clean_text(item.get("group_name"), 80),
                    "memory_type": clean_text(item.get("memory_type"), 40),
                    "occurred_at": clean_text(
                        item.get("link_occurred_at") or item.get("occurred_at") or item.get("created_at"), 40
                    ),
                    "tier": tier_of(item),
                }
                for item in top_rows
            ]
        return {
            "items": page_items,
            "total": total,
            "bots": bot_summary,
            "state": "ok",
        }

    async def merge_legacy_person_bots(
        self,
        *,
        target_bot_id: str,
        source_bot_ids: list[str] | tuple[str, ...] = ("", "self"),
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """将历史空 bot_id 或旧版 self 来源的人物分量与记忆安全合并到目标机器人。"""
        return await self._run_sync(
            self._merge_legacy_person_bots_sync,
            target_bot_id,
            tuple(source_bot_ids),
            bool(dry_run),
        )

    def _merge_legacy_person_bots_sync(
        self,
        target_bot_id: str,
        source_bot_ids: tuple[str, ...],
        dry_run: bool,
    ) -> dict[str, Any]:
        target_bot = clean_text(target_bot_id, 120)
        if not target_bot or target_bot in self.LEGACY_BOT_IDS or target_bot in {
            self.ALL_BOTS_SENTINEL,
            self.EMPTY_BOT_ID_SENTINEL,
        }:
            raise ValueError("target_bot_id 必须是有效的真实机器人 ID")
        normalized_sources: list[str] = []
        for raw in source_bot_ids:
            cleaned = clean_text(raw, 120)
            if cleaned == self.EMPTY_BOT_ID_SENTINEL:
                cleaned = ""
            if cleaned not in self.LEGACY_BOT_IDS:
                raise ValueError("仅允许合并历史空来源('')或旧版默认来源('self')")
            if cleaned not in normalized_sources:
                normalized_sources.append(cleaned)
        if not normalized_sources:
            raise ValueError("source_bot_ids 不能为空")

        placeholders = ",".join("?" for _ in normalized_sources)
        now = utc_now()
        with self._lock, self._transaction_sync():
            legacy_rows = [
                dict(row)
                for row in self._conn.execute(
                    f"SELECT bot_id, platform, user_id, weight, base, correction, band, source "
                    f"FROM person_weights WHERE bot_id IN ({placeholders})",
                    normalized_sources,
                ).fetchall()
            ]
            existing_target_rows = {
                (clean_text(row["platform"], 40), clean_text(row["user_id"], 120)): dict(row)
                for row in self._conn.execute(
                    "SELECT platform, user_id, weight, base, correction, band, source "
                    "FROM person_weights WHERE bot_id=?",
                    (target_bot,),
                ).fetchall()
            }
            affected_memories = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM memories "
                    f"WHERE subject_kind='user' AND COALESCE(owner_bot_id, '') IN ({placeholders})",
                    normalized_sources,
                ).fetchone()[0]
                or 0
            )
            affected_people = len(
                {
                    clean_text(row.get("user_id"), 120)
                    for row in legacy_rows
                    if clean_text(row.get("user_id"), 120)
                }
            )
            ghost_rows = self._ghost_person_weight_rows_sync(self._conn, legacy_rows)
            ghost_keys = {
                (
                    clean_text(row.get("bot_id"), 120),
                    clean_text(row.get("platform"), 40),
                    clean_text(row.get("user_id"), 120),
                )
                for row in ghost_rows
            }
            pruned_ghost_rows = len(ghost_rows)
            will_merge_existing = 0
            will_move_new = 0
            seen_new_keys: set[tuple[str, str]] = set()
            for row in legacy_rows:
                full_key = (
                    clean_text(row.get("bot_id"), 120),
                    clean_text(row.get("platform"), 40),
                    clean_text(row.get("user_id"), 120),
                )
                if full_key in ghost_keys:
                    continue
                key = (full_key[1], full_key[2])
                if key in existing_target_rows or key in seen_new_keys:
                    will_merge_existing += 1
                else:
                    seen_new_keys.add(key)
                    will_move_new += 1

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "target_bot_id": target_bot,
                    "source_bot_ids": normalized_sources,
                    "affected_weight_rows": len(legacy_rows),
                    "affected_people": affected_people,
                    "affected_memories": affected_memories,
                    "will_move_new": will_move_new,
                    "will_merge_existing": will_merge_existing,
                    "pruned_ghost_rows": pruned_ghost_rows,
                }

            moved_weight_rows = 0
            merged_weight_rows = 0
            deleted_ghost_rows = 0
            for row in legacy_rows:
                src_bot = clean_text(row.get("bot_id"), 120)
                platform = clean_text(row.get("platform"), 40)
                user_id = clean_text(row.get("user_id"), 120)
                if (src_bot, platform, user_id) in ghost_keys:
                    cur = self._conn.execute(
                        "DELETE FROM person_weights "
                        "WHERE bot_id=? AND platform=? AND user_id=? "
                        "AND weight <= 0 AND correction = 0 "
                        "AND COALESCE(NULLIF(TRIM(source), ''), 'auto') = 'auto'",
                        (src_bot, platform, user_id),
                    )
                    deleted_ghost_rows += int(cur.rowcount or 0)
                    continue
                key = (platform, user_id)
                existing = existing_target_rows.get(key)
                if existing is not None:
                    src_source = clean_text(row.get("source"), 20)
                    dst_source = clean_text(existing.get("source"), 20)
                    src_weight = clamp_weight(row.get("weight"))
                    dst_weight = clamp_weight(existing.get("weight"))
                    if (src_source == "user" and dst_source != "user") or (
                        dst_source != "user" and src_weight > dst_weight
                    ):
                        next_source = "user" if src_source == "user" else dst_source or "auto"
                        next_correction = int(row.get("correction") or 0)
                        next_band = band_of(src_weight)
                        self._conn.execute(
                            "UPDATE person_weights SET weight=?, correction=?, band=?, source=?, updated_at=? "
                            "WHERE bot_id=? AND platform=? AND user_id=?",
                            (
                                src_weight,
                                next_correction,
                                next_band,
                                next_source,
                                now,
                                target_bot,
                                platform,
                                user_id,
                            ),
                        )
                        existing["weight"] = src_weight
                        existing["correction"] = next_correction
                        existing["band"] = next_band
                        existing["source"] = next_source
                    self._conn.execute(
                        "DELETE FROM person_weights WHERE bot_id=? AND platform=? AND user_id=?",
                        (src_bot, platform, user_id),
                    )
                    merged_weight_rows += 1
                else:
                    self._conn.execute(
                        "UPDATE person_weights SET bot_id=?, updated_at=? "
                        "WHERE bot_id=? AND platform=? AND user_id=?",
                        (target_bot, now, src_bot, platform, user_id),
                    )
                    existing_target_rows[key] = dict(row)
                    moved_weight_rows += 1

            cur = self._conn.execute(
                "UPDATE memories SET owner_bot_id=?, updated_at=? "
                f"WHERE subject_kind='user' AND COALESCE(owner_bot_id, '') IN ({placeholders})",
                [target_bot, now, *normalized_sources],
            )
            updated_memories = int(cur.rowcount or 0)
            updated_person_links = 0
            if self._table_exists_sync("memory_person_links"):
                cur_links = self._conn.execute(
                    "UPDATE memory_person_links SET bot_id=?, updated_at=? "
                    f"WHERE COALESCE(bot_id, '') IN ({placeholders})",
                    [target_bot, now, *normalized_sources],
                )
                updated_person_links = int(cur_links.rowcount or 0)
            if self._table_exists_sync("memory_person_link_suppressions"):
                self._conn.execute(
                    "INSERT OR IGNORE INTO memory_person_link_suppressions"
                    "(memory_id, user_id, bot_id, reason, created_at) "
                    "SELECT memory_id, user_id, ?, reason, created_at "
                    "FROM memory_person_link_suppressions "
                    f"WHERE COALESCE(bot_id, '') IN ({placeholders})",
                    [target_bot, *normalized_sources],
                )
                self._conn.execute(
                    "DELETE FROM memory_person_link_suppressions "
                    f"WHERE COALESCE(bot_id, '') IN ({placeholders})",
                    normalized_sources,
                )

        self.invalidate_registered_caches(reason="merge_legacy_person_bots")
        return {
            "ok": True,
            "dry_run": False,
            "target_bot_id": target_bot,
            "source_bot_ids": normalized_sources,
            "affected_people": affected_people,
            "moved_weight_rows": moved_weight_rows,
            "merged_weight_rows": merged_weight_rows,
            "pruned_ghost_rows": deleted_ghost_rows,
            "updated_memories": updated_memories,
            "updated_person_links": updated_person_links,
        }

    async def person_panel_detail(
        self,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        limit: int = 80,
    ) -> dict[str, Any]:
        """面板里点开一个人：身份档案 + 分量 + 记得的事。"""
        return await self._run_sync(
            self._person_panel_detail_sync, user_id, platform, bot_id, limit
        )

    def _person_panel_detail_sync(
        self, user_id: str, platform: str, bot_id: str, limit: int
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        try:
            limit = max(1, min(400, int(limit)))
        except (TypeError, ValueError):
            limit = 80
        if not user_id:
            return {"user_id": "", "state": "empty", "memories": []}
        with self._lock:
            identity_rows = self._person_identity_rows_sync(self._conn, [user_id])
            identity = self._person_panel_identity(identity_rows.get(user_id, []), platform)
            weight_sql = "SELECT * FROM person_weights WHERE user_id=?"
            weight_params: list[Any] = [user_id]
            if filter_by_bot:
                weight_sql += " AND bot_id=?"
                weight_params.append(target_bot_id)
            elif platform:
                weight_sql += " AND platform=?"
                weight_params.append(platform)
            weight_sql += " ORDER BY weight DESC LIMIT 1"
            weight_row = self._conn.execute(weight_sql, weight_params).fetchone()
            if weight_row is None and (filter_by_bot or platform):
                # 这个人是在别的 bot / 平台下被记过的：详情仍然要给出分量，
                # 否则合并卡点开会显示成 0。
                weight_row = self._conn.execute(
                    "SELECT * FROM person_weights WHERE user_id=?"
                    " ORDER BY weight DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
        weight_item = (
            self._person_weight_to_dict(dict(weight_row))
            if weight_row is not None
            else {}
        )
        where = (
            "mpl.user_id=? "
            f"AND {self._MPL_HIGHEST_ROLE_EXISTS_SQL} "
            "AND m.lifecycle!='archived' "
            "AND COALESCE(m.validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'quarantined')"
        )
        params: list[Any] = [user_id]
        if filter_by_bot:
            where += " AND mpl.bot_id=?"
            params.append(target_bot_id)
        elif platform:
            where += " AND mpl.platform=?"
            params.append(platform)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT m.id, m.content, m.memory_type, m.subject_name, m.scope, m.group_id,
                       m.visibility, m.durability, m.validity_status, m.importance,
                       m.metadata, m.tags, m.occurred_at, m.created_at,
                       m.owner_bot_id, m.source_plugin,
                       mpl.link_role, mpl.fact_excerpt, mpl.occurred_at AS link_occurred_at
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE {where}
                ORDER BY mpl.occurred_at DESC
                LIMIT ?
                """,
                params + [limit],
            ).fetchall()
            stat_rows = self._conn.execute(
                f"""
                SELECT m.memory_type, mpl.link_role, COUNT(*) AS n
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE {where}
                GROUP BY m.memory_type, mpl.link_role
                """,
                params,
            ).fetchall()
            group_ids = {
                clean_text(row["group_id"], 120)
                for row in rows
                if clean_text(row["group_id"], 120)
            }
            group_names = (
                self._resolve_group_display_names_sync(self._conn, group_ids)
                if group_ids
                else {}
            )
        total = 0
        type_counts: dict[str, int] = {}
        link_role_counts: dict[str, int] = {"subject": 0, "fact_subject": 0, "participant": 0}
        for s_row in stat_rows:
            cnt = int(s_row["n"] or 0)
            total += cnt
            mtype = clean_text(s_row["memory_type"], 40) or "unknown"
            type_counts[mtype] = type_counts.get(mtype, 0) + cnt
            role = clean_text(s_row["link_role"], 24)
            if role in link_role_counts:
                link_role_counts[role] += cnt
        direct_count = link_role_counts["subject"]
        group_count = link_role_counts["fact_subject"] + link_role_counts["participant"]
        memories: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            link_role = clean_text(item.get("link_role"), 24) or "subject"
            scope = clean_text(item.get("scope"), 20)
            gid = clean_text(item.get("group_id"), 120)
            memories.append(
                {
                    "id": clean_text(item.get("id"), 120),
                    "content": clean_text(item.get("content"), 2000),
                    "memory_type": clean_text(item.get("memory_type"), 40),
                    "tier": tier_of(item),
                    "durability": clean_text(item.get("durability"), 20),
                    "validity_status": clean_text(item.get("validity_status"), 20),
                    "visibility": clean_text(item.get("visibility"), 20),
                    "scope": scope,
                    "group_id": gid,
                    "group_name": group_names.get(gid, "") if gid else "",
                    "link_role": link_role,
                    "fact_excerpt": clean_text(item.get("fact_excerpt"), 280),
                    "is_shared_group": bool(link_role != "subject" and scope == "group"),
                    "importance": item.get("importance") or 0,
                    "occurred_at": clean_text(
                        item.get("link_occurred_at") or item.get("occurred_at") or item.get("created_at"), 40
                    ),
                    "source_plugin": clean_text(item.get("source_plugin"), 60),
                }
            )
        return {
            "user_id": user_id,
            "platform": clean_text(identity.get("platform"), 40) or platform,
            "bot_id": self.EMPTY_BOT_ID_SENTINEL
            if (filter_by_bot and target_bot_id == "")
            else target_bot_id,
            "display_name": identity.get("display_name") or user_id,
            "aliases": identity.get("aliases", []),
            "profile": identity.get("profile", {}),
            "weight": weight_item,
            "total": int(total or 0),
            "direct_count": direct_count,
            "group_count": group_count,
            "link_role_counts": link_role_counts,
            "state": "ok" if (total or weight_item) else "empty",
            "type_counts": type_counts,
            "memories": memories,
        }

    @classmethod
    def _clean_resolved_identity_name(cls, value: Any, *, entity_id: str) -> str:
        candidate = sanitize_display_name(value, 80)
        if not candidate or candidate == entity_id:
            return ""
        if candidate.casefold() in cls._INVALID_IDENTITY_SPEAKER_NAMES:
            return ""
        return candidate

    async def resolve_identity_relation_address(
        self,
        entity_id: str,
        *,
        platform: str = "",
    ) -> str:
        """Resolve user-confirmed or absorbed ``relation_address`` from ``identities.profile``."""
        eid = clean_text(entity_id, 120)
        plat = clean_text(platform, 80)
        if not eid:
            return ""

        def read() -> str:
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT platform, profile, confidence, updated_at
                    FROM identities
                    WHERE entity_kind='user' AND entity_id=?
                    ORDER BY updated_at DESC
                    LIMIT 16
                    """,
                    (eid,),
                ).fetchall()
            candidates: list[tuple[int, int, str, str, bool]] = []
            for row in rows:
                row_plat = clean_text(row["platform"], 80)
                if plat and row_plat and row_plat.casefold() != plat.casefold():
                    continue
                profile = json_loads(row["profile"], {})
                if not isinstance(profile, dict) or "relation_address" not in profile:
                    continue
                is_user = (
                    clean_text(profile.get("relation_source"), 40) == RELATION_SOURCE_USER
                )
                is_exact_plat = bool(plat and row_plat.casefold() == plat.casefold()) or (
                    not plat and not row_plat
                )
                raw_addr = clean_text(profile.get("relation_address"), 80)
                updated_at = clean_text(row["updated_at"], 40)
                candidates.append(
                    (
                        1 if is_user else 0,
                        1 if is_exact_plat else 0,
                        updated_at,
                        raw_addr,
                        is_user,
                    )
                )
            if not candidates:
                return ""
            candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            # If the highest-priority user-authored profile explicitly cleared
            # relation_address to "", respect the clear instead of falling back
            # to a stale lower-priority absorbed entry.
            top_raw, top_is_user = candidates[0][3], candidates[0][4]
            if top_is_user and not top_raw:
                return ""
            for _, _, _, raw_addr, _ in candidates:
                cleaned = self._clean_resolved_identity_name(raw_addr, entity_id=eid)
                if cleaned:
                    return cleaned
            return ""

        return await self._run_sync(read)

    async def resolve_identity_display_name(
        self,
        entity_kind: str,
        entity_id: str,
        *,
        platform: str = "",
    ) -> str:
        """Resolve an unambiguous, non-placeholder display name from ``identities``."""
        kind = clean_text(entity_kind, 40).lower()
        eid = clean_text(entity_id, 120)
        plat = clean_text(platform, 80)
        if not kind or not eid:
            return ""

        def read() -> str:
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT display_name, platform, confidence, updated_at
                    FROM identities
                    WHERE entity_kind=? AND entity_id=? AND trim(display_name)!=''
                    ORDER BY (CASE WHEN ? != '' AND lower(platform)=lower(?) THEN 1 ELSE 0 END) DESC,
                             confidence DESC,
                             updated_at DESC
                    LIMIT 8
                    """,
                    (kind, eid, plat, plat),
                ).fetchall()
                for row in rows:
                    candidate = self._clean_resolved_identity_name(
                        row["display_name"], entity_id=eid
                    )
                    if candidate:
                        return candidate
                return ""

        return await self._run_sync(read)

    async def repair_synthetic_proactive_unknown_records(
        self,
        *,
        action: str = "preview",
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        """Preview, apply, or revert lossless repair of synthetic proactive/unknown memories."""
        from ..proactive_identity_repair import plan_or_apply_repair_sync, revert_repair_sync

        mode = clean_text(action, 32).lower()
        if not mode:
            mode = "preview" if (dry_run is True or dry_run is None) else "apply"
        elif dry_run is not None and mode != "revert":
            mode = "preview" if dry_run else "apply"

        if mode == "preview":
            return await self._run_sync(plan_or_apply_repair_sync, self, dry_run=True)
        if mode == "apply":
            return await self._run_sync(
                plan_or_apply_repair_sync, self, dry_run=False, mark_completed=True
            )
        if mode == "revert":
            return await self._run_sync(revert_repair_sync, self)
        raise ValueError("action must be preview, apply, or revert")

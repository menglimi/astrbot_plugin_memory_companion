"""Timeline event ingestion, display backfill, recent/cross-window/authorized timeline reads, source paging, and resummarize."""
from __future__ import annotations
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any
from ..astrbot_compat import logger
from ..identity import is_bloated_group_name_dump, is_synthetic_bot_id, sanitize_group_name
from ..memory_revision import MemoryRevisionError, memory_ref
from ..models import (
    MemoryRecord,
    clean_text,
    json_dumps,
    json_loads,
    new_id,
    stable_fingerprint,
    utc_now,
)
from ..scope_envelope import extract_record_persona_id
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value

from .common import (
    SQLITE_IN_CHUNK_SIZE,
    _chunk_sequence,
    _keyset_seek_predicate,
    _timeline_time_sql,
    decode_time_keyset_cursor,
)


def _timeline_order_key(row: dict[str, Any]) -> tuple[float, str, str]:
    for value in (row.get("occurred_at"), row.get("created_at")):
        text = clean_text(value, 80)
        if not text:
            continue
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            timestamp = moment.astimezone(timezone.utc).timestamp()
            return timestamp, clean_text(row.get("created_at"), 80), clean_text(row.get("id"), 160)
        except (TypeError, ValueError, OverflowError):
            continue
    return 0.0, clean_text(row.get("created_at"), 80), clean_text(row.get("id"), 160)


class StoreTimelineMixin:
    """Timeline event ingestion, display backfill, recent/cross-window/authorized timeline reads, source paging, and resummarize."""

    async def add_timeline_event(
        self,
        *,
        event_type: str,
        session_id: str,
        scope: str,
        subject_id: str,
        object_id: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        occurred_at: str = "",
        summarized_at: str = "",
    ) -> str:
        return await self._run_sync(
            self._add_timeline_event_sync,
            event_type,
            session_id,
            scope,
            subject_id,
            object_id,
            content,
            metadata or {},
            occurred_at,
            summarized_at,
        )

    @staticmethod
    def _sanitize_timeline_metadata_dict(metadata: Any) -> dict[str, Any]:
        """Sanitize bloated Group object dumps in timeline metadata without touching ownership fields."""
        if not isinstance(metadata, dict):
            return {}
        cleaned = dict(metadata)
        for key in ("source_group_name", "group_name"):
            if key not in cleaned:
                continue
            val = cleaned.get(key)
            if isinstance(val, str):
                if is_bloated_group_name_dump(val):
                    fixed = sanitize_group_name(val)
                    if fixed:
                        cleaned[key] = fixed
                    else:
                        cleaned.pop(key, None)
            elif val is not None and not isinstance(val, (int, float, bool)):
                fixed = sanitize_group_name(val)
                if fixed:
                    cleaned[key] = fixed
                else:
                    cleaned.pop(key, None)
        return cleaned

    def _backfill_timeline_display_metadata_in_tx(
        self,
        row_id: str,
        raw_existing_meta: Any,
        incoming_metadata: dict[str, Any],
    ) -> bool:
        """Fill missing display metadata on a deduplicated timeline row without touching capture fields."""
        if not row_id or not isinstance(incoming_metadata, dict):
            return False
        incoming_clean = self._sanitize_timeline_metadata_dict(incoming_metadata)
        existing_meta = (
            dict(raw_existing_meta)
            if isinstance(raw_existing_meta, dict)
            else json_loads(raw_existing_meta, {})
        )
        if not isinstance(existing_meta, dict):
            existing_meta = {}
        changed = False
        for key in self._TIMELINE_DISPLAY_BACKFILL_KEYS:
            incoming_val = incoming_clean.get(key)
            if incoming_val in ("", None, [], {}):
                continue
            if existing_meta.get(key) in ("", None, [], {}):
                existing_meta[key] = incoming_val
                changed = True
        if not changed:
            return False
        self._conn.execute(
            "UPDATE timeline SET metadata=? WHERE id=?",
            (json_dumps(redact_sensitive_value(existing_meta)), row_id),
        )
        return True

    async def backfill_timeline_display_metadata(
        self,
        row_id: str,
        incoming_metadata: dict[str, Any],
    ) -> bool:
        return await self._run_sync(
            self._backfill_timeline_display_metadata_sync,
            clean_text(row_id, 160),
            incoming_metadata or {},
        )

    def _backfill_timeline_display_metadata_sync(
        self,
        row_id: str,
        incoming_metadata: dict[str, Any],
    ) -> bool:
        if not row_id or not isinstance(incoming_metadata, dict):
            return False
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT metadata FROM timeline WHERE id=?",
                    (row_id,),
                ).fetchone()
                if not row:
                    return False
                return self._backfill_timeline_display_metadata_in_tx(
                    row_id, row["metadata"], incoming_metadata,
                )

    def _add_timeline_event_sync(
        self,
        event_type: str,
        session_id: str,
        scope: str,
        subject_id: str,
        object_id: str,
        content: str,
        metadata: dict[str, Any],
        occurred_at: str,
        summarized_at: str = "",
    ) -> str:
        now = utc_now()
        content = redact_sensitive_text(clean_text(content, 4000))
        metadata = redact_sensitive_value(self._sanitize_timeline_metadata_dict(metadata))
        # 归属从 metadata 推导：service 写事件时统一塞了 owner_bot_id，
        # 这里落成独立列，供查询按 bot 过滤（缺省 '' 表示旧数据/公共）。
        owner_bot_id = clean_text(metadata.get("owner_bot_id"), 120)
        llm_checkpoint_id = clean_text(metadata.get("llm_checkpoint_id"), 160)
        if llm_checkpoint_id:
            metadata = dict(metadata)
            metadata["llm_checkpoint_id"] = llm_checkpoint_id
        row_id = new_id("tl")
        event_type = clean_text(event_type, 80)
        session_id = clean_text(session_id, 200)
        subject_id = clean_text(subject_id, 120)
        object_id_clean = clean_text(object_id, 120)
        message_id = clean_text(metadata.get("message_id"), 120)
        platform_key = clean_text(metadata.get("platform"), 80).lower()
        persona_key = clean_text(metadata.get("persona_id"), 96)
        dedupe_key = (
            stable_fingerprint("timeline", event_type, platform_key, session_id, subject_id, message_id)
            if message_id
            else ""
        )
        with self._lock:
            with self._transaction_sync():
                from ..message_sources import suppressed
                if suppressed(self._conn, source_id=row_id, event_type=event_type, scope=clean_text(scope, 40),
                              session_id=session_id, subject_id=subject_id, object_id=object_id_clean,
                              message_id=message_id, metadata=metadata):
                    return ""
                if message_id:
                    match_clauses = [
                        "event_type=?",
                        "session_id=?",
                        "subject_id=?",
                        "message_id=?",
                        "COALESCE(checkpoint_discarded_at,'')=''",
                    ]
                    match_params: list[Any] = [event_type, session_id, subject_id, message_id]
                    if object_id_clean:
                        match_clauses.append("object_id=?")
                        match_params.append(object_id_clean)
                    if owner_bot_id:
                        match_clauses.append("(bot_id='' OR bot_id=?)")
                        match_params.append(owner_bot_id)
                    if platform_key:
                        match_clauses.append(
                            "LOWER(COALESCE(CASE WHEN json_valid(metadata) "
                            "THEN json_extract(metadata, '$.platform') ELSE '' END, '')) IN ('', ?)"
                        )
                        match_params.append(platform_key)
                    if persona_key and persona_key != "legacy":
                        match_clauses.append(
                            "COALESCE(CASE WHEN json_valid(metadata) "
                            "THEN json_extract(metadata, '$.persona_id') ELSE '' END, '') IN ('', 'legacy', ?)"
                        )
                        match_params.append(persona_key)
                    existing_msg = self._conn.execute(
                        f"SELECT id, metadata, llm_checkpoint_id FROM timeline WHERE {' AND '.join(match_clauses)} LIMIT 1",
                        match_params,
                    ).fetchone()
                    if existing_msg:
                        existing_id = clean_text(existing_msg["id"], 120)
                        self._backfill_timeline_display_metadata_in_tx(
                            existing_id, existing_msg["metadata"], metadata,
                        )
                        if llm_checkpoint_id and not clean_text(existing_msg["llm_checkpoint_id"], 160):
                            self._attach_timeline_checkpoint_in_tx(
                                existing_id, llm_checkpoint_id, restore_active=False,
                            )
                        return existing_id
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO timeline(
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, metadata, message_id, dedupe_key,
                        occurred_at, created_at, summarized_at,
                        retention_class, import_batch_id, source_sequence, bot_id,
                        llm_checkpoint_id
                    )
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        row_id,
                        event_type,
                        session_id,
                        clean_text(scope, 40),
                        subject_id,
                        clean_text(object_id, 120),
                        clean_text(content, 4000),
                        json_dumps(metadata),
                        message_id,
                        dedupe_key,
                        occurred_at or now,
                        now,
                        clean_text(summarized_at, 160),
                        clean_text(metadata.get("retention_class"), 40) or "normal",
                        clean_text(metadata.get("import_batch_id"), 120),
                        max(0, int(metadata.get("source_sequence") or 0)),
                        owner_bot_id,
                        llm_checkpoint_id,
                    ),
                )
                if cur.rowcount == 0 and dedupe_key:
                    existing = self._conn.execute(
                        "SELECT id FROM timeline WHERE dedupe_key=?",
                        (dedupe_key,),
                    ).fetchone()
                    if existing:
                        return clean_text(existing["id"], 120)
                # A governance tombstone can suppress an insert. Never return
                # the uncommitted random ID as a successful capture receipt.
                if cur.rowcount == 0:
                    return ""
        return row_id

    async def recent_timeline(
        self,
        limit: int = 10,
        scope: str = "",
        session_id: str = "",
        entity_id: str = "",
        *,
        offset: int = 0,
        bot_id: str = "",
        cursor: tuple[str, str, str] | str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._recent_timeline_sync,
            limit,
            scope,
            session_id,
            entity_id,
            offset,
            bot_id,
            cursor,
        )

    def _recent_timeline_sync(
        self,
        limit: int,
        scope: str,
        session_id: str,
        entity_id: str,
        offset: int,
        bot_id: str = "",
        cursor: tuple[str, str, str] | str | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        parsed_cursor = decode_time_keyset_cursor(cursor) if cursor is not None else None
        safe_offset = 0 if parsed_cursor is not None else max(0, int(offset))
        owner_bot = clean_text(bot_id, 120)
        conn, lock = self._timeline_read_connection()
        if scope and session_id and entity_id:
            return self._recent_timeline_entity_split_sync(
                safe_limit,
                scope,
                session_id,
                entity_id,
                safe_offset,
                conn,
                lock,
                owner_bot,
                parsed_cursor,
            )
        params: list[Any] = []
        where = "COALESCE(checkpoint_discarded_at,'')=''"
        if scope:
            where += " AND scope=?"
            params.append(scope)
        if session_id:
            where += " AND session_id=?"
            params.append(session_id)
        if entity_id:
            where += " AND (subject_id=? OR object_id=?)"
            params.extend([entity_id, entity_id])
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", owner_bot, allow_all_when_empty=True
        )
        if bot_clause:
            # 有 bot_id 的行只归该 bot；'' 的历史行按公共数据继续可读。
            where += bot_clause
            params.extend(bot_params)
        event_time_sql = _timeline_time_sql()
        with lock:
            cursor_clause, cursor_params = _keyset_seek_predicate(conn, event_time_sql, parsed_cursor)
            rows = conn.execute(
                f"""
                SELECT * FROM timeline
                WHERE {where}{cursor_clause}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params + cursor_params + [safe_limit, safe_offset],
            ).fetchall()
        return [dict(row) for row in rows]

    def _recent_timeline_entity_split_sync(
        self,
        limit: int,
        scope: str,
        session_id: str,
        entity_id: str,
        offset: int,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        bot_id: str = "",
        cursor: tuple[str, str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read the subject/object branches through dedicated indexes and merge.

        ``(subject_id=? OR object_id=?)`` forces a scan plus temp B-tree on
        large sessions. Two index-driven branch reads keep the same rows and
        ordering: any row in the merged top-(offset+limit) must be in its own
        branch's top-(offset+limit), so bounded branch reads are exact.
        """
        branch_size = limit + offset
        merged: dict[str, dict[str, Any]] = {}
        event_time_sql = _timeline_time_sql()
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", bot_id, allow_all_when_empty=True
        )
        with lock:
            cursor_clause, cursor_params = _keyset_seek_predicate(conn, event_time_sql, cursor)
            for column in ("subject_id", "object_id"):
                rows = conn.execute(
                    f"""
                    SELECT * FROM timeline
                    WHERE scope=? AND session_id=? AND {column}=? AND COALESCE(checkpoint_discarded_at,'')=''{bot_clause}{cursor_clause}
                    ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (scope, session_id, entity_id, *bot_params, *cursor_params, branch_size),
                ).fetchall()
                for row in rows:
                    merged.setdefault(str(row["id"]), dict(row))
        ordered = sorted(
            merged.values(),
            key=_timeline_order_key,
            reverse=True,
        )
        return ordered[offset : offset + limit]

    async def recent_cross_window_timeline(
        self,
        *,
        source_scope: str,
        current_session_id: str,
        since_at: str,
        limit: int = 48,
        bot_id: str = "",
        subject_id: str = "",
        include_bot_responses: bool = True,
        excluded_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._recent_cross_window_timeline_sync,
            source_scope,
            current_session_id,
            since_at,
            limit,
            bot_id,
            subject_id,
            include_bot_responses,
            excluded_group_ids,
        )

    def _recent_cross_window_timeline_sync(
        self,
        source_scope: str,
        current_session_id: str,
        since_at: str,
        limit: int,
        bot_id: str = "",
        subject_id: str = "",
        include_bot_responses: bool = True,
        excluded_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        scope = clean_text(source_scope, 40)
        session_id = clean_text(current_session_id, 200)
        cutoff = clean_text(since_at, 80)
        owner_bot = clean_text(bot_id, 120)
        target_subject = clean_text(subject_id, 120)
        if scope not in {"private", "group"} or not session_id or not cutoff:
            return []
        event_time_sql = _timeline_time_sql()
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", owner_bot, allow_all_when_empty=True
        )
        params: list[Any] = [scope, session_id, cutoff]
        if not include_bot_responses:
            event_filter = "AND event_type = 'user_message'"
            if target_subject:
                event_filter += " AND subject_id = ?"
                params.append(target_subject)
        elif target_subject:
            participant_expr = (
                "COALESCE(CASE WHEN json_valid(metadata) "
                "THEN json_extract(metadata, '$.participant_user_id') ELSE '' END, '')"
            )
            if owner_bot:
                event_filter = (
                    "AND ("
                    "(event_type = 'user_message' AND subject_id = ?) "
                    "OR (event_type = 'bot_response' AND subject_id IN (?, 'self') "
                    f"AND (object_id = ? OR {participant_expr} = ?))"
                    ")"
                )
                params.extend([target_subject, owner_bot, target_subject, target_subject])
            else:
                event_filter = (
                    "AND ("
                    "(event_type = 'user_message' AND subject_id = ?) "
                    f"OR (event_type = 'bot_response' AND (object_id = ? OR {participant_expr} = ?))"
                    ")"
                )
                params.extend([target_subject, target_subject, target_subject])
        else:
            event_filter = "AND event_type IN ('user_message', 'bot_response')"
        excluded_clause = ""
        if scope == "group" and excluded_group_ids:
            excluded = sorted({clean_text(g, 120) for g in excluded_group_ids if clean_text(g, 120)})
            if excluded:
                marks = ",".join("?" for _ in excluded)
                excluded_clause = f" AND object_id NOT IN ({marks})"
                params.extend(excluded)
        params.extend(bot_params)
        params.append(max(1, min(240, int(limit or 48))))
        conn, lock = self._timeline_read_connection()
        with lock:
            rows = conn.execute(
                f"""
                SELECT * FROM timeline
                WHERE scope=?
                  AND session_id!=?
                  AND COALESCE(checkpoint_discarded_at,'')=''
                  AND {event_time_sql} >= julianday(?)
                  {event_filter}{excluded_clause}{bot_clause}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    async def timeline_window(
        self,
        *,
        start_at: str,
        end_at: str,
        limit: int = 30,
        scope: str = "",
        session_id: str = "",
        entity_id: str = "",
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._timeline_window_sync,
            start_at,
            end_at,
            limit,
            scope,
            session_id,
            entity_id,
            bot_id,
        )

    def _timeline_window_sync(
        self,
        start_at: str,
        end_at: str,
        limit: int,
        scope: str,
        session_id: str,
        entity_id: str,
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        params: list[Any] = [clean_text(start_at, 80), clean_text(end_at, 80)]
        event_time_sql = _timeline_time_sql()
        where = (
            f"COALESCE(checkpoint_discarded_at,'')='' "
            f"AND {event_time_sql} >= julianday(?) AND {event_time_sql} < julianday(?)"
        )
        if scope:
            where += " AND scope=?"
            params.append(clean_text(scope, 40))
        if session_id:
            where += " AND session_id=?"
            params.append(clean_text(session_id, 200))
        if entity_id:
            where += " AND (subject_id=? OR object_id=?)"
            params.extend([clean_text(entity_id, 120), clean_text(entity_id, 120)])
        owner_bot = clean_text(bot_id, 120)
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", owner_bot, allow_all_when_empty=True
        )
        if bot_clause:
            where += bot_clause
            params.extend(bot_params)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def authorized_group_self_timeline_window(
        self,
        *,
        start_at: str,
        end_at: str,
        user_id: str,
        limit: int = 12,
        bot_id: str = "",
        platform: str = "",
        persona_id: str = "",
        allow_all_groups: bool = False,
        allowed_group_ids: tuple[str, ...] = (),
        denied_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._authorized_group_self_timeline_window_sync,
            start_at,
            end_at,
            user_id,
            limit,
            bot_id,
            platform,
            persona_id,
            allow_all_groups,
            allowed_group_ids,
            denied_group_ids,
        )

    def _authorized_group_self_timeline_window_sync(
        self,
        start_at: str,
        end_at: str,
        user_id: str,
        limit: int,
        bot_id: str = "",
        platform: str = "",
        persona_id: str = "",
        allow_all_groups: bool = False,
        allowed_group_ids: tuple[str, ...] = (),
        denied_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        sender = clean_text(user_id, 120)
        if not sender:
            return []
        denied = sorted({clean_text(g, 120) for g in denied_group_ids if clean_text(g, 120)})
        allowed = sorted(
            {clean_text(g, 120) for g in allowed_group_ids if clean_text(g, 120)} - set(denied)
        )
        if not allow_all_groups and not allowed:
            return []
        event_time_sql = _timeline_time_sql()
        meta_expr = "CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END"
        participant_expr = f"COALESCE(json_extract({meta_expr}, '$.participant_user_id'), '')"
        platform_expr = f"LOWER(COALESCE(json_extract({meta_expr}, '$.platform'), ''))"
        owner_bot_expr = f"COALESCE(json_extract({meta_expr}, '$.owner_bot_id'), '')"
        meta_bot_expr = f"COALESCE(json_extract({meta_expr}, '$.bot_id'), '')"
        persona_expr = f"COALESCE(json_extract({meta_expr}, '$.persona_id'), '')"
        clauses = [
            f"{event_time_sql} >= julianday(?)",
            f"{event_time_sql} < julianday(?)",
            "scope='group'",
            "event_type='user_message'",
            "COALESCE(checkpoint_discarded_at,'')=''",
            "subject_id=?",
            f"{participant_expr} IN ('', ?)",
            f"{persona_expr} IN ('', 'legacy', ?)",
            "object_id!=''",
        ]
        params: list[Any] = [
            clean_text(start_at, 80),
            clean_text(end_at, 80),
            sender,
            sender,
            clean_text(persona_id, 96),
        ]
        if allow_all_groups:
            if denied:
                marks = ",".join("?" for _ in denied)
                clauses.append(f"object_id NOT IN ({marks})")
                params.extend(denied)
        else:
            marks = ",".join("?" for _ in allowed)
            clauses.append(f"object_id IN ({marks})")
            params.extend(allowed)
        plat = clean_text(platform, 80).lower()
        if plat:
            clauses.append(f"{platform_expr} IN ('', ?)")
            params.append(plat)
        owner_bot = clean_text(bot_id, 120)
        if owner_bot:
            clauses.append(f"{owner_bot_expr} IN ('', ?)")
            clauses.append(f"{meta_bot_expr} IN ('', ?)")
            params.extend([owner_bot, owner_bot])
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", owner_bot, allow_all_when_empty=True
        )
        where = " AND ".join(clauses) + bot_clause
        params.extend(bot_params)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def source_revision(self) -> str:
        return await self._run_recoverable_database_operation(self._source_revision_sync)

    async def query_progress_revisions(self) -> tuple[str, str]:
        """One bounded metadata read for progress authorization/version checks."""
        return await self._run_recoverable_database_operation(self._query_progress_revisions_sync)

    def _query_progress_revisions_sync(self) -> tuple[str, str]:
        from ..source_query import SourceQueryError
        with self._lock:
            row = self._conn.execute(
                "SELECT s.revision, m.revision FROM source_query_revision s "
                "CROSS JOIN retrieval_revision m WHERE s.singleton=1 AND m.singleton=1"
            ).fetchone()
        if row is None:
            raise SourceQueryError("source_index_unavailable")
        return str(row[0]), str(row[1])

    def _source_revision_sync(self) -> str:
        from ..source_query import SourceQueryError
        with self._lock:
            row = self._conn.execute("SELECT revision FROM source_query_revision WHERE singleton=1").fetchone()
            if row is None:
                raise SourceQueryError("source_index_unavailable")
            return str(row[0])

    async def query_source_page(
        self, ctx: Any, query: SourceQuery, *, limit: int,
        boundary: list[Any] | None = None, expected_revision: str | None = None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._query_source_page_sync, ctx, query, limit, boundary, expected_revision, group_policy,
        )

    def _query_source_page_sync(
        self, ctx: Any, query: SourceQuery, limit: int,
        boundary: list[Any] | None, expected_revision: str | None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from ..source_query import SourceQueryError, source_partition
        partition, owner_params = source_partition(ctx, group_policy=group_policy)
        limit = max(1, min(int(limit), 12))
        conn, lock = self._read_connection_for_bundle()
        with lock:
            cutoff = time.monotonic() + 2.0
            conn.set_progress_handler(lambda: int(time.monotonic() > cutoff), 2000)
            try:
                conn.execute("BEGIN")
                revision_row = conn.execute("SELECT revision FROM source_query_revision WHERE singleton=1").fetchone()
                revision = str(revision_row[0]) if revision_row else ""
                if not revision or (expected_revision is not None and expected_revision != revision):
                    raise SourceQueryError("cursor_invalid")
                clauses = [partition, "COALESCE(t.checkpoint_discarded_at,'')=''"]
                if query.action != "read":
                    clauses.append("julianday(t.occurred_at) IS NOT NULL")
                params: list[Any] = list(owner_params)
                if query.start_at:
                    clauses.append("julianday(t.occurred_at)>=julianday(?)")
                    params.append(query.start_at)
                if query.end_at:
                    clauses.append("julianday(t.occurred_at)<julianday(?)")
                    params.append(query.end_at)
                path = "time_range"
                if query.terms:
                    path = "partition_substring"
                    long_terms = [term for term in query.terms if len(term) >= 3]
                    short_terms = [term for term in query.terms if len(term) < 3]
                    if self._source_fts_enabled and long_terms:
                        # Pre-screen via FTS5 trigram whenever ANY term has >= 3 chars
                        # (including mixed 2-char + 4-char queries), then refine with exact instr().
                        clauses.append("t.rowid IN (SELECT rowid FROM timeline_source_fts WHERE timeline_source_fts MATCH ?)")
                        params.append(" OR ".join('"' + term.replace('"', '""') + '"' for term in long_terms))
                        path = "fts5_trigram"
                        clauses.append("(" + " OR ".join("instr(lower(t.content),lower(?))>0" for _ in long_terms) + ")")
                        params.extend(long_terms)
                        if short_terms:
                            clauses.append("(" + " OR ".join("instr(lower(t.content),lower(?))>0" for _ in short_terms) + ")")
                            params.extend(short_terms)
                    else:
                        clauses.append("(" + " OR ".join("instr(lower(t.content),lower(?))>0" for _ in query.terms) + ")")
                        params.extend(query.terms)
                where = " AND ".join(clauses)
                order_columns = "julianday(t.occurred_at),t.created_at,t.id"
                projection = "t.*,julianday(t.occurred_at) AS source_sort_time"
                read_count = 0

                def key(row: dict[str, Any]) -> list[Any]:
                    return [row["source_sort_time"], row["created_at"], row["id"]]

                def select(
                    edge: list[Any] | None,
                    *,
                    ascending: bool,
                    count: int,
                    session_filter: str = "",
                ) -> tuple[list[dict[str, Any]], bool]:
                    nonlocal read_count
                    edge_clause = ""
                    edge_params: list[Any] = []
                    if session_filter:
                        edge_clause += " AND t.session_id=?"
                        edge_params.append(session_filter)
                    if edge:
                        edge_clause += f" AND ({order_columns}) {'>' if ascending else '<'} (?,?,?)"
                        if query.action == "context":
                            # The inclusive scalar bound enables the time index; the tuple remains exact.
                            edge_clause = (
                                (f" AND t.session_id=?" if session_filter else "")
                                + f" AND julianday(t.occurred_at) {'>=' if ascending else '<='} ?"
                                + f" AND ({order_columns}) {'>' if ascending else '<'} (?,?,?)"
                            )
                            edge_params = ([session_filter] if session_filter else []) + [edge[0]]
                    sort = "ASC" if ascending else "DESC"
                    order = ",".join(column + " " + sort for column in order_columns.split(","))
                    found = [dict(row) for row in conn.execute(
                        f"SELECT {projection} FROM timeline t WHERE {where}{edge_clause} ORDER BY {order} LIMIT ?",
                        params + edge_params + (list(edge) if edge else []) + [count + 1],
                    ).fetchall()]
                    read_count += len(found)
                    return found[:count], len(found) > count

                continuations: dict[str, list[Any]] = {}
                if query.action in {"context", "read"}:
                    path = "source_" + query.action
                    anchor = conn.execute(
                        f"SELECT {projection} FROM timeline t WHERE {where} AND t.id=?",
                        params + [query.source_ref[len("timeline:"):]],
                    ).fetchone()
                    if anchor is None:
                        raise SourceQueryError("source_unavailable")
                    read_count += 1
                    anchor_dict = dict(anchor)
                    anchor_key = key(anchor_dict)
                    context_session = (
                        clean_text(anchor_dict.get("session_id"), 200)
                        if isinstance(group_policy, dict) and group_policy.get("enabled")
                        else ""
                    )
                    if query.action == "read":
                        rows = [anchor_dict]
                    elif query.direction == "around":
                        before_count = (limit - 1) // 2
                        after_count = limit - 1 - before_count
                        before, more_before = select(
                            anchor_key, ascending=False, count=before_count, session_filter=context_session,
                        )
                        after, more_after = select(
                            anchor_key, ascending=True, count=after_count, session_filter=context_session,
                        )
                        rows = [*reversed(before), anchor_dict, *after]
                        if more_before:
                            continuations["before"] = key(before[-1]) if before else anchor_key
                        if more_after:
                            continuations["after"] = key(after[-1]) if after else anchor_key
                    else:
                        ascending = query.direction == "after"
                        rows, more = select(
                            boundary or anchor_key,
                            ascending=ascending,
                            count=limit,
                            session_filter=context_session,
                        )
                        if more and rows:
                            continuations[query.direction] = key(rows[-1])
                        if not ascending:
                            rows.reverse()
                else:
                    rows, more = select(boundary, ascending=False, count=limit)
                    if more and rows:
                        continuations["next"] = key(rows[-1])
                return {"rows": rows, "revision": revision, "continuations": continuations, "path": path, "read_count": read_count}
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise SourceQueryError("source_query_timeout") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()

    async def query_source_range_batch(
        self, ctx: Any, *, start_at: str, end_at: str, limit: int,
        boundary: list[Any] | None = None, expected_revision: str | None = None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._query_source_range_batch_sync, ctx, start_at, end_at, limit, boundary, expected_revision, group_policy,
        )

    def _query_source_range_batch_sync(
        self, ctx: Any, start_at: str, end_at: str, limit: int,
        boundary: list[Any] | None, expected_revision: str | None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from ..source_query import SourceQueryError, source_partition
        partition, params = source_partition(ctx, group_policy=group_policy)
        limit = max(1, min(256, int(limit)))
        conn, lock = self._read_connection_for_bundle()
        with lock:
            cutoff = time.monotonic() + 2.0
            conn.set_progress_handler(lambda: int(time.monotonic() > cutoff), 2000)
            try:
                conn.execute("BEGIN")
                revision_row = conn.execute("SELECT revision FROM source_query_revision WHERE singleton=1").fetchone()
                revision = str(revision_row[0]) if revision_row else ""
                if not revision or (expected_revision is not None and expected_revision != revision):
                    raise SourceQueryError("cursor_invalid")
                where = (
                    partition
                    + " AND COALESCE(t.checkpoint_discarded_at,'')=''"
                    + " AND julianday(t.occurred_at)>=julianday(?) AND julianday(t.occurred_at)<julianday(?)"
                )
                params.extend([start_at, end_at])
                if boundary is not None:
                    # The cursor identifies the next unread row, including a partially delivered body.
                    where += " AND julianday(t.occurred_at)>=? AND (julianday(t.occurred_at),t.created_at,t.id)>=(?,?,?)"
                    params.extend([boundary[0], *boundary])
                projection = (
                    "t.id,t.event_type,t.scope,t.session_id,t.subject_id,t.object_id,t.occurred_at,t.created_at,"
                    "CASE WHEN length(t.content)<=262144 THEN t.content ELSE NULL END AS content,"
                    "CASE WHEN length(t.metadata)<=65536 THEN t.metadata ELSE NULL END AS metadata,"
                    "length(t.content) AS source_content_chars,length(t.metadata) AS source_metadata_chars,"
                    "julianday(t.occurred_at) AS source_sort_time"
                )
                rows = [dict(row) for row in conn.execute(
                    f"SELECT {projection} FROM timeline t WHERE {where} "
                    "ORDER BY julianday(t.occurred_at),t.created_at,t.id LIMIT ?", params + [limit + 1],
                ).fetchall()]
                lookahead = rows[limit] if len(rows) > limit else None
                return {"rows": rows[:limit], "revision": revision, "read_count": len(rows),
                        "eof": lookahead is None, "next_boundary": (
                            [lookahead["source_sort_time"], lookahead["created_at"], lookahead["id"]]
                            if lookahead is not None else None
                        )}
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise SourceQueryError("source_query_timeout") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()

    async def get_timeline_by_ids(self, event_ids: list[str]) -> dict[str, dict[str, Any]]:
        return await self._run_recoverable_database_operation(self._get_timeline_by_ids_sync, event_ids)

    def _get_timeline_by_ids_sync(self, event_ids: list[str]) -> dict[str, dict[str, Any]]:
        ids = list(
            dict.fromkeys(
                clean_text(event_id, 160)
                for event_id in event_ids
                if clean_text(event_id, 160)
            )
        )
        if not ids:
            return {}
        rows: list[Any] = []
        with self._read_conn_sync() as conn:
            for index in range(0, len(ids), 500):
                chunk = ids[index:index + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"SELECT * FROM timeline WHERE id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
        return {clean_text(row["id"], 160): dict(row) for row in rows}

    async def resolve_memory_source_timeline_rows(
        self,
        memory_id: str,
        *,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Resolve preserved verbatim timeline rows backing a memory for re-summarization."""
        return await self._run_recoverable_database_operation(
            self._resolve_memory_source_timeline_rows_sync,
            memory_id,
            limit,
        )

    def _resolve_memory_source_timeline_rows_sync(
        self,
        memory_id: str,
        limit: int = 200,
    ) -> dict[str, Any]:
        mid = clean_text(memory_id, 120)
        empty = {
            "found": False,
            "memory": None,
            "rows": [],
            "source_event_ids": [],
            "source_event_count": 0,
            "resummarize_eligible": False,
            "can_revert_resummarize": False,
            "resummarize_history_count": 0,
        }
        if not mid:
            return empty
        safe_limit = max(2, min(500, int(limit or 200)))
        with self._read_conn_sync() as conn:
            mem_row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            if not mem_row:
                return empty
            record = MemoryRecord.from_row(mem_row)
            meta = record.metadata if isinstance(record.metadata, dict) else {}
            history = meta.get("resummarize_history")
            history_count = len(history) if isinstance(history, list) else 0
            mem_session_id = clean_text(record.session_id, 200)
            if not mem_session_id:
                return {
                    "found": True,
                    "memory": record,
                    "rows": [],
                    "source_event_ids": [],
                    "source_event_count": 0,
                    "resummarize_eligible": False,
                    "can_revert_resummarize": history_count > 0,
                    "resummarize_history_count": history_count,
                }

            mem_owner_bot = clean_text(
                record.owner_bot_id or meta.get("owner_bot_id"), 120
            )
            if mem_owner_bot.casefold() in {"self", "bot", "bot_self", "unknown"}:
                mem_owner_bot = ""
            by_id: dict[str, dict[str, Any]] = {}

            def _collect(fetched: list[Any]) -> None:
                for row in fetched:
                    row_dict = dict(row)
                    if row_dict.get("checkpoint_discarded_at"):
                        continue
                    rid = clean_text(row_dict.get("id"), 160)
                    if not rid or rid in by_id:
                        continue
                    row_sess = clean_text(row_dict.get("session_id"), 200)
                    if row_sess != mem_session_id:
                        continue
                    row_bot = clean_text(row_dict.get("bot_id"), 120)
                    if mem_owner_bot and row_bot and row_bot != mem_owner_bot:
                        continue
                    if not clean_text(row_dict.get("content"), 4000):
                        continue
                    by_id[rid] = row_dict

            # 1. Explicit source_event_ids recorded in memory metadata.
            raw_source_ids = meta.get("source_event_ids")
            if isinstance(raw_source_ids, list):
                source_ids = list(
                    dict.fromkeys(
                        clean_text(eid, 160)
                        for eid in raw_source_ids
                        if clean_text(eid, 160)
                    )
                )
                for idx in range(0, len(source_ids), 500):
                    chunk = source_ids[idx:idx + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    _collect(
                        conn.execute(
                            f"SELECT * FROM timeline WHERE id IN ({placeholders})",
                            chunk,
                        ).fetchall()
                    )

            # 2. Linked summary_batch_events rows (indexed via session_id + batch_id).
            batch_id = clean_text(meta.get("summary_batch_id"), 160)
            has_batch_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_batch_events' LIMIT 1"
            ).fetchone()
            if has_batch_table:
                if batch_id:
                    _collect(
                        conn.execute(
                            """
                            SELECT t.*
                            FROM timeline t
                            JOIN summary_batch_events e ON e.event_id=t.id
                            WHERE e.batch_id=?
                            """,
                            (batch_id,),
                        ).fetchall()
                    )
                has_batches_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_batches' LIMIT 1"
                ).fetchone()
                if has_batches_table:
                    _collect(
                        conn.execute(
                            """
                            SELECT t.*
                            FROM summary_batches b
                            JOIN summary_batch_events e ON e.batch_id=b.id
                            JOIN timeline t ON t.id=e.event_id
                            WHERE b.session_id=? AND b.memory_id=?
                            """,
                            (mem_session_id, mid),
                        ).fetchall()
                    )

            # 3. Direct summarized_at linkage fallback (indexed via idx_timeline_summary).
            _collect(
                conn.execute(
                    "SELECT * FROM timeline WHERE session_id=? AND summarized_at=?",
                    (mem_session_id, mid),
                ).fetchall()
            )

            ordered_rows = sorted(
                by_id.values(),
                key=lambda r: (
                    clean_text(r.get("occurred_at") or r.get("created_at"), 80),
                    clean_text(r.get("created_at"), 80),
                    clean_text(r.get("id"), 160),
                ),
            )[:safe_limit]

            is_bot_personal = clean_text(record.source_plugin, 120) == "bot_personal_bridge"
            source_count = len(ordered_rows)
            return {
                "found": True,
                "memory": record,
                "rows": ordered_rows,
                "source_event_ids": [clean_text(r.get("id"), 160) for r in ordered_rows],
                "source_event_count": source_count,
                "resummarize_eligible": bool(not is_bot_personal and source_count >= 2),
                "can_revert_resummarize": history_count > 0,
                "resummarize_history_count": history_count,
            }

    async def apply_memory_resummarize(
        self,
        memory_id: str,
        *,
        content: str,
        evidence: str,
        metadata_updates: dict[str, Any],
        topics: list[str] | None = None,
        provider_id: str = "",
        provider_source: str = "",
        source_event_ids: list[str] | None = None,
        expected_memory_version: str = "",
        expected_source_versions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Atomically update a memory with a re-summarized body while saving a byte-exact rollback snapshot."""
        return await self._run_recoverable_database_operation(
            self._apply_memory_resummarize_sync,
            memory_id,
            content,
            evidence,
            metadata_updates,
            topics or [],
            provider_id,
            provider_source,
            source_event_ids or [],
            expected_memory_version,
            expected_source_versions or {},
        )

    def _apply_memory_resummarize_sync(
        self,
        memory_id: str,
        content: str,
        evidence: str,
        metadata_updates: dict[str, Any],
        topics: list[str],
        provider_id: str,
        provider_source: str,
        source_event_ids: list[str],
        expected_memory_version: str,
        expected_source_versions: dict[str, str],
    ) -> dict[str, Any]:
        from ..source_evidence import message_source_version

        mid = clean_text(memory_id, 120)
        next_content = clean_text(redact_sensitive_text(content), 4000)
        if not next_content:
            raise ValueError("重总结内容为空，已拒绝写入")
        next_evidence = clean_text(redact_sensitive_text(evidence), 4000)
        now = utc_now()
        revision_id = new_id("rsum")

        ledger_batch_id = ""
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                if not row:
                    raise LookupError("memory not found")
                from ..mutation_ledger import (
                    OP_KIND_RESUMMARIZE,
                    record_mutation_batch_sync,
                    serialize_memory_row_sync,
                )

                resummarize_before_snap = serialize_memory_row_sync(self._conn, row)
                record = MemoryRecord.from_row(row)
                if expected_memory_version and memory_ref(record)["version"] != expected_memory_version:
                    raise MemoryRevisionError("记忆在总结期间已更新，请刷新后重试")
                if expected_source_versions:
                    placeholders = ",".join("?" for _ in expected_source_versions)
                    sources = self._conn.execute(
                        f"SELECT * FROM timeline WHERE id IN ({placeholders})",
                        tuple(expected_source_versions),
                    ).fetchall()
                    actual_versions = {
                        source["id"]: message_source_version(dict(source))
                        for source in sources
                        if not source["checkpoint_discarded_at"] and source["session_id"] == record.session_id
                    }
                    if actual_versions != expected_source_versions:
                        raise MemoryRevisionError("关联原文在总结期间已变化，请刷新后重试")
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}

                existing_history = meta.get("resummarize_history")
                history: list[dict[str, Any]] = (
                    [dict(item) for item in existing_history if isinstance(item, dict)]
                    if isinstance(existing_history, list)
                    else []
                )
                prev_lineage_id = (
                    clean_text(history[-1].get("revision_id"), 120)
                    if history and clean_text(history[-1].get("revision_id"), 120)
                    else mid
                )
                prev_count = 0
                try:
                    prev_count = max(0, int(meta.get("resummarize_count") or 0))
                except (TypeError, ValueError):
                    prev_count = len(history)

                snapshot: dict[str, Any] = {
                    "revision_id": revision_id,
                    "previous_id": prev_lineage_id,
                    "saved_at": now,
                    "provider_id": clean_text(provider_id, 120),
                    "provider_source": clean_text(provider_source, 40),
                    "content": str(row["content"] or ""),
                    "evidence": str(row["evidence"] or ""),
                    "tags": str(row["tags"] or "[]"),
                    "review_status": str(row["review_status"] or ""),
                    "content_fingerprint": str(row["content_fingerprint"] or ""),
                    "canonical_key": str(row["canonical_key"] or ""),
                    "updated_at": str(row["updated_at"] or ""),
                    "meta_prev": {
                        k: meta[k]
                        for k in self._RESUMMARIZE_TRACKED_META_KEYS
                        if k in meta
                    },
                    "meta_absent": [
                        k
                        for k in self._RESUMMARIZE_TRACKED_META_KEYS
                        if k not in meta
                    ],
                }

                # Preserve existing structural/manual tags while refreshing topic tags.
                raw_old_tags = json_loads(row["tags"], [])
                old_tags = [
                    clean_text(t, 80)
                    for t in (raw_old_tags if isinstance(raw_old_tags, list) else [])
                    if clean_text(t, 80)
                ]
                old_topics_set = {
                    clean_text(t, 80)
                    for t in (meta.get("topics") if isinstance(meta.get("topics"), list) else [])
                    if clean_text(t, 80)
                }
                preserved_tags = [t for t in old_tags if t not in old_topics_set]
                for topic in topics[:5]:
                    cleaned_topic = clean_text(topic, 80)
                    if cleaned_topic and cleaned_topic not in preserved_tags:
                        preserved_tags.append(cleaned_topic)

                next_meta = dict(meta)
                safe_updates = redact_sensitive_value(metadata_updates) if isinstance(metadata_updates, dict) else {}
                for k, v in safe_updates.items():
                    if k in self._RESUMMARIZE_TRACKED_META_KEYS:
                        next_meta[k] = v
                if source_event_ids:
                    next_meta["source_event_ids"] = [
                        clean_text(eid, 160) for eid in source_event_ids if clean_text(eid, 160)
                    ]
                    next_meta["summary_event_count"] = len(next_meta["source_event_ids"])
                if provider_id:
                    next_meta["summary_provider_id"] = clean_text(provider_id, 120)
                if provider_source:
                    next_meta["summary_provider_source"] = clean_text(provider_source, 40)
                next_meta["previous_id"] = prev_lineage_id
                next_meta["resummarized_at"] = now
                next_meta["resummarize_count"] = prev_count + 1
                history.append(snapshot)
                next_meta["resummarize_history"] = history[-10:]

                next_fp = stable_fingerprint(
                    row["scope"],
                    row["session_id"],
                    row["memory_type"],
                    next_content,
                )
                self._conn.execute(
                    """
                    UPDATE memories
                    SET content=?,
                        evidence=?,
                        tags=?,
                        metadata=?,
                        content_fingerprint=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        next_content,
                        next_evidence or str(row["evidence"] or ""),
                        json_dumps(preserved_tags),
                        json_dumps(next_meta),
                        next_fp,
                        now,
                        mid,
                    ),
                )
                self._conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (mid,))
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
                updated_record = MemoryRecord.from_row(refreshed)
                if resummarize_before_snap:
                    try:
                        with self._transaction_sync():
                            ledger_entry = record_mutation_batch_sync(
                                self,
                                op_kind=OP_KIND_RESUMMARIZE,
                                actor="panel_resummarize",
                                before_rows=[resummarize_before_snap],
                                after_ids=[mid],
                                affected_count=1,
                                metadata={
                                    "memory_id": mid,
                                    "revision_id": revision_id,
                                    "source_event_count": len(source_event_ids),
                                    "provider_id": clean_text(provider_id, 120),
                                },
                                _conn=self._conn,
                            )
                            ledger_batch_id = str(ledger_entry.get("batch_id") or "")
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 记录重总结时光机账本失败，不影响主业务: %s",
                            exc,
                        )

        haystack_cache = getattr(self, "haystack_cache", None)
        if haystack_cache is not None and hasattr(haystack_cache, "clear"):
            haystack_cache.clear()
        self.invalidate_registered_caches(reason="memory_resummarize")
        return {
            "ok": True,
            "action": "apply",
            "memory_id": mid,
            "revision_id": revision_id,
            "previous_id": prev_lineage_id,
            "resummarize_count": prev_count + 1,
            "can_revert_resummarize": True,
            "history_count": len(history[-10:]),
            "memory_record": updated_record,
            "ledger_batch_id": ledger_batch_id,
        }

    async def revert_memory_resummarize(self, memory_id: str) -> dict[str, Any]:
        """Atomically revert the latest re-summarization snapshot byte-for-byte."""
        return await self._run_recoverable_database_operation(
            self._revert_memory_resummarize_sync,
            memory_id,
        )

    def _revert_memory_resummarize_sync(self, memory_id: str) -> dict[str, Any]:
        mid = clean_text(memory_id, 120)
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                if not row:
                    raise LookupError("memory not found")
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}
                raw_history = meta.get("resummarize_history")
                if not isinstance(raw_history, list) or not raw_history:
                    raise ValueError("该记忆没有可撤销的重总结记录")
                history = [dict(item) for item in raw_history if isinstance(item, dict)]
                if not history:
                    raise ValueError("该记忆没有可撤销的重总结记录")

                snapshot = history.pop()
                reverted_revision_id = clean_text(snapshot.get("revision_id"), 120)
                next_meta = dict(meta)
                for absent_key in snapshot.get("meta_absent") or []:
                    if isinstance(absent_key, str):
                        next_meta.pop(absent_key, None)
                for prev_key, prev_val in (snapshot.get("meta_prev") or {}).items():
                    if isinstance(prev_key, str):
                        next_meta[prev_key] = prev_val
                if history:
                    next_meta["resummarize_history"] = history
                else:
                    next_meta.pop("resummarize_history", None)

                self._conn.execute(
                    """
                    UPDATE memories
                    SET content=?,
                        evidence=?,
                        tags=?,
                        review_status=?,
                        content_fingerprint=?,
                        canonical_key=?,
                        metadata=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        str(snapshot.get("content", row["content"])),
                        str(snapshot.get("evidence", row["evidence"])),
                        str(snapshot.get("tags", row["tags"])),
                        str(snapshot.get("review_status", row["review_status"])),
                        str(snapshot.get("content_fingerprint", row["content_fingerprint"])),
                        str(snapshot.get("canonical_key", row["canonical_key"])),
                        json_dumps(next_meta),
                        str(snapshot.get("updated_at", row["updated_at"])),
                        mid,
                    ),
                )
                self._conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (mid,))
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
                restored_record = MemoryRecord.from_row(refreshed)

        haystack_cache = getattr(self, "haystack_cache", None)
        if haystack_cache is not None and hasattr(haystack_cache, "clear"):
            haystack_cache.clear()
        self.invalidate_registered_caches(reason="memory_resummarize_revert")
        return {
            "ok": True,
            "action": "revert",
            "memory_id": mid,
            "reverted_revision_id": reverted_revision_id,
            "can_revert_resummarize": len(history) > 0,
            "history_count": len(history),
            "memory_record": restored_record,
        }

    async def unsummarized_timeline_window(
        self,
        *,
        session_id: str,
        scope: str = "",
        limit: int = 40,
        after_timeline_id: str = "",
        exclude_assigned: bool = False,
        bot_id: str = "",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self._unsummarized_timeline_window_sync,
            session_id,
            scope,
            limit,
            after_timeline_id,
            exclude_assigned,
            bot_id,
        )

    def _unsummarized_timeline_window_sync(
        self,
        session_id: str,
        scope: str,
        limit: int,
        after_timeline_id: str = "",
        exclude_assigned: bool = False,
        bot_id: str = "",
    ) -> dict[str, Any]:
        params: list[Any] = [clean_text(session_id, 200)]
        where = "session_id=? AND summarized_at='' AND COALESCE(checkpoint_discarded_at,'')=''"
        if exclude_assigned:
            where += " AND NOT EXISTS (SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)"
        if scope:
            where += " AND scope=?"
            params.append(clean_text(scope, 40))
        owner_bot = clean_text(bot_id, 120)
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", owner_bot, allow_all_when_empty=True
        )
        if bot_clause:
            # 摘要任务也必须按 bot 取事件，否则会把别人的会话总结进自己的记忆。
            where += bot_clause
            params.extend(bot_params)
        event_time_sql = _timeline_time_sql()
        with self._read_conn_sync() as conn:
            cursor = None
            if clean_text(after_timeline_id, 160):
                cursor = conn.execute(
                    "SELECT occurred_at, created_at, id FROM timeline WHERE id=? AND session_id=?"
                    + bot_clause,
                    (clean_text(after_timeline_id, 160), clean_text(session_id, 200), owner_bot)
                    if owner_bot
                    else (clean_text(after_timeline_id, 160), clean_text(session_id, 200)),
                ).fetchone()
            if cursor:
                where += (
                    f" AND ({event_time_sql}, created_at, id) > "
                    "(COALESCE(julianday(NULLIF(?, '')), julianday(NULLIF(?, '')), 0), ?, ?)"
                )
                params.extend(
                    [
                        clean_text(cursor["occurred_at"], 80),
                        clean_text(cursor["created_at"], 80),
                        clean_text(cursor["created_at"], 80),
                        clean_text(cursor["id"], 160),
                    ]
                )
            total = conn.execute(
                f"SELECT COUNT(*) FROM timeline WHERE {where}",
                params,
            ).fetchone()[0]
            first = conn.execute(
                f"""
                SELECT occurred_at
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} ASC, created_at ASC, id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            last = conn.execute(
                f"""
                SELECT occurred_at
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT *
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} ASC, created_at ASC, id ASC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        row_dicts = [dict(row) for row in rows]
        if not owner_bot and len(row_dicts) > 1:
            # When an unfiltered recovery window spans >=2 distinct real bot_ids
            # (e.g. after switching QQ bot accounts on the same default UMO),
            # slice to the earliest contiguous run of the first real bot_id so
            # each bot's timeline summarizes cleanly without cross-bot mixing
            # or permanent bot_conflict deadlocks.
            def _row_real_bot(item: dict[str, Any]) -> str:
                raw_meta = item.get("metadata")
                meta = json_loads(raw_meta, {}) if isinstance(raw_meta, str) else raw_meta
                candidates = [clean_text(item.get("bot_id"), 160)]
                if isinstance(meta, dict):
                    candidates.append(clean_text(meta.get("bot_id"), 160))
                    candidates.append(clean_text(meta.get("owner_bot_id"), 160))
                for cand in candidates:
                    if cand and not is_synthetic_bot_id(cand):
                        return cand
                return ""

            real_bots_in_window = {b for b in (_row_real_bot(r) for r in row_dicts) if b}
            if len(real_bots_in_window) >= 2:
                primary_bot = ""
                isolated_rows: list[dict[str, Any]] = []
                for item in row_dicts:
                    rb = _row_real_bot(item)
                    if not rb:
                        isolated_rows.append(item)
                        continue
                    if not primary_bot:
                        primary_bot = rb
                        isolated_rows.append(item)
                    elif rb == primary_bot:
                        isolated_rows.append(item)
                    else:
                        break
                if isolated_rows:
                    row_dicts = isolated_rows
                    first_ts = clean_text(row_dicts[0].get("occurred_at"), 80)
                    last_ts = clean_text(row_dicts[-1].get("occurred_at"), 80)
                    return {
                        "total": len(row_dicts),
                        "first_occurred_at": first_ts or (first["occurred_at"] if first else ""),
                        "last_occurred_at": last_ts or (last["occurred_at"] if last else ""),
                        "rows": row_dicts,
                    }
        return {
            "total": int(total or 0),
            "first_occurred_at": first["occurred_at"] if first else "",
            "last_occurred_at": last["occurred_at"] if last else "",
            "rows": row_dicts,
        }

    async def mark_timeline_summarized(self, event_ids: list[str]) -> int:
        return await self._run_sync(self._mark_timeline_summarized_sync, event_ids)

    def _mark_timeline_summarized_sync(self, event_ids: list[str], _commit: bool = True) -> int:
        ids = [clean_text(event_id, 120) for event_id in event_ids if clean_text(event_id, 120)]
        if not ids:
            return 0
        now = utc_now()
        updated = 0
        with self._lock:
            for chunk in _chunk_sequence(ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"UPDATE timeline SET summarized_at=? WHERE id IN ({placeholders}) AND COALESCE(checkpoint_discarded_at,'')=''",
                    [now] + chunk,
                )
                updated += int(cur.rowcount or 0)
            # _commit=False 用于批量导入：由外层事务统一提交，避免逐次 fsync。
            if _commit:
                self._conn.commit()
        return updated

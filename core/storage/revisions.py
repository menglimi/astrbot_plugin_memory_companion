"""Session revisions, context checkpoints, rollback/withdraw/reconcile, summary failures, cross-window threads, and injection logs."""
from __future__ import annotations
import sqlite3
from typing import Any
from ..models import clean_text, json_dumps, json_loads, new_id, utc_now
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value
from .common import _timeline_time_sql
from collections.abc import Mapping, Sequence
from ..memory_revision import memory_ref
from ..models import MemoryRecord


class StoreRevisionsMixin:
    """Session revisions, context checkpoints, rollback/withdraw/reconcile, summary failures, cross-window threads, and injection logs."""

    def _get_session_revision_in_tx(self, session_id: str) -> int:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return 0
        row = self._conn.execute(
            "SELECT revision FROM session_revisions WHERE session_id=?",
            (normalized_session,),
        ).fetchone()
        return max(0, int(row["revision"] or 0)) if row else 0

    def _get_session_revision_state_in_tx(self, session_id: str) -> dict[str, Any]:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return {
                "session_id": "",
                "revision": 0,
                "last_checkpoint_id": "",
                "context_checkpoints_seen": False,
                "updated_at": "",
            }
        row = self._conn.execute(
            "SELECT session_id, revision, last_checkpoint_id, context_checkpoints_seen, updated_at "
            "FROM session_revisions WHERE session_id=?",
            (normalized_session,),
        ).fetchone()
        if not row:
            return {
                "session_id": normalized_session,
                "revision": 0,
                "last_checkpoint_id": "",
                "context_checkpoints_seen": False,
                "updated_at": "",
            }
        return {
            "session_id": clean_text(row["session_id"], 200),
            "revision": max(0, int(row["revision"] or 0)),
            "last_checkpoint_id": clean_text(row["last_checkpoint_id"], 160),
            "context_checkpoints_seen": bool(row["context_checkpoints_seen"]),
            "updated_at": clean_text(row["updated_at"], 80),
        }

    async def get_session_revision(self, session_id: str) -> int:
        return await self._run_sync(self._get_session_revision_sync, session_id)

    def _get_session_revision_sync(self, session_id: str) -> int:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return 0
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT revision FROM session_revisions WHERE session_id=?",
                (normalized_session,),
            ).fetchone()
        return max(0, int(row["revision"] or 0)) if row else 0

    async def get_session_revision_state(self, session_id: str) -> dict[str, Any]:
        return await self._run_sync(self._get_session_revision_state_sync, session_id)

    def _get_session_revision_state_sync(self, session_id: str) -> dict[str, Any]:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return {
                "session_id": "",
                "revision": 0,
                "last_checkpoint_id": "",
                "context_checkpoints_seen": False,
                "updated_at": "",
            }
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT session_id, revision, last_checkpoint_id, context_checkpoints_seen, updated_at "
                "FROM session_revisions WHERE session_id=?",
                (normalized_session,),
            ).fetchone()
        if not row:
            return {
                "session_id": normalized_session,
                "revision": 0,
                "last_checkpoint_id": "",
                "context_checkpoints_seen": False,
                "updated_at": "",
            }
        return {
            "session_id": clean_text(row["session_id"], 200),
            "revision": max(0, int(row["revision"] or 0)),
            "last_checkpoint_id": clean_text(row["last_checkpoint_id"], 160),
            "context_checkpoints_seen": bool(row["context_checkpoints_seen"]),
            "updated_at": clean_text(row["updated_at"], 80),
        }

    def _attach_timeline_checkpoint_in_tx(
        self,
        row_id: str,
        checkpoint_id: str,
        *,
        restore_active: bool = False,
    ) -> bool:
        clean_row_id = clean_text(row_id, 160)
        clean_cp_id = clean_text(checkpoint_id, 160)
        if not clean_row_id or not clean_cp_id:
            return False
        row = self._conn.execute(
            "SELECT metadata, llm_checkpoint_id, checkpoint_discarded_at FROM timeline WHERE id=?",
            (clean_row_id,),
        ).fetchone()
        if not row:
            return False
        meta = json_loads(row["metadata"], {})
        if not isinstance(meta, dict):
            meta = {}
        changed = clean_text(row["llm_checkpoint_id"], 160) != clean_cp_id or clean_text(
            meta.get("llm_checkpoint_id"), 160
        ) != clean_cp_id
        meta["llm_checkpoint_id"] = clean_cp_id
        discarded_at = clean_text(row["checkpoint_discarded_at"], 80)
        if restore_active and (discarded_at or meta.get("discarded_by_checkpoint_rollback")):
            discarded_at = ""
            for key in (
                "discarded_by_checkpoint_rollback",
                "checkpoint_discarded_at",
                "checkpoint_rollback_reason",
                "checkpoint_rollback_revision",
                "checkpoint_rollback_target",
                "checkpoint_rollback_keep",
            ):
                meta.pop(key, None)
            changed = True
        if not changed:
            return False
        self._conn.execute(
            "UPDATE timeline SET llm_checkpoint_id=?, checkpoint_discarded_at=?, metadata=? WHERE id=?",
            (clean_cp_id, discarded_at, json_dumps(redact_sensitive_value(meta)), clean_row_id),
        )
        return True

    async def attach_timeline_checkpoint(
        self,
        row_id: str,
        checkpoint_id: str,
        *,
        restore_active: bool = False,
    ) -> bool:
        return await self._run_sync(
            self._attach_timeline_checkpoint_sync,
            clean_text(row_id, 160),
            clean_text(checkpoint_id, 160),
            bool(restore_active),
        )

    def _attach_timeline_checkpoint_sync(
        self,
        row_id: str,
        checkpoint_id: str,
        restore_active: bool = False,
    ) -> bool:
        if not row_id or not checkpoint_id:
            return False
        with self._lock, self._transaction_sync():
            return self._attach_timeline_checkpoint_in_tx(
                row_id, checkpoint_id, restore_active=restore_active,
            )

    def _reload_context_checkpoint_sessions_locked(self) -> None:
        try:
            rows = self._conn.execute(
                "SELECT session_id FROM session_revisions WHERE context_checkpoints_seen=1"
            ).fetchall()
            self._context_checkpoint_sessions = {
                clean_text(row[0], 200) for row in rows if row and clean_text(row[0], 200)
            }
        except sqlite3.Error:
            self._context_checkpoint_sessions = set()

    def session_has_context_checkpoints(self, session_id: str) -> bool:
        """O(1) in-memory check for whether ``session_id`` has ever carried context checkpoints."""
        normalized = clean_text(session_id, 200)
        if not normalized:
            return False
        return normalized in self._context_checkpoint_sessions

    def _touch_session_checkpoint_state_in_tx(
        self,
        session_id: str,
        *,
        last_checkpoint_id: str = "",
        context_checkpoints_seen: bool = False,
    ) -> None:
        normalized_session = clean_text(session_id, 200)
        if not normalized_session:
            return
        cp_id = clean_text(last_checkpoint_id, 160)
        seen_flag = 1 if context_checkpoints_seen else 0
        if not cp_id and not seen_flag:
            return
        now = utc_now()
        self._conn.execute(
            """
            INSERT INTO session_revisions(
                session_id, revision, last_checkpoint_id, context_checkpoints_seen, updated_at
            )
            VALUES(?, 0, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                last_checkpoint_id=CASE
                    WHEN excluded.last_checkpoint_id!='' THEN excluded.last_checkpoint_id
                    ELSE session_revisions.last_checkpoint_id
                END,
                context_checkpoints_seen=MAX(
                    session_revisions.context_checkpoints_seen,
                    excluded.context_checkpoints_seen
                ),
                updated_at=excluded.updated_at
            """,
            (normalized_session, cp_id, seen_flag, now),
        )
        if seen_flag:
            self._context_checkpoint_sessions.add(normalized_session)

    def _discard_timeline_rows_in_tx(
        self,
        session_id: str,
        row_ids: list[str],
        *,
        reason: str,
        checkpoint_id: str = "",
        keep_checkpoint_id: str = "",
        next_checkpoint_id: str = "",
        mark_context_checkpoints_seen: bool = False,
    ) -> dict[str, Any]:
        normalized_session = clean_text(session_id, 200)
        prev_rev = self._get_session_revision_in_tx(normalized_session)
        clean_reason = clean_text(reason, 80) or "checkpoint_rollback"
        unique_ids = list(
            dict.fromkeys(clean_text(item, 160) for item in row_ids if clean_text(item, 160))
        )
        if not normalized_session or not unique_ids:
            return {
                "rolled_back": False,
                "discarded_count": 0,
                "discarded_ids": [],
                "previous_revision": prev_rev,
                "session_revision": prev_rev,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": clean_reason,
            }
        placeholders = ",".join("?" for _ in unique_ids)
        targets = self._conn.execute(
            f"""
            SELECT id, metadata
            FROM timeline
            WHERE session_id=?
              AND id IN ({placeholders})
              AND summarized_at=''
              AND COALESCE(checkpoint_discarded_at,'')=''
            ORDER BY rowid ASC
            """,
            [normalized_session, *unique_ids],
        ).fetchall()
        if not targets:
            return {
                "rolled_back": False,
                "discarded_count": 0,
                "discarded_ids": [],
                "previous_revision": prev_rev,
                "session_revision": prev_rev,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": clean_reason,
            }
        now = utc_now()
        new_rev = prev_rev + 1
        recorded_cp = clean_text(next_checkpoint_id or keep_checkpoint_id, 160)
        seen_flag = 1 if mark_context_checkpoints_seen else 0
        self._conn.execute(
            """
            INSERT INTO session_revisions(
                session_id, revision, last_checkpoint_id, context_checkpoints_seen, updated_at
            )
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                revision=excluded.revision,
                last_checkpoint_id=CASE
                    WHEN excluded.last_checkpoint_id!='' THEN excluded.last_checkpoint_id
                    ELSE session_revisions.last_checkpoint_id
                END,
                context_checkpoints_seen=MAX(
                    session_revisions.context_checkpoints_seen,
                    excluded.context_checkpoints_seen
                ),
                updated_at=excluded.updated_at
            """,
            (normalized_session, new_rev, recorded_cp, seen_flag, now),
        )
        if seen_flag:
            self._context_checkpoint_sessions.add(normalized_session)
        discarded_ids: list[str] = []
        for row in targets:
            row_id = clean_text(row["id"], 160)
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            meta["discarded_by_checkpoint_rollback"] = True
            meta["checkpoint_discarded_at"] = now
            meta["checkpoint_rollback_reason"] = clean_reason
            meta["checkpoint_rollback_revision"] = new_rev
            if checkpoint_id:
                meta["checkpoint_rollback_target"] = clean_text(checkpoint_id, 160)
            if keep_checkpoint_id:
                meta["checkpoint_rollback_keep"] = clean_text(keep_checkpoint_id, 160)
            cur = self._conn.execute(
                """
                UPDATE timeline
                SET checkpoint_discarded_at=?, dedupe_key='', metadata=?
                WHERE id=? AND summarized_at='' AND COALESCE(checkpoint_discarded_at,'')=''
                """,
                (now, json_dumps(redact_sensitive_value(meta)), row_id),
            )
            if cur.rowcount:
                discarded_ids.append(row_id)
        detached_batch_ids: list[str] = []
        closed_batch_ids: list[str] = []
        if discarded_ids:
            d_placeholders = ",".join("?" for _ in discarded_ids)
            affected_rows = self._conn.execute(
                f"""
                SELECT DISTINCT e.batch_id
                FROM summary_batch_events e
                JOIN summary_batches b ON b.id=e.batch_id
                WHERE e.event_id IN ({d_placeholders})
                  AND b.state NOT IN ('completed', 'no_memory')
                """,
                discarded_ids,
            ).fetchall()
            detached_batch_ids = [
                clean_text(item["batch_id"], 160)
                for item in affected_rows
                if clean_text(item["batch_id"], 160)
            ]
            if detached_batch_ids:
                b_placeholders = ",".join("?" for _ in detached_batch_ids)
                self._conn.execute(
                    f"""
                    DELETE FROM summary_batch_events
                    WHERE event_id IN ({d_placeholders})
                      AND batch_id IN ({b_placeholders})
                    """,
                    [*discarded_ids, *detached_batch_ids],
                )
                for batch_id in detached_batch_ids:
                    batch_row = self._conn.execute(
                        "SELECT state, lease_token, lease_expires_at FROM summary_batches WHERE id=?",
                        (batch_id,),
                    ).fetchone()
                    if not batch_row or batch_row["state"] not in {"pending", "retry_pending", "quarantined"}:
                        continue
                    remaining = int(
                        self._conn.execute(
                            "SELECT COUNT(*) FROM summary_batch_events WHERE batch_id=?",
                            (batch_id,),
                        ).fetchone()[0]
                        or 0
                    )
                    if remaining > 0:
                        continue
                    lease_token = clean_text(batch_row["lease_token"], 160)
                    lease_expires = clean_text(batch_row["lease_expires_at"], 40)
                    has_active_lease = bool(lease_token and lease_expires and lease_expires > now)
                    if not has_active_lease:
                        self._conn.execute(
                            """
                            UPDATE summary_batches
                            SET state='completed', memory_id='', last_error='discarded_by_checkpoint_rollback',
                                next_retry_at=NULL, retry_reason='', lease_token='', lease_expires_at=NULL,
                                updated_at=?
                            WHERE id=?
                            """,
                            (now, batch_id),
                        )
                        closed_batch_ids.append(batch_id)
        return {
            "rolled_back": bool(discarded_ids),
            "discarded_count": len(discarded_ids),
            "discarded_ids": discarded_ids,
            "previous_revision": prev_rev,
            "session_revision": new_rev,
            "detached_batch_ids": detached_batch_ids,
            "closed_batch_ids": closed_batch_ids,
            "reason": clean_reason,
        }

    def _checkpoint_scope_filter(
        self,
        session_id: str,
        *,
        scope: str = "",
        bot_id: str = "",
    ) -> tuple[str, list[Any]]:
        where = "session_id=?"
        params: list[Any] = [clean_text(session_id, 200)]
        clean_scope = clean_text(scope, 40)
        if clean_scope:
            where += " AND scope=?"
            params.append(clean_scope)
        bot_clause, bot_params = self._bot_scope_clause(
            "bot_id", clean_text(bot_id, 120), allow_all_when_empty=True
        )
        if bot_clause:
            where += bot_clause
            params.extend(bot_params)
        return where, params

    async def rollback_session_checkpoint(
        self,
        session_id: str,
        *,
        checkpoint_id: str = "",
        keep_checkpoint_id: str = "",
        inclusive: bool = True,
        bot_id: str = "",
        scope: str = "",
        reason: str = "explicit_rollback",
        exclude_checkpoint_id: str = "",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self._rollback_session_checkpoint_sync,
            session_id,
            checkpoint_id,
            keep_checkpoint_id,
            inclusive,
            bot_id,
            scope,
            reason,
            exclude_checkpoint_id,
        )

    def _rollback_session_checkpoint_sync(
        self,
        session_id: str,
        checkpoint_id: str = "",
        keep_checkpoint_id: str = "",
        inclusive: bool = True,
        bot_id: str = "",
        scope: str = "",
        reason: str = "explicit_rollback",
        exclude_checkpoint_id: str = "",
    ) -> dict[str, Any]:
        normalized_session = clean_text(session_id, 200)
        cp_id = clean_text(checkpoint_id, 160)
        keep_cp_id = clean_text(keep_checkpoint_id, 160)
        exclude_cp_id = clean_text(exclude_checkpoint_id, 160)
        if not normalized_session:
            return {
                "rolled_back": False,
                "discarded_count": 0,
                "discarded_ids": [],
                "previous_revision": 0,
                "session_revision": 0,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": clean_text(reason, 80) or "explicit_rollback",
            }
        event_time_sql = _timeline_time_sql()
        base_where, base_params = self._checkpoint_scope_filter(
            normalized_session, scope=scope, bot_id=bot_id,
        )
        with self._lock, self._transaction_sync():
            prev_rev = self._get_session_revision_in_tx(normalized_session)
            candidate_ids: list[str] = []
            already_rolled_back = False
            if cp_id:
                anchor_order = "ASC" if inclusive else "DESC"
                anchor = self._conn.execute(
                    f"""
                    SELECT rowid AS _rid, {event_time_sql} AS _event_time
                    FROM timeline
                    WHERE {base_where}
                      AND COALESCE(checkpoint_discarded_at,'')=''
                      AND llm_checkpoint_id!=''
                      AND llm_checkpoint_id=?
                    ORDER BY _event_time {anchor_order}, rowid {anchor_order}
                    LIMIT 1
                    """,
                    [*base_params, cp_id],
                ).fetchone()
                if anchor is None:
                    discarded_hit = self._conn.execute(
                        f"""
                        SELECT 1 FROM timeline
                        WHERE {base_where}
                          AND COALESCE(checkpoint_discarded_at,'')!=''
                          AND llm_checkpoint_id!=''
                          AND llm_checkpoint_id=?
                        LIMIT 1
                        """,
                        [*base_params, cp_id],
                    ).fetchone()
                    already_rolled_back = discarded_hit is not None
                else:
                    comparator = ">=" if inclusive else ">"
                    exclude_sql = " AND llm_checkpoint_id!=?" if exclude_cp_id else ""
                    extra_params = [exclude_cp_id] if exclude_cp_id else []
                    rows = self._conn.execute(
                        f"""
                        SELECT id
                        FROM timeline
                        WHERE {base_where}
                          AND summarized_at=''
                          AND COALESCE(checkpoint_discarded_at,'')=''
                          AND ({event_time_sql}, rowid) {comparator} (?, ?)
                          {exclude_sql}
                        ORDER BY {event_time_sql} ASC, rowid ASC
                        """,
                        [*base_params, anchor["_event_time"], int(anchor["_rid"]), *extra_params],
                    ).fetchall()
                    candidate_ids = [clean_text(row["id"], 160) for row in rows]
            elif keep_cp_id:
                anchor = self._conn.execute(
                    f"""
                    SELECT rowid AS _rid, {event_time_sql} AS _event_time
                    FROM timeline
                    WHERE {base_where}
                      AND COALESCE(checkpoint_discarded_at,'')=''
                      AND llm_checkpoint_id!=''
                      AND llm_checkpoint_id=?
                    ORDER BY _event_time DESC, rowid DESC
                    LIMIT 1
                    """,
                    [*base_params, keep_cp_id],
                ).fetchone()
                if anchor is not None:
                    exclude_sql = " AND llm_checkpoint_id!=?" if exclude_cp_id else ""
                    extra_params = [exclude_cp_id] if exclude_cp_id else []
                    rows = self._conn.execute(
                        f"""
                        SELECT id
                        FROM timeline
                        WHERE {base_where}
                          AND summarized_at=''
                          AND COALESCE(checkpoint_discarded_at,'')=''
                          AND ({event_time_sql}, rowid) > (?, ?)
                          {exclude_sql}
                        ORDER BY {event_time_sql} ASC, rowid ASC
                        """,
                        [*base_params, anchor["_event_time"], int(anchor["_rid"]), *extra_params],
                    ).fetchall()
                    candidate_ids = [clean_text(row["id"], 160) for row in rows]
            else:
                exclude_sql = " AND llm_checkpoint_id!=?" if exclude_cp_id else ""
                extra_params = [exclude_cp_id] if exclude_cp_id else []
                rows = self._conn.execute(
                    f"""
                    SELECT id
                    FROM timeline
                    WHERE {base_where}
                      AND summarized_at=''
                      AND COALESCE(checkpoint_discarded_at,'')=''
                      AND llm_checkpoint_id!=''
                      {exclude_sql}
                    ORDER BY {event_time_sql} ASC, rowid ASC
                    """,
                    [*base_params, *extra_params],
                ).fetchall()
                candidate_ids = [clean_text(row["id"], 160) for row in rows]

            if not candidate_ids:
                return {
                    "rolled_back": False,
                    "already_rolled_back": already_rolled_back,
                    "discarded_count": 0,
                    "discarded_ids": [],
                    "previous_revision": prev_rev,
                    "session_revision": prev_rev,
                    "detached_batch_ids": [],
                    "closed_batch_ids": [],
                    "reason": clean_text(reason, 80) or "explicit_rollback",
                }
            return self._discard_timeline_rows_in_tx(
                normalized_session,
                candidate_ids,
                reason=reason,
                checkpoint_id=cp_id,
                keep_checkpoint_id=keep_cp_id,
            )

    async def withdraw_timeline_message(
        self,
        session_id: str,
        message_id: Any,
        *,
        reason: str = "message_withdrawn",
        bot_id: str = "",
        scope: str = "",
        recent_limit: int = 50,
    ) -> dict[str, Any]:
        runner = getattr(self, "_run_sync", None) or self._run_recoverable_database_operation
        return await runner(
            self._withdraw_timeline_message_sync,
            session_id,
            message_id,
            reason,
            bot_id,
            scope,
            recent_limit,
        )

    def _withdraw_timeline_message_sync(
        self,
        session_id: str,
        message_id: Any,
        reason: str = "message_withdrawn",
        bot_id: str = "",
        scope: str = "",
        recent_limit: int = 50,
    ) -> dict[str, Any]:
        normalized_session = clean_text(session_id, 200)
        normalized_message_id = clean_text(message_id, 120)
        clean_reason = clean_text(reason, 80) or "message_withdrawn"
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
        safe_limit = max(1, min(200, int(recent_limit or 50)))
        recent_scan_limit = max(safe_limit * 8, 400)
        base_where, base_params = self._checkpoint_scope_filter(
            normalized_session, scope=scope, bot_id=bot_id,
        )
        # Phase 1: locate candidate timeline IDs on a read-only connection without
        # holding self._lock or full-scanning json_extract(metadata, ...).
        candidate_ids: list[str] = []
        already_withdrawn = False
        with self._read_conn_sync() as rconn:
            # Step 1A: fast O(log N) indexed lookup on (session_id, message_id).
            direct_rows = rconn.execute(
                f"""
                SELECT id, checkpoint_discarded_at
                FROM timeline
                WHERE {base_where}
                  AND message_id=?
                ORDER BY rowid DESC
                LIMIT ?
                """,
                [*base_params, normalized_message_id, safe_limit * 2],
            ).fetchall()
            for row in direct_rows:
                row_id = clean_text(row["id"], 160)
                if not row_id:
                    continue
                if clean_text(row["checkpoint_discarded_at"], 40):
                    already_withdrawn = True
                elif len(candidate_ids) < safe_limit:
                    candidate_ids.append(row_id)
            # Step 1B: bounded recent-window fallback for legacy rows whose
            # message_id column is empty and only metadata.message_id was written.
            if not candidate_ids and not already_withdrawn:
                recent_rows = rconn.execute(
                    f"""
                    SELECT id, metadata, checkpoint_discarded_at
                    FROM timeline
                    WHERE {base_where}
                      AND message_id=''
                    ORDER BY occurred_at DESC, created_at DESC
                    LIMIT ?
                    """,
                    [*base_params, recent_scan_limit],
                ).fetchall()
                for row in recent_rows:
                    meta = json_loads(row["metadata"], {})
                    if not isinstance(meta, dict):
                        continue
                    if clean_text(meta.get("message_id"), 120) != normalized_message_id:
                        continue
                    row_id = clean_text(row["id"], 160)
                    if not row_id:
                        continue
                    if clean_text(row["checkpoint_discarded_at"], 40):
                        already_withdrawn = True
                    elif len(candidate_ids) < safe_limit:
                        candidate_ids.append(row_id)
                        if len(candidate_ids) >= safe_limit:
                            break
        if not candidate_ids:
            return {
                "ok": True,
                "withdrawn": False,
                "withdrawn_count": 0,
                "withdrawn_ids": [],
                "already_withdrawn": already_withdrawn,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": clean_reason if already_withdrawn else "not_found",
            }
        # Phase 2: hold the write lock strictly for PK lookup + mutation.
        id_placeholders = ",".join("?" for _ in candidate_ids)
        with self._lock, self._transaction_sync():
            rows = self._conn.execute(
                f"""
                SELECT id, metadata, summarized_at
                FROM timeline
                WHERE id IN ({id_placeholders})
                  AND COALESCE(checkpoint_discarded_at,'')=''
                ORDER BY rowid DESC
                """,
                candidate_ids,
            ).fetchall()
            if not rows:
                return {
                    "ok": True,
                    "withdrawn": False,
                    "withdrawn_count": 0,
                    "withdrawn_ids": [],
                    "already_withdrawn": True,
                    "detached_batch_ids": [],
                    "closed_batch_ids": [],
                    "reason": clean_reason,
                }
            now = utc_now()
            prev_rev = self._get_session_revision_in_tx(normalized_session)
            new_rev = prev_rev + 1
            self._conn.execute(
                """
                INSERT INTO session_revisions(
                    session_id, revision, last_checkpoint_id, context_checkpoints_seen, updated_at
                )
                VALUES(?, ?, '', 0, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    revision=excluded.revision,
                    updated_at=excluded.updated_at
                """,
                (normalized_session, new_rev, now),
            )
            withdrawn_ids: list[str] = []
            for row in rows:
                row_id = clean_text(row["id"], 160)
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}
                meta["withdrawn"] = True
                meta["withdrawn_at"] = now
                meta["withdrawn_reason"] = clean_reason
                meta["checkpoint_discarded_at"] = now
                cur = self._conn.execute(
                    """
                    UPDATE timeline
                    SET checkpoint_discarded_at=?, dedupe_key='', metadata=?
                    WHERE id=? AND COALESCE(checkpoint_discarded_at,'')=''
                    """,
                    (now, json_dumps(redact_sensitive_value(meta)), row_id),
                )
                if cur.rowcount:
                    withdrawn_ids.append(row_id)
            detached_batch_ids: list[str] = []
            closed_batch_ids: list[str] = []
            if withdrawn_ids:
                w_placeholders = ",".join("?" for _ in withdrawn_ids)
                affected_rows = self._conn.execute(
                    f"""
                    SELECT DISTINCT e.batch_id
                    FROM summary_batch_events e
                    JOIN summary_batches b ON b.id=e.batch_id
                    WHERE e.event_id IN ({w_placeholders})
                      AND b.state NOT IN ('completed', 'no_memory')
                    """,
                    withdrawn_ids,
                ).fetchall()
                detached_batch_ids = [
                    clean_text(item["batch_id"], 160)
                    for item in affected_rows
                    if clean_text(item["batch_id"], 160)
                ]
                if detached_batch_ids:
                    b_placeholders = ",".join("?" for _ in detached_batch_ids)
                    self._conn.execute(
                        f"""
                        DELETE FROM summary_batch_events
                        WHERE event_id IN ({w_placeholders})
                          AND batch_id IN ({b_placeholders})
                        """,
                        [*withdrawn_ids, *detached_batch_ids],
                    )
                    for batch_id in detached_batch_ids:
                        batch_row = self._conn.execute(
                            "SELECT state, lease_token, lease_expires_at FROM summary_batches WHERE id=?",
                            (batch_id,),
                        ).fetchone()
                        if not batch_row or batch_row["state"] not in {"pending", "retry_pending", "quarantined"}:
                            continue
                        remaining = int(
                            self._conn.execute(
                                "SELECT COUNT(*) FROM summary_batch_events WHERE batch_id=?",
                                (batch_id,),
                            ).fetchone()[0]
                            or 0
                        )
                        if remaining > 0:
                            continue
                        lease_token = clean_text(batch_row["lease_token"], 160)
                        lease_expires = clean_text(batch_row["lease_expires_at"], 40)
                        has_active_lease = bool(lease_token and lease_expires and lease_expires > now)
                        if not has_active_lease:
                            self._conn.execute(
                                """
                                UPDATE summary_batches
                                SET state='completed', memory_id='', last_error='withdrawn_message',
                                    next_retry_at=NULL, retry_reason='', lease_token='', lease_expires_at=NULL,
                                    updated_at=?
                                WHERE id=?
                                """,
                                (now, batch_id),
                            )
                            closed_batch_ids.append(batch_id)
            return {
                "ok": True,
                "withdrawn": bool(withdrawn_ids),
                "withdrawn_count": len(withdrawn_ids),
                "withdrawn_ids": withdrawn_ids,
                "already_withdrawn": False,
                "previous_revision": prev_rev,
                "session_revision": new_rev,
                "detached_batch_ids": detached_batch_ids,
                "closed_batch_ids": closed_batch_ids,
                "reason": clean_reason,
            }

    async def reconcile_checkpoint_state(
        self,
        session_id: str,
        *,
        current_checkpoint_id: str = "",
        active_context_checkpoints: list[str] | tuple[str, ...] | None = None,
        event_type: str = "user_message",
        message_id: str = "",
        content: str = "",
        bot_id: str = "",
        scope: str = "",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self._reconcile_checkpoint_state_sync,
            session_id,
            current_checkpoint_id,
            active_context_checkpoints,
            event_type,
            message_id,
            content,
            bot_id,
            scope,
        )

    def _reconcile_checkpoint_state_sync(
        self,
        session_id: str,
        current_checkpoint_id: str = "",
        active_context_checkpoints: list[str] | tuple[str, ...] | None = None,
        event_type: str = "user_message",
        message_id: str = "",
        content: str = "",
        bot_id: str = "",
        scope: str = "",
    ) -> dict[str, Any]:
        normalized_session = clean_text(session_id, 200)
        cp_id = clean_text(current_checkpoint_id, 160)
        ctx_cps = (
            [clean_text(item, 160) for item in active_context_checkpoints if clean_text(item, 160)]
            if active_context_checkpoints is not None
            else None
        )
        if not normalized_session or (not cp_id and ctx_cps is None):
            return {
                "rolled_back": False,
                "discarded_count": 0,
                "discarded_ids": [],
                "previous_revision": 0,
                "session_revision": 0,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": "",
            }
        normalized_event_type = clean_text(event_type, 80) or "user_message"
        clean_msg_id = clean_text(message_id, 120)
        clean_content = clean_text(content, 1000)
        event_time_sql = _timeline_time_sql()
        base_where, base_params = self._checkpoint_scope_filter(
            normalized_session, scope=scope, bot_id=bot_id,
        )
        with self._lock, self._transaction_sync():
            state = self._get_session_revision_state_in_tx(normalized_session)
            prev_rev = state["revision"]
            discard_ids: list[str] = []
            rollback_reason = ""
            rollback_target = ""
            rollback_keep = ""
            saw_ctx_cps = bool(ctx_cps)

            # Signal A: current_checkpoint_id already exists on active timeline rows.
            if cp_id:
                matches = self._conn.execute(
                    f"""
                    SELECT id, event_type, message_id, content, rowid AS _rid,
                           {event_time_sql} AS _event_time
                    FROM timeline
                    WHERE {base_where}
                      AND COALESCE(checkpoint_discarded_at,'')=''
                      AND llm_checkpoint_id!=''
                      AND llm_checkpoint_id=?
                    ORDER BY _event_time ASC, rowid ASC
                    """,
                    [*base_params, cp_id],
                ).fetchall()
                if matches:
                    first_match = matches[0]
                    last_match = matches[-1]
                    later_row = self._conn.execute(
                        f"""
                        SELECT 1 FROM timeline
                        WHERE {base_where}
                          AND COALESCE(checkpoint_discarded_at,'')=''
                          AND ({event_time_sql}, rowid) > (?, ?)
                          AND llm_checkpoint_id!=?
                        LIMIT 1
                        """,
                        [*base_params, last_match["_event_time"], int(last_match["_rid"]), cp_id],
                    ).fetchone()
                    has_later_rows = later_row is not None
                    if normalized_event_type == "bot_response":
                        prior_bots = [r for r in matches if clean_text(r["event_type"], 80) == "bot_response"]
                        if prior_bots:
                            exact_dup = (
                                not has_later_rows
                                and any(
                                    (
                                        clean_content
                                        and clean_text(r["content"], 1000) == clean_content
                                    )
                                    or (
                                        not clean_content
                                        and clean_msg_id
                                        and clean_text(r["message_id"], 120) == clean_msg_id
                                    )
                                    for r in prior_bots
                                )
                            )
                            if not exact_dup:
                                anchor = prior_bots[0]
                                rows = self._conn.execute(
                                    f"""
                                    SELECT id FROM timeline
                                    WHERE {base_where}
                                      AND summarized_at=''
                                      AND COALESCE(checkpoint_discarded_at,'')=''
                                      AND ({event_time_sql}, rowid) >= (?, ?)
                                    ORDER BY {event_time_sql} ASC, rowid ASC
                                    """,
                                    [*base_params, anchor["_event_time"], int(anchor["_rid"])],
                                ).fetchall()
                                discard_ids.extend(clean_text(r["id"], 160) for r in rows)
                                rollback_reason = "checkpoint_bot_response_regenerated"
                                rollback_target = cp_id
                    else:
                        has_bot_reply = any(
                            clean_text(r["event_type"], 80) == "bot_response" for r in matches
                        )
                        user_rows = [
                            r for r in matches if clean_text(r["event_type"], 80) == "user_message"
                        ]
                        content_changed = bool(
                            clean_content
                            and user_rows
                            and all(clean_text(r["content"], 1000) != clean_content for r in user_rows)
                        )
                        message_id_changed = bool(
                            clean_msg_id
                            and user_rows
                            and all(
                                clean_text(r["message_id"], 120)
                                and clean_text(r["message_id"], 120) != clean_msg_id
                                for r in user_rows
                            )
                        )
                        if has_bot_reply or has_later_rows or content_changed or message_id_changed:
                            rows = self._conn.execute(
                                f"""
                                SELECT id FROM timeline
                                WHERE {base_where}
                                  AND summarized_at=''
                                  AND COALESCE(checkpoint_discarded_at,'')=''
                                  AND ({event_time_sql}, rowid) >= (?, ?)
                                ORDER BY {event_time_sql} ASC, rowid ASC
                                """,
                                [*base_params, first_match["_event_time"], int(first_match["_rid"])],
                            ).fetchall()
                            discard_ids.extend(clean_text(r["id"], 160) for r in rows)
                            rollback_reason = "checkpoint_reseen_regenerate"
                            rollback_target = cp_id

            # Signal B: req.contexts checkpoint trail restored an earlier checkpoint.
            if ctx_cps is not None:
                if ctx_cps:
                    anchor_cp = ""
                    anchor_row = None
                    for candidate_cp in reversed(ctx_cps):
                        found = self._conn.execute(
                            f"""
                            SELECT rowid AS _rid, {event_time_sql} AS _event_time
                            FROM timeline
                            WHERE {base_where}
                              AND COALESCE(checkpoint_discarded_at,'')=''
                              AND llm_checkpoint_id!=''
                              AND llm_checkpoint_id=?
                            ORDER BY _event_time DESC, rowid DESC
                            LIMIT 1
                            """,
                            [*base_params, candidate_cp],
                        ).fetchone()
                        if found is not None:
                            anchor_cp = candidate_cp
                            anchor_row = found
                            break
                    if anchor_row is not None:
                        exclude_sql = " AND llm_checkpoint_id!=?" if cp_id else ""
                        extra_params = [cp_id] if cp_id else []
                        tail_rows = self._conn.execute(
                            f"""
                            SELECT id FROM timeline
                            WHERE {base_where}
                              AND summarized_at=''
                              AND COALESCE(checkpoint_discarded_at,'')=''
                              AND llm_checkpoint_id!=''
                              AND ({event_time_sql}, rowid) > (?, ?)
                              {exclude_sql}
                            ORDER BY {event_time_sql} ASC, rowid ASC
                            """,
                            [*base_params, anchor_row["_event_time"], int(anchor_row["_rid"]), *extra_params],
                        ).fetchall()
                        tail_ids = [clean_text(r["id"], 160) for r in tail_rows if clean_text(r["id"], 160)]
                        if tail_ids:
                            discard_ids.extend(tail_ids)
                            if not rollback_reason:
                                rollback_reason = "earlier_checkpoint_restored"
                            rollback_keep = anchor_cp
                elif not discard_ids and state["context_checkpoints_seen"]:
                    # Host previously supplied context checkpoints and now explicitly
                    # cleared conversation history back to empty before regenerating.
                    exclude_sql = " AND llm_checkpoint_id!=?" if cp_id else ""
                    extra_params = [cp_id] if cp_id else []
                    tail_rows = self._conn.execute(
                        f"""
                        SELECT id FROM timeline
                        WHERE {base_where}
                          AND summarized_at=''
                          AND COALESCE(checkpoint_discarded_at,'')=''
                          AND llm_checkpoint_id!=''
                          {exclude_sql}
                        ORDER BY {event_time_sql} ASC, rowid ASC
                        """,
                        [*base_params, *extra_params],
                    ).fetchall()
                    tail_ids = [clean_text(r["id"], 160) for r in tail_rows if clean_text(r["id"], 160)]
                    if tail_ids:
                        discard_ids.extend(tail_ids)
                        if not rollback_reason:
                            rollback_reason = "context_history_cleared"

            if discard_ids:
                return self._discard_timeline_rows_in_tx(
                    normalized_session,
                    discard_ids,
                    reason=rollback_reason or "checkpoint_rollback",
                    checkpoint_id=rollback_target,
                    keep_checkpoint_id=rollback_keep,
                    next_checkpoint_id=cp_id,
                    mark_context_checkpoints_seen=saw_ctx_cps,
                )

            self._touch_session_checkpoint_state_in_tx(
                normalized_session,
                last_checkpoint_id=cp_id,
                context_checkpoints_seen=saw_ctx_cps,
            )
            return {
                "rolled_back": False,
                "discarded_count": 0,
                "discarded_ids": [],
                "previous_revision": prev_rev,
                "session_revision": prev_rev,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": "",
            }

    async def record_summary_failure(
        self,
        *,
        session_id: str,
        scope: str,
        start_timeline_id: str,
        end_timeline_id: str,
        error: str,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        return await self._run_sync(
            self._record_summary_failure_sync,
            session_id,
            scope,
            start_timeline_id,
            end_timeline_id,
            error,
            metadata or {},
        )

    def _record_summary_failure_sync(
        self,
        session_id: str,
        scope: str,
        start_timeline_id: str,
        end_timeline_id: str,
        error: str,
        metadata: dict[str, Any],
    ) -> int:
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO summary_failures(
                    session_id, scope, start_timeline_id, end_timeline_id,
                    retry_count, last_error, metadata, created_at, updated_at
                )
                VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    scope=excluded.scope,
                    start_timeline_id=excluded.start_timeline_id,
                    end_timeline_id=excluded.end_timeline_id,
                    retry_count=summary_failures.retry_count + 1,
                    last_error=excluded.last_error,
                    metadata=excluded.metadata,
                    updated_at=excluded.updated_at
                """,
                (
                    clean_text(session_id, 200),
                    clean_text(scope, 40),
                    clean_text(start_timeline_id, 120),
                    clean_text(end_timeline_id, 120),
                    clean_text(redact_sensitive_text(error), 1000),
                    json_dumps(redact_sensitive_value(metadata)),
                    now,
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT retry_count FROM summary_failures WHERE session_id=?",
                (clean_text(session_id, 200),),
            ).fetchone()
            self._conn.commit()
        return int(row["retry_count"] if row else 1)

    async def get_summary_failure(self, session_id: str) -> dict[str, Any] | None:
        return await self._run_sync(self._get_summary_failure_sync, session_id)

    def _get_summary_failure_sync(self, session_id: str) -> dict[str, Any] | None:
        cleaned = clean_text(session_id, 200)
        if not cleaned:
            return None
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT * FROM summary_failures WHERE session_id=?",
                (cleaned,),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        raw_meta = data.get("metadata")
        data["metadata"] = json_loads(raw_meta, {}) if isinstance(raw_meta, str) else (raw_meta or {})
        return data

    async def clear_summary_failure(self, session_id: str) -> bool:
        return await self._run_sync(self._clear_summary_failure_sync, session_id)

    async def mark_summary_failure_dead_letter(self, session_id: str, max_retries: int) -> bool:
        return await self._run_sync(
            self._mark_summary_failure_dead_letter_sync,
            session_id,
            max_retries,
        )

    async def mark_summary_failure_cooldown(
        self,
        session_id: str,
        max_retries: int,
        cooldown_seconds: int,
        state: str = "transient_cooldown",
    ) -> bool:
        return await self._run_sync(
            self._mark_summary_failure_state_sync,
            session_id,
            clean_text(state, 40) or "transient_cooldown",
            {
                "max_retries": max(1, int(max_retries or 1)),
                "cooldown_seconds": max(0, int(cooldown_seconds or 0)),
                "cooldown_at": utc_now(),
            },
        )

    def _mark_summary_failure_dead_letter_sync(self, session_id: str, max_retries: int) -> bool:
        return self._mark_summary_failure_state_sync(
            session_id,
            "dead_letter",
            {
                "max_retries": max(1, int(max_retries or 1)),
                "dead_letter_at": utc_now(),
            },
        )

    def _mark_summary_failure_state_sync(
        self,
        session_id: str,
        state: str,
        extra_metadata: dict[str, Any],
    ) -> bool:
        session_id = clean_text(session_id, 200)
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT metadata FROM summary_failures WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if not row:
                    return False
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata.update(extra_metadata or {})
                metadata["state"] = clean_text(state, 40)
                cur = self._conn.execute(
                    "UPDATE summary_failures SET metadata=?, updated_at=? WHERE session_id=?",
                    (json_dumps(metadata), utc_now(), session_id),
                )
                return cur.rowcount > 0

    def _clear_summary_failure_sync(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM summary_failures WHERE session_id=?",
                (clean_text(session_id, 200),),
            )
            self._conn.commit()
        return int(cur.rowcount or 0) > 0

    async def create_cross_window_thread(
        self,
        *,
        from_session: str,
        to_session: str,
        topic: str,
        content: str,
        visibility: str = "shareable",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await self._run_sync(
            self._create_cross_window_thread_sync,
            from_session,
            to_session,
            topic,
            content,
            visibility,
            metadata or {},
        )

    def _create_cross_window_thread_sync(
        self,
        from_session: str,
        to_session: str,
        topic: str,
        content: str,
        visibility: str,
        metadata: dict[str, Any],
    ) -> str:
        now = utc_now()
        row_id = new_id("thread")
        topic = redact_sensitive_text(topic)
        content = redact_sensitive_text(content)
        metadata = redact_sensitive_value(metadata)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cross_window_threads(
                    id, status, from_session, to_session, topic, content,
                    visibility, metadata, created_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row_id,
                    "open",
                    clean_text(from_session, 200),
                    clean_text(to_session, 200),
                    clean_text(topic, 200),
                    clean_text(content, 4000),
                    clean_text(visibility, 40),
                    json_dumps(metadata),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return row_id

    async def list_cross_window_threads(
        self,
        status: str = "open",
        limit: int = 20,
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        return await self._run_sync(self._list_cross_window_threads_sync, status, limit, session_id)

    def _list_cross_window_threads_sync(
        self,
        status: str,
        limit: int,
        session_id: str,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if status and status != "all":
            where += " AND status=?"
            params.append(status)
        if session_id:
            where += " AND (from_session=? OR to_session=?)"
            params.extend([session_id, session_id])
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM cross_window_threads
                WHERE {where}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def update_cross_window_thread_status(self, thread_id: str, status: str) -> bool:
        return await self._run_sync(self._update_cross_window_thread_status_sync, thread_id, status)

    def _update_cross_window_thread_status_sync(self, thread_id: str, status: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE cross_window_threads SET status=?, updated_at=? WHERE id=?",
                (clean_text(status, 40), utc_now(), clean_text(thread_id, 120)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def add_injection_log(
        self,
        *,
        session_id: str,
        scope: str,
        query: str,
        selected_memory_ids: list[str],
        blocked_reasons: list[dict[str, Any]],
        injection_chars: int,
        retrieval_info: dict[str, Any] | None = None,
        user_id: str = "",
        bot_id: str = "",
    ) -> str:
        return await self._run_sync(
            self._add_injection_log_sync,
            session_id,
            scope,
            query,
            selected_memory_ids,
            blocked_reasons,
            injection_chars,
            retrieval_info,
            user_id,
            bot_id,
        )

    @staticmethod
    def _compact_blocked_reasons(blocked_reasons: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """Persist compact ID + reason summaries instead of 30 full rejected memory bodies."""
        compact: list[dict[str, Any]] = []
        for item in (blocked_reasons or [])[:30]:
            if isinstance(item, dict):
                mem_id = clean_text(item.get("id"), 120)
                reason = clean_text(item.get("reason"), 120)
                entry: dict[str, Any] = {"id": mem_id, "reason": reason}
                if not mem_id:
                    note = clean_text(item.get("content"), 60)
                    if note:
                        entry["content"] = note
                compact.append(entry)
            else:
                reason = clean_text(item, 120)
                if reason:
                    compact.append({"id": "", "reason": reason})
        return compact

    def _add_injection_log_sync(
        self,
        session_id: str,
        scope: str,
        query: str,
        selected_memory_ids: list[str],
        blocked_reasons: list[dict[str, Any]],
        injection_chars: int,
        retrieval_info: dict[str, Any] | None = None,
        user_id: str = "",
        bot_id: str = "",
    ) -> str:
        row_id = new_id("inj")
        compact_blocked = self._compact_blocked_reasons(blocked_reasons)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO injection_logs(
                    id, session_id, user_id, bot_id, scope, query,
                    selected_memory_ids, blocked_reasons, retrieval_info, injection_chars, created_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row_id,
                    clean_text(session_id, 200),
                    clean_text(user_id, 120),
                    clean_text(bot_id, 120),
                    clean_text(scope, 40),
                    clean_text(redact_sensitive_text(query), 1000),
                    json_dumps(selected_memory_ids),
                    json_dumps(redact_sensitive_value(compact_blocked)),
                    json_dumps(redact_sensitive_value(retrieval_info or {})),
                    max(0, int(injection_chars or 0)),
                    utc_now(),
                ),
            )
            self._conn.commit()
        return row_id

    async def recent_injection_logs(
        self,
        limit: int = 10,
        scope: str = "",
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        return await self._run_sync(self._recent_injection_logs_sync, limit, scope, session_id)

    def _recent_injection_logs_sync(self, limit: int, scope: str, session_id: str) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if scope:
            where += " AND scope=?"
            params.append(scope)
        if session_id:
            where += " AND session_id=?"
            params.append(session_id)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM injection_logs
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["selected_memory_ids"] = json_loads(item.get("selected_memory_ids"), [])
            item["blocked_reasons"] = json_loads(item.get("blocked_reasons"), [])
            item["retrieval_info"] = json_loads(item.get("retrieval_info"), {})
            result.append(item)
        return result

    async def apply_fuzzy_correction_mutation(
        self,
        memory_id: str,
        *,
        expected_version: str = "",
        replacement_record: MemoryRecord | None = None,
        new_validity_status: str = "superseded",
        new_valid_to: str = "",
        new_lifecycle: str | None = None,
        metadata_updates: Any = None,
        now_iso: str = "",
    ) -> dict[str, Any]:
        """Atomically supersede/rectify/retract one active memory via SQLite CAS."""
        return await self._run_recoverable_database_operation(
            self._apply_fuzzy_correction_mutation_sync,
            memory_id,
            expected_version,
            replacement_record,
            new_validity_status,
            new_valid_to,
            new_lifecycle,
            dict(metadata_updates or {}),
            now_iso,
        )

    def _apply_fuzzy_correction_mutation_sync(
        self,
        memory_id: str,
        expected_version: str,
        replacement_record: MemoryRecord | None,
        new_validity_status: str,
        new_valid_to: str,
        new_lifecycle: str | None,
        metadata_updates: dict[str, Any],
        now_iso: str,
    ) -> dict[str, Any]:
        from ..memory_revision import memory_ref

        target_id = clean_text(memory_id, 160)
        if not target_id:
            return {"ok": False, "code": "not_found"}
        ts = clean_text(now_iso, 64) or utc_now()
        mutated_core = False
        with self._lock, self._transaction_sync():
            row = self._conn.execute(
                "SELECT * FROM memories WHERE id=?", (target_id,)
            ).fetchone()
            if row is None:
                return {"ok": False, "code": "not_found"}
            existing = MemoryRecord.from_row(row)
            if (
                clean_text(existing.validity_status, 32).lower() != "active"
                or clean_text(existing.lifecycle, 32).lower() == "archived"
            ):
                return {"ok": False, "code": "revision_conflict"}
            if expected_version and memory_ref(existing)["version"] != expected_version:
                return {"ok": False, "code": "revision_conflict"}

            old_meta = dict(existing.metadata) if isinstance(existing.metadata, dict) else {}
            old_meta.update(metadata_updates)
            if (
                new_lifecycle == "archived"
                and existing.memory_type in getattr(self, "PROFILE_MEMORY_TYPES", ())
            ):
                old_meta.setdefault("profile_state", "superseded")
                old_meta.setdefault("profile_status", "superseded")
            existing.metadata = old_meta
            existing.validity_status = clean_text(new_validity_status, 32) or "superseded"
            existing.valid_to = clean_text(new_valid_to, 64) or ts
            if new_lifecycle is not None:
                existing.lifecycle = clean_text(new_lifecycle, 40) or existing.lifecycle
            existing.updated_at = ts

            self._write_memory_record_sync(existing)
            new_mem_id = ""
            if replacement_record is not None:
                replacement_record.ensure_defaults()
                self._write_memory_record_sync(replacement_record)
                new_mem_id = replacement_record.id
            mutated_core = (
                clean_text(existing.memory_type, 80).lower() == "core_memory"
                or bool(old_meta.get("core_memory"))
            )
        if mutated_core:
            self._notify_core_memory_mutation_sync(reason="fuzzy_correction_cascade")
        return {
            "ok": True,
            "old_memory_id": existing.id,
            "new_memory_id": new_mem_id,
        }

    async def requeue_summary_batches_for_memories(
        self,
        stale_summary_ids: Any,
    ) -> list[str]:
        """Re-queue completed summary_batches whose generated summaries became stale."""
        ids = [clean_text(mid, 120) for mid in (stale_summary_ids or ()) if clean_text(mid, 120)]
        if not ids:
            return []
        return await self._run_recoverable_database_operation(
            self._requeue_summary_batches_for_memories_sync,
            ids,
        )

    def _requeue_summary_batches_for_memories_sync(self, stale_ids: list[str]) -> list[str]:
        requeued: list[str] = []
        now = utc_now()
        with self._lock, self._transaction_sync():
            if not self._table_exists_sync("summary_batches"):
                return []
            placeholders = ",".join("?" for _ in stale_ids)
            rows = self._conn.execute(
                f"""
                SELECT id FROM summary_batches
                WHERE memory_id IN ({placeholders})
                  AND state IN ('completed', 'no_memory')
                """,
                stale_ids,
            ).fetchall()
            batch_ids = [clean_text(r["id"], 160) for r in rows if clean_text(r["id"], 160)]
            if not batch_ids:
                return []
            has_batch_events = self._table_exists_sync("summary_batch_events")
            for bid in batch_ids:
                if has_batch_events:
                    ev_rows = self._conn.execute(
                        "SELECT event_id FROM summary_batch_events WHERE batch_id=?",
                        (bid,),
                    ).fetchall()
                    ev_ids = [clean_text(r["event_id"], 160) for r in ev_rows if clean_text(r["event_id"], 160)]
                    if not ev_ids:
                        continue
                    ev_ph = ",".join("?" for _ in ev_ids)
                    self._conn.execute(
                        f"UPDATE timeline SET summarized_at='' WHERE id IN ({ev_ph})",
                        ev_ids,
                    )
                self._conn.execute(
                    """
                    UPDATE summary_batches
                    SET state='pending', memory_id='', last_error='',
                        next_retry_at=NULL, retry_reason='fuzzy_correction_stale_refresh',
                        lease_token='', lease_expires_at=NULL, updated_at=?
                    WHERE id=?
                    """,
                    (now, bid),
                )
                requeued.append(bid)
        return requeued

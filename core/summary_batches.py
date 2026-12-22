"""Durable summary work: event ownership, bounded calls and per-batch recovery."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import clean_text, json_dumps, json_loads, utc_now
from .sensitive_data import redact_sensitive_text, redact_sensitive_value


class SummarySessionRevisionMismatchError(RuntimeError):
    """Raised when a session rolled back while a summary batch was in flight."""

    def __init__(
        self,
        message: str = "summary batch aborted because session checkpoint rolled back",
        *,
        batch_id: str = "",
        session_id: str = "",
        expected_revision: int = 0,
        current_revision: int = 0,
        reason: str = "session_revision_mismatch",
    ) -> None:
        super().__init__(message)
        self.batch_id = clean_text(batch_id, 160)
        self.session_id = clean_text(session_id, 200)
        self.expected_revision = int(expected_revision)
        self.current_revision = int(current_revision)
        self.reason = clean_text(reason, 80) or "session_revision_mismatch"


class SummaryBatchStore:
    """Batch queue state; the store owns the transaction and the clock."""

    BUDGET_RETRY_REASON = "budget"
    TRANSIENT_RETRY_REASON = "transient"
    TRANSIENT_EXHAUSTED_REASON = "transient_exhausted"
    QUOTA_EXHAUSTED_REASON = "quota_exhausted"
    CIRCUIT_OPEN_RETRY_REASON = "circuit_open"
    DAILY_BUDGET_RETRY_REASON = "daily_budget"
    NON_RECOVERABLE_QUARANTINE_REASONS = frozenset({
        TRANSIENT_EXHAUSTED_REASON,
        QUOTA_EXHAUSTED_REASON,
    })

    @contextmanager
    def _summary_read_conn(self):
        """Use the store's non-blocking dedicated reader when available."""
        read_conn = getattr(self, "_read_conn_sync", None)
        if callable(read_conn):
            with read_conn() as conn:
                yield conn
            return
        with self._lock:
            yield self._conn

    async def _run_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        """Execute a synchronous DB operation off-loop under the store's close barrier."""
        guard = getattr(self, "_guard_operation_sync", None)
        if callable(guard):
            return await asyncio.to_thread(guard, operation, *args, **kwargs)
        return await asyncio.to_thread(operation, *args, **kwargs)

    @staticmethod
    def _summary_content_clause(*, unsummarized: bool = False, all_timeline_nonempty: bool = False) -> str:
        pending = (
            "AND t.summarized_at='' AND COALESCE(t.checkpoint_discarded_at,'')=''"
            if unsummarized
            else "AND COALESCE(t.checkpoint_discarded_at,'')=''"
        )
        if all_timeline_nonempty:
            return f"""EXISTS(SELECT 1 FROM summary_batch_events e JOIN timeline t ON t.id=e.event_id
                WHERE e.batch_id=b.id {pending})"""
        return f"""EXISTS(SELECT 1 FROM summary_batch_events e JOIN timeline t ON t.id=e.event_id
            WHERE e.batch_id=b.id {pending}
              AND trim(COALESCE(t.content,''),char(9)||char(10)||char(13)||' ')<>'')"""

    @classmethod
    def _due_clause(cls, alias: str = "") -> str:
        """The single definition of "this batch may be dispatched now".

        ``next_retry_at`` is NULL for a batch that was never scheduled (or was
        explicitly released) and a deadline otherwise.  The predicate lives
        here so no caller can write its own comparison: the previous
        ``next_retry_at <= ?`` form compared the empty-string default as
        "always due", which made the queue re-select a batch on every message.

        A budget deferral is the one deadline that can lapse early: its
        duration is derived from the sliding hourly window, so when that window
        is empty again the batch must become dispatchable immediately instead
        of waiting out a timestamp that no longer describes reality.
        """
        prefix = f"{clean_text(alias, 40)}." if clean_text(alias, 40) else ""
        return (
            f"(({prefix}next_retry_at IS NULL OR {prefix}next_retry_at <= ?"
            f" OR ({prefix}retry_reason='{cls.BUDGET_RETRY_REASON}' AND NOT EXISTS("
            f"SELECT 1 FROM summary_batch_calls budget_call"
            f" WHERE budget_call.session_id={prefix}session_id"
            f" AND budget_call.automatic=1 AND budget_call.attempted_at>?)))"
            f" AND (COALESCE({prefix}lease_token,'')='' OR {prefix}lease_expires_at IS NULL"
            f" OR {prefix}lease_expires_at<=?))"
        )

    @staticmethod
    def _due_params() -> list[str]:
        """Parameters matching ``_due_clause`` in order."""
        now = datetime.now(timezone.utc)
        return [
            utc_now(),
            (now - timedelta(hours=1)).isoformat(timespec='seconds'),
            utc_now(),
        ]

    def _initialize_summary_batches(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS summary_batches (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, scope TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', automatic_calls INTEGER NOT NULL DEFAULT 0,
                repair_used INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT DEFAULT NULL,
                retry_reason TEXT NOT NULL DEFAULT '',
                lease_token TEXT NOT NULL DEFAULT '', lease_expires_at TEXT DEFAULT NULL,
                leased_session_revision INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}',
                memory_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_summary_batches_queue
                ON summary_batches(session_id, state, next_retry_at);
            CREATE INDEX IF NOT EXISTS idx_summary_batches_global_queue
                ON summary_batches(state, next_retry_at, created_at, id, session_id);
            CREATE INDEX IF NOT EXISTS idx_summary_batches_state_updated
                ON summary_batches(state, updated_at);
            CREATE TABLE IF NOT EXISTS summary_batch_events (
                event_id TEXT PRIMARY KEY REFERENCES timeline(id) ON DELETE CASCADE,
                batch_id TEXT NOT NULL REFERENCES summary_batches(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_summary_batch_events_batch ON summary_batch_events(batch_id);
            CREATE TABLE IF NOT EXISTS summary_batch_calls (
                id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES summary_batches(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL, attempted_at TEXT NOT NULL, automatic INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_summary_batch_calls_budget
                ON summary_batch_calls(session_id, automatic, attempted_at);
        """)

    def _ensure_summary_batch_indexes_sync(self) -> None:
        """Idempotently create indexes needed by both local and global queues."""
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_summary_batches_queue "
            "ON summary_batches(session_id, state, next_retry_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_summary_batches_global_queue "
            "ON summary_batches(state, next_retry_at, created_at, id, session_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_summary_batches_state_updated "
            "ON summary_batches(state, updated_at)"
        )

    def _migrate_summary_batch_retry_state_sync(self) -> None:
        """Bring legacy batch rows to the nullable retry state.

        Existing databases were created with ``next_retry_at NOT NULL DEFAULT
        ''``, and SQLite cannot drop a NOT NULL constraint in place, so those
        tables are rebuilt.  ``retry_reason`` is added afterwards, and legacy
        empty strings are normalized to NULL because the empty string was the
        value that made the queue predicate compare as "always due".
        """
        columns = [
            row
            for row in self._conn.execute("PRAGMA table_info(summary_batches)").fetchall()
        ]
        if not columns:
            return
        retry_column = next(
            (row for row in columns if clean_text(row["name"], 40) == "next_retry_at"),
            None,
        )
        if retry_column is None:
            return
        if int(retry_column["notnull"] or 0) == 1:
            self._rebuild_summary_batches_nullable_retry_sync(columns)
            # The rebuild recreates the table with ``retry_reason`` already in
            # place, so the snapshot taken before it is stale: re-read the
            # columns or the follow-up ALTER would fail with "duplicate column
            # name" on exactly the legacy shape this method exists to fix.
            columns = [
                row
                for row in self._conn.execute("PRAGMA table_info(summary_batches)").fetchall()
            ]
        if not any(clean_text(row["name"], 40) == "retry_reason" for row in columns):
            self._conn.execute(
                "ALTER TABLE summary_batches ADD COLUMN retry_reason TEXT NOT NULL DEFAULT ''"
            )
            self._conn.commit()
            columns = self._conn.execute("PRAGMA table_info(summary_batches)").fetchall()
        existing_names = {clean_text(row["name"], 40) for row in columns}
        if "lease_token" not in existing_names:
            self._conn.execute(
                "ALTER TABLE summary_batches ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''"
            )
        if "lease_expires_at" not in existing_names:
            self._conn.execute(
                "ALTER TABLE summary_batches ADD COLUMN lease_expires_at TEXT DEFAULT NULL"
            )
        if "leased_session_revision" not in existing_names:
            self._conn.execute(
                "ALTER TABLE summary_batches ADD COLUMN leased_session_revision INTEGER NOT NULL DEFAULT 0"
            )
        if self._conn.execute(
            "SELECT COUNT(*) FROM summary_batches WHERE next_retry_at=''"
        ).fetchone()[0]:
            self._conn.execute(
                "UPDATE summary_batches SET next_retry_at=NULL WHERE next_retry_at=''"
            )
            self._conn.commit()
        # The table may have been rebuilt above, or created by an older
        # release without the global recovery index.
        self._ensure_summary_batch_indexes_sync()
        self._conn.commit()

    def _rebuild_summary_batches_nullable_retry_sync(self, columns: list[Any]) -> None:
        copy_columns = [
            "id",
            "session_id",
            "scope",
            "state",
            "automatic_calls",
            "repair_used",
            "next_retry_at",
            "last_error",
            "metadata",
            "memory_id",
            "created_at",
            "updated_at",
        ]
        if any(clean_text(row["name"], 40) == "retry_reason" for row in columns):
            copy_columns.append("retry_reason")
        for optional_column in ("lease_token", "lease_expires_at", "leased_session_revision"):
            if any(clean_text(row["name"], 40) == optional_column for row in columns):
                copy_columns.append(optional_column)
        target_columns = ", ".join(
            "NULLIF(next_retry_at, '')" if name == "next_retry_at" else name
            for name in copy_columns
        )
        self._conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self._transaction_sync():
                self._conn.execute("""
                    CREATE TABLE summary_batches_nullable_retry (
                        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, scope TEXT NOT NULL,
                        state TEXT NOT NULL DEFAULT 'pending', automatic_calls INTEGER NOT NULL DEFAULT 0,
                        repair_used INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT DEFAULT NULL,
                        retry_reason TEXT NOT NULL DEFAULT '',
                        lease_token TEXT NOT NULL DEFAULT '', lease_expires_at TEXT DEFAULT NULL,
                        leased_session_revision INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}',
                        memory_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    )
                """)
                self._conn.execute(
                    f"INSERT INTO summary_batches_nullable_retry({', '.join(copy_columns)}) "
                    f"SELECT {target_columns} FROM summary_batches"
                )
                self._conn.execute("DROP TABLE summary_batches")
                self._conn.execute(
                    "ALTER TABLE summary_batches_nullable_retry RENAME TO summary_batches"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_summary_batches_queue "
                    "ON summary_batches(session_id, state, next_retry_at)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_summary_batches_global_queue "
                    "ON summary_batches(state, next_retry_at, created_at, id, session_id)"
                )
        finally:
            self._conn.execute("PRAGMA foreign_keys=ON")

    def _create_summary_batch_sync(self, session_id, scope, rows, metadata=None):
        ids = [str(row['id']) for row in rows]
        batch_id = 'sb_' + hashlib.sha256(json_dumps([session_id, ids]).encode('utf-8')).hexdigest()[:32]
        now = utc_now()
        current_rev = self._session_revision_for_summary_in_tx(session_id)
        self._conn.execute(
            'INSERT OR IGNORE INTO summary_batches(id,session_id,scope,leased_session_revision,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
            (batch_id, session_id, scope, current_rev, json_dumps(redact_sensitive_value(metadata or {})), now, now),
        )
        for event_id in ids:
            self._conn.execute(
                'INSERT OR IGNORE INTO summary_batch_events(event_id,batch_id) VALUES(?,?)',
                (event_id, batch_id),
            )
        return batch_id

    async def create_summary_batch(self, session_id, scope, rows, metadata=None):
        def create():
            with self._lock, self._transaction_sync():
                for row in rows:
                    source = self._conn.execute(
                        "SELECT session_id,scope,summarized_at,COALESCE(checkpoint_discarded_at,'') AS checkpoint_discarded_at "
                        "FROM timeline WHERE id=?",
                        (row['id'],),
                    ).fetchone()
                    if (
                        not source
                        or source['session_id'] != session_id
                        or source['scope'] != scope
                        or source['summarized_at']
                        or source['checkpoint_discarded_at']
                    ):
                        raise ValueError('summary event is outside the pending session')
                return self._create_summary_batch_sync(session_id, scope, rows, metadata=metadata)
        return await self._run_sync(create)

    async def migrate_summary_failure(self, session_id: str, max_calls: int, cooldown: int = 0) -> None:
        """Import the old session blocker once; preserve its candidate and raw events."""
        def migrate():
            with self._lock, self._transaction_sync():
                failure = self._conn.execute('SELECT * FROM summary_failures WHERE session_id=?', (session_id,)).fetchone()
                if not failure:
                    return
                bounds = [self._conn.execute('''SELECT occurred_at,created_at,id,
                          COALESCE(julianday(NULLIF(occurred_at,'')),julianday(NULLIF(created_at,'')),0) AS event_time
                          FROM timeline WHERE id=? AND session_id=?''',
                          (failure[key], session_id)).fetchone() for key in ('start_timeline_id', 'end_timeline_id')]
                if all(bounds):
                    bounds.sort(key=lambda bound: (float(bound['event_time']), bound['created_at'], bound['id']))
                    rows = self._conn.execute('''SELECT * FROM timeline t WHERE session_id=? AND scope=? AND summarized_at=''
                        AND COALESCE(t.checkpoint_discarded_at,'')=''
                        AND (COALESCE(julianday(NULLIF(t.occurred_at,'')),julianday(NULLIF(t.created_at,'')),0),t.created_at,t.id) >= (?,?,?)
                        AND (COALESCE(julianday(NULLIF(t.occurred_at,'')),julianday(NULLIF(t.created_at,'')),0),t.created_at,t.id) <= (?,?,?)
                        AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=t.id)
                        ORDER BY COALESCE(julianday(NULLIF(t.occurred_at,'')),julianday(NULLIF(t.created_at,'')),0),t.created_at,t.id''',
                        (session_id, failure['scope'], bounds[0]['event_time'], bounds[0]['created_at'], bounds[0]['id'],
                         bounds[1]['event_time'], bounds[1]['created_at'], bounds[1]['id'])).fetchall()
                else:
                    # Never guess a range when a legacy boundary was deleted.
                    rows = []
                metadata = json_loads(failure['metadata'], {})
                metadata = metadata if isinstance(metadata, dict) else {}
                metadata.update(legacy_retry_count=failure['retry_count'], legacy_failure=True,
                                start_timeline_id=failure['start_timeline_id'], end_timeline_id=failure['end_timeline_id'])
                batch_id = self._create_summary_batch_sync(session_id, failure['scope'], rows, metadata)
                is_evidence = metadata.get('state') == 'evidence_quarantine'
                due = metadata.get('cooldown_at') or failure['updated_at']
                try:
                    due = (datetime.fromisoformat(due) + timedelta(seconds=int(metadata.get('cooldown_seconds', cooldown)))).isoformat(timespec='seconds')
                except (ValueError, TypeError):
                    due = utc_now()
                self._conn.execute('''UPDATE summary_batches SET state=?,automatic_calls=?,next_retry_at=?,retry_reason='',last_error=?
                    WHERE id=?''', ('retry_pending' if rows else 'quarantined', max(0, max_calls - 1), due,
                                    'repair:旧批次需要纠正引用、移除无来源的结论并同步修正正文。' if is_evidence else failure['last_error'], batch_id))
                self._conn.execute('DELETE FROM summary_failures WHERE session_id=?', (session_id,))
        await self._run_sync(migrate)

    async def get_summary_batch(self, batch_id: str):
        def read():
            with self._lock:
                row = self._conn.execute('SELECT * FROM summary_batches WHERE id=?', (batch_id,)).fetchone()
                return dict(row) if row else None
        return await self._run_sync(read)

    async def get_due_summary_batch(
        self,
        batch_id: str,
        *,
        session_id: str,
        scope: str,
    ) -> dict[str, Any] | None:
        """Read one named batch only when it still belongs to the due queue."""
        normalized_id = clean_text(batch_id, 160)
        normalized_session = clean_text(session_id, 200)
        normalized_scope = clean_text(scope, 40).lower()
        if not normalized_id or not normalized_session or normalized_scope not in {"private", "group"}:
            return None

        def read():
            with self._lock:
                row = self._conn.execute(
                    f"""SELECT b.* FROM summary_batches b
                        WHERE b.id=? AND b.session_id=? AND b.scope=?
                          AND b.state IN ('pending','retry_pending')
                          AND EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.batch_id=b.id)
                          AND {self._due_clause('b')}""",
                    [normalized_id, normalized_session, normalized_scope, *self._due_params()],
                ).fetchone()
                return dict(row) if row else None

        return await self._run_sync(read)

    async def next_summary_batch(self, session_id: str, *, force=False):
        def _query(conn):
            states = "('pending','retry_pending','quarantined')" if force else "('pending','retry_pending')"
            due = '' if force else f'AND {self._due_clause("b")}'
            params = [session_id] if force else [session_id, *self._due_params()]
            row = conn.execute(f'''SELECT * FROM summary_batches b WHERE session_id=? AND state IN {states} {due}
                AND EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.batch_id=b.id)
                ORDER BY created_at,id LIMIT 1''', params).fetchone()
            return dict(row) if row else None

        def read():
            read_conn = getattr(self, "_read_conn_sync", None)
            if callable(read_conn):
                with read_conn() as conn:
                    return _query(conn)
            with self._lock:
                return _query(self._conn)
        run_sync = getattr(self, "_run_sync", None)
        if callable(run_sync):
            return await run_sync(read)
        return await SummaryBatchStore._run_sync(self, read)

    async def oldest_due_summary_batches(self, *, limit: int = 5) -> list[dict[str, Any]]:
        """Freeze a globally oldest bounded trial manifest, including one session's multiple batches."""
        def read():
            with self._summary_read_conn() as conn:
                rows = conn.execute(
                    f"""SELECT b.* FROM summary_batches b
                        WHERE b.state IN ('pending','retry_pending')
                          AND EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.batch_id=b.id)
                          AND {self._due_clause('b')}
                        ORDER BY b.created_at,b.id LIMIT ?""",
                    [*self._due_params(), max(1, min(5, int(limit)))],
                ).fetchall()
                return [dict(row) for row in rows]
        return await self._run_sync(read)

    async def next_due_summary_batches(
        self,
        *,
        limit: int = 8,
        exclude_session_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        after_session_id: str = "",
    ) -> list[dict[str, Any]]:
        """Return one due batch per session, ordered by the oldest work first.

        The normal message path asks for a batch for one known session.  A
        silent session has no message to wake it, so the recovery dispatcher
        needs a global queue view.  This query deliberately returns at most
        one eligible batch for each session; a slow or repeatedly failing
        session therefore cannot consume the whole recovery round.

        ``exclude_session_ids`` is used by the service while a worker already
        owns a session.  The filtering happens in SQL so a completed query
        cannot race a worker into scheduling a second recovery task for the
        same session during the same round.  ``after_session_id`` is a
        best-effort ring cursor: when supplied, candidates are rotated after
        that session before applying ``limit``.  This keeps a bounded recovery
        loop fair when one old session keeps producing new work or fails
        quickly.
        """
        batch_limit = max(1, min(int(limit or 1), 1000))
        excluded = sorted({clean_text(item, 200) for item in (exclude_session_ids or ()) if clean_text(item, 200)})
        cursor = clean_text(after_session_id, 200)

        def read() -> list[dict[str, Any]]:
            with self._lock:
                exclusion_sql = ""
                params: list[Any] = []
                if excluded:
                    placeholders = ",".join("?" for _ in excluded)
                    exclusion_sql = f"AND b.session_id NOT IN ({placeholders})"
                    params.extend(excluded)

                # Keep the inner candidate predicate identical to the outer
                # one.  A deferred older batch must not hide a newer due batch
                # for the same session, while a non-due older batch is ignored.
                outer_due_params = self._due_params()
                inner_due_params = self._due_params()
                order_sql = (
                    "ORDER BY b.created_at, b.id LIMIT ?"
                    if not cursor
                    else "ORDER BY CASE WHEN b.session_id>? THEN 0 ELSE 1 END, "
                         "b.session_id, b.created_at, b.id LIMIT ?"
                )
                query = f"""
                    SELECT b.*
                    FROM summary_batches b
                    WHERE b.state IN ('pending','retry_pending')
                      {exclusion_sql}
                      AND EXISTS(
                          SELECT 1 FROM summary_batch_events e
                          WHERE e.batch_id=b.id
                      )
                      AND {self._due_clause('b')}
                      AND NOT EXISTS(
                          SELECT 1
                          FROM summary_batches earlier
                          WHERE earlier.session_id=b.session_id
                            AND earlier.state IN ('pending','retry_pending')
                            AND EXISTS(
                                SELECT 1 FROM summary_batch_events earlier_event
                                WHERE earlier_event.batch_id=earlier.id
                            )
                            AND {self._due_clause('earlier')}
                            AND (
                                earlier.created_at < b.created_at
                                OR (earlier.created_at = b.created_at AND earlier.id < b.id)
                            )
                      )
                    {order_sql}
                """
                params.extend(outer_due_params)
                params.extend(inner_due_params)
                if cursor:
                    params.extend([cursor, batch_limit])
                else:
                    params.append(batch_limit)
                rows = self._conn.execute(query, params).fetchall()
                return [dict(row) for row in rows]

        return await self._run_sync(read)

    async def summary_recovery_sessions(self, *, limit=1, after_session_id="", exclude_session_ids=()):
        """Discover quiet sessions with due batches or unassigned originals."""
        def read():
            with self._summary_read_conn() as conn:
                excluded = sorted(set(exclude_session_ids))
                exclusion = ""
                if excluded:
                    exclusion = "WHERE session_id NOT IN (" + ",".join("?" for _ in excluded) + ")"
                rows = conn.execute(
                    f"""SELECT session_id, scope, MIN(created_at) AS created_at FROM (
                        SELECT b.session_id,b.scope,b.created_at FROM summary_batches b
                        WHERE b.state IN ('pending','retry_pending')
                          AND EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.batch_id=b.id)
                          AND {self._due_clause('b')}
                        UNION ALL
                        SELECT t.session_id,t.scope,t.created_at FROM timeline t
                        WHERE t.summarized_at='' AND COALESCE(t.checkpoint_discarded_at,'')='' AND t.scope IN ('private','group')
                          AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=t.id)
                    ) {exclusion} GROUP BY session_id,scope
                    ORDER BY CASE WHEN session_id>? THEN 0 ELSE 1 END,session_id,created_at LIMIT ?""",
                    [*self._due_params(), *excluded, clean_text(after_session_id, 200), max(1, int(limit))],
                ).fetchall()
                return [dict(row) for row in rows]
        return await self._run_sync(read)

    async def release_summary_budget_deferrals(self) -> None:
        """Release pending delays that were caused only by the hourly budget."""
        def release():
            with self._lock, self._transaction_sync():
                self._conn.execute(
                    "UPDATE summary_batches SET next_retry_at=NULL,retry_reason='',updated_at=? "
                    "WHERE state IN ('pending','retry_pending') AND retry_reason=?",
                    (utc_now(), self.BUDGET_RETRY_REASON),
                )
        await self._run_sync(release)

    async def summary_budget_available(self, session_id: str, hourly_limit: int) -> bool:
        """Cheap admission hint; reserve_summary_call remains the final authority."""
        if hourly_limit == 0:
            return True

        def read():
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec='seconds')
            with self._summary_read_conn() as conn:
                calls = conn.execute(
                    'SELECT COUNT(*) FROM summary_batch_calls WHERE session_id=? AND automatic=1 AND attempted_at>?',
                    (session_id, cutoff),
                ).fetchone()[0]
                return calls < max(1, hourly_limit)
        return await self._run_sync(read)

    async def summary_batch_context(self, batch_id: str) -> dict[str, Any] | None:
        """Return the batch snapshot and every owned event's persisted context.

        Keep the sources separate so a caller can reject contradictory values
        instead of letting batch metadata silently overwrite event metadata.
        """
        normalized_id = clean_text(batch_id, 160)

        def read() -> dict[str, Any] | None:
            if not normalized_id:
                return None
            with self._lock:
                batch = self._conn.execute(
                    """
                    SELECT session_id, scope, metadata
                    FROM summary_batches WHERE id=?
                    """,
                    (normalized_id,),
                ).fetchone()
                if not batch:
                    return None
                batch_metadata = json_loads(batch["metadata"], {})
                if not isinstance(batch_metadata, dict):
                    batch_metadata = {}
                event_rows = self._conn.execute(
                    """
                    SELECT t.id, t.event_type, t.session_id, t.scope, t.subject_id, t.object_id,
                           t.bot_id, t.metadata, t.summarized_at
                    FROM summary_batch_events e
                    JOIN timeline t ON t.id=e.event_id
                    WHERE e.batch_id=?
                    ORDER BY COALESCE(julianday(NULLIF(t.occurred_at,'')),
                                      julianday(NULLIF(t.created_at,'')),0),
                             t.created_at, t.id
                    """,
                    (normalized_id,),
                ).fetchall()
                return {
                    "session_id": clean_text(batch["session_id"], 200),
                    "scope": clean_text(batch["scope"], 40),
                    "batch_metadata": batch_metadata,
                    "events": [
                        {
                            "id": clean_text(row["id"], 160),
                            "event_type": clean_text(row["event_type"], 40),
                            "session_id": clean_text(row["session_id"], 200),
                            "scope": clean_text(row["scope"], 40),
                            "bot_id": clean_text(row["bot_id"], 120),
                            "subject_id": clean_text(row["subject_id"], 120),
                            "object_id": clean_text(row["object_id"], 120),
                            "summarized_at": row["summarized_at"],
                            "metadata": (
                                json_loads(row["metadata"], {})
                                if isinstance(json_loads(row["metadata"], {}), dict)
                                else {}
                            ),
                        }
                        for row in event_rows
                    ],
                }

        return await self._run_sync(read)

    async def summary_batch_rows(self, batch_id: str):
        def read():
            with self._lock:
                return [dict(r) for r in self._conn.execute('''SELECT t.* FROM timeline t
                    JOIN summary_batch_events e ON t.id=e.event_id
                    WHERE e.batch_id=? AND t.summarized_at='' AND COALESCE(t.checkpoint_discarded_at,'')=''
                    ORDER BY COALESCE(julianday(NULLIF(t.occurred_at,'')),julianday(NULLIF(t.created_at,'')),0),
                             t.created_at,t.id''', (batch_id,)).fetchall()]
        return await self._run_sync(read)

    async def finish_already_summarized_batch(self, batch_id: str) -> bool:
        """Retire a due, unleased batch whose original events already have receipts."""
        def finish():
            with self._lock, self._transaction_sync():
                cursor = self._conn.execute(
                    f"""UPDATE summary_batches AS b
                        SET state='completed', next_retry_at=NULL, retry_reason='',
                            last_error='', lease_token='', lease_expires_at=NULL, updated_at=?
                        WHERE b.id=? AND b.state IN ('pending','retry_pending')
                          AND {self._due_clause('b')}
                          AND EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.batch_id=b.id)
                          AND NOT EXISTS(
                              SELECT 1 FROM summary_batch_events e
                              LEFT JOIN timeline t ON t.id=e.event_id
                              WHERE e.batch_id=b.id AND (t.id IS NULL OR t.session_id<>b.session_id
                                  OR t.scope<>b.scope OR COALESCE(t.summarized_at,'')='')
                          )""",
                    (utc_now(), batch_id, *self._due_params()),
                )
                return cursor.rowcount == 1
        return await self._run_sync(finish)

    def _session_revision_for_summary_in_tx(self, session_id: str) -> int:
        reader = getattr(self, "_get_session_revision_in_tx", None)
        if callable(reader):
            return int(reader(session_id) or 0)
        normalized = clean_text(session_id, 200)
        if not normalized:
            return 0
        try:
            row = self._conn.execute(
                "SELECT revision FROM session_revisions WHERE session_id=?",
                (normalized,),
            ).fetchone()
        except Exception:
            return 0
        return max(0, int(row["revision"] or 0)) if row else 0

    def _reconcile_aborted_summary_batch_in_tx(
        self,
        batch_id: str,
        *,
        current_revision: int,
        refund_call: bool = False,
    ) -> None:
        """Detach checkpoint-discarded events and release lease after a revision mismatch."""
        now = utc_now()
        self._conn.execute(
            """
            DELETE FROM summary_batch_events
            WHERE batch_id=?
              AND EXISTS (
                  SELECT 1 FROM timeline t
                  WHERE t.id=summary_batch_events.event_id
                    AND COALESCE(t.checkpoint_discarded_at,'')!=''
              )
            """,
            (batch_id,),
        )
        remaining = int(
            self._conn.execute(
                """
                SELECT COUNT(*) FROM summary_batch_events e
                JOIN timeline t ON t.id=e.event_id
                WHERE e.batch_id=? AND t.summarized_at='' AND COALESCE(t.checkpoint_discarded_at,'')=''
                """,
                (batch_id,),
            ).fetchone()[0]
            or 0
        )
        if remaining <= 0:
            self._conn.execute(
                """
                UPDATE summary_batches
                SET state='completed', memory_id='', last_error='discarded_by_checkpoint_rollback',
                    next_retry_at=NULL, retry_reason='', lease_token='', lease_expires_at=NULL,
                    leased_session_revision=?, updated_at=?
                WHERE id=? AND state IN ('pending', 'retry_pending')
                """,
                (int(current_revision), now, batch_id),
            )
            return
        self._conn.execute(
            """
            UPDATE summary_batches
            SET state='retry_pending',
                automatic_calls=MAX(0, automatic_calls - ?),
                next_retry_at=NULL, retry_reason='', last_error='reconciled_after_checkpoint_rollback',
                lease_token='', lease_expires_at=NULL, leased_session_revision=?, updated_at=?
            WHERE id=? AND state IN ('pending', 'retry_pending')
            """,
            (1 if refund_call else 0, int(current_revision), now, batch_id),
        )

    async def abort_stale_summary_batch(
        self,
        batch_id: str,
        *,
        expected_session_revision: int,
        lease_token: str = "",
    ) -> bool:
        """Reconcile a leased/pending batch if session_revision moved during LLM execution."""
        normalized_id = clean_text(batch_id, 160)
        if not normalized_id:
            return False

        def abort() -> bool:
            with self._lock, self._transaction_sync():
                row = self._conn.execute(
                    "SELECT session_id, state, lease_token FROM summary_batches WHERE id=?",
                    (normalized_id,),
                ).fetchone()
                if not row or row["state"] not in {"pending", "retry_pending"}:
                    return False
                if lease_token and clean_text(row["lease_token"], 160) not in {"", clean_text(lease_token, 160)}:
                    return False
                live_rev = self._session_revision_for_summary_in_tx(row["session_id"])
                if live_rev == int(expected_session_revision):
                    return False
                self._reconcile_aborted_summary_batch_in_tx(
                    normalized_id,
                    current_revision=live_rev,
                    refund_call=bool(lease_token and clean_text(row["lease_token"], 160) == clean_text(lease_token, 160)),
                )
                return True

        return await self._run_sync(abort)

    @staticmethod
    def _budget_release_at(oldest_attempt: Any, now: datetime) -> str:
        """Return the exact moment the sliding hourly budget frees a slot.

        The budget is temporary by construction, so the deadline is derived
        from the oldest counted call rather than from a hard-coded cooldown.
        """
        release = now + timedelta(hours=1)
        text = clean_text(oldest_attempt, 40)
        if text:
            try:
                oldest = datetime.fromisoformat(text)
            except ValueError:
                oldest = None
            if oldest is not None:
                if oldest.tzinfo is None:
                    oldest = oldest.replace(tzinfo=timezone.utc)
                release = oldest + timedelta(hours=1)
        if release <= now:
            release = now + timedelta(seconds=1)
        return release.isoformat(timespec='seconds')

    async def reserve_summary_call(
        self,
        batch_id,
        *,
        max_calls,
        hourly_limit,
        repair=False,
        force=False,
        lease_seconds=240,
        lease_token="",
        preserve_lease=False,
        expected_session_revision=None,
    ):
        """Commit the reservation before the request, including repairs and fallbacks.

        Every refusal writes its batch state inside the same transaction that
        made the decision.  A temporary budget shortage defers the batch to the
        moment the budget frees up, while an exhausted lifetime call count is
        final and quarantines it; treating both as one bare ``return False``
        left deferred batches selectable on every following message.
        """
        owner_token = clean_text(lease_token, 160)
        if not owner_token:
            # Keep older direct callers (and administrative repair scripts)
            # compatible while the service uses an explicit per-worker token.
            # The token is scoped to this store instance, so two independent
            # processes cannot accidentally share the compatibility lease.
            owner_token = getattr(self, "_legacy_summary_lease_token", "")
            if not owner_token:
                owner_token = "legacy:" + secrets.token_hex(16)
                self._legacy_summary_lease_token = owner_token

        def reserve():
            now = datetime.now(timezone.utc)
            now_text = now.isoformat(timespec="seconds")
            lease_deadline = (
                now + timedelta(seconds=max(1, int(lease_seconds or 1)))
            ).isoformat(timespec="seconds")
            with self._lock, self._transaction_sync():
                row = self._conn.execute('SELECT * FROM summary_batches WHERE id=?', (batch_id,)).fetchone()
                if not row or row['state'] in {'completed', 'no_memory'}:
                    return False
                row_owner = clean_text(row['lease_token'], 160)
                row_lease_expires = clean_text(row['lease_expires_at'], 40)
                active_owner = bool(row_owner and row_lease_expires and row_lease_expires > now_text)
                same_owner = bool(owner_token and active_owner and owner_token == row_owner)
                if active_owner and not same_owner:
                    return False
                current_session_rev = self._session_revision_for_summary_in_tx(row['session_id'])
                if expected_session_revision is not None and current_session_rev != int(expected_session_revision):
                    self._reconcile_aborted_summary_batch_in_tx(
                        batch_id,
                        current_revision=current_session_rev,
                        refund_call=False,
                    )
                    return False
                if not force:
                    if row['state'] not in {'pending', 'retry_pending'}:
                        return False
                    if not same_owner:
                        due = self._conn.execute(
                            f"SELECT 1 FROM summary_batches b WHERE b.id=? AND {self._due_clause('b')}",
                            [batch_id, *self._due_params()],
                        ).fetchone()
                        if not due:
                            return False
                    if row['automatic_calls'] >= max_calls:
                        self._conn.execute(
                            "UPDATE summary_batches SET state='quarantined',lease_token='',lease_expires_at=NULL,updated_at=? WHERE id=?",
                            (utc_now(), batch_id),
                        )
                        return False
                    window = self._conn.execute('''SELECT COUNT(*),MIN(attempted_at) FROM summary_batch_calls
                        WHERE session_id=? AND automatic=1 AND attempted_at>?''',
                        (row['session_id'], (now - timedelta(hours=1)).isoformat(timespec='seconds'))).fetchone()
                    if hourly_limit > 0 and int(window[0] or 0) >= hourly_limit:
                        # Temporary by construction: the slot opens when the
                        # oldest counted call ages out of the sliding window,
                        # so record that exact moment and never quarantine a
                        # batch that only ran out of hourly budget.
                        # If this worker already holds the active lease (for
                        # example, to finalize an earlier usable body), keep its
                        # ownership intact while still recording the budget wait.
                        if preserve_lease and same_owner:
                            self._conn.execute(
                                "UPDATE summary_batches SET next_retry_at=?,retry_reason=?,updated_at=? WHERE id=?",
                                (self._budget_release_at(window[1], now), self.BUDGET_RETRY_REASON, utc_now(), batch_id),
                            )
                        else:
                            self._conn.execute(
                                "UPDATE summary_batches SET next_retry_at=?,retry_reason=?,lease_token='',lease_expires_at=NULL,updated_at=? WHERE id=?",
                                (self._budget_release_at(window[1], now), self.BUDGET_RETRY_REASON, utc_now(), batch_id),
                            )
                        return False
                recorded_session_rev = (
                    int(row['leased_session_revision'] or 0)
                    if same_owner
                    else (
                        int(expected_session_revision)
                        if expected_session_revision is not None
                        else current_session_rev
                    )
                )
                self._conn.execute('''UPDATE summary_batches SET automatic_calls=automatic_calls+?,repair_used=MAX(repair_used,?),
                    state='retry_pending',next_retry_at=?,retry_reason='',lease_token=?,lease_expires_at=?,
                    leased_session_revision=?,updated_at=? WHERE id=?''',
                    (int(not force), int(repair and not force), lease_deadline if not force else None,
                     owner_token if not force else '', lease_deadline if not force else None,
                     recorded_session_rev, utc_now(), batch_id))
                self._conn.execute('INSERT INTO summary_batch_calls(batch_id,session_id,attempted_at,automatic) VALUES(?,?,?,?)',
                                   (batch_id, row['session_id'], utc_now(), int(not force)))
                # The hourly budget needs only recent reservations; lifetime counts live on the batch.
                self._conn.execute('DELETE FROM summary_batch_calls WHERE attempted_at<?', ((now - timedelta(days=2)).isoformat(timespec='seconds'),))
                return True
        return await self._run_sync(reserve)

    async def acquire_summary_batch_lease(
        self,
        batch_id: str,
        *,
        lease_token: str,
        lease_seconds: int = 60,
        expected_session_revision: int | None = None,
    ) -> bool:
        """Atomically claim a short-lived ownership lease for pre-screen settlement.

        Does NOT increment ``automatic_calls`` or consume hourly summarizer
        budget, while enforcing exclusive lease ownership and session-revision
        consistency so stale pre-screeners can never clobber another worker.
        """
        owner_token = clean_text(lease_token, 160)
        if not owner_token:
            return False

        def claim() -> bool:
            now = datetime.now(timezone.utc)
            now_text = now.isoformat(timespec="seconds")
            lease_deadline = (
                now + timedelta(seconds=max(5, int(lease_seconds or 60)))
            ).isoformat(timespec="seconds")
            with self._lock, self._transaction_sync():
                row = self._conn.execute(
                    "SELECT * FROM summary_batches WHERE id=?", (batch_id,)
                ).fetchone()
                if not row or row["state"] not in {"pending", "retry_pending"}:
                    return False
                row_owner = clean_text(row["lease_token"], 160)
                row_lease_expires = clean_text(row["lease_expires_at"], 40)
                active_owner = bool(row_owner and row_lease_expires and row_lease_expires > now_text)
                same_owner = bool(active_owner and owner_token == row_owner)
                if active_owner and not same_owner:
                    return False
                current_session_rev = self._session_revision_for_summary_in_tx(row["session_id"])
                if (
                    expected_session_revision is not None
                    and current_session_rev != int(expected_session_revision)
                ):
                    self._reconcile_aborted_summary_batch_in_tx(
                        batch_id,
                        current_revision=current_session_rev,
                        refund_call=False,
                    )
                    return False
                if not same_owner:
                    due = self._conn.execute(
                        f"SELECT 1 FROM summary_batches b WHERE b.id=? AND {self._due_clause('b')}",
                        [batch_id, *self._due_params()],
                    ).fetchone()
                    if not due:
                        return False
                recorded_session_rev = (
                    int(row["leased_session_revision"] or 0)
                    if same_owner
                    else (
                        int(expected_session_revision)
                        if expected_session_revision is not None
                        else current_session_rev
                    )
                )
                self._conn.execute(
                    "UPDATE summary_batches SET lease_token=?,lease_expires_at=?,leased_session_revision=?,updated_at=? WHERE id=?",
                    (owner_token, lease_deadline, recorded_session_rev, utc_now(), batch_id),
                )
                return True

        return await self._run_sync(claim)

    async def release_summary_batch_lease(
        self,
        batch_id: str,
        *,
        lease_token: str,
    ) -> bool:
        """Release a pre-screen lease only when still owned by ``lease_token``."""
        owner_token = clean_text(lease_token, 160)
        if not owner_token:
            return False

        def release() -> bool:
            with self._lock, self._transaction_sync():
                cursor = self._conn.execute(
                    "UPDATE summary_batches SET lease_token='',lease_expires_at=NULL,updated_at=? "
                    "WHERE id=? AND lease_token=?",
                    (utc_now(), batch_id, owner_token),
                )
                return bool(cursor.rowcount)

        return await self._run_sync(release)

    async def defer_summary_batch(
        self,
        batch_id,
        error,
        *,
        quarantine=False,
        delay=60,
        only_if_due=False,
        lease_token="",
        preserve_lease=None,
        retry_reason="",
        refund_automatic_call=False,
    ) -> bool:
        """Defer a batch, optionally preserving a newer lease or completion.

        Recovery validates a persisted batch outside the store lock.  The batch
        can therefore be reserved or completed by the normal message path
        before recovery reports its validation result.  ``only_if_due`` makes
        that report conditional on the batch still being dispatchable at the
        moment of the update.  When ``refund_automatic_call`` is True (for
        transient infrastructure errors), the call reserved for this attempt is
        removed from the batch's quarantine counter while the caller holds its
        lease. The reservation still counts toward the hourly provider budget.
        """
        owner_token = clean_text(lease_token, 160)
        normalized_reason = clean_text(retry_reason, 80)

        def update():
            with self._lock, self._transaction_sync():
                row = self._conn.execute(
                    "SELECT lease_token,lease_expires_at FROM summary_batches WHERE id=?",
                    (batch_id,),
                ).fetchone()
                current_owner = clean_text(row["lease_token"], 160) if row else ""
                if owner_token:
                    if current_owner != owner_token:
                        return False
                    expires_at = clean_text(row["lease_expires_at"], 40) if row else ""
                    if not expires_at or expires_at <= utc_now():
                        return False
                where = "id=?"
                where_params: list[Any] = [batch_id]
                if only_if_due:
                    where = (
                        "id=? AND state IN ('pending','retry_pending') "
                        f"AND {self._due_clause()}"
                    )
                    where_params.extend(self._due_params())
                keep_lease = bool(owner_token and current_owner == owner_token and not quarantine)
                if preserve_lease is not None:
                    keep_lease = bool(
                        preserve_lease
                        and owner_token
                        and current_owner == owner_token
                        and not quarantine
                    )
                refund_sql = (
                    "automatic_calls=MAX(0,automatic_calls-1),"
                    if refund_automatic_call and owner_token and not quarantine else ""
                )
                cursor = self._conn.execute(
                    f"UPDATE summary_batches SET {refund_sql}state=?,last_error=?,next_retry_at=?,retry_reason=?,lease_token=?,lease_expires_at=?,updated_at=? WHERE {where}",
                    ('quarantined' if quarantine else 'retry_pending', clean_text(redact_sensitive_text(error), 1800),
                     (datetime.now(timezone.utc) + timedelta(seconds=max(0, int(delay or 0)))).isoformat(timespec='seconds'),
                     normalized_reason,
                     current_owner if keep_lease else '',
                     clean_text(row["lease_expires_at"], 40) if keep_lease and row else None,
                     utc_now(), *where_params),
                )
                return bool(cursor.rowcount)
        return await self._run_sync(update)

    async def release_summary_batch(self, batch_id: str, *, mode: str = "retry") -> dict[str, Any]:
        """Release a quarantined batch's events after explicit human review.

        Quarantine keeps failing content away from the automatic path, but it
        also keeps owning its timeline events: the pending window excludes
        assigned events, so those messages could never reach a later batch and
        the raw history would never become long-term memory.  This is the
        review step that ends the freeze, and it only ever runs on request.

        - ``retry``: drop the ownership rows and re-open the batch, so the
          events become eligible for a new batch.
        - ``discard``: delete the owned timeline rows and close the batch,
          accepting the loss instead of leaving them dangling.
        """
        normalized_mode = clean_text(mode, 20).lower()
        if normalized_mode not in {"retry", "discard"}:
            return {"ok": False, "error": "unsupported_release_mode", "mode": normalized_mode}

        def release():
            with self._lock, self._transaction_sync():
                row = self._conn.execute(
                    'SELECT * FROM summary_batches WHERE id=?', (batch_id,)
                ).fetchone()
                if not row:
                    return {"ok": False, "error": "batch_not_found", "batch_id": batch_id}
                if row['state'] != 'quarantined':
                    return {
                        "ok": False,
                        "error": "batch_not_quarantined",
                        "batch_id": batch_id,
                        "state": clean_text(row['state'], 40),
                    }
                event_ids = [
                    clean_text(item[0], 160)
                    for item in self._conn.execute(
                        'SELECT event_id FROM summary_batch_events WHERE batch_id=?', (batch_id,)
                    )
                ]
                event_ids = [event_id for event_id in event_ids if event_id]
                if normalized_mode == 'discard' and event_ids:
                    placeholders = ','.join('?' for _ in event_ids)
                    self._conn.execute(
                        f"DELETE FROM timeline WHERE id IN ({placeholders})",
                        event_ids,
                    )
                self._conn.execute('DELETE FROM summary_batch_events WHERE batch_id=?', (batch_id,))
                if normalized_mode == 'retry':
                    state = 'retry_pending'
                    metadata = json_loads(row['metadata'], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    metadata.pop('auto_requeue_count', None)
                    metadata.pop('last_auto_requeued_at', None)
                    self._conn.execute(
                        "UPDATE summary_batches SET state=?,automatic_calls=0,repair_used=0,"
                        "next_retry_at=NULL,retry_reason='',last_error='',memory_id='',"
                        "lease_token='',lease_expires_at=NULL,metadata=?,updated_at=? WHERE id=?",
                        (state, json_dumps(redact_sensitive_value(metadata)), utc_now(), batch_id),
                    )
                else:
                    state = 'completed'
                    self._conn.execute(
                        "UPDATE summary_batches SET state=?,next_retry_at=NULL,retry_reason='',lease_token='',lease_expires_at=NULL,updated_at=? WHERE id=?",
                        (state, utc_now(), batch_id),
                    )
                return {
                    "ok": True,
                    "batch_id": batch_id,
                    "mode": normalized_mode,
                    "released_events": len(event_ids),
                    "state": state,
                }

        return await self._run_sync(release)

    async def list_quarantined_batches(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Read the quarantined queue for the panel, most recently touched first.

        A quarantined batch owns its events and is never selected by the
        automatic pass again, so the only way to end the freeze is this listing
        plus ``release_quarantined_batches``.  Without it the panel could show a
        count but never the batch ids a human is asked to review.
        """
        def read():
            with self._lock:
                total = self._conn.execute(
                    "SELECT COUNT(*) FROM summary_batches WHERE state='quarantined'"
                ).fetchone()[0]
                legacy = self._conn.execute("SELECT COUNT(*) FROM summary_failures").fetchone()[0]
                rows = self._conn.execute('''
                    SELECT b.id, b.session_id, b.scope, b.automatic_calls, b.repair_used,
                           b.last_error, b.created_at, b.updated_at,
                           (SELECT COUNT(*) FROM summary_batch_events e WHERE e.batch_id=b.id) AS event_count
                    FROM summary_batches b WHERE b.state='quarantined'
                    ORDER BY b.updated_at DESC, b.id LIMIT ? OFFSET ?''',
                    (max(1, int(limit)), max(0, int(offset)))).fetchall()
                return {
                    "total": int(total or 0),
                    "legacy_failures": int(legacy or 0),
                    "batches": [dict(row) for row in rows],
                }
        return await self._run_sync(read)

    async def close_orphan_retry_batches(self) -> int:
        """Retire queued batches whose raw events are gone; they can never run."""

        def update():
            with self._lock:
                with self._transaction_sync():
                    cursor = self._conn.execute(
                        """UPDATE summary_batches
                           SET state='completed', next_retry_at=NULL, retry_reason='',
                               last_error='', updated_at=?
                           WHERE state IN ('pending','retry_pending')
                             AND NOT EXISTS(
                                 SELECT 1 FROM summary_batch_events e
                                 WHERE e.batch_id=summary_batches.id)""",
                        (utc_now(),),
                    )
                    return int(cursor.rowcount or 0)

        return await self._run_sync(update)

    async def list_pending_batches(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Read the batches still waiting for a normal summary pass.

        This is the read-only counterpart of the overview ``待处理批次`` count:
        it is a queue, not an error list, so the panel only shows it and never
        offers release actions for these rows.
        """
        def read():
            with self._lock:
                valid = self._summary_content_clause(unsummarized=True)
                total = self._conn.execute(
                    "SELECT COUNT(*) FROM summary_batches b "
                    "WHERE b.state IN ('pending','retry_pending') "
                    f"AND {valid}"
                ).fetchone()[0]
                rows = self._conn.execute(
                    "SELECT b.id, b.session_id, b.scope, b.automatic_calls, b.repair_used, "
                    "b.last_error, b.created_at, b.updated_at, "
                    "(SELECT COUNT(*) FROM summary_batch_events e WHERE e.batch_id=b.id) AS event_count "
                    "FROM summary_batches b "
                    "WHERE b.state IN ('pending','retry_pending') "
                    f"AND {valid} "
                    "ORDER BY b.updated_at DESC, b.id LIMIT ? OFFSET ?",
                    (max(1, int(limit)), max(0, int(offset)))).fetchall()
                return {
                    "total": int(total or 0),
                    "legacy_failures": 0,
                    "batches": [dict(row) for row in rows],
                }
        return await self._run_sync(read)

    async def list_processed_batches(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Read batches that already finished, most recently touched first.

        ``completed`` batches produced memories, ``no_memory`` batches finished
        without anything worth keeping.  Both are history, so the panel shows
        them read-only and never offers release actions.
        """
        def read():
            with self._lock:
                total = self._conn.execute(
                    "SELECT COUNT(*) FROM summary_batches WHERE state IN ('completed','no_memory')"
                ).fetchone()[0]
                rows = self._conn.execute('''
                    SELECT b.id, b.session_id, b.scope, b.automatic_calls, b.repair_used,
                           b.last_error, b.created_at, b.updated_at, b.state,
                           (SELECT COUNT(*) FROM summary_batch_events e WHERE e.batch_id=b.id) AS event_count
                    FROM summary_batches b WHERE b.state IN ('completed','no_memory')
                    ORDER BY b.updated_at DESC, b.id LIMIT ? OFFSET ?''',
                    (max(1, int(limit)), max(0, int(offset)))).fetchall()
                return {
                    "total": int(total or 0),
                    "legacy_failures": 0,
                    "batches": [dict(row) for row in rows],
                }
        return await self._run_sync(read)

    async def release_quarantined_batches(
        self,
        *,
        mode: str = "retry",
        batch_ids=None,
        all_quarantined: bool = False,
        limit=None,
        _increment_auto_requeue: bool = False,
    ) -> dict[str, Any]:
        """Release many quarantined batches in one transaction.

        ``release_summary_batch`` handles a single human-chosen batch; the panel
        also needs to clear a backlog of hundreds, which would otherwise mean one
        round-trip per id.  ``mode='retry'`` hands the events back for a later
        batch, ``mode='discard'`` deletes them and accepts the loss.
        """
        normalized_mode = clean_text(mode, 20).lower()
        if normalized_mode not in {"retry", "discard"}:
            return {"ok": False, "error": "unsupported_release_mode", "mode": normalized_mode}

        def release():
            with self._lock, self._transaction_sync():
                if all_quarantined:
                    selected = self._conn.execute(
                        "SELECT id FROM summary_batches WHERE state='quarantined' ORDER BY updated_at, id"
                    ).fetchall()
                    ids = [clean_text(row[0], 160) for row in selected]
                else:
                    ids = [clean_text(item, 160) for item in (batch_ids or [])]
                ids = [item for item in ids if item]
                if limit is not None:
                    ids = ids[: max(0, int(limit))]
                released = 0
                skipped = 0
                now_text = utc_now()
                for batch_id in ids:
                    row = self._conn.execute(
                        "SELECT state, metadata FROM summary_batches WHERE id=?", (batch_id,)
                    ).fetchone()
                    if not row or row["state"] != "quarantined":
                        skipped += 1
                        continue
                    event_ids = [
                        clean_text(item[0], 160)
                        for item in self._conn.execute(
                            "SELECT event_id FROM summary_batch_events WHERE batch_id=?", (batch_id,)
                        )
                    ]
                    event_ids = [event_id for event_id in event_ids if event_id]
                    if normalized_mode == "discard" and event_ids:
                        placeholders = ",".join("?" for _ in event_ids)
                        self._conn.execute(
                            f"DELETE FROM timeline WHERE id IN ({placeholders})",
                            event_ids,
                        )
                    self._conn.execute("DELETE FROM summary_batch_events WHERE batch_id=?", (batch_id,))
                    if normalized_mode == "retry":
                        metadata = json_loads(row["metadata"], {})
                        if not isinstance(metadata, dict):
                            metadata = {}
                        if _increment_auto_requeue:
                            prev_count = 0
                            try:
                                prev_count = max(0, int(metadata.get("auto_requeue_count") or 0))
                            except (TypeError, ValueError):
                                prev_count = 0
                            metadata["auto_requeue_count"] = prev_count + 1
                            metadata["last_auto_requeued_at"] = now_text
                        else:
                            metadata.pop("auto_requeue_count", None)
                            metadata.pop("last_auto_requeued_at", None)
                        self._conn.execute(
                            "UPDATE summary_batches SET state='retry_pending',automatic_calls=0,repair_used=0,"
                            "next_retry_at=NULL,retry_reason='',last_error='',memory_id='',"
                            "lease_token='',lease_expires_at=NULL,metadata=?,updated_at=? WHERE id=?",
                            (json_dumps(redact_sensitive_value(metadata)), now_text, batch_id),
                        )
                    else:
                        self._conn.execute(
                            "UPDATE summary_batches SET state='completed',next_retry_at=NULL,retry_reason='',lease_token='',lease_expires_at=NULL,updated_at=? WHERE id=?",
                            (now_text, batch_id),
                        )
                    released += 1
                return {
                    "ok": True,
                    "mode": normalized_mode,
                    "released": released,
                    "skipped": skipped,
                    "candidates": len(ids),
                }
        return await self._run_sync(release)

    async def reap_stale_quarantined_batches(
        self,
        *,
        older_than_days: int,
        limit: int = 10,
        mode: str = "retry",
        max_auto_requeues: int = 2,
    ) -> dict[str, Any]:
        """Re-queue quarantined batches that have been frozen longer than a window.

        Tracks ``auto_requeue_count`` inside ``summary_batches.metadata`` so a
        poison-pill batch is automatically re-queued at most ``max_auto_requeues``
        rounds and then stays quarantined for manual review.
        """
        days = int(older_than_days or 0)
        requeue_cap = max(0, int(max_auto_requeues))
        if days <= 0:
            return {
                "ok": True,
                "released": 0,
                "skipped_max_requeues": 0,
                "max_auto_requeues": requeue_cap,
                "mode": mode,
                "disabled": True,
            }
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        batch_limit = max(1, int(limit))

        def select() -> tuple[list[str], int]:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id, metadata FROM summary_batches WHERE state='quarantined' AND updated_at<=? "
                    "ORDER BY updated_at, id",
                    (cutoff,),
                ).fetchall()
                eligible: list[str] = []
                skipped_capped = 0
                for row in rows:
                    batch_id = clean_text(row["id"], 160)
                    if not batch_id:
                        continue
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    try:
                        requeue_count = max(0, int(metadata.get("auto_requeue_count") or 0))
                    except (TypeError, ValueError):
                        requeue_count = 0
                    if requeue_count >= requeue_cap:
                        skipped_capped += 1
                        continue
                    eligible.append(batch_id)
                    if len(eligible) >= batch_limit:
                        break
                return eligible, skipped_capped

        ids, skipped_capped = await self._run_sync(select)
        if not ids:
            return {
                "ok": True,
                "released": 0,
                "skipped_max_requeues": skipped_capped,
                "max_auto_requeues": requeue_cap,
                "mode": mode,
                "cutoff": cutoff,
            }
        result = await self.release_quarantined_batches(
            mode=mode,
            batch_ids=ids,
            _increment_auto_requeue=(clean_text(mode, 20).lower() == "retry"),
        )
        result["cutoff"] = cutoff
        result["skipped_max_requeues"] = skipped_capped
        result["max_auto_requeues"] = requeue_cap
        return result

    async def release_transient_quarantined_batches(
        self,
        *,
        is_transient: Any,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Unfreeze quarantined batches whose persisted last_error is a transient fault.

        Unlike manual release (which drops batch ownership), transient recovery
        keeps ``summary_batch_events`` intact whenever unsummarized events still
        belong to the batch so the recovery dispatcher can immediately resume
        summarizing those exact conversations without waiting for new messages.
        Batches with non-transient, empty, ``transient_exhausted`` or
        ``quota_exhausted`` quarantine reasons stay quarantined untouched.
        """
        max_release = max(1, int(limit or 100))

        def recover() -> dict[str, Any]:
            with self._lock, self._transaction_sync():
                rows = self._conn.execute(
                    "SELECT id, last_error, retry_reason FROM summary_batches "
                    "WHERE state='quarantined' ORDER BY updated_at ASC, id"
                ).fetchall()
                scanned = len(rows)
                released_ids: list[str] = []
                retired_empty = 0
                now_text = utc_now()
                for row in rows:
                    if len(released_ids) >= max_release:
                        break
                    batch_id = clean_text(row["id"], 160)
                    last_error = clean_text(row["last_error"], 1800)
                    retry_reason = clean_text(row["retry_reason"], 80).lower()
                    if retry_reason in self.NON_RECOVERABLE_QUARANTINE_REASONS:
                        continue
                    if not batch_id or not last_error or not bool(is_transient(last_error)):
                        continue
                    has_pending_events = bool(
                        self._conn.execute(
                            "SELECT 1 FROM summary_batch_events e "
                            "JOIN timeline t ON t.id=e.event_id "
                            "WHERE e.batch_id=? AND t.summarized_at='' LIMIT 1",
                            (batch_id,),
                        ).fetchone()
                    )
                    if has_pending_events:
                        self._conn.execute(
                            "UPDATE summary_batches SET state='retry_pending',automatic_calls=0,"
                            "repair_used=0,next_retry_at=NULL,retry_reason='',last_error='',"
                            "lease_token='',lease_expires_at=NULL,updated_at=? "
                            "WHERE id=? AND state='quarantined'",
                            (now_text, batch_id),
                        )
                    else:
                        self._conn.execute("DELETE FROM summary_batch_events WHERE batch_id=?", (batch_id,))
                        self._conn.execute(
                            "UPDATE summary_batches SET state='completed',automatic_calls=0,"
                            "repair_used=0,next_retry_at=NULL,retry_reason='',last_error='',"
                            "lease_token='',lease_expires_at=NULL,updated_at=? "
                            "WHERE id=? AND state='quarantined'",
                            (now_text, batch_id),
                        )
                        retired_empty += 1
                    released_ids.append(batch_id)
                return {
                    "ok": True,
                    "scanned": scanned,
                    "released": len(released_ids),
                    "retired_empty": retired_empty,
                    "batch_ids": released_ids,
                }

        return await self._run_sync(recover)

    async def finish_summary_batch(
        self,
        batch_id,
        event_ids,
        *,
        memory_id='',
        no_memory=False,
        reason='',
        record=None,
        records=None,
        mark_timeline=True,
        lease_token='',
        expected_session_revision=None,
    ):
        def finish():
            result_memory_id = memory_id
            inserted_memory_ids: list[str] = []
            mismatch_error: SummarySessionRevisionMismatchError | None = None
            with self._lock:
                with self._transaction_sync():
                    batch_row = self._conn.execute(
                        "SELECT session_id,state,lease_token,lease_expires_at,leased_session_revision,metadata "
                        "FROM summary_batches WHERE id=?",
                        (batch_id,),
                    ).fetchone()
                    if lease_token:
                        if (
                            not batch_row
                            or batch_row["state"] not in {"pending", "retry_pending"}
                            or clean_text(batch_row["lease_token"], 160) != clean_text(lease_token, 160)
                            or not clean_text(batch_row["lease_expires_at"], 40)
                            or clean_text(batch_row["lease_expires_at"], 40) <= utc_now()
                        ):
                            raise RuntimeError("summary batch lease ownership changed before completion")
                    consumed_list = [clean_text(eid, 160) for eid in (event_ids or []) if clean_text(eid, 160)]
                    if batch_row is not None:
                        batch_session_id = clean_text(batch_row["session_id"], 200)
                        live_rev = self._session_revision_for_summary_in_tx(batch_session_id)
                        expected_rev = (
                            int(expected_session_revision)
                            if expected_session_revision is not None
                            else int(batch_row["leased_session_revision"] or 0)
                        )
                        has_discarded_event = False
                        if consumed_list:
                            placeholders = ",".join("?" for _ in consumed_list)
                            discarded_row = self._conn.execute(
                                f"SELECT 1 FROM timeline WHERE id IN ({placeholders}) "
                                "AND COALESCE(checkpoint_discarded_at,'')!='' LIMIT 1",
                                consumed_list,
                            ).fetchone()
                            has_discarded_event = discarded_row is not None
                        if live_rev != expected_rev or has_discarded_event:
                            self._reconcile_aborted_summary_batch_in_tx(
                                batch_id,
                                current_revision=live_rev,
                                refund_call=bool(lease_token),
                            )
                            mismatch_reason = (
                                "timeline_discarded_by_checkpoint_rollback"
                                if has_discarded_event and live_rev == expected_rev
                                else "session_revision_mismatch"
                            )
                            mismatch_error = SummarySessionRevisionMismatchError(
                                f"summary batch {batch_id} aborted: session {batch_session_id} rolled back "
                                f"(expected_revision={expected_rev}, current_revision={live_rev})",
                                batch_id=batch_id,
                                session_id=batch_session_id,
                                expected_revision=expected_rev,
                                current_revision=live_rev,
                                reason=mismatch_reason,
                            )
                    if mismatch_error is None:
                        owned = {r[0] for r in self._conn.execute('SELECT event_id FROM summary_batch_events WHERE batch_id=?', (batch_id,))}
                        consumed = set(event_ids)
                        if not consumed or not consumed <= owned:
                            raise ValueError('summary completion has invalid event ownership')
                        # A reduced prompt budget must release the unconsumed tail for later work.
                        for event_id in owned - consumed:
                            self._conn.execute('DELETE FROM summary_batch_events WHERE event_id=?', (event_id,))
                        record_entries: list[tuple[Any, list[str]]] = []
                        if records:
                            for entry in records:
                                if isinstance(entry, tuple) and len(entry) == 2:
                                    rec_obj, rec_eids = entry
                                    clean_eids = [
                                        clean_text(eid, 160)
                                        for eid in (rec_eids or [])
                                        if clean_text(eid, 160) in consumed
                                    ]
                                    if rec_obj is not None:
                                        record_entries.append((rec_obj, clean_eids or list(consumed)))
                                elif entry is not None:
                                    record_entries.append((entry, list(consumed)))
                        elif record is not None:
                            record_entries.append((record, list(consumed)))
                        for rec_obj, rec_eids in record_entries:
                            mid = self._insert_memory_sync(
                                rec_obj,
                                _commit=False,
                                _source_event_ids=rec_eids,
                            )
                            if mid:
                                inserted_memory_ids.append(mid)
                        if inserted_memory_ids:
                            result_memory_id = inserted_memory_ids[0]
                        if not no_memory and mark_timeline:
                            self._mark_timeline_summarized_sync(list(consumed), _commit=False)
                        if len(inserted_memory_ids) > 1 and batch_row is not None:
                            batch_meta = json_loads(batch_row["metadata"], {})
                            if not isinstance(batch_meta, dict):
                                batch_meta = {}
                            batch_meta["segment_memory_ids"] = list(inserted_memory_ids)
                            batch_meta["segment_count"] = len(inserted_memory_ids)
                            self._conn.execute(
                                "UPDATE summary_batches SET state=?,memory_id=?,last_error=?,metadata=?,next_retry_at=NULL,retry_reason='',lease_token='',lease_expires_at=NULL,updated_at=? WHERE id=?",
                                ('no_memory' if no_memory else 'completed', result_memory_id, clean_text(redact_sensitive_text(reason), 500), json_dumps(redact_sensitive_value(batch_meta)), utc_now(), batch_id),
                            )
                        else:
                            self._conn.execute(
                                "UPDATE summary_batches SET state=?,memory_id=?,last_error=?,next_retry_at=NULL,retry_reason='',lease_token='',lease_expires_at=NULL,updated_at=? WHERE id=?",
                                ('no_memory' if no_memory else 'completed', result_memory_id, clean_text(redact_sensitive_text(reason), 500), utc_now(), batch_id),
                            )
            if mismatch_error is not None:
                raise mismatch_error
            refresh_ids = inserted_memory_ids or ([result_memory_id] if result_memory_id else [])
            if not no_memory and refresh_ids:
                refresher = getattr(self, "_refresh_person_weights_for_memory_sync", None)
                if callable(refresher):
                    for mid in refresh_ids:
                        try:
                            refresher(mid)
                        except Exception:
                            pass
            return result_memory_id
        return await self._run_sync(finish)

    async def summary_progress(self) -> dict[str, Any]:
        def read():
            with self._summary_read_conn() as conn:
                counts = dict(conn.execute('SELECT state,COUNT(*) FROM summary_batches GROUP BY state').fetchall())
                pending = conn.execute('''SELECT COUNT(*) FROM summary_batches b
                    WHERE b.state IN ('pending','retry_pending')
                    AND EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.batch_id=b.id)''').fetchone()[0]
                discarded_events = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM timeline WHERE checkpoint_discarded_at!=''"
                    ).fetchone()[0]
                    or 0
                )
                if discarded_events == 0:
                    timeline = conn.execute('SELECT COUNT(*),MAX(created_at) FROM timeline').fetchone()
                    raw_events = int(timeline[0] or 0)
                    last_recorded_at = timeline[1] or ''
                else:
                    total_timeline = int(conn.execute('SELECT COUNT(*) FROM timeline').fetchone()[0] or 0)
                    raw_events = max(0, total_timeline - discarded_events)
                    last_row = conn.execute(
                        "SELECT MAX(created_at) FROM timeline WHERE COALESCE(checkpoint_discarded_at,'')=''"
                    ).fetchone()
                    last_recorded_at = (last_row[0] if last_row else '') or ''
                memories = conn.execute("SELECT COUNT(*),MAX(created_at) FROM memories WHERE memory_type='conversation_summary' AND review_status!='pending'").fetchone()
                legacy = conn.execute('SELECT COUNT(*) FROM summary_failures').fetchone()[0]
                # Quarantined batches own their events permanently, so report
                # how many raw events are frozen behind human review.
                frozen = conn.execute('''SELECT COUNT(*) FROM summary_batch_events e
                    JOIN summary_batches b ON b.id=e.batch_id WHERE b.state='quarantined' ''').fetchone()[0]
                return {'raw_events': raw_events, 'last_recorded_at': last_recorded_at,
                        'conversation_memories': memories[0], 'last_summary_at': memories[1] or '',
                        'pending_batches': int(pending or 0),
                        'quarantined_batches': int(counts.get('quarantined', 0) or 0),
                        'legacy_failures': int(legacy or 0),
                        'frozen_events': int(frozen or 0),
                        'no_memory_batches': counts.get('no_memory', 0)}
        return await self._run_sync(read)

    async def summary_status_snapshot(
        self,
        *,
        max_events: int,
        include_all_unbatched_rows: bool = False,
    ) -> dict[str, Any]:
        """Internal read-only snapshot; source identity never crosses the page API.

        Read the queue, ownership and call ledger under one consistent read
        snapshot without blocking the store write lock. Do not create batches,
        migrate failures, reserve calls or advance retry times.
        """
        def read():
            with self._summary_read_conn() as conn:
                meaningful = "trim(COALESCE(t.content,''),char(9)||char(10)||char(13)||' ')<>''"
                # 4 KiB partial index idx_timeline_empty_content covers empty rows;
                # when zero empty rows exist (normal production state), raw_events and
                # batch state counts skip reading 60 MiB of timeline.content pages.
                empty_events = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM timeline "
                        "WHERE trim(COALESCE(content,''),char(9)||char(10)||char(13)||' ')=''"
                    ).fetchone()[0]
                    or 0
                )
                discarded_events = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM timeline WHERE checkpoint_discarded_at!=''"
                    ).fetchone()[0]
                    or 0
                )
                discarded_empty = (
                    int(
                        conn.execute(
                            "SELECT COUNT(*) FROM timeline "
                            "WHERE checkpoint_discarded_at!='' "
                            "AND trim(COALESCE(content,''),char(9)||char(10)||char(13)||' ')=''"
                        ).fetchone()[0]
                        or 0
                    )
                    if empty_events > 0 and discarded_events > 0
                    else 0
                )
                all_nonempty = (empty_events - discarded_empty) <= 0
                active = (
                    "b.state IN ('pending','retry_pending') AND "
                    f"{self._summary_content_clause(unsummarized=True, all_timeline_nonempty=all_nonempty)}"
                )
                batches = [dict(row) for row in conn.execute(f"""
                    SELECT b.*, {self._due_clause('b')} AS due
                    FROM summary_batches b WHERE {active} ORDER BY b.created_at,b.id
                    """, self._due_params()).fetchall()]
                by_batch = {batch['id']: [] for batch in batches}
                if by_batch:
                    batch_ids = list(by_batch.keys())
                    for offset in range(0, len(batch_ids), 500):
                        chunk = batch_ids[offset : offset + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        for row in conn.execute(f"""
                            SELECT e.batch_id,t.id,t.event_type,t.session_id,t.scope,
                                   t.subject_id,t.object_id,t.bot_id,t.metadata
                            FROM summary_batch_events e JOIN timeline t ON t.id=e.event_id
                            WHERE e.batch_id IN ({placeholders})
                            ORDER BY e.batch_id,t.created_at,t.id
                            """, chunk).fetchall():
                            by_batch[row['batch_id']].append(dict(row))
                cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec='seconds')
                budgets = {row['session_id']: int(row['calls']) for row in conn.execute("""
                    SELECT session_id,COUNT(*) AS calls FROM summary_batch_calls
                    WHERE automatic=1 AND attempted_at>? GROUP BY session_id
                    """, (cutoff,)).fetchall()}
                originals = {}
                originals_content_clause = "" if all_nonempty else f"AND {meaningful}"
                for row in conn.execute(f"""
                    SELECT t.id,t.event_type,t.session_id,t.scope,t.subject_id,t.object_id,
                           t.bot_id,t.metadata,t.occurred_at,t.created_at
                    FROM timeline t WHERE t.summarized_at='' AND COALESCE(t.checkpoint_discarded_at,'')='' {originals_content_clause}
                      AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=t.id)
                    ORDER BY COALESCE(julianday(NULLIF(t.occurred_at,'')),
                        julianday(NULLIF(t.created_at,'')),0),t.created_at,t.id
                    """).fetchall():
                    key = (row['session_id'], row['scope'])
                    window = originals.setdefault(key, {'total': 0, 'first_occurred_at': row['occurred_at'] or row['created_at'], 'rows': []})
                    window['total'] += 1
                    if include_all_unbatched_rows or len(window['rows']) < max(1, max_events):
                        window['rows'].append(dict(row))
                counts = dict(conn.execute(f"""
                    SELECT b.state,COUNT(*) FROM summary_batches b
                    WHERE {self._summary_content_clause(all_timeline_nonempty=all_nonempty)} GROUP BY b.state
                    """).fetchall())
                memories = dict(conn.execute("""SELECT CASE WHEN review_status IN ('auto','manual')
                        THEN 'adopted' ELSE review_status END AS status,COUNT(*) FROM memories
                    WHERE memory_type='conversation_summary' AND lifecycle!='archived'
                    GROUP BY status""").fetchall())
                total_events = int(conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0] or 0)
                raw_events = max(0, total_events - discarded_events - max(0, empty_events - discarded_empty))
                return {'batches': batches, 'sources': by_batch, 'budgets': budgets,
                        'originals': originals, 'counts': counts, 'memories': memories,
                        'raw_events': int(raw_events)}
        return await self._run_sync(read)

    async def archive_unbatched_orphan_windows(
        self,
        targets: list[dict[str, Any]],
        *,
        marker: str,
    ) -> dict[str, int]:
        """Mark unbatched orphan timeline rows as skipped without deleting chat logs."""
        clean_marker = clean_text(marker, 80) or f"skipped:orphan_identity:{utc_now()}"
        clean_targets = []
        for target in targets or []:
            if not isinstance(target, dict):
                continue
            session_id = clean_text(target.get('session_id'), 200)
            scope = clean_text(target.get('scope'), 40)
            token = clean_text(target.get('window_token'), 32)
            row_guards = []
            for row in target.get('rows') or []:
                if not isinstance(row, dict):
                    continue
                row_id = clean_text(row.get('id'), 160)
                if not row_id:
                    continue
                expected_metadata = row.get('metadata')
                row_guards.append((
                    row_id,
                    clean_text(row.get('object_id'), 120),
                    clean_text(row.get('bot_id'), 120),
                    '' if expected_metadata is None else str(expected_metadata),
                ))
            if session_id and scope and token and row_guards:
                clean_targets.append((token, session_id, scope, row_guards))
        if not clean_targets:
            return {}

        def write() -> dict[str, int]:
            affected_by_window: dict[str, int] = {}
            with self._lock, self._transaction_sync():
                for token, session_id, scope, row_guards in clean_targets:
                    affected = 0
                    for offset in range(0, len(row_guards), 500):
                        chunk = row_guards[offset : offset + 500]
                        cur = self._conn.executemany(
                            """
                            UPDATE timeline
                            SET summarized_at=?
                            WHERE session_id=? AND scope=? AND summarized_at=''
                              AND id=? AND COALESCE(object_id,'')=?
                              AND COALESCE(bot_id,'')=? AND COALESCE(metadata,'')=?
                              AND NOT EXISTS (
                                  SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id
                              )
                            """,
                            [
                                (
                                    clean_marker,
                                    session_id,
                                    scope,
                                    row_id,
                                    object_id,
                                    bot_id,
                                    metadata,
                                )
                                for row_id, object_id, bot_id, metadata in chunk
                            ],
                        )
                        affected += max(0, int(cur.rowcount or 0))
                    if affected:
                        affected_by_window[token] = affected
            return affected_by_window

        return await self._run_sync(write)

    async def reconcile_unbatched_orphan_rows(
        self,
        plans: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Normalize conflicting legacy bot/platform metadata on verified unbatched windows."""
        if not plans:
            return {}

        def write() -> dict[str, int]:
            affected_by_window: dict[str, int] = {}
            with self._lock, self._transaction_sync():
                for plan in plans:
                    token = clean_text(plan.get('window_token'), 32)
                    session_id = clean_text(plan.get('session_id'), 200)
                    scope = clean_text(plan.get('scope'), 40)
                    object_id = clean_text(plan.get('object_id'), 120)
                    affected = 0
                    for row_id, expected_bot_id, expected_metadata, bot_id, metadata in plan.get('updates') or ():
                        clean_id = clean_text(row_id, 160)
                        expected_bot = clean_text(expected_bot_id, 120)
                        expected_meta = '' if expected_metadata is None else str(expected_metadata)
                        clean_bot = clean_text(bot_id, 120)
                        if not token or not session_id or not scope or not clean_id or not clean_bot:
                            continue
                        safe_meta = json_dumps(redact_sensitive_value(metadata))
                        if scope == 'group' and object_id:
                            cur = self._conn.execute(
                                """
                                UPDATE timeline
                                SET bot_id=?, object_id=?, metadata=?
                                WHERE id=? AND session_id=? AND scope=? AND summarized_at=''
                                  AND COALESCE(bot_id,'')=? AND COALESCE(metadata,'')=?
                                  AND NOT EXISTS (
                                      SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id
                                  )
                                """,
                                (clean_bot, object_id, safe_meta, clean_id, session_id, scope,
                                 expected_bot, expected_meta),
                            )
                        else:
                            cur = self._conn.execute(
                                """
                                UPDATE timeline
                                SET bot_id=?, metadata=?
                                WHERE id=? AND session_id=? AND scope=? AND summarized_at=''
                                  AND COALESCE(bot_id,'')=? AND COALESCE(metadata,'')=?
                                  AND NOT EXISTS (
                                      SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id
                                  )
                                """,
                                (clean_bot, safe_meta, clean_id, session_id, scope,
                                 expected_bot, expected_meta),
                            )
                        affected += max(0, int(cur.rowcount or 0))
                    if affected:
                        affected_by_window[token] = affected
            return affected_by_window

        return await self._run_sync(write)

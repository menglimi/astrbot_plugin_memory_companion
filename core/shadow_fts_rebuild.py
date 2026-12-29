"""Atomic batched shadow FTS5 rebuild without blocking live queries.

Preserves ``memory_fts`` contentless FTS5 schema (``content='', contentless_delete=1``
with SQLite < 3.43 fallback), respects outer transaction boundaries (never issuing
premature inner commits or ``BEGIN IMMEDIATE`` inside an active caller transaction),
and performs lock-releasing batched shadow swaps when invoked at top level.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, Callable

# Generous tier-driven FTS rebuild batch sizes (no extra user clutter config).
TIER_FTS_REBUILD_BATCH_SIZE: dict[str, int] = {
    "eco": 400,
    "compat": 500,
    "balanced": 1500,
    "turbo": 4000,
}

DEFAULT_SHADOW_FTS_THRESHOLD = 200
_SHADOW_TABLE = "memory_fts_shadow"
_PREV_TABLE = "memory_fts_prev"


def resolve_fts_rebuild_batch_size(tier: str = "balanced") -> int:
    """Return auto batch size driven by the active 5-tier performance profile."""
    return int(TIER_FTS_REBUILD_BATCH_SIZE.get(str(tier or "balanced").lower(), 1500))


def _drop_table_quietly(conn: sqlite3.Connection, table_name: str) -> None:
    try:
        conn.execute(f"DROP TABLE IF EXISTS {table_name}")
    except sqlite3.Error:
        pass


def _create_shadow_fts_table_sync(conn: sqlite3.Connection) -> bool:
    """Create ``memory_fts_shadow`` preserving contentless FTS5 schema from ``memory_fts``.

    Returns True when the created shadow table is contentless (``content=''``).
    """
    existing = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
    ).fetchone()
    live_sql = str(existing[0] or "").lower() if existing is not None else ""
    prefer_contentless = (not live_sql) or ("content=''" in live_sql) or ('content=""' in live_sql)
    if prefer_contentless:
        try:
            conn.execute(
                f"CREATE VIRTUAL TABLE {_SHADOW_TABLE} "
                "USING fts5(search_text, content='', contentless_delete=1, tokenize='unicode61')"
            )
            return True
        except sqlite3.OperationalError as exc:
            if "contentless_delete" not in str(exc).lower():
                raise
    conn.execute(
        f"CREATE VIRTUAL TABLE {_SHADOW_TABLE} USING fts5(search_text, tokenize='unicode61')"
    )
    return False


def _rebuild_inline_transactional_sync(
    conn: sqlite3.Connection,
    *,
    indexable_where_sql: str,
    text_builder: Callable[[sqlite3.Row], str],
    batch_size: int,
    commit_after: bool,
    started: float,
) -> dict[str, Any]:
    """Rebuild ``memory_fts`` in place without breaking an outer transaction."""
    conn.execute("DELETE FROM memory_fts")
    cur = conn.execute(
        f"SELECT rowid AS _fts_rowid, * FROM memories WHERE {indexable_where_sql}"
    )
    count = 0
    while True:
        rows = cur.fetchmany(batch_size)
        if not rows:
            break
        payload = [(int(r["_fts_rowid"]), text_builder(r)) for r in rows]
        conn.executemany(
            "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
            payload,
        )
        count += len(payload)
    if commit_after:
        conn.commit()
    return {
        "mode": "inline",
        "rebuilt": count,
        "batch_size": batch_size,
        "replayed": 0,
        "swap_ms": round((time.perf_counter() - started) * 1000.0, 2),
    }


def rebuild_memory_fts_atomic_shadow_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    *,
    indexable_where_sql: str,
    text_builder: Callable[[sqlite3.Row], str],
    batch_size: int = 1500,
    shadow_threshold: int = DEFAULT_SHADOW_FTS_THRESHOLD,
    on_batch_hook: Callable[[int], None] | None = None,
    in_outer_transaction: bool | None = None,
) -> dict[str, Any]:
    """Rebuild ``memory_fts`` via an atomic shadow table swap when outside an outer transaction.

    Parameters
    ----------
    conn:
        Primary writable SQLite connection.
    lock:
        Store re-entrant write lock. Released between batches ONLY when invoked
        outside an active outer transaction; when called inside an open caller
        transaction (e.g., ``_init_db`` or consistency repair), falls back to
        transactional inline rebuild so outer atomicity is never broken.
    indexable_where_sql:
        SQL WHERE clause matching memories that belong in ``memory_fts``.
    text_builder:
        Callable mapping one ``memories`` row to its tokenized FTS string.
    batch_size:
        Rows processed per batch (auto-driven by performance tier).
    shadow_threshold:
        Row count at or above which atomic shadow swap is used.
    on_batch_hook:
        Optional test/telemetry hook invoked after each batch commit.
    in_outer_transaction:
        Override detection of whether caller owns an outer SQLite transaction.
    """
    started = time.perf_counter()
    eff_batch = max(100, min(10000, int(batch_size or 1500)))

    with lock:
        outer_tx = bool(conn.in_transaction) if in_outer_transaction is None else bool(in_outer_transaction)
        if outer_tx:
            return _rebuild_inline_transactional_sync(
                conn,
                indexable_where_sql=indexable_where_sql,
                text_builder=text_builder,
                batch_size=eff_batch,
                commit_after=False,
                started=started,
            )
        total_row = conn.execute(
            f"SELECT COUNT(*) FROM memories WHERE {indexable_where_sql}"
        ).fetchone()
        total_indexable = int(total_row[0] or 0) if total_row else 0
        start_updated_row = conn.execute(
            "SELECT COALESCE(MAX(updated_at), '') FROM memories"
        ).fetchone()
        start_watermark = str(start_updated_row[0] or "") if start_updated_row else ""

        # Small DB fast path: single clean transaction (<5ms).
        if total_indexable < max(0, int(shadow_threshold)):
            return _rebuild_inline_transactional_sync(
                conn,
                indexable_where_sql=indexable_where_sql,
                text_builder=text_builder,
                batch_size=eff_batch,
                commit_after=True,
                started=started,
            )

    # Atomic Shadow FTS5 Rebuild path: live `memory_fts` remains 100% online!
    rebuilt_count = 0
    last_rowid = 0
    contentless_shadow = False
    try:
        with lock:
            _drop_table_quietly(conn, _SHADOW_TABLE)
            _drop_table_quietly(conn, _PREV_TABLE)
            contentless_shadow = _create_shadow_fts_table_sync(conn)
            conn.commit()

        batch_num = 0
        while True:
            with lock:
                rows = conn.execute(
                    f"SELECT rowid AS _fts_rowid, * FROM memories "
                    f"WHERE rowid > ? AND ({indexable_where_sql}) "
                    f"ORDER BY rowid ASC LIMIT ?",
                    (last_rowid, eff_batch),
                ).fetchall()
                if not rows:
                    break
                payload = [(int(r["_fts_rowid"]), text_builder(r)) for r in rows]
                last_rowid = int(rows[-1]["_fts_rowid"])
                # Strictly ascending rowids: plain INSERT is 100% compatible with contentless FTS5.
                conn.executemany(
                    f"INSERT INTO {_SHADOW_TABLE}(rowid, search_text) VALUES(?, ?)",
                    payload,
                )
                conn.commit()
                rebuilt_count += len(payload)
                batch_num += 1
            if callable(on_batch_hook):
                on_batch_hook(batch_num)
            # Yield briefly outside the lock so concurrent chat queries stay snappy.
            time.sleep(0)

        # Atomic swap + concurrent write delta replay inside one brief locked step.
        swap_started = time.perf_counter()
        replayed = 0
        with lock:
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Replay only rows added past last_rowid OR modified since a non-empty watermark.
                if start_watermark:
                    delta_rows = conn.execute(
                        f"SELECT rowid AS _fts_rowid, * FROM memories "
                        f"WHERE (rowid > ? OR updated_at >= ?) AND ({indexable_where_sql})",
                        (last_rowid, start_watermark),
                    ).fetchall()
                else:
                    delta_rows = conn.execute(
                        f"SELECT rowid AS _fts_rowid, * FROM memories "
                        f"WHERE rowid > ? AND ({indexable_where_sql})",
                        (last_rowid,),
                    ).fetchall()
                if delta_rows:
                    delta_payload = [(int(r["_fts_rowid"]), text_builder(r)) for r in delta_rows]
                    # Use DELETE + INSERT (never INSERT OR REPLACE) for contentless FTS5 safety.
                    conn.executemany(
                        f"DELETE FROM {_SHADOW_TABLE} WHERE rowid=?",
                        [(rid,) for rid, _ in delta_payload],
                    )
                    conn.executemany(
                        f"INSERT INTO {_SHADOW_TABLE}(rowid, search_text) VALUES(?, ?)",
                        delta_payload,
                    )
                    replayed = len(delta_payload)

                stale_rows = conn.execute(
                    f"SELECT s.rowid FROM {_SHADOW_TABLE} s "
                    f"LEFT JOIN memories m ON m.rowid = s.rowid AND ({indexable_where_sql}) "
                    f"WHERE m.rowid IS NULL"
                ).fetchall()
                if stale_rows:
                    conn.executemany(
                        f"DELETE FROM {_SHADOW_TABLE} WHERE rowid=?",
                        [(int(r[0]),) for r in stale_rows],
                    )

                conn.execute(f"ALTER TABLE memory_fts RENAME TO {_PREV_TABLE}")
                conn.execute(f"ALTER TABLE {_SHADOW_TABLE} RENAME TO memory_fts")
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            final_count_row = conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()
            final_count = int(final_count_row[0] or 0) if final_count_row else rebuilt_count
        swap_ms = round((time.perf_counter() - swap_started) * 1000.0, 2)

        # Drop old table outside the hot swap.
        with lock:
            _drop_table_quietly(conn, _PREV_TABLE)
            conn.commit()

        return {
            "mode": "shadow_swap",
            "contentless": contentless_shadow,
            "rebuilt": final_count,
            "batch_size": eff_batch,
            "replayed": replayed,
            "swap_ms": swap_ms,
            "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
    except BaseException:
        with lock:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            _drop_table_quietly(conn, _SHADOW_TABLE)
            try:
                conn.commit()
            except sqlite3.Error:
                pass
        raise

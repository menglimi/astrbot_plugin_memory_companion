"""Unified reversible memory mutation ledger ("记忆时光机账本").

Provides a thin, atomic, 30-day rolling TTL ledger table (``memory_mutation_ledger``)
that records pre-mutation row snapshots and post-mutation derived IDs across four
unified mutation primitives:

- ``decay_archive`` (睡眠衰减归档)
- ``orphan_claim`` (孤儿认领)
- ``dedup_merge`` (记忆去重合并)
- ``resummarize`` (一键重总结)

Design guarantees:
- **Zero ``executescript()``**: schema DDL uses individual ``conn.execute()`` calls
  and runs during ``MemoryStore.initialize()`` outside write transactions.
- **Chunked SQL ``IN (?)``**: every bulk query/delete slices IDs to ``<= 450``
  placeholders so large batches never hit SQLite's variable limit.
- **Idempotent single-step rollback**: restores original memory rows atomically,
  safely soft-archives newly generated ``after_ids`` (removing them from FTS5 and
  active embeddings), stamps ``rolled_back_at``, and returns
  ``status="already_rolled_back"`` on repeated calls.
- **Safe async execution**: all async entrypoints dispatch through
  ``getattr(store, "_run_sync", None) or store._run_recoverable_database_operation``
  rather than bare ``asyncio.to_thread``.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import clean_text, json_dumps, json_loads, new_id, utc_now

logger = logging.getLogger("astrbot")

MUTATION_LEDGER_TABLE = "memory_mutation_ledger"
DEFAULT_MUTATION_LEDGER_TTL_DAYS = 30
SQL_IN_CHUNK_SIZE = 450
MAX_MUTATION_LEDGER_LIMIT = 200

OP_KIND_DECAY_ARCHIVE = "decay_archive"
OP_KIND_ORPHAN_CLAIM = "orphan_claim"
OP_KIND_DEDUP_MERGE = "dedup_merge"
OP_KIND_RESUMMARIZE = "resummarize"

SUPPORTED_MUTATION_OP_KINDS = frozenset(
    {
        OP_KIND_DECAY_ARCHIVE,
        OP_KIND_ORPHAN_CLAIM,
        OP_KIND_DEDUP_MERGE,
        OP_KIND_RESUMMARIZE,
    }
)

MUTATION_OP_META: dict[str, dict[str, str]] = {
    OP_KIND_DECAY_ARCHIVE: {
        "label": "睡眠衰减归档",
        "short_label": "衰减归档",
        "tone": "sleep",
    },
    OP_KIND_ORPHAN_CLAIM: {
        "label": "孤儿记忆认领",
        "short_label": "孤儿认领",
        "tone": "claim",
    },
    OP_KIND_DEDUP_MERGE: {
        "label": "记忆去重合并",
        "short_label": "去重合并",
        "tone": "merge",
    },
    OP_KIND_RESUMMARIZE: {
        "label": "一键重总结",
        "short_label": "重总结",
        "tone": "resummarize",
    },
}

_NON_RECALLABLE_LIFECYCLES = frozenset({"archived"})
_NON_RECALLABLE_VALIDITY = frozenset({"archived", "deleted", "superseded", "quarantined"})

_ORPHAN_CLAIM_ALLOWED_FIELDS = frozenset(
    {
        "owner_bot_id",
        "session_id",
        "scope",
        "visibility",
        "platform",
        "group_id",
        "subject_kind",
        "subject_id",
        "subject_name",
        "subject_role",
        "subject_person_id",
        "identity_assurance",
        "object_kind",
        "object_id",
        "object_name",
        "object_role",
        "lifecycle",
        "validity_status",
        "metadata",
    }
)


def _chunk_ids(ids: Iterable[Any], chunk_size: int = SQL_IN_CHUNK_SIZE) -> Iterator[list[str]]:
    """Yield deduplicated clean ID slices strictly bounded to ``<= 450`` items."""
    size = max(1, min(SQL_IN_CHUNK_SIZE, int(chunk_size or SQL_IN_CHUNK_SIZE)))
    seen: set[str] = set()
    buf: list[str] = []
    for raw in ids:
        cleaned = clean_text(raw, 120)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        buf.append(cleaned)
        if len(buf) >= size:
            yield buf
            buf = []
    if buf:
        yield buf


def _dedupe_clean_ids(ids: Iterable[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        cleaned = clean_text(raw, 120)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _parse_utc_iso(raw: Any) -> datetime | None:
    text = clean_text(raw, 80)
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compute_expires_at(created_at: str, *, ttl_days: int = DEFAULT_MUTATION_LEDGER_TTL_DAYS) -> str:
    base_dt = _parse_utc_iso(created_at) or datetime.now(timezone.utc)
    safe_days = max(0, int(ttl_days))
    return (base_dt + timedelta(days=safe_days)).isoformat(timespec="seconds")


def _is_expired(expires_at: str, now_iso: str) -> bool:
    exp_dt = _parse_utc_iso(expires_at)
    if exp_dt is None:
        return False
    now_dt = _parse_utc_iso(now_iso) or datetime.now(timezone.utc)
    return exp_dt <= now_dt


def ensure_mutation_ledger_schema_sync(conn: sqlite3.Connection) -> None:
    """Idempotently create ``memory_mutation_ledger`` and its indexes without ``executescript()``."""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {MUTATION_LEDGER_TABLE} (
            batch_id TEXT PRIMARY KEY,
            op_kind TEXT NOT NULL,
            actor TEXT NOT NULL,
            summary_text TEXT NOT NULL,
            affected_count INTEGER NOT NULL DEFAULT 0,
            before_json TEXT NOT NULL,
            after_ids_json TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{{}}',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            rolled_back_at TEXT
        )
        """
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_memory_mutation_ledger_created_at "
        f"ON {MUTATION_LEDGER_TABLE}(created_at DESC)"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_memory_mutation_ledger_expires_at "
        f"ON {MUTATION_LEDGER_TABLE}(expires_at)"
    )


def _writable_memory_columns_sync(conn: sqlite3.Connection) -> tuple[str, ...]:
    """Return writable (non-generated) column names of the ``memories`` table."""
    try:
        rows = conn.execute("PRAGMA table_xinfo(memories)").fetchall()
        cols = [
            str(row["name"])
            for row in rows
            if str(row["name"]) and int(row["hidden"] or 0) == 0
        ]
        if cols:
            return tuple(cols)
    except sqlite3.OperationalError:
        pass
    rows = conn.execute("PRAGMA table_info(memories)").fetchall()
    return tuple(str(row["name"]) for row in rows if str(row["name"]))


def serialize_memory_row_sync(
    conn: sqlite3.Connection,
    row: sqlite3.Row | Mapping[str, Any],
    *,
    writable_columns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Extract a JSON-serializable dict of all writable columns from a memory row."""
    cols = tuple(writable_columns) if writable_columns is not None else _writable_memory_columns_sync(conn)
    row_keys = set(row.keys()) if hasattr(row, "keys") else set()
    snap: dict[str, Any] = {}
    for col in cols:
        if col in row_keys:
            value = row[col]
            if isinstance(value, (bytes, bytearray, memoryview)):
                value = bytes(value).decode("utf-8", errors="replace")
            snap[col] = value
    return snap


def snapshot_memory_rows_sync(
    conn: sqlite3.Connection,
    memory_ids: Iterable[str],
    *,
    exclude_archived: bool = False,
) -> list[dict[str, Any]]:
    """Snapshot full writable columns for ``memory_ids`` using ``<= 450`` chunked ``IN`` queries."""
    ordered_ids = _dedupe_clean_ids(memory_ids)
    if not ordered_ids:
        return []
    cols = _writable_memory_columns_sync(conn)
    if not cols or "id" not in cols:
        return []
    col_sql = ", ".join(cols)
    extra_filter = " AND lifecycle!='archived'" if exclude_archived else ""
    by_id: dict[str, dict[str, Any]] = {}
    for chunk in _chunk_ids(ordered_ids):
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT {col_sql} FROM memories WHERE id IN ({marks}){extra_filter}",
            chunk,
        ).fetchall()
        for row in rows:
            snap = serialize_memory_row_sync(conn, row, writable_columns=cols)
            rid = clean_text(snap.get("id"), 120)
            if rid:
                by_id[rid] = snap
    return [by_id[mid] for mid in ordered_ids if mid in by_id]


def build_mutation_summary_text(
    op_kind: str,
    *,
    affected_count: int,
    after_count: int = 0,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Build warm, plain Chinese summary copy for the Time Machine timeline."""
    count = max(0, int(affected_count or 0))
    after = max(0, int(after_count or 0))
    meta = dict(metadata or {})
    if op_kind == OP_KIND_DECAY_ARCHIVE:
        if after > 0:
            return f"整理并归档了 {count} 条旧琐事，凝练成 {after} 条回忆"
        return f"整理并归档了 {count} 条久未触及的旧琐事"
    if op_kind == OP_KIND_ORPHAN_CLAIM:
        return f"认领并归位了 {count} 条未归属的历史记忆"
    if op_kind == OP_KIND_DEDUP_MERGE:
        dup_archived = int(meta.get("duplicates_archived") or 0)
        kept = int(meta.get("kept_count") or 0)
        if dup_archived > 0 and kept > 0:
            return f"去重合并了 {dup_archived} 条重复记忆，保留了 {kept} 条主记忆"
        return f"去重合并了 {count} 条重复记忆"
    if op_kind == OP_KIND_RESUMMARIZE:
        source_events = int(meta.get("source_event_count") or 0)
        if source_events > 0:
            return f"依据 {source_events} 条保留原文重新总结了 {max(1, count)} 条记忆"
        return f"依据保留原文重新总结了 {max(1, count)} 条记忆"
    return f"记录了 {count} 条记忆变更"


def _extract_before_rows(before_json: Any) -> list[dict[str, Any]]:
    parsed = json_loads(before_json, {}) if isinstance(before_json, str) else before_json
    if isinstance(parsed, dict):
        items = parsed.get("memories")
        if isinstance(items, list):
            return [dict(item) for item in items if isinstance(item, dict) and clean_text(item.get("id"), 120)]
        return []
    if isinstance(parsed, list):
        return [dict(item) for item in parsed if isinstance(item, dict) and clean_text(item.get("id"), 120)]
    return []


def _extract_after_ids(after_ids_json: Any) -> list[str]:
    parsed = json_loads(after_ids_json, []) if isinstance(after_ids_json, str) else after_ids_json
    if not isinstance(parsed, list):
        return []
    return _dedupe_clean_ids(parsed)


def _format_ledger_item(row: sqlite3.Row | Mapping[str, Any], *, now_iso: str) -> dict[str, Any]:
    op_kind = clean_text(row["op_kind"], 60)
    op_meta = MUTATION_OP_META.get(op_kind, {"label": op_kind or "记忆变更", "short_label": "变更", "tone": "default"})
    rolled_back_at = clean_text(row["rolled_back_at"], 80) if row["rolled_back_at"] else ""
    expires_at = clean_text(row["expires_at"], 80)
    expired = (not rolled_back_at) and _is_expired(expires_at, now_iso)
    if rolled_back_at:
        status = "rolled_back"
        status_label = "已放回记忆"
    elif expired:
        status = "expired"
        status_label = "已过保留期"
    else:
        status = "active"
        status_label = "可放回"
    before_rows = _extract_before_rows(row["before_json"])
    after_ids = _extract_after_ids(row["after_ids_json"])
    meta = json_loads(row["metadata_json"], {})
    if not isinstance(meta, dict):
        meta = {}
    affected_count = max(0, int(row["affected_count"] or 0))
    summary_text = clean_text(row["summary_text"], 400) or build_mutation_summary_text(
        op_kind,
        affected_count=affected_count,
        after_count=len(after_ids),
        metadata=meta,
    )
    return {
        "batch_id": clean_text(row["batch_id"], 120),
        "op_kind": op_kind,
        "op_label": op_meta["label"],
        "op_short_label": op_meta["short_label"],
        "op_tone": op_meta["tone"],
        "actor": clean_text(row["actor"], 80),
        "summary_text": summary_text,
        "affected_count": affected_count,
        "before_count": len(before_rows),
        "after_ids": after_ids,
        "after_count": len(after_ids),
        "metadata": meta,
        "created_at": clean_text(row["created_at"], 80),
        "expires_at": expires_at,
        "rolled_back_at": rolled_back_at or None,
        "status": status,
        "status_label": status_label,
        "can_rollback": status == "active",
    }


def _prune_expired_on_conn(conn: sqlite3.Connection, now_iso: str) -> int:
    try:
        cur = conn.execute(
            f"""
            DELETE FROM {MUTATION_LEDGER_TABLE}
            WHERE expires_at != ''
              AND julianday(expires_at) IS NOT NULL
              AND julianday(expires_at) <= julianday(?)
            """,
            (now_iso,),
        )
        return int(cur.rowcount or 0)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise


def prune_expired_mutation_batches_sync(
    store: Any,
    *,
    now: str = "",
    _conn: sqlite3.Connection | None = None,
) -> int:
    """Delete mutation ledger rows whose rolling TTL has expired."""
    if getattr(store, "_read_only", False):
        return 0
    now_iso = clean_text(now, 80) or utc_now()
    if _conn is not None:
        return _prune_expired_on_conn(_conn, now_iso)
    with store._lock, store._transaction_sync():
        return _prune_expired_on_conn(store._conn, now_iso)


def record_mutation_batch_sync(
    store: Any,
    *,
    op_kind: str,
    actor: str,
    before_rows: Sequence[Mapping[str, Any]],
    after_ids: Sequence[str] = (),
    summary_text: str = "",
    affected_count: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    batch_id: str = "",
    created_at: str = "",
    expires_at: str = "",
    ttl_days: int = DEFAULT_MUTATION_LEDGER_TTL_DAYS,
    auto_prune: bool = True,
    _conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Atomically record a mutation batch snapshot into ``memory_mutation_ledger``."""
    if getattr(store, "_read_only", False):
        raise PermissionError("database is read-only")
    clean_op = clean_text(op_kind, 60)
    if clean_op not in SUPPORTED_MUTATION_OP_KINDS:
        raise ValueError(f"unsupported mutation op_kind: {clean_op!r}")
    clean_actor = clean_text(actor, 80) or "system"
    normalized_before: list[dict[str, Any]] = []
    for item in before_rows or ():
        if not isinstance(item, Mapping):
            continue
        rid = clean_text(item.get("id"), 120)
        if not rid:
            continue
        snap = dict(item)
        snap["id"] = rid
        normalized_before.append(snap)
    normalized_after = _dedupe_clean_ids(after_ids or ())
    safe_meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    safe_affected = (
        max(0, int(affected_count))
        if affected_count is not None
        else len(normalized_before)
    )
    safe_summary = clean_text(summary_text, 400) or build_mutation_summary_text(
        clean_op,
        affected_count=safe_affected,
        after_count=len(normalized_after),
        metadata=safe_meta,
    )
    bid = clean_text(batch_id, 120) or new_id("ml")
    created_iso = clean_text(created_at, 80) or utc_now()
    expires_iso = clean_text(expires_at, 80) or _compute_expires_at(
        created_iso,
        ttl_days=ttl_days,
    )
    before_json = json_dumps({"version": 1, "memories": normalized_before})
    after_ids_json = json_dumps(normalized_after)
    metadata_json = json_dumps(safe_meta)

    def _write(conn: sqlite3.Connection) -> None:
        if auto_prune:
            _prune_expired_on_conn(conn, created_iso)
        conn.execute(
            f"""
            INSERT INTO {MUTATION_LEDGER_TABLE} (
                batch_id,
                op_kind,
                actor,
                summary_text,
                affected_count,
                before_json,
                after_ids_json,
                metadata_json,
                created_at,
                expires_at,
                rolled_back_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                bid,
                clean_op,
                clean_actor,
                safe_summary,
                safe_affected,
                before_json,
                after_ids_json,
                metadata_json,
                created_iso,
                expires_iso,
            ),
        )

    if _conn is not None:
        _write(_conn)
    else:
        with store._lock, store._transaction_sync():
            _write(store._conn)

    return _format_ledger_item(
        {
            "batch_id": bid,
            "op_kind": clean_op,
            "actor": clean_actor,
            "summary_text": safe_summary,
            "affected_count": safe_affected,
            "before_json": before_json,
            "after_ids_json": after_ids_json,
            "metadata_json": metadata_json,
            "created_at": created_iso,
            "expires_at": expires_iso,
            "rolled_back_at": None,
        },
        now_iso=created_iso,
    )


def list_mutation_batches_sync(
    store: Any,
    *,
    limit: int = 50,
    op_kind: str = "",
    include_rolled_back: bool = True,
    include_expired: bool = False,
    now: str = "",
) -> list[dict[str, Any]]:
    """Return recent mutation ledger entries ordered newest-first."""
    safe_limit = max(1, min(MAX_MUTATION_LEDGER_LIMIT, int(limit or 50)))
    clean_op = clean_text(op_kind, 60)
    if clean_op and clean_op not in SUPPORTED_MUTATION_OP_KINDS:
        raise ValueError(f"unsupported mutation op_kind: {clean_op!r}")
    now_iso = clean_text(now, 80) or utc_now()

    where_clauses: list[str] = []
    params: list[Any] = []
    if clean_op:
        where_clauses.append("op_kind = ?")
        params.append(clean_op)
    if not include_rolled_back:
        where_clauses.append("(rolled_back_at IS NULL OR rolled_back_at = '')")
    if not include_expired:
        where_clauses.append(
            "(expires_at = '' OR julianday(expires_at) IS NULL OR julianday(expires_at) > julianday(?))"
        )
        params.append(now_iso)
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    query = (
        f"SELECT batch_id, op_kind, actor, summary_text, affected_count, "
        f"before_json, after_ids_json, metadata_json, created_at, expires_at, rolled_back_at "
        f"FROM {MUTATION_LEDGER_TABLE} {where_sql} "
        f"ORDER BY created_at DESC, rowid DESC LIMIT ?"
    )
    params.append(safe_limit)

    def _query(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        try:
            return conn.execute(query, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise

    read_ctx = getattr(store, "_read_conn_sync", None)
    if callable(read_ctx):
        with read_ctx() as conn:
            rows = _query(conn)
    else:
        with store._lock:
            rows = _query(store._conn)
    return [_format_ledger_item(row, now_iso=now_iso) for row in rows]


def _invalidate_store_vector_caches_locked(store: Any) -> None:
    """Clear store-owned vector/candidate caches while ``store._lock`` is held."""
    inv_vec = getattr(store, "invalidate_vector_caches_sync", None)
    if callable(inv_vec):
        try:
            inv_vec()
        except Exception as exc:
            logger.warning("[MemoryCompanion] 时光机回滚失效向量缓存失败: %s", exc)
    emb_cache = getattr(store, "_embedding_candidate_cache", None)
    if isinstance(emb_cache, dict):
        emb_cache.clear()
    if hasattr(store, "_embedding_candidate_cache_revision"):
        store._embedding_candidate_cache_revision = ""
    if hasattr(store, "_vector_cache_epoch"):
        try:
            store._vector_cache_epoch = int(getattr(store, "_vector_cache_epoch") or 0) + 1
        except (TypeError, ValueError):
            pass


def _invalidate_store_caches_after_commit(store: Any, *, reason: str) -> list[str]:
    haystack_cache = getattr(store, "haystack_cache", None)
    if haystack_cache is not None and hasattr(haystack_cache, "clear"):
        try:
            haystack_cache.clear()
        except Exception:
            pass
    inv_reg = getattr(store, "invalidate_registered_caches", None)
    if callable(inv_reg):
        return list(inv_reg(reason=reason) or [])
    return []


def _sync_fts_for_memory_ids_locked(store: Any, conn: sqlite3.Connection, memory_ids: Sequence[str]) -> None:
    if not getattr(store, "_fts_enabled", False):
        return
    upsert_fts = getattr(store, "_upsert_memory_fts_row", None)
    delete_fts = getattr(store, "_delete_memory_fts_row", None)
    if not callable(upsert_fts) or not callable(delete_fts):
        return
    for chunk in _chunk_ids(memory_ids):
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT rowid AS _fts_rowid, * FROM memories WHERE id IN ({marks})",
            chunk,
        ).fetchall()
        found_ids: set[str] = set()
        for row in rows:
            mid = clean_text(row["id"], 120)
            found_ids.add(mid)
            lifecycle = clean_text(row["lifecycle"], 40).lower()
            validity = clean_text(row["validity_status"], 40).lower()
            if lifecycle in _NON_RECALLABLE_LIFECYCLES or validity in _NON_RECALLABLE_VALIDITY:
                delete_fts(mid, rowid=int(row["_fts_rowid"]))
            else:
                upsert_fts(row)
        for missing_id in chunk:
            if missing_id not in found_ids:
                delete_fts(missing_id)


def rollback_mutation_batch_sync(
    store: Any,
    batch_id: str,
    *,
    actor: str = "operator",
    now: str = "",
) -> dict[str, Any]:
    """Atomically and idempotently roll back a recorded mutation ledger batch.

    - Restores every original row captured in ``before_json`` (status, lifecycle,
      content, evidence, tags, metadata, owner/session, etc.).
    - Safely archives newly generated ``after_ids`` (those not present in
      ``before_json``), stripping them from ``memory_fts`` and ``memory_embeddings``
      so they no longer duplicate restored originals in recall.
    - Stamps ``rolled_back_at`` so repeated rollbacks idempotently return
      ``status="already_rolled_back"``.
    - Invalidates vector and registered store caches after commit.
    """
    if getattr(store, "_read_only", False):
        raise PermissionError("database is read-only")
    bid = clean_text(batch_id, 120)
    if not bid:
        raise ValueError("缺少要回滚的批次编号（batch_id）")
    clean_actor = clean_text(actor, 80) or "operator"
    now_iso = clean_text(now, 80) or utc_now()

    restored_ids: list[str] = []
    archived_after_ids: list[str] = []
    op_kind = ""
    op_label = ""
    summary_text = ""

    with store._lock, store._transaction_sync():
        conn: sqlite3.Connection = store._conn
        ledger_row = conn.execute(
            f"SELECT * FROM {MUTATION_LEDGER_TABLE} WHERE batch_id = ?",
            (bid,),
        ).fetchone()
        if ledger_row is None:
            raise LookupError(f"未找到对应的记忆变动记录：{bid}")

        op_kind = clean_text(ledger_row["op_kind"], 60)
        op_meta = MUTATION_OP_META.get(op_kind, {"label": op_kind or "记忆变更"})
        op_label = op_meta["label"]
        summary_text = clean_text(ledger_row["summary_text"], 400)

        existing_rolled_back = (
            clean_text(ledger_row["rolled_back_at"], 80)
            if ledger_row["rolled_back_at"]
            else ""
        )
        if existing_rolled_back:
            return {
                "ok": True,
                "status": "already_rolled_back",
                "already_rolled_back": True,
                "batch_id": bid,
                "op_kind": op_kind,
                "op_label": op_label,
                "summary_text": summary_text,
                "restored_count": 0,
                "archived_after_count": 0,
                "restored_ids": [],
                "archived_after_ids": [],
                "rolled_back_at": existing_rolled_back,
                "caches_invalidated": [],
                "message": "这条记忆变动之前已经放回过啦，原记忆保持完好。",
            }

        expires_at = clean_text(ledger_row["expires_at"], 80)
        if _is_expired(expires_at, now_iso):
            raise ValueError("该条变更记录已超过 30 天保留期，无法再执行回滚")

        before_rows = _extract_before_rows(ledger_row["before_json"])
        after_ids = _extract_after_ids(ledger_row["after_ids_json"])
        writable_cols = _writable_memory_columns_sync(conn)
        writable_set = set(writable_cols)

        # Capture current content of before_ids in <=450 chunks so we only invalidate
        # embeddings whose text actually changed (preserving valid vectors on unarchive).
        before_ids = _dedupe_clean_ids(row.get("id") for row in before_rows)
        before_id_set = set(before_ids)
        current_content_by_id: dict[str, str] = {}
        for chunk in _chunk_ids(before_ids):
            marks = ",".join("?" for _ in chunk)
            existing_rows = conn.execute(
                f"SELECT id, content FROM memories WHERE id IN ({marks})",
                chunk,
            ).fetchall()
            for existing_row in existing_rows:
                current_content_by_id[clean_text(existing_row["id"], 120)] = str(
                    existing_row["content"] or ""
                )

        embedding_invalidate_ids: list[str] = []
        for snap in before_rows:
            mid = clean_text(snap.get("id"), 120)
            if not mid:
                continue
            restore_cols = [col for col in writable_cols if col in snap and col in writable_set]
            if "id" not in restore_cols:
                restore_cols.insert(0, "id")
            values: list[Any] = []
            for col in restore_cols:
                val = snap.get(col)
                if col in {"tags", "metadata"} and not isinstance(val, str):
                    val = json_dumps(val if val is not None else ([] if col == "tags" else {}))
                values.append(val)
            col_sql = ", ".join(restore_cols)
            marks = ", ".join("?" for _ in restore_cols)
            update_cols = [col for col in restore_cols if col != "id"]
            if update_cols:
                update_sql = ", ".join(f"{col}=excluded.{col}" for col in update_cols)
                sql = (
                    f"INSERT INTO memories ({col_sql}) VALUES ({marks}) "
                    f"ON CONFLICT(id) DO UPDATE SET {update_sql}"
                )
            else:
                sql = f"INSERT OR IGNORE INTO memories ({col_sql}) VALUES ({marks})"
            conn.execute(sql, values)
            restored_ids.append(mid)
            snap_content = str(snap.get("content") or "")
            if mid not in current_content_by_id or current_content_by_id[mid] != snap_content:
                embedding_invalidate_ids.append(mid)

        if embedding_invalidate_ids:
            for chunk in _chunk_ids(embedding_invalidate_ids):
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM memory_embeddings WHERE memory_id IN ({marks})",
                    chunk,
                )

        if restored_ids:
            _sync_fts_for_memory_ids_locked(store, conn, restored_ids)

        # Safely archive newly generated after_ids (e.g., condensed decay summaries)
        # that were not part of before_rows so active recall never duplicates.
        new_after_ids = [aid for aid in after_ids if aid not in before_id_set]
        if new_after_ids:
            delete_fts = getattr(store, "_delete_memory_fts_row", None)
            fts_enabled = bool(getattr(store, "_fts_enabled", False))
            for chunk in _chunk_ids(new_after_ids):
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT rowid AS _fts_rowid, id, metadata FROM memories WHERE id IN ({marks})",
                    chunk,
                ).fetchall()
                for row in rows:
                    aid = clean_text(row["id"], 120)
                    meta = json_loads(row["metadata"], {})
                    if not isinstance(meta, dict):
                        meta = {}
                    meta["mutation_ledger_rollback"] = {
                        "batch_id": bid,
                        "op_kind": op_kind,
                        "rolled_back_at": now_iso,
                        "actor": clean_actor,
                    }
                    conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived',
                            validity_status='archived',
                            metadata=?,
                            updated_at=?
                        WHERE id=?
                        """,
                        (json_dumps(meta), now_iso, aid),
                    )
                    if fts_enabled and callable(delete_fts):
                        delete_fts(aid, rowid=int(row["_fts_rowid"]))
                    archived_after_ids.append(aid)
            if archived_after_ids:
                for chunk in _chunk_ids(archived_after_ids):
                    marks = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM memory_embeddings WHERE memory_id IN ({marks})",
                        chunk,
                    )

        ledger_meta = json_loads(ledger_row["metadata_json"], {})
        if not isinstance(ledger_meta, dict):
            ledger_meta = {}
        ledger_meta["rollback"] = {
            "actor": clean_actor,
            "rolled_back_at": now_iso,
            "restored_count": len(restored_ids),
            "archived_after_count": len(archived_after_ids),
        }
        conn.execute(
            f"""
            UPDATE {MUTATION_LEDGER_TABLE}
            SET rolled_back_at = ?,
                metadata_json = ?
            WHERE batch_id = ?
              AND (rolled_back_at IS NULL OR rolled_back_at = '')
            """,
            (now_iso, json_dumps(ledger_meta), bid),
        )
        _invalidate_store_vector_caches_locked(store)

    invalidated = _invalidate_store_caches_after_commit(
        store,
        reason=f"mutation_ledger_rollback:{op_kind}",
    )

    if restored_ids and archived_after_ids:
        message = (
            f"已把 {len(restored_ids)} 条原记忆放回原地，"
            f"并收起了本次生成的 {len(archived_after_ids)} 条派生记忆。"
        )
    elif restored_ids:
        message = f"已把 {len(restored_ids)} 条记忆安稳放回原地。"
    elif archived_after_ids:
        message = f"已收起本次生成的 {len(archived_after_ids)} 条派生记忆。"
    else:
        message = "已完成状态恢复。"

    return {
        "ok": True,
        "status": "rolled_back",
        "already_rolled_back": False,
        "batch_id": bid,
        "op_kind": op_kind,
        "op_label": op_label,
        "summary_text": summary_text,
        "restored_count": len(restored_ids),
        "archived_after_count": len(archived_after_ids),
        "restored_ids": restored_ids,
        "archived_after_ids": archived_after_ids,
        "rolled_back_at": now_iso,
        "caches_invalidated": invalidated,
        "message": message,
    }


def apply_orphan_claim_batch_sync(
    store: Any,
    updates: Sequence[Mapping[str, Any]],
    *,
    actor: str = "orphan_claim",
    summary_text: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reusable atomic primitive for claiming orphan memories with Time Machine rollback.

    Each item in ``updates`` must specify ``"id"`` plus one or more allowed fields
    from ``_ORPHAN_CLAIM_ALLOWED_FIELDS`` (e.g. ``owner_bot_id``, ``session_id``,
    ``scope``, ``visibility``, ``metadata``).
    """
    if getattr(store, "_read_only", False):
        raise PermissionError("database is read-only")
    normalized_updates: list[dict[str, Any]] = []
    for raw in updates or ():
        if not isinstance(raw, Mapping):
            continue
        mid = clean_text(raw.get("id"), 120)
        if not mid:
            continue
        fields = {
            k: v
            for k, v in raw.items()
            if k in _ORPHAN_CLAIM_ALLOWED_FIELDS
        }
        if not fields:
            continue
        fields["id"] = mid
        normalized_updates.append(fields)
    if not normalized_updates:
        return {"ok": True, "claimed": 0, "batch_id": "", "claimed_ids": []}

    now_iso = utc_now()
    target_ids = _dedupe_clean_ids(item["id"] for item in normalized_updates)
    claimed_ids: list[str] = []
    ledger_entry: dict[str, Any] = {}

    with store._lock, store._transaction_sync():
        conn: sqlite3.Connection = store._conn
        before_rows = snapshot_memory_rows_sync(conn, target_ids)
        before_by_id = {row["id"]: row for row in before_rows}
        if not before_by_id:
            return {"ok": True, "claimed": 0, "batch_id": "", "claimed_ids": []}

        touched_before: list[dict[str, Any]] = []
        seen_touched: set[str] = set()
        for item in normalized_updates:
            mid = item["id"]
            if mid not in before_by_id:
                continue
            set_clauses: list[str] = []
            params: list[Any] = []
            for key, value in item.items():
                if key == "id":
                    continue
                if key == "metadata":
                    if isinstance(value, Mapping):
                        base_meta = json_loads(before_by_id[mid].get("metadata"), {})
                        merged_meta = dict(base_meta) if isinstance(base_meta, dict) else {}
                        merged_meta.update(dict(value))
                        params.append(json_dumps(merged_meta))
                    else:
                        params.append(str(value or "{}"))
                else:
                    params.append(clean_text(value, 240))
                set_clauses.append(f"{key}=?")
            if not set_clauses:
                continue
            set_clauses.append("updated_at=?")
            params.append(now_iso)
            params.append(mid)
            cur = conn.execute(
                f"UPDATE memories SET {', '.join(set_clauses)} WHERE id=?",
                params,
            )
            if cur.rowcount:
                if mid not in seen_touched:
                    seen_touched.add(mid)
                    touched_before.append(before_by_id[mid])
                    claimed_ids.append(mid)

        if claimed_ids:
            _sync_fts_for_memory_ids_locked(store, conn, claimed_ids)
            _invalidate_store_vector_caches_locked(store)
            ledger_entry = record_mutation_batch_sync(
                store,
                op_kind=OP_KIND_ORPHAN_CLAIM,
                actor=clean_text(actor, 80) or "orphan_claim",
                before_rows=touched_before,
                after_ids=claimed_ids,
                affected_count=len(claimed_ids),
                summary_text=summary_text,
                metadata=metadata,
                _conn=conn,
            )

    if claimed_ids:
        _invalidate_store_caches_after_commit(store, reason="mutation_ledger_orphan_claim")

    return {
        "ok": True,
        "claimed": len(claimed_ids),
        "claimed_ids": claimed_ids,
        "batch_id": str(ledger_entry.get("batch_id") or ""),
        "ledger": ledger_entry or None,
    }


async def run_store_sync(store: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
    """Dispatch sync SQLite work via ``store._run_sync`` or recoverable operation barrier."""
    runner = getattr(store, "_run_sync", None) or store._run_recoverable_database_operation
    return await runner(operation, *args, **kwargs)


async def record_mutation_batch(store: Any, **kwargs: Any) -> dict[str, Any]:
    return await run_store_sync(store, record_mutation_batch_sync, store, **kwargs)


async def list_mutation_batches(store: Any, **kwargs: Any) -> list[dict[str, Any]]:
    return await run_store_sync(store, list_mutation_batches_sync, store, **kwargs)


async def rollback_mutation_batch(
    store: Any,
    batch_id: str,
    *,
    actor: str = "operator",
) -> dict[str, Any]:
    return await run_store_sync(
        store,
        rollback_mutation_batch_sync,
        store,
        batch_id,
        actor=actor,
    )


async def prune_expired_mutation_batches(store: Any, *, now: str = "") -> int:
    return await run_store_sync(
        store,
        prune_expired_mutation_batches_sync,
        store,
        now=now,
    )


async def apply_orphan_claim_batch(
    store: Any,
    updates: Sequence[Mapping[str, Any]],
    *,
    actor: str = "orphan_claim",
    summary_text: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return await run_store_sync(
        store,
        apply_orphan_claim_batch_sync,
        store,
        updates,
        actor=actor,
        summary_text=summary_text,
        metadata=metadata,
    )

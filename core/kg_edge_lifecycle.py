"""Deterministic lazy knowledge-graph edge expiry lifecycle.

Stores closed-form ``threshold_crossing_at = anchor + half_life * log2(strength / freeze_threshold)``
on ``knowledge_edges`` so stale/superseded edges are pruned lazily during reads
or compaction with ZERO periodic full-table decay sweeps!

Supports: ``reinforce``, ``weaken``, ``protect``, ``freeze``, ``recycle``, ``restore``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import sqlite3
import threading
from typing import Any

from .models import clean_text, utc_now

DEFAULT_EDGE_HALF_LIFE_DAYS = 90.0
DEFAULT_FREEZE_THRESHOLD = 0.25
MIN_EDGE_STRENGTH = 0.01
MAX_EDGE_STRENGTH = 10.0

_LIFECYCLE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("strength", "REAL NOT NULL DEFAULT 1.0"),
    ("anchor_at", "TEXT NOT NULL DEFAULT ''"),
    ("half_life_days", "REAL NOT NULL DEFAULT 90.0"),
    ("threshold_crossing_at", "TEXT NOT NULL DEFAULT ''"),
    ("lifecycle_state", "TEXT NOT NULL DEFAULT 'active'"),
    ("protected", "INTEGER NOT NULL DEFAULT 0"),
)


def _parse_iso_timestamp(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def has_kg_edge_lifecycle_schema_sync(conn: sqlite3.Connection) -> bool:
    """Return True if ``knowledge_edges`` already has lazy-expiry lifecycle columns.

    Caller MUST hold the connection lock (or own a dedicated read-pool connection).
    """
    try:
        cols = {
            str(r[1]).strip().lower()
            for r in conn.execute("PRAGMA table_info(knowledge_edges)").fetchall()
        }
    except sqlite3.Error:
        return False
    return {"lifecycle_state", "threshold_crossing_at", "protected"}.issubset(cols)


def active_edge_sql_predicate(
    conn: sqlite3.Connection | None = None,
    alias: str = "e",
    *,
    lifecycle_ready: bool | None = None,
) -> str:
    """Return a backward-compatible SQL predicate filtering active KG edges.

    When ``lifecycle_ready`` is explicitly supplied (e.g., cached on ``MemoryStore``
    during ``initialize()``), executes ZERO ``PRAGMA table_info`` queries and never
    touches ``conn`` on the hot path.
    """
    ready = bool(lifecycle_ready) if lifecycle_ready is not None else (
        has_kg_edge_lifecycle_schema_sync(conn) if conn is not None else False
    )
    if ready:
        pfx = f"{alias}." if alias else ""
        return f"COALESCE({pfx}lifecycle_state, 'active') = 'active'"
    return "1=1"


def active_edge_sql_filter(
    alias: str = "e",
    *,
    lifecycle_ready: bool = True,
    now_iso: str | None = None,
) -> tuple[str, list[Any]]:
    """Return ``(sql_predicate, params)`` enforcing both lifecycle state and lazy expiry.

    Filters out frozen/recycled edges AND any unprotected active edge whose
    ``threshold_crossing_at`` has already elapsed, without running any schema PRAGMA.
    """
    if not lifecycle_ready:
        return "1=1", []
    pfx = f"{alias}." if alias else ""
    ref_iso = clean_text(now_iso, 80) or utc_now()
    sql = (
        f"(COALESCE({pfx}lifecycle_state, 'active') = 'active' "
        f"AND (COALESCE({pfx}protected, 0) = 1 "
        f"OR COALESCE({pfx}threshold_crossing_at, '') = '' "
        f"OR {pfx}threshold_crossing_at > ?))"
    )
    return sql, [ref_iso]


def ensure_kg_edge_lifecycle_schema_sync(conn: sqlite3.Connection) -> bool:
    """Auto-idempotent ALTER TABLE migration adding lazy-expiry columns to ``knowledge_edges``."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_edges'"
    ).fetchone()
    if not exists:
        return False
    cols = {
        str(r[1]).strip().lower()
        for r in conn.execute("PRAGMA table_info(knowledge_edges)").fetchall()
    }
    for col_name, col_def in _LIFECYCLE_COLUMNS:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE knowledge_edges ADD COLUMN {col_name} {col_def}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_expiry "
        "ON knowledge_edges(lifecycle_state, protected, threshold_crossing_at)"
    )
    return True


def compute_threshold_crossing_iso(
    *,
    strength: float,
    anchor_at: str | datetime,
    half_life_days: float = DEFAULT_EDGE_HALF_LIFE_DAYS,
    freeze_threshold: float = DEFAULT_FREEZE_THRESHOLD,
) -> str:
    """Closed-form deterministic expiry timestamp: ``anchor + half_life * log2(strength / threshold)``."""
    if isinstance(anchor_at, datetime):
        anchor_dt = anchor_at
    else:
        anchor_dt = _parse_iso_timestamp(str(anchor_at or "")) or datetime.now(timezone.utc)
    if anchor_dt.tzinfo is None:
        anchor_dt = anchor_dt.replace(tzinfo=timezone.utc)

    s = max(MIN_EDGE_STRENGTH, float(strength or 1.0))
    thr = max(1e-4, float(freeze_threshold or DEFAULT_FREEZE_THRESHOLD))
    hl = max(1.0, float(half_life_days or DEFAULT_EDGE_HALF_LIFE_DAYS))

    if s <= thr:
        return anchor_dt.isoformat(timespec="seconds")
    days_until_cross = hl * math.log2(s / thr)
    # Cap at 50 years so datetime overflow is impossible.
    days_until_cross = min(365.0 * 50.0, max(0.0, days_until_cross))
    crossing = anchor_dt + timedelta(days=days_until_cross)
    return crossing.isoformat(timespec="seconds")


def effective_edge_strength(
    *,
    strength: float,
    anchor_at: str | datetime,
    half_life_days: float = DEFAULT_EDGE_HALF_LIFE_DAYS,
    now: datetime | None = None,
) -> float:
    """Evaluate exact exponential decayed edge strength at ``now``."""
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    anchor_dt = (
        anchor_at
        if isinstance(anchor_at, datetime)
        else (_parse_iso_timestamp(str(anchor_at or "")) or ref)
    )
    if anchor_dt.tzinfo is None:
        anchor_dt = anchor_dt.replace(tzinfo=timezone.utc)
    elapsed_days = max(0.0, (ref - anchor_dt).total_seconds() / 86400.0)
    hl = max(1.0, float(half_life_days or DEFAULT_EDGE_HALF_LIFE_DAYS))
    return float(max(0.0, float(strength or 1.0) * (0.5 ** (elapsed_days / hl))))


def _update_edge_state_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    edge_id: str,
    *,
    delta_multiplier: float | None = None,
    set_protected: bool | None = None,
    set_state: str | None = None,
    half_life_days: float | None = None,
    freeze_threshold: float = DEFAULT_FREEZE_THRESHOLD,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    eid = clean_text(edge_id, 160)
    if not eid:
        return None
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    now_iso = ref.isoformat(timespec="seconds")

    with lock:
        if not has_kg_edge_lifecycle_schema_sync(conn):
            ensure_kg_edge_lifecycle_schema_sync(conn)
        row = conn.execute(
            "SELECT id, strength, anchor_at, half_life_days, threshold_crossing_at, lifecycle_state, protected "
            "FROM knowledge_edges WHERE id=?",
            (eid,),
        ).fetchone()
        if row is None:
            return None
        cur_strength = float(row["strength"] if row["strength"] is not None else 1.0)
        cur_anchor = clean_text(row["anchor_at"], 80) or now_iso
        cur_hl = float(
            half_life_days
            if half_life_days is not None
            else (row["half_life_days"] or DEFAULT_EDGE_HALF_LIFE_DAYS)
        )
        cur_prot = int(row["protected"] or 0)
        cur_state = clean_text(row["lifecycle_state"], 32) or "active"

        # Bring strength up to `now` before applying reinforce/weaken.
        decayed = effective_edge_strength(
            strength=cur_strength,
            anchor_at=cur_anchor,
            half_life_days=cur_hl,
            now=ref,
        )
        new_strength = decayed
        if delta_multiplier is not None:
            new_strength = min(MAX_EDGE_STRENGTH, max(MIN_EDGE_STRENGTH, decayed * float(delta_multiplier)))
        if set_protected is not None:
            cur_prot = 1 if set_protected else 0
        if set_state is not None:
            cur_state = clean_text(set_state, 32) or cur_state
            if cur_state == "active" and new_strength < freeze_threshold:
                new_strength = max(new_strength, 1.0)

        crossing = compute_threshold_crossing_iso(
            strength=new_strength,
            anchor_at=ref,
            half_life_days=cur_hl,
            freeze_threshold=freeze_threshold,
        )
        conn.execute(
            """
            UPDATE knowledge_edges
               SET strength=?, anchor_at=?, half_life_days=?,
                   threshold_crossing_at=?, lifecycle_state=?, protected=?, updated_at=?
             WHERE id=?
            """,
            (round(new_strength, 6), now_iso, cur_hl, crossing, cur_state, cur_prot, now_iso, eid),
        )
        conn.commit()
        return {
            "id": eid,
            "strength": round(new_strength, 6),
            "anchor_at": now_iso,
            "half_life_days": cur_hl,
            "threshold_crossing_at": crossing,
            "lifecycle_state": cur_state,
            "protected": bool(cur_prot),
        }


def reinforce_edge_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    edge_id: str,
    *,
    factor: float = 1.5,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    return _update_edge_state_sync(
        conn, lock, edge_id, delta_multiplier=max(1.05, float(factor or 1.5)), set_state="active", now=now
    )


def weaken_edge_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    edge_id: str,
    *,
    factor: float = 0.5,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    return _update_edge_state_sync(
        conn, lock, edge_id, delta_multiplier=min(0.95, max(0.05, float(factor or 0.5))), now=now
    )


def protect_edge_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    edge_id: str,
    *,
    protected: bool = True,
) -> dict[str, Any] | None:
    return _update_edge_state_sync(conn, lock, edge_id, set_protected=protected)


def restore_edge_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    edge_id: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    return _update_edge_state_sync(conn, lock, edge_id, set_state="active", now=now)


def lazy_prune_expired_edges_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    *,
    now: datetime | None = None,
    limit: int = 200,
    also_prune_superseded_memories: bool = True,
) -> dict[str, int]:
    """Lazily freeze expired unprotected KG edges and edges linked to superseded memories."""
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    now_iso = ref.isoformat(timespec="seconds")
    cap = max(1, min(2000, int(limit or 200)))

    with lock:
        if not has_kg_edge_lifecycle_schema_sync(conn):
            if not ensure_kg_edge_lifecycle_schema_sync(conn):
                return {"frozen_expired": 0, "recycled_superseded": 0, "total_pruned": 0}
        # 1. Freeze unprotected edges whose deterministic crossing timestamp has elapsed.
        expired_ids = [
            str(r[0])
            for r in conn.execute(
                """
                SELECT id FROM knowledge_edges
                 WHERE lifecycle_state = 'active'
                   AND protected = 0
                   AND threshold_crossing_at != ''
                   AND threshold_crossing_at <= ?
                 LIMIT ?
                """,
                (now_iso, cap),
            ).fetchall()
        ]
        if expired_ids:
            marks = ",".join("?" for _ in expired_ids)
            conn.execute(
                f"UPDATE knowledge_edges SET lifecycle_state='frozen', updated_at=? WHERE id IN ({marks})",
                [now_iso, *expired_ids],
            )

        # 2. Recycle unprotected edges whose source memory was superseded/retracted/archived.
        superseded_ids: list[str] = []
        if also_prune_superseded_memories:
            superseded_ids = [
                str(r[0])
                for r in conn.execute(
                    """
                    SELECT e.id FROM knowledge_edges e
                    JOIN memories m ON m.id = e.source_memory_id
                     WHERE e.lifecycle_state = 'active'
                       AND e.protected = 0
                       AND (m.lifecycle = 'archived'
                            OR COALESCE(m.validity_status, 'active') IN ('superseded', 'retracted', 'expired', 'deleted'))
                     LIMIT ?
                    """,
                    (cap,),
                ).fetchall()
            ]
            if superseded_ids:
                marks = ",".join("?" for _ in superseded_ids)
                conn.execute(
                    f"UPDATE knowledge_edges SET lifecycle_state='recycled', updated_at=? WHERE id IN ({marks})",
                    [now_iso, *superseded_ids],
                )
        if expired_ids or superseded_ids:
            conn.commit()
    return {
        "frozen_expired": len(expired_ids),
        "recycled_superseded": len(superseded_ids),
        "total_pruned": len(expired_ids) + len(superseded_ids),
    }

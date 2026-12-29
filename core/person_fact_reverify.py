"""Resumable cursor reverification for historical person facts.

Scans older ``uncertain`` / ``pending`` / legacy person memories in bounded
cursor batches without blocking hot chat paths:
  - Persists resumable cursor checkpoint in ``schema_metadata``;
  - Strictly NEVER modifies user-edited, locked, or already approved items;
  - Holds ``lock`` across read-verify-update (and enforces optimistic CAS
    ``updated_at`` + fresh protection check when an external verifier is used)
    so concurrent human edits can NEVER be clobbered by TOCTOU races;
  - Promotes grounded first-person evidence facts to ``approved`` and keeps
    weak/hearsay facts as ``pending`` for user review in ``people.js``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any, Callable

from .models import clean_text, json_dumps, json_loads, utc_now

CURSOR_META_KEY = "person_fact_reverify_cursor_v1"

# Person-oriented memory types eligible for historical fact reverification.
_PERSON_FACT_TYPES: tuple[str, ...] = (
    "user_profile",
    "user_preference",
    "person_fact",
    "assertion",
    "profile_fact",
    "relationship",
)

# Metadata markers indicating a human user manually edited or locked the fact.
_PROTECTED_EDIT_MARKERS: frozenset[str] = frozenset(
    {"manual_edit", "user_edited", "locked", "pinned", "manually_verified"}
)


def _is_manually_protected(review_status: str, metadata: dict[str, Any]) -> bool:
    rs = clean_text(review_status, 32).lower()
    if rs in {"approved", "locked", "manual"}:
        return True
    for key in _PROTECTED_EDIT_MARKERS:
        if metadata.get(key) is True:
            return True
    managed_by = clean_text(metadata.get("managed_by"), 48).lower()
    if managed_by in {"user", "manual", "memory_panel_edit"}:
        return True
    return False


def _default_evidence_verifier(row: dict[str, Any], metadata: dict[str, Any]) -> tuple[str, float, str]:
    """Deterministic zero-LLM grounding check when no custom verifier callback is provided.

    Returns ``(decision, new_confidence, reason)`` where ``decision`` is one of
    ``'promote'``, ``'keep_pending'``, or ``'skip'``.
    """
    epistemic = clean_text(metadata.get("epistemic_stance") or metadata.get("epistemic_status"), 40).lower()
    if epistemic in {"hearsay", "rumor", "joke", "hypothetical", "speculative"}:
        return "keep_pending", min(0.48, float(row.get("confidence") or 0.48)), f"epistemic:{epistemic}"

    confidence = float(row.get("confidence") or 0.0)
    src_ids = metadata.get("source_event_ids")
    has_direct_quote = bool(metadata.get("direct_quote_verified") or metadata.get("first_person_verified"))
    evidence_count = len(src_ids) if isinstance(src_ids, list) else 0

    if has_direct_quote or (confidence >= 0.78 and evidence_count >= 1):
        return "promote", max(confidence, 0.82), "grounded_direct_evidence"
    if confidence < 0.65:
        return "keep_pending", confidence, "low_confidence_needs_review"
    return "skip", confidence, "already_stable"


def _load_cursor_unlocked(conn: sqlite3.Connection) -> dict[str, Any]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_metadata'"
    ).fetchone()
    if not exists:
        return {"last_rowid": 0, "processed_total": 0, "promoted_total": 0, "flagged_total": 0, "completed": False}
    row = conn.execute(
        "SELECT value FROM schema_metadata WHERE key=?",
        (CURSOR_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {"last_rowid": 0, "processed_total": 0, "promoted_total": 0, "flagged_total": 0, "completed": False}
    parsed = json_loads(row["value"], {})
    return parsed if isinstance(parsed, dict) else {"last_rowid": 0, "completed": False}


def _save_cursor_unlocked(conn: sqlite3.Connection, state: dict[str, Any], now: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_metadata "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO schema_metadata(key, value, updated_at) VALUES(?, ?, ?)",
        (CURSOR_META_KEY, json_dumps(state), now),
    )


def load_reverify_cursor_sync(conn: sqlite3.Connection, lock: threading.RLock) -> dict[str, Any]:
    with lock:
        return _load_cursor_unlocked(conn)


def save_reverify_cursor_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    state: dict[str, Any],
) -> None:
    now = utc_now()
    with lock:
        _save_cursor_unlocked(conn, state, now)
        conn.commit()


def reset_reverify_cursor_sync(conn: sqlite3.Connection, lock: threading.RLock) -> None:
    save_reverify_cursor_sync(
        conn,
        lock,
        {"last_rowid": 0, "processed_total": 0, "promoted_total": 0, "flagged_total": 0, "completed": False},
    )


def reverify_person_facts_batch_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    *,
    batch_size: int = 40,
    verifier: Callable[[dict[str, Any], dict[str, Any]], tuple[str, float, str]] | None = None,
) -> dict[str, Any]:
    """Process one bounded resumable cursor batch of historical person facts atomically."""
    cap = max(1, min(200, int(batch_size or 40)))
    type_marks = ",".join("?" for _ in _PERSON_FACT_TYPES)
    select_sql = f"""
        SELECT rowid AS _rid, id, memory_type, content, confidence,
               review_status, lifecycle, validity_status, metadata, updated_at
          FROM memories
         WHERE rowid > ?
           AND memory_type IN ({type_marks})
           AND lifecycle != 'archived'
           AND COALESCE(validity_status, 'active') = 'active'
         ORDER BY rowid ASC
         LIMIT ?
    """

    # Fast deterministic path: hold `lock` across SELECT + verify + UPDATE + cursor commit (zero TOCTOU).
    if verifier is None:
        with lock:
            cursor = _load_cursor_unlocked(conn)
            last_rowid = int(cursor.get("last_rowid") or 0)
            rows = conn.execute(select_sql, (last_rowid, *_PERSON_FACT_TYPES, cap)).fetchall()
            now_iso = utc_now()
            if not rows:
                cursor["completed"] = True
                cursor["updated_at"] = now_iso
                _save_cursor_unlocked(conn, cursor, now_iso)
                conn.commit()
                return {
                    "processed": 0,
                    "promoted": 0,
                    "flagged_pending": 0,
                    "skipped_protected": 0,
                    "skipped_concurrent": 0,
                    "completed": True,
                    "cursor": cursor,
                }

            promoted = 0
            flagged = 0
            skipped_protected = 0
            new_last_rowid = last_rowid
            updates: list[tuple[str, float, str, str, str, str, str]] = []

            for r in rows:
                row_dict = dict(r)
                new_last_rowid = int(row_dict["_rid"])
                meta = json_loads(row_dict.get("metadata"), {}) if row_dict.get("metadata") else {}
                if not isinstance(meta, dict):
                    meta = {}
                cur_status = str(row_dict.get("review_status") or "")
                cur_updated_at = str(row_dict.get("updated_at") or "")
                if _is_manually_protected(cur_status, meta):
                    skipped_protected += 1
                    continue

                decision, new_conf, reason = _default_evidence_verifier(row_dict, meta)
                if decision == "promote":
                    meta["reverified_at"] = now_iso
                    meta["reverify_reason"] = clean_text(reason, 80)
                    updates.append(
                        (
                            "approved",
                            round(float(new_conf), 4),
                            json_dumps(meta),
                            now_iso,
                            str(row_dict["id"]),
                            cur_updated_at,
                            cur_status,
                        )
                    )
                    promoted += 1
                elif decision == "keep_pending":
                    meta["reverified_at"] = now_iso
                    meta["reverify_reason"] = clean_text(reason, 80)
                    updates.append(
                        (
                            "pending",
                            round(float(new_conf), 4),
                            json_dumps(meta),
                            now_iso,
                            str(row_dict["id"]),
                            cur_updated_at,
                            cur_status,
                        )
                    )
                    flagged += 1

            if updates:
                conn.executemany(
                    "UPDATE memories SET review_status=?, confidence=?, metadata=?, updated_at=? "
                    "WHERE id=? AND COALESCE(updated_at, '')=? AND COALESCE(review_status, '')=?",
                    updates,
                )

            cursor["last_rowid"] = new_last_rowid
            cursor["processed_total"] = int(cursor.get("processed_total") or 0) + len(rows)
            cursor["promoted_total"] = int(cursor.get("promoted_total") or 0) + promoted
            cursor["flagged_total"] = int(cursor.get("flagged_total") or 0) + flagged
            cursor["completed"] = len(rows) < cap
            cursor["updated_at"] = now_iso
            _save_cursor_unlocked(conn, cursor, now_iso)
            conn.commit()
            return {
                "processed": len(rows),
                "promoted": promoted,
                "flagged_pending": flagged,
                "skipped_protected": skipped_protected,
                "skipped_concurrent": 0,
                "completed": bool(cursor["completed"]),
                "cursor": cursor,
            }

    # Custom verifier path: evaluate outside lock, then re-verify live row under lock with CAS.
    with lock:
        cursor = _load_cursor_unlocked(conn)
        last_rowid = int(cursor.get("last_rowid") or 0)
        rows = conn.execute(select_sql, (last_rowid, *_PERSON_FACT_TYPES, cap)).fetchall()
        if not rows:
            now_iso = utc_now()
            cursor["completed"] = True
            cursor["updated_at"] = now_iso
            _save_cursor_unlocked(conn, cursor, now_iso)
            conn.commit()
            return {
                "processed": 0,
                "promoted": 0,
                "flagged_pending": 0,
                "skipped_protected": 0,
                "skipped_concurrent": 0,
                "completed": True,
                "cursor": cursor,
            }
        snapshots = [dict(r) for r in rows]

    proposed: list[tuple[str, str, str, str, float, str]] = []
    skipped_protected = 0
    new_last_rowid = last_rowid
    for row_dict in snapshots:
        new_last_rowid = int(row_dict["_rid"])
        meta = json_loads(row_dict.get("metadata"), {}) if row_dict.get("metadata") else {}
        if not isinstance(meta, dict):
            meta = {}
        cur_status = str(row_dict.get("review_status") or "")
        if _is_manually_protected(cur_status, meta):
            skipped_protected += 1
            continue
        decision, new_conf, reason = verifier(row_dict, dict(meta))
        if decision in {"promote", "keep_pending"}:
            proposed.append(
                (
                    str(row_dict["id"]),
                    str(row_dict.get("updated_at") or ""),
                    cur_status,
                    decision,
                    round(float(new_conf), 4),
                    clean_text(reason, 80),
                )
            )

    promoted = 0
    flagged = 0
    skipped_concurrent = 0
    now_iso = utc_now()
    with lock:
        for mid, expected_updated_at, expected_status, decision, new_conf, reason in proposed:
            live = conn.execute(
                "SELECT review_status, metadata, updated_at, lifecycle, validity_status "
                "FROM memories WHERE id=?",
                (mid,),
            ).fetchone()
            if live is None:
                skipped_concurrent += 1
                continue
            live_status = str(live["review_status"] or "")
            live_updated = str(live["updated_at"] or "")
            live_meta = json_loads(live["metadata"], {}) if live["metadata"] else {}
            if not isinstance(live_meta, dict):
                live_meta = {}
            if (
                live_updated != expected_updated_at
                or live_status != expected_status
                or str(live["lifecycle"] or "") == "archived"
                or str(live["validity_status"] or "active") != "active"
                or _is_manually_protected(live_status, live_meta)
            ):
                skipped_concurrent += 1
                continue
            live_meta["reverified_at"] = now_iso
            live_meta["reverify_reason"] = reason
            target_status = "approved" if decision == "promote" else "pending"
            cur = conn.execute(
                "UPDATE memories SET review_status=?, confidence=?, metadata=?, updated_at=? "
                "WHERE id=? AND COALESCE(updated_at, '')=? AND COALESCE(review_status, '')=?",
                (target_status, new_conf, json_dumps(live_meta), now_iso, mid, expected_updated_at, expected_status),
            )
            if cur.rowcount == 1:
                if target_status == "approved":
                    promoted += 1
                else:
                    flagged += 1
            else:
                skipped_concurrent += 1

        cursor = _load_cursor_unlocked(conn)
        cursor["last_rowid"] = max(int(cursor.get("last_rowid") or 0), new_last_rowid)
        cursor["processed_total"] = int(cursor.get("processed_total") or 0) + len(snapshots)
        cursor["promoted_total"] = int(cursor.get("promoted_total") or 0) + promoted
        cursor["flagged_total"] = int(cursor.get("flagged_total") or 0) + flagged
        cursor["completed"] = len(snapshots) < cap
        cursor["updated_at"] = now_iso
        _save_cursor_unlocked(conn, cursor, now_iso)
        conn.commit()

    return {
        "processed": len(snapshots),
        "promoted": promoted,
        "flagged_pending": flagged,
        "skipped_protected": skipped_protected,
        "skipped_concurrent": skipped_concurrent,
        "completed": bool(cursor["completed"]),
        "cursor": cursor,
    }


async def run_person_fact_reverify_async(
    store: Any,
    *,
    batch_size: int = 40,
    max_batches: int = 5,
    verifier: Callable[[dict[str, Any], dict[str, Any]], tuple[str, float, str]] | None = None,
) -> dict[str, Any]:
    """Run up to ``max_batches`` yielding between batches so hot chat stays unblocked."""
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None) or threading.RLock()
    if conn is None:
        return {"processed": 0, "promoted": 0, "flagged_pending": 0, "completed": True}

    totals = {
        "processed": 0,
        "promoted": 0,
        "flagged_pending": 0,
        "skipped_protected": 0,
        "skipped_concurrent": 0,
        "batches": 0,
        "completed": False,
    }
    for _ in range(max(1, int(max_batches or 1))):
        res = await asyncio.to_thread(
            reverify_person_facts_batch_sync,
            conn,
            lock,
            batch_size=batch_size,
            verifier=verifier,
        )
        totals["processed"] += int(res["processed"])
        totals["promoted"] += int(res["promoted"])
        totals["flagged_pending"] += int(res["flagged_pending"])
        totals["skipped_protected"] += int(res["skipped_protected"])
        totals["skipped_concurrent"] += int(res.get("skipped_concurrent") or 0)
        totals["batches"] += 1
        totals["completed"] = bool(res["completed"])
        if res["completed"]:
            break
        await asyncio.sleep(0)
    return totals

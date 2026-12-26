"""Reversible batch claim repairer for historical LivingMemory orphan/global memories.

Rescues previously imported ``source_plugin='livingmemory'`` records trapped in
``scope='unknown'`` / ``scope='global'`` / ``visibility='internal'`` by binding
them to an explicit ``BindingTarget`` with full preview, automatic SQLite backup,
per-batch pre-change snapshots, exact byte-for-byte ``undo(batch_id)``, and
immediate FTS5 / vector / recall cache synchronization.

Safety invariants:
- **Zero-write preview**: ``inspect()`` and ``claim(..., dry_run=True)`` never
  execute DDL or DML writes.
- **Strict scope isolation**: Rows already owned by another concrete user or
  group are never modified.
- **Byte-for-byte reversible**: Every modified row's pre-claim columns (including
  raw ``metadata``, ``updated_at``, and ``content_fingerprint``) are persisted in
  ``livingmemory_claim_batch_items`` under a unique ``batch_id``; ``undo``
  restores every field identically.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
import sqlite3
from typing import Any

from .memory_atom import scoped_canonical_key, scoped_content_fingerprint
from .migration_livingmemory import (
    BindingTarget,
    SYNTHETIC_PLATFORMS,
    invalidate_store_caches,
    parse_livingmemory_session,
)
from .models import (
    MemoryRecord,
    clean_text,
    json_dumps,
    json_loads,
    memory_embedding_text_hash,
    new_id,
    utc_now,
)
from .store import MemoryStore, SQLITE_IN_CHUNK_SIZE, _chunk_sequence


CLAIM_TABLE_BATCHES = "livingmemory_claim_batches"
CLAIM_TABLE_ITEMS = "livingmemory_claim_batch_items"

_SNAPSHOT_COLUMNS: tuple[str, ...] = (
    "scope",
    "visibility",
    "session_id",
    "platform",
    "group_id",
    "owner_bot_id",
    "subject_kind",
    "subject_id",
    "subject_name",
    "subject_role",
    "object_kind",
    "object_id",
    "object_name",
    "object_role",
    "subject_person_id",
    "identity_assurance",
    "lifecycle",
    "review_status",
    "validity_status",
    "canonical_key",
    "content_fingerprint",
    "metadata",
    "updated_at",
)

_PLACEHOLDER_IDS = frozenset(
    {
        "",
        "unknown",
        "global",
        "none",
        "null",
        "self",
        "bot",
        "bot_self",
        "default",
    }
)
_SYNTHETIC_SESSION_PREFIXES = (
    "bot_personal:",
    "private_companion:",
    "private_companion_v2:",
    "livingmemory:",
    "together_companion:",
)


def _ensure_claim_tables_sync(conn: sqlite3.Connection) -> None:
    """Idempotently ensure claim audit tables exist using individual executes (never executescript)."""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {CLAIM_TABLE_BATCHES} (
            batch_id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'applied',
            created_at TEXT NOT NULL DEFAULT '',
            reverted_at TEXT NOT NULL DEFAULT '',
            claimed_count INTEGER NOT NULL DEFAULT 0,
            target_json TEXT NOT NULL DEFAULT '{{}}',
            backup_path TEXT NOT NULL DEFAULT '',
            backup_file TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {CLAIM_TABLE_ITEMS} (
            batch_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            before_json TEXT NOT NULL DEFAULT '{{}}',
            PRIMARY KEY (batch_id, memory_id)
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_lm_claim_items_batch
            ON {CLAIM_TABLE_ITEMS}(batch_id)
        """
    )


async def _run_store_sync(store: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking store helper through the store's close/recovery barrier."""
    run_sync = getattr(store, "_run_sync", None)
    if callable(run_sync):
        if args or kwargs:
            def _bound() -> Any:
                return operation(*args, **kwargs)

            _bound.__name__ = getattr(operation, "__name__", "livingmemory_repair_op")
            return await run_sync(_bound)
        return await run_sync(operation)
    run_recoverable = getattr(store, "_run_recoverable_database_operation", None)
    if callable(run_recoverable):
        return await run_recoverable(operation, *args, **kwargs)
    return await asyncio.to_thread(operation, *args, **kwargs)


def _invalidate_store_caches(store: MemoryStore, *, reason: str) -> None:
    invalidate_store_caches(store, reason=reason)


def _row_origin_kind(row: Mapping[str, Any], meta: dict[str, Any]) -> tuple[str, str]:
    """Infer ``(source_scope, origin_kind)`` for an existing LivingMemory row."""
    explicit_origin = clean_text(meta.get("origin_kind"), 60)
    explicit_scope = clean_text(
        meta.get("source_scope") or meta.get("livingmemory_original_scope"),
        40,
    ).lower()
    if explicit_origin and explicit_scope:
        return explicit_scope, explicit_origin

    lm_meta = meta.get("livingmemory_metadata")
    if not isinstance(lm_meta, dict):
        lm_meta = {}
    candidates = [
        clean_text(row.get("session_id"), 200),
        clean_text(meta.get("livingmemory_original_session_id"), 200),
        clean_text(lm_meta.get("source_session_id"), 200),
        clean_text(lm_meta.get("session_id"), 200),
        clean_text(lm_meta.get("unified_msg_origin"), 200),
    ]
    info = parse_livingmemory_session(
        [c for c in candidates if c],
        metadata=lm_meta,
        row_scope=row.get("scope"),
        row_group_id=row.get("group_id"),
    )
    if info.original_scope == "global":
        return "global", "livingmemory_global"
    if clean_text(row.get("scope"), 40).lower() == "global":
        return "global", "livingmemory_global"
    return explicit_scope or "unknown", explicit_origin or "livingmemory_orphan"


def _is_claimable_orphan_row(row: Mapping[str, Any], meta: dict[str, Any]) -> bool:
    """Return True strictly for unowned/global LivingMemory rows.

    Rows that already belong to a concrete user or group are strictly excluded
    to prevent cross-user or cross-group contamination.
    """
    if clean_text(row.get("source_plugin"), 80).lower() != "livingmemory":
        return False
    if clean_text(row.get("lifecycle"), 40).lower() == "archived":
        return False
    validity = clean_text(row.get("validity_status"), 40).lower() or "active"
    if validity != "active":
        return False

    scope = clean_text(row.get("scope"), 40).lower()
    visibility = clean_text(row.get("visibility"), 40).lower()
    session_id = clean_text(row.get("session_id"), 200).lower()
    group_id = clean_text(row.get("group_id"), 120)
    subject_id = clean_text(row.get("subject_id"), 120)
    object_id = clean_text(row.get("object_id"), 120)

    if scope in {"", "unknown", "global"}:
        return True
    if session_id == "livingmemory:global" or session_id.startswith("livingmemory:global:"):
        return True
    if visibility == "internal":
        has_concrete_group = scope == "group" and group_id and group_id.casefold() not in _PLACEHOLDER_IDS
        has_concrete_user = scope == "private" and (
            (object_id and object_id.casefold() not in _PLACEHOLDER_IDS)
            or (subject_id and subject_id.casefold() not in _PLACEHOLDER_IDS)
        )
        if not has_concrete_group and not has_concrete_user:
            return True
    return False


def _is_synthetic_session(session_id: str) -> bool:
    lowered = clean_text(session_id, 200).lower()
    return any(lowered.startswith(prefix) for prefix in _SYNTHETIC_SESSION_PREFIXES)


class LivingMemoryOrphanRepairer:
    """Inspect, preview, claim, and atomically undo LivingMemory orphan batches."""

    def __init__(self, store: MemoryStore):
        self.store = store

    def _enrich_target_sync(self, conn: sqlite3.Connection, target: BindingTarget) -> BindingTarget:
        """Fill missing display_name / user_id / platform / session_id from store identities."""
        user_id = target.user_id
        user_name = target.user_name
        platform = target.platform
        session_id = target.session_id
        identity_id = target.identity_id

        if target.scope == "private":
            identity_row = None
            if identity_id:
                identity_row = conn.execute(
                    """
                    SELECT id, platform, entity_id, display_name
                    FROM identities
                    WHERE entity_kind='user' AND (id=? OR entity_id=?)
                    ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END, updated_at DESC
                    LIMIT 1
                    """,
                    (identity_id, user_id or identity_id, identity_id),
                ).fetchone()
            elif user_id:
                identity_row = conn.execute(
                    """
                    SELECT id, platform, entity_id, display_name
                    FROM identities
                    WHERE entity_kind='user' AND entity_id=?
                    ORDER BY CASE WHEN platform=? THEN 0 ELSE 1 END, updated_at DESC
                    LIMIT 1
                    """,
                    (user_id, platform),
                ).fetchone()

            if identity_row is not None:
                row_eid = clean_text(identity_row["entity_id"], 120)
                row_plat = clean_text(identity_row["platform"], 80)
                row_name = clean_text(identity_row["display_name"], 80)
                if not user_id and row_eid and row_eid.casefold() not in _PLACEHOLDER_IDS:
                    user_id = row_eid
                if not platform and row_plat and row_plat.casefold() not in SYNTHETIC_PLATFORMS:
                    platform = row_plat
                if not user_name and row_name:
                    user_name = row_name
                if not identity_id:
                    identity_id = clean_text(identity_row["id"], 120) or user_id

            if not session_id and user_id:
                escaped_uid = (
                    user_id.replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                like_tail = f"%{escaped_uid}"
                pref_rows = conn.execute(
                    """
                    SELECT session_id, COUNT(*) AS total_count,
                           MAX(COALESCE(NULLIF(occurred_at, ''), NULLIF(created_at, ''), '')) AS latest_at
                    FROM memories
                    WHERE scope='private' AND session_id!=''
                      AND (subject_id=? OR object_id=? OR session_id LIKE ? ESCAPE '\\')
                    GROUP BY session_id
                    ORDER BY total_count DESC, latest_at DESC
                    LIMIT 32
                    """,
                    (user_id, user_id, like_tail),
                ).fetchall()
                for pref_row in pref_rows:
                    cand_sess = clean_text(pref_row["session_id"], 200)
                    if not cand_sess or _is_synthetic_session(cand_sess):
                        continue
                    parsed_info = parse_livingmemory_session([cand_sess])
                    if parsed_info.scope == "private" and parsed_info.target == user_id:
                        session_id = cand_sess
                        if not platform and ":" in cand_sess:
                            prefix = clean_text(cand_sess.split(":", 1)[0], 80)
                            if prefix.casefold() not in SYNTHETIC_PLATFORMS:
                                platform = prefix
                        break

        return BindingTarget(
            scope=target.scope,
            visibility=target.visibility,
            user_id=user_id,
            identity_id=identity_id or user_id,
            user_name=user_name,
            group_id=target.group_id,
            owner_bot_id=target.owner_bot_id,
            persona_id=target.persona_id,
            session_id=session_id,
            platform=platform,
            subject_person_id=target.subject_person_id,
            identity_assurance=target.identity_assurance,
        ).normalized()

    def _list_batches_sync(self, conn: sqlite3.Connection, *, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit or 20)))
        try:
            rows = conn.execute(
                f"""
                SELECT batch_id, status, created_at, reverted_at, claimed_count,
                       target_json, backup_path, backup_file, note
                FROM {CLAIM_TABLE_BATCHES}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        batches: list[dict[str, Any]] = []
        for row in rows:
            target = json_loads(row["target_json"], {})
            if not isinstance(target, dict):
                target = {}
            batches.append(
                {
                    "batch_id": clean_text(row["batch_id"], 120),
                    "status": clean_text(row["status"], 40) or "applied",
                    "created_at": clean_text(row["created_at"], 80),
                    "reverted_at": clean_text(row["reverted_at"], 80),
                    "claimed_count": int(row["claimed_count"] or 0),
                    "target": target,
                    "target_summary": clean_text(target.get("summary"), 200),
                    "backup_file": clean_text(row["backup_file"], 200),
                    "note": clean_text(row["note"], 200),
                }
            )
        return batches

    def _fetch_livingmemory_rows_sync(
        self,
        conn: sqlite3.Connection,
        *,
        import_batch_id: str = "",
        memory_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM memories WHERE source_plugin='livingmemory' AND lifecycle!='archived'"
        params: list[Any] = []
        cleaned_batch = clean_text(import_batch_id, 120)
        if cleaned_batch:
            sql += " AND import_batch_id=?"
            params.append(cleaned_batch)
        if memory_ids:
            cleaned_ids = list(
                dict.fromkeys(clean_text(mid, 120) for mid in memory_ids if clean_text(mid, 120))
            )
            if not cleaned_ids:
                return []
            fetched: list[dict[str, Any]] = []
            for chunk in _chunk_sequence(cleaned_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ", ".join("?" for _ in chunk)
                chunk_sql = f"{sql} AND id IN ({placeholders})"
                fetched.extend(dict(row) for row in conn.execute(chunk_sql, [*params, *chunk]).fetchall())
            fetched.sort(key=lambda r: str(r.get("id") or ""))
            fetched.sort(
                key=lambda r: (
                    str(r.get("occurred_at") or ""),
                    str(r.get("created_at") or ""),
                ),
                reverse=True,
            )
            return fetched
        sql += " ORDER BY occurred_at DESC, created_at DESC, id ASC"
        return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def _plan_claim_row(
        self,
        row: dict[str, Any],
        target: BindingTarget,
        *,
        batch_id: str,
        now: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build updated column map and compact diff preview for one orphan row."""
        raw_meta = row.get("metadata")
        meta = json_loads(raw_meta, {}) if isinstance(raw_meta, str) else (dict(raw_meta) if isinstance(raw_meta, dict) else {})
        if not isinstance(meta, dict):
            meta = {}
        next_meta = deepcopy(meta)
        source_scope, origin_kind = _row_origin_kind(row, meta)

        next_meta.setdefault("source_scope", source_scope)
        next_meta.setdefault("origin_kind", origin_kind)
        next_meta.setdefault("livingmemory_original_scope", source_scope)
        if clean_text(row.get("session_id"), 200) and "livingmemory_original_session_id" not in next_meta:
            next_meta["livingmemory_original_session_id"] = clean_text(row.get("session_id"), 200)
        next_meta.setdefault(
            "livingmemory_original_visibility",
            clean_text(row.get("visibility"), 40) or "internal",
        )
        next_meta["livingmemory_bound_by"] = "orphan_claim_repair"
        if batch_id:
            next_meta["livingmemory_claim_batch_id"] = batch_id
        if target.identity_id:
            next_meta["bound_identity_id"] = target.identity_id

        prev_persona = clean_text(meta.get("persona_id"), 120)
        if target.persona_id:
            if prev_persona and prev_persona != target.persona_id and "source_persona_id" not in next_meta:
                next_meta["source_persona_id"] = prev_persona
            next_meta["persona_id"] = target.persona_id

        owner_bot_id = target.owner_bot_id or clean_text(row.get("owner_bot_id"), 120)
        if owner_bot_id:
            next_meta["owner_bot_id"] = owner_bot_id

        if target.scope == "private":
            subject_kind = "user"
            subject_id = target.user_id
            subject_name = target.user_name or clean_text(row.get("subject_name"), 80)
            subject_role = "imported_user"
            object_kind = "user"
            object_id = target.user_id
            object_name = target.user_name or clean_text(row.get("object_name"), 80)
            object_role = "imported_target"
            group_id = ""
            subject_person_id = target.subject_person_id
            identity_assurance = target.identity_assurance
        else:
            subject_kind = clean_text(row.get("subject_kind"), 40) or "unknown"
            subject_id = clean_text(row.get("subject_id"), 120)
            subject_name = clean_text(row.get("subject_name"), 80)
            subject_role = clean_text(row.get("subject_role"), 80) or "imported_subject"
            object_kind = "group"
            object_id = target.group_id
            object_name = clean_text(row.get("object_name"), 80)
            object_role = "imported_group"
            group_id = target.group_id
            subject_person_id = ""
            identity_assurance = ""

        next_canonical = scoped_canonical_key(
            owner_bot_id=owner_bot_id,
            platform=target.platform,
            scope=target.scope,
            session_id=target.session_id,
            group_id=group_id,
            subject_kind=subject_kind,
            subject_id=subject_id,
            object_kind=object_kind,
            object_id=object_id,
            memory_type=clean_text(row.get("memory_type"), 80),
            content=clean_text(row.get("content"), 4000),
            seed=clean_text(row.get("canonical_key"), 240),
        )
        next_fp = scoped_content_fingerprint(
            owner_bot_id=owner_bot_id,
            platform=target.platform,
            scope=target.scope,
            session_id=target.session_id,
            group_id=group_id,
            subject_kind=subject_kind,
            subject_id=subject_id,
            object_kind=object_kind,
            object_id=object_id,
            memory_type=clean_text(row.get("memory_type"), 80),
            visibility=target.visibility,
            reality_level=clean_text(row.get("reality_level"), 80),
            content=clean_text(row.get("content"), 4000),
            canonical_key=next_canonical,
        )

        update_fields: dict[str, Any] = {
            "id": row["id"],
            "scope": target.scope,
            "visibility": target.visibility,
            "session_id": target.session_id,
            "platform": target.platform,
            "group_id": group_id,
            "owner_bot_id": owner_bot_id,
            "subject_kind": subject_kind,
            "subject_id": subject_id,
            "subject_name": subject_name,
            "subject_role": subject_role,
            "object_kind": object_kind,
            "object_id": object_id,
            "object_name": object_name,
            "object_role": object_role,
            "subject_person_id": subject_person_id,
            "identity_assurance": identity_assurance,
            "canonical_key": next_canonical,
            "content_fingerprint": next_fp,
            "metadata": json_dumps(next_meta),
            "updated_at": now,
        }
        diff_sample = {
            "id": row["id"],
            "content_preview": clean_text(row.get("content"), 110),
            "origin_kind": origin_kind,
            "source_scope": source_scope,
            "occurred_at": clean_text(row.get("occurred_at") or row.get("created_at"), 80),
            "before": {
                "scope": clean_text(row.get("scope"), 40) or "unknown",
                "visibility": clean_text(row.get("visibility"), 40) or "internal",
                "session_id": clean_text(row.get("session_id"), 200),
                "platform": clean_text(row.get("platform"), 80),
                "owner_bot_id": clean_text(row.get("owner_bot_id"), 120),
                "persona_id": prev_persona,
                "subject_id": clean_text(row.get("subject_id"), 120),
                "object_id": clean_text(row.get("object_id"), 120),
            },
            "after": {
                "scope": target.scope,
                "visibility": target.visibility,
                "session_id": target.session_id,
                "platform": target.platform,
                "owner_bot_id": owner_bot_id,
                "persona_id": clean_text(next_meta.get("persona_id"), 120),
                "subject_id": subject_id,
                "object_id": object_id,
            },
        }
        return update_fields, diff_sample

    async def inspect(self, *, sample_limit: int = 8, batch_limit: int = 12) -> dict[str, Any]:
        return await _run_store_sync(
            self.store,
            self._inspect_sync,
            sample_limit=sample_limit,
            batch_limit=batch_limit,
        )

    def _inspect_sync(self, *, sample_limit: int = 8, batch_limit: int = 12) -> dict[str, Any]:
        safe_samples = max(0, min(50, int(sample_limit or 0)))
        with self.store._read_conn_sync() as conn:
            rows = self._fetch_livingmemory_rows_sync(conn)
            by_origin_kind: dict[str, int] = {}
            by_scope: dict[str, int] = {}
            by_visibility: dict[str, int] = {}
            orphan_total = 0
            samples: list[dict[str, Any]] = []
            for row in rows:
                meta = json_loads(row.get("metadata"), {}) if isinstance(row.get("metadata"), str) else {}
                if not isinstance(meta, dict):
                    meta = {}
                if not _is_claimable_orphan_row(row, meta):
                    continue
                orphan_total += 1
                source_scope, origin_kind = _row_origin_kind(row, meta)
                cur_scope = clean_text(row.get("scope"), 40) or "unknown"
                cur_vis = clean_text(row.get("visibility"), 40) or "internal"
                by_origin_kind[origin_kind] = by_origin_kind.get(origin_kind, 0) + 1
                by_scope[cur_scope] = by_scope.get(cur_scope, 0) + 1
                by_visibility[cur_vis] = by_visibility.get(cur_vis, 0) + 1
                if len(samples) < safe_samples:
                    samples.append(
                        {
                            "id": row["id"],
                            "content_preview": clean_text(row.get("content"), 110),
                            "scope": cur_scope,
                            "visibility": cur_vis,
                            "session_id": clean_text(row.get("session_id"), 200),
                            "source_scope": source_scope,
                            "origin_kind": origin_kind,
                            "occurred_at": clean_text(row.get("occurred_at") or row.get("created_at"), 80),
                            "import_batch_id": clean_text(row.get("import_batch_id"), 120),
                        }
                    )
            batches = self._list_batches_sync(conn, limit=batch_limit)
        return {
            "ok": True,
            "total_livingmemory": len(rows),
            "orphan_total": orphan_total,
            "bound_total": max(0, len(rows) - orphan_total),
            "global_orphan_total": int(by_origin_kind.get("livingmemory_global") or 0),
            "by_origin_kind": by_origin_kind,
            "by_scope": by_scope,
            "by_visibility": by_visibility,
            "samples": samples,
            "claimed_batches": batches,
            "active_batch_count": sum(1 for b in batches if b.get("status") == "applied"),
        }

    async def list_binding_targets(self, *, limit: int = 100) -> dict[str, Any]:
        buckets = await self.store.list_memory_buckets(limit=200, include_raw_events=True)
        return await _run_store_sync(self.store, self._assemble_binding_targets_sync, buckets, limit=limit)

    def _assemble_binding_targets_sync(
        self,
        buckets: list[dict[str, Any]],
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(200, int(limit or 100)))
        targets_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        personas: set[str] = set()
        bots: set[str] = set()

        with self.store._read_conn_sync() as conn:
            id_rows = conn.execute(
                """
                SELECT id, platform, entity_id, display_name, updated_at
                FROM identities
                WHERE entity_kind='user' AND trim(entity_id)!=''
                ORDER BY updated_at DESC
                LIMIT 300
                """
            ).fetchall()
            identity_index: dict[tuple[str, str], dict[str, str]] = {}
            identity_by_uid: dict[str, dict[str, str]] = {}
            for r in id_rows:
                uid = clean_text(r["entity_id"], 120)
                if uid.casefold() in _PLACEHOLDER_IDS:
                    continue
                plat = clean_text(r["platform"], 80)
                if plat.casefold() in SYNTHETIC_PLATFORMS:
                    plat = ""
                entry = {
                    "identity_id": clean_text(r["id"], 120) or uid,
                    "user_id": uid,
                    "platform": plat,
                    "display_name": clean_text(r["display_name"], 80),
                    "updated_at": clean_text(r["updated_at"], 80),
                }
                identity_index[(plat.casefold(), uid)] = entry
                identity_by_uid.setdefault(uid, entry)

            # Discover active owner_bot_id and persona_id pairs per private session
            session_meta_rows = conn.execute(
                """
                SELECT session_id, owner_bot_id,
                       CASE WHEN json_valid(metadata)
                            THEN COALESCE(CAST(json_extract(metadata, '$.persona_id') AS TEXT), '')
                            ELSE '' END AS persona_id,
                       COUNT(*) AS cnt
                FROM memories
                WHERE scope='private' AND lifecycle!='archived' AND session_id!=''
                GROUP BY session_id, owner_bot_id, persona_id
                ORDER BY cnt DESC
                LIMIT 400
                """
            ).fetchall()
            session_owner_hint: dict[str, tuple[str, str]] = {}
            for r in session_meta_rows:
                sess = clean_text(r["session_id"], 200)
                if not sess or _is_synthetic_session(sess):
                    continue
                owner_bot = clean_text(r["owner_bot_id"], 120)
                if owner_bot.casefold() in _PLACEHOLDER_IDS:
                    owner_bot = ""
                persona = clean_text(r["persona_id"], 96)
                if persona.casefold() in {"", "legacy", "none", "null", "[%none]"}:
                    persona = ""
                if owner_bot:
                    bots.add(owner_bot)
                if persona:
                    personas.add(persona)
                session_owner_hint.setdefault(sess, (owner_bot, persona))

        # 1. Add real private buckets first (richest session/memory-count signal)
        for bucket in buckets:
            if clean_text(bucket.get("scope"), 40) != "private":
                continue
            session_id = clean_text(bucket.get("session_id"), 200)
            if session_id and _is_synthetic_session(session_id):
                continue
            uid = clean_text(bucket.get("target_id") or bucket.get("user_id"), 120)
            if uid.casefold() in _PLACEHOLDER_IDS:
                continue
            platform = clean_text(bucket.get("platform"), 80)
            if platform.casefold() in SYNTHETIC_PLATFORMS:
                platform = ""
            id_entry = identity_index.get((platform.casefold(), uid)) or identity_by_uid.get(uid) or {}
            display_name = (
                clean_text(bucket.get("display_name") or bucket.get("label"), 80)
                or clean_text(id_entry.get("display_name"), 80)
            )
            hint_bot, hint_persona = session_owner_hint.get(session_id, ("", ""))
            owner_bot_id = clean_text(bucket.get("owner_bot_id") or hint_bot, 120)
            if owner_bot_id.casefold() in _PLACEHOLDER_IDS or (
                platform and owner_bot_id.casefold() == platform.casefold() and platform.casefold() != "webchat"
            ):
                owner_bot_id = ""
            persona_id = clean_text(bucket.get("persona_id") or hint_persona, 96)
            if persona_id.casefold() in {"legacy", "none", "null", "[%none]"}:
                persona_id = ""
            if owner_bot_id:
                bots.add(owner_bot_id)
            if persona_id:
                personas.add(persona_id)
            mem_count = int(bucket.get("memory_count") or bucket.get("count") or 0)
            key = (platform.casefold(), uid, session_id)
            item = {
                "target_key": f"private:{platform}:{uid}:{session_id}",
                "scope": "private",
                "visibility": "private_pair",
                "user_id": uid,
                "identity_id": clean_text(id_entry.get("identity_id"), 120) or uid,
                "user_name": display_name,
                "session_id": session_id or (f"{platform}:FriendMessage:{uid}" if platform else ""),
                "platform": platform,
                "owner_bot_id": owner_bot_id,
                "persona_id": persona_id,
                "memory_count": mem_count,
                "updated_at": clean_text(bucket.get("latest_at") or id_entry.get("updated_at"), 80),
            }
            item["label"] = self._format_target_dropdown_label(item)
            existing = targets_by_key.get(key)
            if existing is None or mem_count > int(existing.get("memory_count") or 0):
                targets_by_key[key] = item

        # 2. Supplement identities without private buckets yet (e.g. newly switched Telegram user)
        covered_pairs = {(t["platform"].casefold(), t["user_id"]) for t in targets_by_key.values()}
        for (plat_cf, uid), entry in identity_index.items():
            if (plat_cf, uid) in covered_pairs:
                continue
            platform = entry["platform"]
            session_id = f"{platform}:FriendMessage:{uid}" if platform else ""
            item = {
                "target_key": f"identity:{platform}:{uid}:{entry['identity_id']}",
                "scope": "private",
                "visibility": "private_pair",
                "user_id": uid,
                "identity_id": entry["identity_id"],
                "user_name": entry["display_name"],
                "session_id": session_id,
                "platform": platform,
                "owner_bot_id": "",
                "persona_id": "",
                "memory_count": 0,
                "updated_at": entry["updated_at"],
            }
            item["label"] = self._format_target_dropdown_label(item)
            targets_by_key[(plat_cf, uid, session_id)] = item

        ordered = sorted(
            targets_by_key.values(),
            key=lambda it: (-int(it.get("memory_count") or 0), str(it.get("updated_at") or ""), str(it.get("user_id") or "")),
            reverse=False,
        )
        # Re-sort with descending updated_at tie-breaker cleanly
        ordered.sort(
            key=lambda it: (
                int(it.get("memory_count") or 0),
                str(it.get("updated_at") or ""),
            ),
            reverse=True,
        )
        return {
            "targets": ordered[:safe_limit],
            "personas": sorted(personas),
            "bots": sorted(bots),
        }

    @staticmethod
    def _format_target_dropdown_label(item: dict[str, Any]) -> str:
        name = clean_text(item.get("user_name"), 60)
        uid = clean_text(item.get("user_id"), 80)
        who = f"{name} ({uid})" if name and name != uid else (name or uid or clean_text(item.get("session_id"), 80))
        parts = [who]
        platform = clean_text(item.get("platform"), 40)
        if platform:
            parts.append(platform)
        persona = clean_text(item.get("persona_id"), 48)
        if persona:
            parts.append(f"人格:{persona}")
        count = int(item.get("memory_count") or 0)
        if count > 0:
            parts.append(f"{count} 条记忆")
        else:
            parts.append("已知身份")
        return " · ".join(parts)

    async def claim(
        self,
        binding_target: BindingTarget | Mapping[str, Any],
        *,
        dry_run: bool = True,
        create_backup: bool = True,
        import_batch_id: str = "",
        memory_ids: list[str] | None = None,
        limit: int = 0,
        sample_limit: int = 10,
        note: str = "",
    ) -> dict[str, Any]:
        """Preview (``dry_run=True``, zero DB writes) or apply reversible orphan claim."""
        parsed_target = BindingTarget.from_mapping(binding_target)
        if parsed_target is None:
            raise ValueError("请先选择要归属的目标私聊身份或会话，再执行预览或认领")

        plan = await _run_store_sync(
            self.store,
            self._plan_claim_sync,
            parsed_target,
            import_batch_id=import_batch_id,
            memory_ids=memory_ids,
            limit=limit,
            sample_limit=sample_limit,
        )
        candidate_ids = list(plan.pop("_candidate_ids", []))
        resolved_target: BindingTarget = plan.pop("_resolved_target")
        if dry_run:
            return plan
        if not candidate_ids:
            return {
                "ok": True,
                "dry_run": False,
                "batch_id": "",
                "claimed": 0,
                "candidate_count": 0,
                "total_livingmemory": plan["total_livingmemory"],
                "unaffected_count": plan["unaffected_count"],
                "affected_breakdown": plan["affected_breakdown"],
                "backup_path": "",
                "backup_file": "",
                "fts_synced": 0,
                "target": resolved_target.to_dict(),
                "samples": [],
            }

        backup_path = ""
        backup_file = ""
        if create_backup:
            backup_result = await self.store.backup_async(".before_livingmemory_claim")
            if backup_result:
                backup_path = str(backup_result)
                backup_file = Path(backup_path).name

        applied = await _run_store_sync(
            self.store,
            self._apply_claim_sync,
            resolved_target,
            candidate_ids=candidate_ids,
            backup_path=backup_path,
            backup_file=backup_file,
            sample_limit=sample_limit,
            note=note,
        )
        return applied

    def _plan_claim_sync(
        self,
        target: BindingTarget,
        *,
        import_batch_id: str = "",
        memory_ids: list[str] | None = None,
        limit: int = 0,
        sample_limit: int = 10,
    ) -> dict[str, Any]:
        safe_samples = max(0, min(50, int(sample_limit or 0)))
        safe_limit = max(0, int(limit or 0))
        with self.store._read_conn_sync() as conn:
            resolved_target = self._enrich_target_sync(conn, target)
            rows = self._fetch_livingmemory_rows_sync(
                conn,
                import_batch_id=import_batch_id,
                memory_ids=memory_ids,
            )
        candidate_ids: list[str] = []
        by_origin_kind: dict[str, int] = {}
        by_before_scope: dict[str, int] = {}
        by_before_visibility: dict[str, int] = {}
        samples: list[dict[str, Any]] = []
        now = utc_now()

        for row in rows:
            meta = json_loads(row.get("metadata"), {}) if isinstance(row.get("metadata"), str) else {}
            if not isinstance(meta, dict):
                meta = {}
            if not _is_claimable_orphan_row(row, meta):
                continue
            if safe_limit > 0 and len(candidate_ids) >= safe_limit:
                break
            candidate_ids.append(str(row["id"]))
            _update, diff = self._plan_claim_row(row, resolved_target, batch_id="", now=now)
            origin_kind = diff["origin_kind"]
            before_scope = diff["before"]["scope"]
            before_vis = diff["before"]["visibility"]
            by_origin_kind[origin_kind] = by_origin_kind.get(origin_kind, 0) + 1
            by_before_scope[before_scope] = by_before_scope.get(before_scope, 0) + 1
            by_before_visibility[before_vis] = by_before_visibility.get(before_vis, 0) + 1
            if len(samples) < safe_samples:
                samples.append(diff)

        return {
            "ok": True,
            "dry_run": True,
            "total_livingmemory": len(rows),
            "candidate_count": len(candidate_ids),
            "unaffected_count": max(0, len(rows) - len(candidate_ids)),
            "affected_breakdown": {
                "by_origin_kind": by_origin_kind,
                "by_before_scope": by_before_scope,
                "by_before_visibility": by_before_visibility,
            },
            "target": resolved_target.to_dict(),
            "samples": samples,
            "_candidate_ids": candidate_ids,
            "_resolved_target": resolved_target,
        }

    def _apply_claim_sync(
        self,
        target: BindingTarget,
        *,
        candidate_ids: list[str],
        backup_path: str,
        backup_file: str,
        sample_limit: int,
        note: str,
    ) -> dict[str, Any]:
        batch_id = new_id("lmclaim")
        now = utc_now()
        safe_samples = max(0, min(50, int(sample_limit or 0)))
        claimed = 0
        fts_synced = 0
        vectors_synced = 0
        samples: list[dict[str, Any]] = []
        by_origin_kind: dict[str, int] = {}
        by_before_scope: dict[str, int] = {}
        by_before_visibility: dict[str, int] = {}

        with self.store._lock:
            conn = self.store._conn
            was_in_tx = bool(conn.in_transaction)
            self.store._ensure_memory_fts_sync()
            _ensure_claim_tables_sync(conn)
            if not was_in_tx and conn.in_transaction:
                conn.commit()
            with self.store._transaction_sync():
                total_living = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE source_plugin='livingmemory' AND lifecycle!='archived'"
                    ).fetchone()[0]
                    or 0
                )
                fetched_rows: list[dict[str, Any]] = []
                for chunk in _chunk_sequence(candidate_ids, SQLITE_IN_CHUNK_SIZE):
                    placeholders = ", ".join("?" for _ in chunk)
                    fetched_rows.extend(
                        dict(r)
                        for r in conn.execute(
                            f"SELECT * FROM memories WHERE id IN ({placeholders})",
                            chunk,
                        ).fetchall()
                    )
                by_id = {str(r["id"]): r for r in fetched_rows}

                snapshot_inserts: list[tuple[str, str, str]] = []
                for mid in candidate_ids:
                    row = by_id.get(mid)
                    if row is None:
                        continue
                    meta = json_loads(row.get("metadata"), {}) if isinstance(row.get("metadata"), str) else {}
                    if not isinstance(meta, dict):
                        meta = {}
                    if not _is_claimable_orphan_row(row, meta):
                        continue

                    before_snapshot: dict[str, Any] = {col: row.get(col) for col in _SNAPSHOT_COLUMNS}
                    old_embed_hash = memory_embedding_text_hash(MemoryRecord.from_row(row))
                    embed_rows = conn.execute(
                        "SELECT provider_id, text_hash, updated_at FROM memory_embeddings WHERE memory_id=?",
                        (mid,),
                    ).fetchall()
                    matched_embeds = [
                        {
                            "provider_id": clean_text(er["provider_id"], 160),
                            "text_hash": clean_text(er["text_hash"], 120),
                            "updated_at": clean_text(er["updated_at"], 80),
                        }
                        for er in embed_rows
                        if old_embed_hash and clean_text(er["text_hash"], 120) == old_embed_hash
                    ]
                    if matched_embeds:
                        before_snapshot["_embedding_hashes"] = matched_embeds
                    snapshot_inserts.append((batch_id, mid, json_dumps(before_snapshot)))

                    upd, diff = self._plan_claim_row(row, target, batch_id=batch_id, now=now)
                    conn.execute(
                        """
                        UPDATE memories
                        SET scope=:scope,
                            visibility=:visibility,
                            session_id=:session_id,
                            platform=:platform,
                            group_id=:group_id,
                            owner_bot_id=:owner_bot_id,
                            subject_kind=:subject_kind,
                            subject_id=:subject_id,
                            subject_name=:subject_name,
                            subject_role=:subject_role,
                            object_kind=:object_kind,
                            object_id=:object_id,
                            object_name=:object_name,
                            object_role=:object_role,
                            subject_person_id=:subject_person_id,
                            identity_assurance=:identity_assurance,
                            canonical_key=:canonical_key,
                            content_fingerprint=:content_fingerprint,
                            metadata=:metadata,
                            updated_at=:updated_at
                        WHERE id=:id AND source_plugin='livingmemory'
                        """,
                        upd,
                    )
                    refreshed = conn.execute("SELECT rowid AS _fts_rowid, * FROM memories WHERE id=?", (mid,)).fetchone()
                    if refreshed is not None:
                        self.store._upsert_memory_fts_row(refreshed)
                        if self.store._fts_enabled:
                            fts_synced += 1
                        if matched_embeds:
                            new_embed_hash = memory_embedding_text_hash(MemoryRecord.from_row(refreshed))
                            if new_embed_hash and new_embed_hash != old_embed_hash:
                                emb_cur = conn.execute(
                                    """
                                    UPDATE memory_embeddings
                                    SET text_hash=?, updated_at=?
                                    WHERE memory_id=? AND text_hash=?
                                    """,
                                    (new_embed_hash, now, mid, old_embed_hash),
                                )
                                vectors_synced += int(emb_cur.rowcount or 0)
                    claimed += 1
                    origin_kind = diff["origin_kind"]
                    before_scope = diff["before"]["scope"]
                    before_vis = diff["before"]["visibility"]
                    by_origin_kind[origin_kind] = by_origin_kind.get(origin_kind, 0) + 1
                    by_before_scope[before_scope] = by_before_scope.get(before_scope, 0) + 1
                    by_before_visibility[before_vis] = by_before_visibility.get(before_vis, 0) + 1
                    if len(samples) < safe_samples:
                        samples.append(diff)

                if claimed > 0:
                    conn.execute(
                        f"""
                        INSERT INTO {CLAIM_TABLE_BATCHES}(
                            batch_id, status, created_at, reverted_at, claimed_count,
                            target_json, backup_path, backup_file, note
                        )
                        VALUES(?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            batch_id,
                            "applied",
                            now,
                            "",
                            claimed,
                            json_dumps(target.to_dict()),
                            backup_path,
                            backup_file,
                            clean_text(note, 200),
                        ),
                    )
                    conn.executemany(
                        f"INSERT INTO {CLAIM_TABLE_ITEMS}(batch_id, memory_id, before_json) VALUES(?,?,?)",
                        snapshot_inserts,
                    )

        if claimed > 0:
            _invalidate_store_caches(self.store, reason="livingmemory_orphan_claim")
        return {
            "ok": True,
            "dry_run": False,
            "batch_id": batch_id if claimed > 0 else "",
            "claimed": claimed,
            "candidate_count": claimed,
            "total_livingmemory": total_living,
            "unaffected_count": max(0, total_living - claimed),
            "affected_breakdown": {
                "by_origin_kind": by_origin_kind,
                "by_before_scope": by_before_scope,
                "by_before_visibility": by_before_visibility,
            },
            "backup_path": backup_path if claimed > 0 else "",
            "backup_file": backup_file if claimed > 0 else "",
            "fts_enabled": bool(self.store._fts_enabled),
            "fts_synced": fts_synced,
            "vectors_synced": vectors_synced,
            "target": target.to_dict(),
            "samples": samples,
        }

    async def undo(self, batch_id: str) -> dict[str, Any]:
        """Atomically restore every memory modified by ``batch_id`` to its exact pre-claim state."""
        cleaned_batch = clean_text(batch_id, 120)
        if not cleaned_batch:
            raise ValueError("请提供要撤销的认领批次编号（batch_id）")
        return await _run_store_sync(self.store, self._undo_sync, cleaned_batch)

    async def revert(self, batch_id: str) -> dict[str, Any]:
        """Alias of ``undo(batch_id)``."""
        return await self.undo(batch_id)

    def _undo_sync(self, batch_id: str) -> dict[str, Any]:
        now = utc_now()
        reverted = 0
        missing = 0
        fts_synced = 0
        vectors_synced = 0
        target_dict: dict[str, Any] = {}

        with self.store._lock:
            conn = self.store._conn
            was_in_tx = bool(conn.in_transaction)
            self.store._ensure_memory_fts_sync()
            if not was_in_tx and conn.in_transaction:
                conn.commit()
            try:
                batch_row = conn.execute(
                    f"SELECT * FROM {CLAIM_TABLE_BATCHES} WHERE batch_id=?",
                    (batch_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                batch_row = None

            if batch_row is None:
                raise ValueError(f"找不到认领批次 {batch_id}，请确认批次编号是否正确")
            if clean_text(batch_row["status"], 40) == "reverted":
                raise ValueError(f"认领批次 {batch_id} 已经撤销过，无需重复操作")

            target_dict = json_loads(batch_row["target_json"], {})
            if not isinstance(target_dict, dict):
                target_dict = {}

            with self.store._transaction_sync():
                item_rows = conn.execute(
                    f"SELECT memory_id, before_json FROM {CLAIM_TABLE_ITEMS} WHERE batch_id=?",
                    (batch_id,),
                ).fetchall()
                for item in item_rows:
                    mid = clean_text(item["memory_id"], 120)
                    before = json_loads(item["before_json"], {})
                    if not mid or not isinstance(before, dict):
                        missing += 1
                        continue
                    existing = conn.execute("SELECT id FROM memories WHERE id=?", (mid,)).fetchone()
                    if existing is None:
                        missing += 1
                        continue
                    params = {col: before.get(col, "") for col in _SNAPSHOT_COLUMNS}
                    params["id"] = mid
                    conn.execute(
                        """
                        UPDATE memories
                        SET scope=:scope,
                            visibility=:visibility,
                            session_id=:session_id,
                            platform=:platform,
                            group_id=:group_id,
                            owner_bot_id=:owner_bot_id,
                            subject_kind=:subject_kind,
                            subject_id=:subject_id,
                            subject_name=:subject_name,
                            subject_role=:subject_role,
                            object_kind=:object_kind,
                            object_id=:object_id,
                            object_name=:object_name,
                            object_role=:object_role,
                            subject_person_id=:subject_person_id,
                            identity_assurance=:identity_assurance,
                            lifecycle=:lifecycle,
                            review_status=:review_status,
                            validity_status=:validity_status,
                            canonical_key=:canonical_key,
                            content_fingerprint=:content_fingerprint,
                            metadata=:metadata,
                            updated_at=:updated_at
                        WHERE id=:id
                        """,
                        params,
                    )
                    refreshed = conn.execute("SELECT rowid AS _fts_rowid, * FROM memories WHERE id=?", (mid,)).fetchone()
                    if refreshed is not None:
                        self.store._upsert_memory_fts_row(refreshed)
                        if self.store._fts_enabled:
                            fts_synced += 1
                    saved_embeds = before.get("_embedding_hashes")
                    if isinstance(saved_embeds, list):
                        for emb in saved_embeds:
                            if not isinstance(emb, dict):
                                continue
                            prov_id = clean_text(emb.get("provider_id"), 160)
                            orig_hash = clean_text(emb.get("text_hash"), 120)
                            orig_upd = clean_text(emb.get("updated_at"), 80) or now
                            if orig_hash:
                                emb_cur = conn.execute(
                                    """
                                    UPDATE memory_embeddings
                                    SET text_hash=?, updated_at=?
                                    WHERE memory_id=? AND provider_id=?
                                    """,
                                    (orig_hash, orig_upd, mid, prov_id),
                                )
                                vectors_synced += int(emb_cur.rowcount or 0)
                    reverted += 1

                conn.execute(
                    f"""
                    UPDATE {CLAIM_TABLE_BATCHES}
                    SET status='reverted', reverted_at=?
                    WHERE batch_id=?
                    """,
                    (now, batch_id),
                )

        _invalidate_store_caches(self.store, reason="livingmemory_orphan_undo")
        return {
            "ok": True,
            "batch_id": batch_id,
            "status": "reverted",
            "reverted": reverted,
            "missing": missing,
            "fts_enabled": bool(self.store._fts_enabled),
            "fts_synced": fts_synced,
            "vectors_synced": vectors_synced,
            "reverted_at": now,
            "target": target_dict,
        }

    async def list_batches(self, *, limit: int = 20) -> list[dict[str, Any]]:
        def _read() -> list[dict[str, Any]]:
            with self.store._read_conn_sync() as conn:
                return self._list_batches_sync(conn, limit=limit)

        return await _run_store_sync(self.store, _read)


__all__ = [
    "CLAIM_TABLE_BATCHES",
    "CLAIM_TABLE_ITEMS",
    "LivingMemoryOrphanRepairer",
]

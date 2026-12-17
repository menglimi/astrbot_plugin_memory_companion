"""Image assets binding/queries and historical chat import batches, segments, rebinding, repair, and rollback."""
from __future__ import annotations
import re
import sqlite3
from datetime import timedelta
from typing import Any
from ..astrbot_compat import logger
from ..identity import parse_scope_from_session
from ..models import MemoryRecord, clean_text, json_dumps, json_loads, new_id, stable_fingerprint, utc_now
from ..scope_envelope import ScopeEnvelope
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value
from .common import SQLITE_IN_CHUNK_SIZE, _chunk_sequence, _memory_time_sql


class StoreImportsMixin:
    """Image assets binding/queries and historical chat import batches, segments, rebinding, repair, and rollback."""

    async def upsert_image_asset(
        self,
        *,
        content_sha256: str,
        dhash64: str = "",
        scope: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        session_id: str = "",
        group_id: str = "",
        user_id: str = "",
        visibility: str = "private_pair",
        caption: str = "",
        embedding_blob: bytes | None = None,
        memory_id: str = "",
        max_hamming: int = 6,
    ) -> dict[str, Any]:
        return await self._run_sync(
            self._upsert_image_asset_sync,
            content_sha256,
            dhash64,
            scope,
            owner_bot_id,
            persona_id,
            session_id,
            group_id,
            user_id,
            visibility,
            caption,
            embedding_blob,
            memory_id,
            max_hamming,
        )

    def _upsert_image_asset_sync(
        self,
        content_sha256: str,
        dhash64: str = "",
        scope: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        session_id: str = "",
        group_id: str = "",
        user_id: str = "",
        visibility: str = "private_pair",
        caption: str = "",
        embedding_blob: bytes | None = None,
        memory_id: str = "",
        max_hamming: int = 6,
    ) -> dict[str, Any]:
        sha = clean_text(content_sha256, 128).lower()
        dhash = clean_text(dhash64, 32).lower()
        norm_scope = clean_text(scope, 32).lower() or "private"
        norm_bot = clean_text(owner_bot_id, 120)
        norm_persona = clean_text(persona_id, 120)
        norm_session = clean_text(session_id, 160)
        norm_group = clean_text(group_id, 120) if norm_scope == "group" else ""
        norm_user = clean_text(user_id, 120)
        norm_vis = clean_text(visibility, 32).lower() or (
            "group_public" if norm_scope == "group" else "private_pair"
        )
        norm_caption = clean_text(caption, 400)
        norm_mem_id = clean_text(memory_id, 120)
        now = utc_now()

        with self._lock:
            existing: sqlite3.Row | None = None
            # Only deduplicate inside the EXACT same domain (never merge private <-> group!)
            if norm_scope == "group":
                domain_sql = (
                    "owner_bot_id = ? AND persona_id = ? AND scope = 'group' AND group_id = ?"
                )
                domain_params: list[Any] = [norm_bot, norm_persona, norm_group]
            else:
                domain_sql = (
                    "owner_bot_id = ? AND persona_id = ? AND scope = ? AND session_id = ?"
                )
                domain_params = [norm_bot, norm_persona, norm_scope, norm_session]

            if sha:
                existing = self._conn.execute(
                    f"""
                    SELECT id, content_sha256, dhash64, caption, embedding_blob,
                           linked_memory_ids_json, seen_count, first_seen_at, last_seen_at
                    FROM memory_image_assets
                    WHERE {domain_sql} AND content_sha256 = ?
                    LIMIT 1
                    """,
                    [*domain_params, sha],
                ).fetchone()

            if existing is None and dhash:
                cand_rows = self._conn.execute(
                    f"""
                    SELECT id, content_sha256, dhash64, caption, embedding_blob,
                           linked_memory_ids_json, seen_count, first_seen_at, last_seen_at
                    FROM memory_image_assets
                    WHERE {domain_sql} AND dhash64 != ''
                    ORDER BY last_seen_at DESC
                    LIMIT 200
                    """,
                    domain_params,
                ).fetchall()
                try:
                    probe_int = int(dhash, 16)
                except ValueError:
                    probe_int = None
                if probe_int is not None:
                    best_dist = max(0, int(max_hamming)) + 1
                    for crow in cand_rows:
                        cdh = str(crow["dhash64"] or "")
                        if not cdh:
                            continue
                        try:
                            dist = (probe_int ^ int(cdh, 16)).bit_count()
                        except ValueError:
                            continue
                        if dist <= max(0, int(max_hamming)) and dist < best_dist:
                            best_dist = dist
                            existing = crow

            if existing is not None:
                aid = str(existing["id"])
                prev_links = json_loads(existing["linked_memory_ids_json"], [])
                if not isinstance(prev_links, list):
                    prev_links = []
                links = list(dict.fromkeys(clean_text(x, 120) for x in prev_links if clean_text(x, 120)))
                if norm_mem_id and norm_mem_id not in links:
                    links.append(norm_mem_id)
                links = links[-16:]
                prev_caption = clean_text(existing["caption"], 400)
                merged_caption = norm_caption or prev_caption
                caption_changed = bool(norm_caption and norm_caption != prev_caption)
                merged_blob = embedding_blob if embedding_blob is not None else existing["embedding_blob"]
                merged_dhash = clean_text(existing["dhash64"], 32) or dhash
                new_count = int(existing["seen_count"] or 1) + 1
                self._conn.execute(
                    """
                    UPDATE memory_image_assets
                    SET dhash64 = ?,
                        caption = ?,
                        embedding_blob = ?,
                        linked_memory_ids_json = ?,
                        seen_count = ?,
                        last_seen_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged_dhash,
                        merged_caption,
                        merged_blob,
                        json_dumps(links),
                        new_count,
                        now,
                        aid,
                    ),
                )
                self._conn.commit()
                return {
                    "id": aid,
                    "deduplicated": True,
                    "content_sha256": str(existing["content_sha256"] or sha),
                    "dhash64": merged_dhash,
                    "caption": merged_caption,
                    "caption_changed": caption_changed,
                    "has_embedding": merged_blob is not None,
                    "linked_memory_ids": links,
                    "seen_count": new_count,
                    "first_seen_at": str(existing["first_seen_at"] or now),
                    "last_seen_at": now,
                }

            aid = new_id("img")
            links = [norm_mem_id] if norm_mem_id else []
            self._conn.execute(
                """
                INSERT INTO memory_image_assets (
                    id, content_sha256, dhash64, scope, owner_bot_id, persona_id,
                    session_id, group_id, user_id, visibility, caption,
                    embedding_blob, linked_memory_ids_json, seen_count,
                    first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    aid,
                    sha,
                    dhash,
                    norm_scope,
                    norm_bot,
                    norm_persona,
                    norm_session,
                    norm_group,
                    norm_user,
                    norm_vis,
                    norm_caption,
                    embedding_blob,
                    json_dumps(links),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return {
                "id": aid,
                "deduplicated": False,
                "content_sha256": sha,
                "dhash64": dhash,
                "caption": norm_caption,
                "caption_changed": bool(norm_caption),
                "has_embedding": embedding_blob is not None,
                "linked_memory_ids": links,
                "seen_count": 1,
                "first_seen_at": now,
                "last_seen_at": now,
            }

    async def update_image_asset_embedding(
        self,
        asset_id: str,
        embedding_blob: bytes,
        *,
        expected_caption: str = "",
    ) -> bool:
        return await self._run_sync(
            self._update_image_asset_embedding_sync,
            asset_id,
            embedding_blob,
            expected_caption,
        )

    def _update_image_asset_embedding_sync(
        self,
        asset_id: str,
        embedding_blob: bytes,
        expected_caption: str = "",
    ) -> bool:
        aid = clean_text(asset_id, 120)
        if not aid or not embedding_blob:
            return False
        exp_cap = clean_text(expected_caption, 400)
        with self._lock:
            row = self._conn.execute(
                "SELECT caption FROM memory_image_assets WHERE id = ? LIMIT 1",
                (aid,),
            ).fetchone()
            if row is None:
                return False
            if exp_cap and clean_text(row["caption"], 400) != exp_cap:
                return False
            cur = self._conn.execute(
                "UPDATE memory_image_assets SET embedding_blob = ? WHERE id = ?",
                (bytes(embedding_blob), aid),
            )
            self._conn.commit()
            return bool(cur.rowcount)

    async def bind_image_assets_to_memory(
        self,
        *,
        memory_id: str,
        scope: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        session_id: str = "",
        group_id: str = "",
        user_id: str = "",
        asset_ids: list[str] | tuple[str, ...] = (),
        caption: str = "",
        captions_by_asset_id: dict[str, str] | None = None,
        caption_resolver: Any = None,
        window_start: str = "",
        window_end: str = "",
        window_slack_seconds: int = 120,
        overwrite_caption: bool = False,
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._bind_image_assets_to_memory_sync,
            memory_id,
            scope,
            owner_bot_id,
            persona_id,
            session_id,
            group_id,
            user_id,
            list(asset_ids or ()),
            caption,
            dict(captions_by_asset_id) if isinstance(captions_by_asset_id, dict) else None,
            caption_resolver,
            window_start,
            window_end,
            window_slack_seconds,
            overwrite_caption,
        )

    def _bind_image_assets_to_memory_sync(
        self,
        memory_id: str,
        scope: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        session_id: str = "",
        group_id: str = "",
        user_id: str = "",
        asset_ids: list[str] | None = None,
        caption: str = "",
        captions_by_asset_id: dict[str, str] | None = None,
        caption_resolver: Any = None,
        window_start: str = "",
        window_end: str = "",
        window_slack_seconds: int = 120,
        overwrite_caption: bool = False,
    ) -> list[dict[str, Any]]:
        from ..image_memory import (
            DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
            parse_iso_utc,
            sanitize_image_caption,
        )

        norm_mem_id = clean_text(memory_id, 120)
        if not norm_mem_id:
            return []
        norm_scope = clean_text(scope, 32).lower() or "private"
        norm_bot = clean_text(owner_bot_id, 120)
        norm_persona = clean_text(persona_id, 120)
        norm_session = clean_text(session_id, 160)
        norm_group = clean_text(group_id, 120) if norm_scope == "group" else ""
        norm_user = clean_text(user_id, 120)
        norm_caption = sanitize_image_caption(
            caption,
            max_chars=DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
        )

        env = ScopeEnvelope.from_fields(
            owner_bot_id=norm_bot,
            persona_id=norm_persona,
            scope=norm_scope,
            group_id=norm_group,
            session_id=norm_session,
            user_id=norm_user,
        )
        if env.has_attribution_conflict:
            return []
        if norm_scope == "group":
            if not norm_group:
                return []
            domain_sql = (
                "owner_bot_id = ? AND persona_id = ? AND scope = 'group' AND group_id = ?"
            )
            domain_params: list[Any] = [norm_bot, norm_persona, norm_group]
        else:
            if not norm_session:
                return []
            domain_sql = (
                "owner_bot_id = ? AND persona_id = ? AND scope = ? AND session_id = ?"
            )
            domain_params = [norm_bot, norm_persona, norm_scope, norm_session]

        explicit_ids = list(
            dict.fromkeys(
                clean_text(x, 120)
                for x in (asset_ids or ())
                if clean_text(x, 120)
            )
        )[:16]
        start_dt = parse_iso_utc(window_start)
        end_dt = parse_iso_utc(window_end)
        if start_dt is not None and end_dt is None:
            end_dt = start_dt
        elif end_dt is not None and start_dt is None:
            start_dt = end_dt
        if start_dt is not None and end_dt is not None and end_dt < start_dt:
            start_dt, end_dt = end_dt, start_dt
        slack = timedelta(seconds=max(0, int(window_slack_seconds or 0)))

        if not explicit_ids and start_dt is None:
            return []

        with self._lock:
            if not self._table_exists_sync("memory_image_assets"):
                return []
            matched_rows: dict[str, sqlite3.Row] = {}
            if explicit_ids:
                placeholders = ",".join("?" for _ in explicit_ids)
                rows_by_id = self._conn.execute(
                    f"""
                    SELECT id, scope, owner_bot_id, persona_id, session_id, group_id, user_id,
                           visibility, caption, embedding_blob, linked_memory_ids_json,
                           seen_count, first_seen_at, last_seen_at
                    FROM memory_image_assets
                    WHERE {domain_sql} AND id IN ({placeholders})
                    """,
                    [*domain_params, *explicit_ids],
                ).fetchall()
                for r in rows_by_id:
                    matched_rows[str(r["id"])] = r

            if start_dt is not None and end_dt is not None:
                lo = start_dt - slack
                hi = end_dt + slack
                cand_rows = self._conn.execute(
                    f"""
                    SELECT id, scope, owner_bot_id, persona_id, session_id, group_id, user_id,
                           visibility, caption, embedding_blob, linked_memory_ids_json,
                           seen_count, first_seen_at, last_seen_at
                    FROM memory_image_assets
                    WHERE {domain_sql}
                    ORDER BY last_seen_at DESC
                    LIMIT 200
                    """,
                    domain_params,
                ).fetchall()
                for r in cand_rows:
                    aid = str(r["id"])
                    if aid in matched_rows:
                        continue
                    seen_candidates = (
                        parse_iso_utc(r["last_seen_at"]),
                        parse_iso_utc(r["first_seen_at"]),
                    )
                    if any(dt is not None and lo <= dt <= hi for dt in seen_candidates):
                        matched_rows[aid] = r

            if not matched_rows:
                return []

            total_matched = len(matched_rows)
            updated: list[dict[str, Any]] = []
            for aid, row in matched_rows.items():
                row_env = ScopeEnvelope.from_record(
                    {
                        "owner_bot_id": row["owner_bot_id"],
                        "persona_id": row["persona_id"],
                        "scope": row["scope"],
                        "visibility": row["visibility"],
                        "group_id": row["group_id"],
                        "session_id": row["session_id"],
                    }
                )
                if not env.allows_knowledge_node(
                    row_env,
                    allow_group_public_in_private=False,
                    allow_shared_seed=False,
                ):
                    continue
                prev_links = json_loads(row["linked_memory_ids_json"], [])
                if not isinstance(prev_links, list):
                    prev_links = []
                links = list(
                    dict.fromkeys(clean_text(x, 120) for x in prev_links if clean_text(x, 120))
                )
                link_added = norm_mem_id not in links
                if link_added:
                    links.append(norm_mem_id)
                links = links[-16:]

                prev_caption = clean_text(row["caption"], 400)
                if overwrite_caption or not prev_caption:
                    if isinstance(captions_by_asset_id, dict) and aid in captions_by_asset_id:
                        candidate_caption = sanitize_image_caption(
                            captions_by_asset_id.get(aid),
                            max_chars=DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
                        )
                    elif callable(caption_resolver):
                        try:
                            resolved_raw = caption_resolver(
                                {
                                    "id": aid,
                                    "user_id": str(row["user_id"] or ""),
                                    "scope": str(row["scope"] or norm_scope),
                                    "group_id": str(row["group_id"] or norm_group),
                                    "session_id": str(row["session_id"] or norm_session),
                                    "first_seen_at": str(row["first_seen_at"] or ""),
                                    "last_seen_at": str(row["last_seen_at"] or ""),
                                    "total_bound_assets": total_matched,
                                }
                            )
                        except Exception:
                            resolved_raw = ""
                        candidate_caption = sanitize_image_caption(
                            resolved_raw,
                            max_chars=DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
                        )
                    else:
                        candidate_caption = norm_caption
                    if candidate_caption:
                        merged_caption = candidate_caption
                        caption_updated = merged_caption != prev_caption
                    else:
                        merged_caption = prev_caption
                        caption_updated = False
                else:
                    merged_caption = prev_caption
                    caption_updated = False

                if link_added or caption_updated:
                    self._conn.execute(
                        """
                        UPDATE memory_image_assets
                        SET caption = ?,
                            linked_memory_ids_json = ?
                        WHERE id = ?
                        """,
                        (merged_caption, json_dumps(links), aid),
                    )
                updated.append(
                    {
                        "id": aid,
                        "caption": merged_caption,
                        "caption_updated": caption_updated,
                        "has_embedding": row["embedding_blob"] is not None,
                        "linked_memory_ids": links,
                        "seen_count": max(1, int(row["seen_count"] or 1)),
                    }
                )
            if updated:
                self._conn.commit()
            return updated

    async def list_scoped_image_assets(
        self,
        *,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        user_id: str = "",
        strict_session_only: bool = False,
        allow_group_public_in_private: bool = False,
        envelope: ScopeEnvelope | None = None,
        limit: int = 256,
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._list_scoped_image_assets_sync,
            scope,
            session_id,
            group_id,
            owner_bot_id,
            persona_id,
            user_id,
            strict_session_only,
            allow_group_public_in_private,
            envelope,
            limit,
        )

    def _list_scoped_image_assets_sync(
        self,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        user_id: str = "",
        strict_session_only: bool = False,
        allow_group_public_in_private: bool = False,
        envelope: ScopeEnvelope | None = None,
        limit: int = 256,
    ) -> list[dict[str, Any]]:
        env = envelope or ScopeEnvelope.from_fields(
            owner_bot_id=owner_bot_id,
            persona_id=persona_id,
            scope=scope,
            group_id=group_id,
            session_id=session_id,
            user_id=user_id,
            strict_session_only=strict_session_only,
        )
        if env.has_attribution_conflict:
            return []
        safe_limit = max(1, min(1000, int(limit or 256)))
        sql_filter, params = self._knowledge_entity_sql_filter(
            "a",
            env,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=False,
        )
        with self._read_conn_sync() as conn:
            try:
                rows = conn.execute(
                    f"""
                    SELECT a.id, a.content_sha256, a.dhash64, a.scope, a.owner_bot_id,
                           a.persona_id, a.session_id, a.group_id, a.user_id,
                           a.visibility, a.caption, a.embedding_blob,
                           a.linked_memory_ids_json, a.seen_count,
                           a.first_seen_at, a.last_seen_at
                    FROM memory_image_assets a
                    WHERE 1 = 1 {sql_filter}
                    ORDER BY a.last_seen_at DESC
                    LIMIT ?
                    """,
                    [*params, safe_limit],
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        results: list[dict[str, Any]] = []
        for row in rows:
            row_env = ScopeEnvelope.from_record(
                {
                    "owner_bot_id": row["owner_bot_id"],
                    "persona_id": row["persona_id"],
                    "scope": row["scope"],
                    "visibility": row["visibility"],
                    "group_id": row["group_id"],
                    "session_id": row["session_id"],
                }
            )
            if not env.allows_knowledge_node(
                row_env,
                allow_group_public_in_private=allow_group_public_in_private,
                allow_shared_seed=False,
            ):
                continue
            links = json_loads(row["linked_memory_ids_json"], [])
            if not isinstance(links, list):
                links = []
            results.append(
                {
                    "id": str(row["id"]),
                    "content_sha256": str(row["content_sha256"] or ""),
                    "dhash64": str(row["dhash64"] or ""),
                    "scope": str(row["scope"] or ""),
                    "owner_bot_id": str(row["owner_bot_id"] or ""),
                    "persona_id": str(row["persona_id"] or ""),
                    "session_id": str(row["session_id"] or ""),
                    "group_id": str(row["group_id"] or ""),
                    "user_id": str(row["user_id"] or ""),
                    "visibility": str(row["visibility"] or ""),
                    "caption": clean_text(row["caption"], 400),
                    "embedding_blob": row["embedding_blob"],
                    "linked_memory_ids": [clean_text(x, 120) for x in links if clean_text(x, 120)],
                    "seen_count": max(1, int(row["seen_count"] or 1)),
                    "first_seen_at": str(row["first_seen_at"] or ""),
                    "last_seen_at": str(row["last_seen_at"] or ""),
                }
            )
        return results

    async def delete_image_assets_for_session(self, session_id: str) -> int:
        return await self._run_sync(self._delete_image_assets_for_session_sync, session_id)

    def _delete_image_assets_for_session_sync(self, session_id: str) -> int:
        sid = clean_text(session_id, 160)
        if not sid:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM memory_image_assets WHERE session_id = ?",
                (sid,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    async def add_historical_timeline_events(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        inserted, _ = await self._run_sync(self._add_historical_timeline_events_sync, rows)
        return inserted

    async def add_historical_timeline_events_with_status(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[dict[str, str], set[str]]:
        return await self._run_sync(self._add_historical_timeline_events_sync, rows)

    def _add_historical_timeline_events_sync(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[dict[str, str], set[str]]:
        now = utc_now()
        inserted: dict[str, str] = {}
        newly_inserted: set[str] = set()
        with self._lock:
            with self._transaction_sync():
                for raw in rows:
                    if not isinstance(raw, dict):
                        continue
                    event_type = clean_text(raw.get("event_type"), 80)
                    session_id = clean_text(raw.get("session_id"), 200)
                    subject_id = clean_text(raw.get("subject_id"), 120)
                    message_id = clean_text(raw.get("message_id"), 120)
                    if not event_type or not session_id or not subject_id or not message_id:
                        continue
                    dedupe_key = stable_fingerprint("timeline", event_type, session_id, subject_id, message_id)
                    row_id = clean_text(raw.get("id"), 120) or new_id("tl")
                    metadata = (
                        self._sanitize_timeline_metadata_dict(raw.get("metadata"))
                        if isinstance(raw.get("metadata"), dict)
                        else {}
                    )
                    owner_bot_id = clean_text(metadata.get("owner_bot_id"), 120)
                    from ..message_sources import suppressed
                    if suppressed(self._conn, source_id=row_id, event_type=event_type,
                                  scope=clean_text(raw.get("scope"), 40), session_id=session_id, subject_id=subject_id,
                                  object_id=clean_text(raw.get("object_id"), 120), message_id=message_id,
                                  metadata=redact_sensitive_value(metadata)):
                        continue
                    cursor = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO timeline(
                            id, event_type, session_id, scope, subject_id, object_id,
                            content, metadata, message_id, dedupe_key,
                            occurred_at, created_at, summarized_at,
                            retention_class, import_batch_id, source_sequence, bot_id
                        )
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?, '',?,?,?,?)
                        """,
                        (
                            row_id,
                            event_type,
                            session_id,
                            clean_text(raw.get("scope"), 40),
                            subject_id,
                            clean_text(raw.get("object_id"), 120),
                            clean_text(redact_sensitive_text(raw.get("content")), 4000),
                            json_dumps(redact_sensitive_value(metadata)),
                            message_id,
                            dedupe_key,
                            clean_text(raw.get("occurred_at"), 80) or now,
                            now,
                            clean_text(raw.get("retention_class"), 40) or "historical_archive",
                            clean_text(raw.get("import_batch_id"), 120),
                            max(0, int(raw.get("source_sequence") or 0)),
                            owner_bot_id,
                        ),
                    )
                    if cursor.rowcount > 0:
                        newly_inserted.add(message_id)
                    existing = self._conn.execute(
                        "SELECT id FROM timeline WHERE dedupe_key=?",
                        (dedupe_key,),
                    ).fetchone()
                    if existing:
                        inserted[message_id] = clean_text(existing["id"], 120)
        return inserted, newly_inserted

    async def upsert_chat_import_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._run_sync(self._upsert_chat_import_batch_sync, payload)

    def _upsert_chat_import_batch_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        batch_id = clean_text(payload.get("id"), 120)
        if not batch_id:
            raise ValueError("chat import batch id is required")
        now = utc_now()
        json_fields = {"speaker_map", "options", "stats"}
        payload = redact_sensitive_value(payload)
        values: dict[str, Any] = {
            "id": batch_id,
            "upload_id": clean_text(payload.get("upload_id"), 120),
            "source_name": clean_text(payload.get("source_name"), 240),
            "source_hash": clean_text(payload.get("source_hash"), 120),
            "state": clean_text(payload.get("state"), 40) or "prepared",
            "session_id": clean_text(payload.get("session_id"), 200),
            "scope": clean_text(payload.get("scope"), 40) or "private",
            "platform": clean_text(payload.get("platform"), 40),
            "user_id": clean_text(payload.get("user_id"), 120),
            "user_name": clean_text(payload.get("user_name"), 120),
            "bot_id": clean_text(payload.get("bot_id"), 120),
            "bot_name": clean_text(payload.get("bot_name"), 120),
            "speaker_map": payload.get("speaker_map") if isinstance(payload.get("speaker_map"), dict) else {},
            "options": payload.get("options") if isinstance(payload.get("options"), dict) else {},
            "stats": payload.get("stats") if isinstance(payload.get("stats"), dict) else {},
            "checkpoint_segment": max(0, int(payload.get("checkpoint_segment") or 0)),
            "total_segments": max(0, int(payload.get("total_segments") or 0)),
            "completed_segments": max(0, int(payload.get("completed_segments") or 0)),
            "summary_memory_count": max(0, int(payload.get("summary_memory_count") or 0)),
            "important_event_count": max(0, int(payload.get("important_event_count") or 0)),
            "relationship_observation_count": max(0, int(payload.get("relationship_observation_count") or 0)),
            "backup_path": clean_text(payload.get("backup_path"), 2000),
            "error": clean_text(redact_sensitive_text(payload.get("error")), 1000),
            "created_at": clean_text(payload.get("created_at"), 80) or now,
            "updated_at": now,
        }
        columns = list(values)
        db_values = [json_dumps(values[name]) if name in json_fields else values[name] for name in columns]
        updates = ",".join(f"{name}=excluded.{name}" for name in columns if name not in {"id", "created_at"})
        with self._lock:
            with self._transaction_sync():
                self._conn.execute(
                    f"INSERT INTO chat_import_batches({','.join(columns)}) VALUES({','.join('?' for _ in columns)}) "
                    f"ON CONFLICT(id) DO UPDATE SET {updates}",
                    db_values,
                )
        return self._get_chat_import_batch_sync(batch_id) or {}

    async def get_chat_import_batch(self, batch_id: str) -> dict[str, Any] | None:
        return await self._run_sync(self._get_chat_import_batch_sync, batch_id)

    def _get_chat_import_batch_sync(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chat_import_batches WHERE id=?",
                (clean_text(batch_id, 120),),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        for key in ("speaker_map", "options", "stats"):
            result[key] = json_loads(result.get(key), {})
        return result

    async def list_chat_import_batches(self, limit: int | None = 20) -> list[dict[str, Any]]:
        return await self._run_sync(self._list_chat_import_batches_sync, limit)

    def _list_chat_import_batches_sync(self, limit: int | None) -> list[dict[str, Any]]:
        with self._lock:
            if limit is None:
                rows = self._conn.execute(
                    "SELECT * FROM chat_import_batches ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM chat_import_batches ORDER BY updated_at DESC LIMIT ?",
                    (max(1, min(1000, int(limit or 20))),),
                ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for key in ("speaker_map", "options", "stats"):
                item[key] = json_loads(item.get(key), {})
            results.append(item)
        return results

    async def update_chat_import_batch(self, batch_id: str, **changes: Any) -> dict[str, Any] | None:
        return await self._run_sync(self._update_chat_import_batch_sync, batch_id, changes)

    def _update_chat_import_batch_sync(self, batch_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "state", "checkpoint_segment", "total_segments", "completed_segments",
            "summary_memory_count", "important_event_count", "relationship_observation_count",
            "stats", "options", "speaker_map", "backup_path", "error",
        }
        json_fields = {"stats", "options", "speaker_map"}
        selected = redact_sensitive_value(
            {key: value for key, value in changes.items() if key in allowed}
        )
        if not selected:
            return self._get_chat_import_batch_sync(batch_id)
        selected["updated_at"] = utc_now()
        clauses = ",".join(f"{key}=?" for key in selected)
        params = [json_dumps(value) if key in json_fields else value for key, value in selected.items()]
        params.append(clean_text(batch_id, 120))
        with self._lock:
            with self._transaction_sync():
                self._conn.execute(f"UPDATE chat_import_batches SET {clauses} WHERE id=?", params)
        return self._get_chat_import_batch_sync(batch_id)

    async def replace_chat_import_segments(self, batch_id: str, segments: list[dict[str, Any]]) -> int:
        return await self._run_sync(self._replace_chat_import_segments_sync, batch_id, segments)

    def _replace_chat_import_segments_sync(self, batch_id: str, segments: list[dict[str, Any]]) -> int:
        batch_id = clean_text(batch_id, 120)
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                self._conn.execute("DELETE FROM chat_import_segments WHERE batch_id=?", (batch_id,))
                for raw in segments:
                    self._conn.execute(
                        """
                        INSERT INTO chat_import_segments(
                            id,batch_id,segment_index,start_at,end_at,local_date,message_ids,
                            transcript,char_count,turn_count,status,attempts,result,
                            summary_memory_id,error,created_at,updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            clean_text(raw.get("id"), 120), batch_id, max(0, int(raw.get("segment_index") or 0)),
                            clean_text(raw.get("start_at"), 80), clean_text(raw.get("end_at"), 80),
                            clean_text(raw.get("local_date"), 20), json_dumps(raw.get("message_ids") or []),
                            redact_sensitive_text(raw.get("transcript")), max(0, int(raw.get("char_count") or 0)),
                            max(0, int(raw.get("turn_count") or 0)), clean_text(raw.get("status"), 30) or "pending",
                            max(0, int(raw.get("attempts") or 0)), json_dumps(redact_sensitive_value(raw.get("result") or {})),
                            clean_text(raw.get("summary_memory_id"), 120),
                            clean_text(redact_sensitive_text(raw.get("error")), 1000), now, now,
                        ),
                    )
        return len(segments)

    async def chat_import_segments(self, batch_id: str, *, statuses: set[str] | None = None) -> list[dict[str, Any]]:
        return await self._run_sync(self._chat_import_segments_sync, batch_id, statuses)

    def _chat_import_segments_sync(self, batch_id: str, statuses: set[str] | None) -> list[dict[str, Any]]:
        params: list[Any] = [clean_text(batch_id, 120)]
        where = "batch_id=?"
        normalized = sorted({clean_text(item, 30) for item in (statuses or set()) if clean_text(item, 30)})
        if normalized:
            where += f" AND status IN ({','.join('?' for _ in normalized)})"
            params.extend(normalized)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM chat_import_segments WHERE {where} ORDER BY segment_index ASC",
                params,
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["message_ids"] = json_loads(item.get("message_ids"), [])
            item["result"] = json_loads(item.get("result"), {})
            results.append(item)
        return results

    async def update_chat_import_segment(self, segment_id: str, **changes: Any) -> bool:
        return await self._run_sync(self._update_chat_import_segment_sync, segment_id, changes)

    def _update_chat_import_segment_sync(self, segment_id: str, changes: dict[str, Any]) -> bool:
        allowed = {"status", "attempts", "result", "summary_memory_id", "error"}
        selected = redact_sensitive_value(
            {key: value for key, value in changes.items() if key in allowed}
        )
        if not selected:
            return False
        selected["updated_at"] = utc_now()
        clauses = ",".join(f"{key}=?" for key in selected)
        params = [json_dumps(value) if key == "result" else value for key, value in selected.items()]
        params.append(clean_text(segment_id, 120))
        with self._lock:
            cur = self._conn.execute(f"UPDATE chat_import_segments SET {clauses} WHERE id=?", params)
            self._conn.commit()
        return cur.rowcount > 0

    async def rollback_chat_import_batch(self, batch_id: str) -> dict[str, int]:
        return await self._run_sync(self._rollback_chat_import_batch_sync, batch_id)

    async def chat_import_memory_counts(self, batch_id: str) -> dict[str, int]:
        return await self._run_sync(self._chat_import_memory_counts_sync, batch_id)

    def _chat_import_memory_counts_sync(self, batch_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT memory_type, COUNT(*) AS count FROM memories WHERE import_batch_id=? GROUP BY memory_type",
                (clean_text(batch_id, 120),),
            ).fetchall()
        result = {clean_text(row["memory_type"], 80): int(row["count"] or 0) for row in rows}
        result["total"] = sum(result.values())
        return result

    async def chat_import_rebind_target_exists(
        self,
        *,
        batch_id: str,
        session_id: str,
        user_id: str,
        bot_id: str,
    ) -> bool:
        return await self._run_sync(
            self._private_memory_context_exists_sync,
            session_id,
            user_id,
            bot_id,
            batch_id,
        )

    async def private_memory_context_exists(
        self,
        *,
        session_id: str,
        user_id: str,
        bot_id: str,
        exclude_import_batch_id: str = "",
    ) -> bool:
        return await self._run_sync(
            self._private_memory_context_exists_sync,
            session_id,
            user_id,
            bot_id,
            exclude_import_batch_id,
        )

    def _private_memory_context_exists_sync(
        self,
        session_id: str,
        user_id: str,
        bot_id: str,
        exclude_import_batch_id: str = "",
    ) -> bool:
        return self._private_memory_context_row_sync(
            session_id,
            user_id,
            bot_id,
            exclude_import_batch_id,
        ) is not None

    def _private_memory_context_row_sync(
        self,
        session_id: str,
        user_id: str,
        bot_id: str,
        exclude_import_batch_id: str = "",
    ) -> sqlite3.Row | None:
        session_id = clean_text(session_id, 200)
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        exclude_import_batch_id = clean_text(exclude_import_batch_id, 120)
        if not session_id or not user_id or not bot_id:
            return None
        exclude_clause = ""
        params: list[Any] = [session_id]
        if exclude_import_batch_id:
            exclude_clause = "AND COALESCE(import_batch_id, '')!=?"
            params.append(exclude_import_batch_id)
        params.extend([user_id, user_id, bot_id, bot_id, bot_id])
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE scope='private' AND session_id=?
                  {exclude_clause}
                  AND (
                    (subject_kind='user' AND subject_id=?)
                    OR (object_kind='user' AND object_id=?)
                  )
                  AND (
                    (subject_kind='bot' AND subject_id=?)
                    OR (object_kind='bot' AND object_id=?)
                    OR CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), '')
                        ELSE ''
                       END=?
                  )
                ORDER BY
                  CASE WHEN COALESCE(import_batch_id, '')='' THEN 0 ELSE 1 END,
                  {_memory_time_sql()} DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        return row

    async def rebind_chat_import_batch(
        self,
        *,
        batch_id: str,
        session_id: str,
        platform: str,
        user_id: str,
        user_name: str = "",
        bot_id: str,
        bot_name: str = "",
        backup_path: str = "",
    ) -> dict[str, int]:
        return await self._run_sync(
            self._rebind_chat_import_batch_sync,
            batch_id,
            session_id,
            platform,
            user_id,
            user_name,
            bot_id,
            bot_name,
            backup_path,
        )

    def _rebind_chat_import_batch_sync(
        self,
        batch_id: str,
        session_id: str,
        platform: str,
        user_id: str,
        user_name: str,
        bot_id: str,
        bot_name: str,
        backup_path: str,
    ) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        session_id = clean_text(session_id, 200)
        platform = clean_text(platform, 40)
        user_id = clean_text(user_id, 120)
        user_name = clean_text(user_name, 120)
        bot_id = clean_text(bot_id, 120)
        bot_name = clean_text(bot_name, 120)
        backup_path = clean_text(backup_path, 2000)
        if not batch_id or not session_id or not platform or not user_id or not bot_id:
            raise ValueError("批次、用户、会话、Bot 和平台均不能为空")
        if user_id == bot_id:
            raise ValueError("目标用户 ID 和 Bot ID 不能相同")
        parsed_scope, parsed_target = parse_scope_from_session(session_id)
        if parsed_scope != "private" or clean_text(parsed_target, 120) != user_id:
            raise ValueError("目标用户 ID 与私聊会话不一致")
        session_platform = clean_text(session_id.split(":", 1)[0], 40) if ":" in session_id else ""
        if session_platform and session_platform.casefold() != platform.casefold():
            raise ValueError("目标平台与私聊会话不一致")

        counts = {
            "memories": 0,
            "timeline": 0,
            "embeddings_removed": 0,
            "relationships": 0,
            "relationships_merged": 0,
            "knowledge_edges_removed": 0,
            "knowledge_nodes_removed": 0,
            "batch": 0,
        }
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                batch_row = self._conn.execute(
                    "SELECT * FROM chat_import_batches WHERE id=?",
                    (batch_id,),
                ).fetchone()
                if batch_row is None:
                    raise ValueError("导入批次不存在")
                state = clean_text(batch_row["state"], 40)
                if state not in {"completed", "completed_with_warnings"}:
                    raise ValueError("仅已完成的导入批次可以修正归属")
                if clean_text(batch_row["scope"], 40) != "private":
                    raise ValueError("仅私聊历史导入支持修正归属")
                old_session_id = clean_text(batch_row["session_id"], 200)
                old_user_id = clean_text(batch_row["user_id"], 120)
                old_bot_id = clean_text(batch_row["bot_id"], 120)
                if (old_session_id, old_user_id, old_bot_id) == (session_id, user_id, bot_id):
                    raise ValueError("当前批次已经属于所选私聊，无需重复修正")
                target_context = self._private_memory_context_row_sync(
                    session_id,
                    user_id,
                    bot_id,
                    batch_id,
                )
                if target_context is None:
                    raise ValueError("目标私聊上下文不存在，或用户、Bot 与所选会话不一致")

                old_target = {
                    "session_id": old_session_id,
                    "platform": clean_text(batch_row["platform"], 40),
                    "user_id": old_user_id,
                    "user_name": clean_text(batch_row["user_name"], 120),
                    "bot_id": old_bot_id,
                    "bot_name": clean_text(batch_row["bot_name"], 120),
                }
                matched_user_name = ""
                matched_bot_name = ""
                for prefix in ("subject", "object"):
                    kind = clean_text(target_context[f"{prefix}_kind"], 40)
                    entity_id = clean_text(target_context[f"{prefix}_id"], 120)
                    name = clean_text(target_context[f"{prefix}_name"], 120)
                    if kind == "user" and entity_id == user_id:
                        matched_user_name = name or matched_user_name
                    elif kind == "bot" and entity_id == bot_id:
                        matched_bot_name = name or matched_bot_name
                new_target = {
                    "session_id": session_id,
                    "platform": platform,
                    "user_id": user_id,
                    "user_name": user_name or matched_user_name or old_target["user_name"],
                    "bot_id": bot_id,
                    "bot_name": bot_name or matched_bot_name or old_target["bot_name"],
                }

                speaker_map = json_loads(batch_row["speaker_map"], {})
                if not isinstance(speaker_map, dict):
                    speaker_map = {}
                roles_by_id: dict[str, set[str]] = {}
                roles_by_name: dict[str, set[str]] = {}

                def identity_forms(value: Any) -> set[str]:
                    text = clean_text(value, 160).casefold()
                    if not text:
                        return set()
                    forms = {text}
                    forms.update(
                        clean_text(inner, 160).casefold()
                        for inner in re.findall(r"[（(\[【]([^）)\]】]+)[）)\]】]", text)
                    )
                    forms.add(re.sub(r"[（(\[【][^）)\]】]*[）)\]】]", "", text).strip())
                    forms.update(
                        part.strip()
                        for part in re.split(r"[\s/|,，、;；:：]+", text)
                        if part.strip()
                    )
                    return {item for item in forms if item}

                for mapped_role, mapped_id, mapped_name in (
                    ("user", old_target["user_id"], old_target["user_name"]),
                    ("bot", old_target["bot_id"], old_target["bot_name"]),
                ):
                    if mapped_id:
                        roles_by_id.setdefault(mapped_id, set()).add(mapped_role)
                    for form in identity_forms(mapped_name):
                        roles_by_name.setdefault(form, set()).add(mapped_role)

                for speaker, mapping in speaker_map.items():
                    if not isinstance(mapping, dict):
                        continue
                    mapped_role = clean_text(mapping.get("role"), 20)
                    if mapped_role not in {"user", "bot"}:
                        continue
                    for mapped_id in (
                        mapping.get("source_entity_id"),
                        mapping.get("entity_id"),
                    ):
                        normalized_id = clean_text(mapped_id, 120)
                        if normalized_id:
                            roles_by_id.setdefault(normalized_id, set()).add(mapped_role)
                    for mapped_name in (speaker, mapping.get("display_name")):
                        for form in identity_forms(mapped_name):
                            roles_by_name.setdefault(form, set()).add(mapped_role)

                def binding_metadata(raw: Any) -> dict[str, Any]:
                    metadata = json_loads(raw, {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    original = metadata.get("original_import_target")
                    if not isinstance(original, dict):
                        metadata["original_import_target"] = dict(old_target)
                    metadata["current_import_target"] = dict(new_target)
                    metadata["identity_rebound_at"] = now
                    return metadata

                memory_rows = self._conn.execute(
                    "SELECT * FROM memories WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                timeline_rows = self._conn.execute(
                    "SELECT * FROM timeline WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                if not memory_rows and not timeline_rows:
                    raise ValueError("该导入批次没有可修正的记忆或历史消息")
                memory_ids = [clean_text(row["id"], 120) for row in memory_rows]

                def rebound_entity(row: sqlite3.Row, prefix: str) -> tuple[str, str, str, str]:
                    kind = clean_text(row[f"{prefix}_kind"], 40)
                    entity_id = clean_text(row[f"{prefix}_id"], 120)
                    name = clean_text(row[f"{prefix}_name"], 80)
                    role_key = f"{prefix}_role"
                    role = clean_text(row[role_key], 80) if role_key in row.keys() else ""
                    if kind == "user" or (old_target["user_id"] and entity_id == old_target["user_id"]):
                        return kind or "user", user_id, new_target["user_name"] or name, role
                    if kind == "bot" or (old_target["bot_id"] and entity_id == old_target["bot_id"]):
                        return kind or "bot", bot_id, new_target["bot_name"] or name, role
                    inferred_roles = set(roles_by_id.get(entity_id, set()))
                    row_metadata = json_loads(row["metadata"], {}) if "metadata" in row.keys() else {}
                    if not isinstance(row_metadata, dict):
                        row_metadata = {}
                    fallback_name = row_metadata.get("actor" if prefix == "subject" else "object")
                    for candidate_name in (name, fallback_name):
                        for form in identity_forms(candidate_name):
                            inferred_roles.update(roles_by_name.get(form, set()))
                    if len(inferred_roles) == 1:
                        inferred_role = next(iter(inferred_roles))
                        if inferred_role == "user":
                            return "user", user_id, new_target["user_name"] or name, role
                        return "bot", bot_id, new_target["bot_name"] or name, role
                    return kind, entity_id, name, role

                for row in memory_rows:
                    subject = rebound_entity(row, "subject")
                    object_ref = rebound_entity(row, "object")
                    metadata = binding_metadata(row["metadata"])
                    metadata["owner_bot_id"] = bot_id
                    atom = self._memory_atom_record_for_row(
                        row,
                        subject_kind=subject[0],
                        subject_id=subject[1],
                        subject_name=subject[2],
                        subject_role=subject[3],
                        object_kind=object_ref[0],
                        object_id=object_ref[1],
                        object_name=object_ref[2],
                        object_role=object_ref[3],
                        scope="private",
                        session_id=session_id,
                        platform=platform,
                        group_id="",
                        metadata=json_dumps(metadata),
                        owner_bot_id=bot_id,
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET subject_kind=?, subject_id=?, subject_name=?, subject_role=?,
                            object_kind=?, object_id=?, object_name=?, object_role=?,
                            scope='private', session_id=?, platform=?, group_id='',
                            metadata=?, owner_bot_id=?, canonical_key=?,
                            content_fingerprint=?, updated_at=?
                        WHERE id=? AND import_batch_id=?
                        """,
                        (
                            *subject,
                            *object_ref,
                            session_id,
                            platform,
                            json_dumps(metadata),
                            atom.owner_bot_id,
                            atom.canonical_key,
                            atom.content_fingerprint,
                            now,
                            row["id"],
                            batch_id,
                        ),
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed)
                    counts["memories"] += 1

                if memory_ids:
                    relationship_rows: list[Any] = []
                    for chunk in _chunk_sequence(memory_ids, SQLITE_IN_CHUNK_SIZE):
                        placeholders = ",".join("?" for _ in chunk)
                        relationship_rows.extend(
                            self._conn.execute(
                                f"SELECT * FROM relationship_edges WHERE source_memory_id IN ({placeholders})",
                                chunk,
                            ).fetchall()
                        )
                    for row in relationship_rows:
                        subject = rebound_entity(row, "subject")
                        object_ref = rebound_entity(row, "object")
                        collision = self._conn.execute(
                            """
                            SELECT id FROM relationship_edges
                            WHERE subject_kind=? AND subject_id=? AND object_kind=? AND object_id=?
                              AND relation_type=? AND scope='private' AND session_id=? AND id!=?
                            LIMIT 1
                            """,
                            (
                                subject[0], subject[1], object_ref[0], object_ref[1],
                                row["relation_type"], session_id, row["id"],
                            ),
                        ).fetchone()
                        if collision:
                            self._conn.execute("DELETE FROM relationship_edges WHERE id=?", (row["id"],))
                            counts["relationships_merged"] += 1
                            continue
                        metadata = binding_metadata(row["metadata"])
                        metadata["owner_bot_id"] = bot_id
                        metadata["participant_user_id"] = user_id
                        self._conn.execute(
                            """
                            UPDATE relationship_edges
                            SET subject_kind=?, subject_id=?, subject_name=?,
                                object_kind=?, object_id=?, object_name=?,
                                scope='private', session_id=?, group_id='', metadata=?, updated_at=?
                            WHERE id=? AND source_memory_id=?
                            """,
                            (
                                subject[0], subject[1], subject[2],
                                object_ref[0], object_ref[1], object_ref[2],
                                session_id, json_dumps(metadata), now,
                                row["id"], row["source_memory_id"],
                            ),
                        )
                        counts["relationships"] += 1

                    node_ids: set[str] = set()
                    edges_removed = 0
                    for chunk in _chunk_sequence(memory_ids, SQLITE_IN_CHUNK_SIZE):
                        placeholders = ",".join("?" for _ in chunk)
                        knowledge_rows = self._conn.execute(
                            f"""
                            SELECT id, source_node_id, target_node_id
                            FROM knowledge_edges
                            WHERE source_memory_id IN ({placeholders})
                            """,
                            chunk,
                        ).fetchall()
                        for row in knowledge_rows:
                            for node_id in (row["source_node_id"], row["target_node_id"]):
                                cleaned = clean_text(node_id, 120)
                                if cleaned:
                                    node_ids.add(cleaned)
                        edges_removed += int(
                            self._conn.execute(
                                f"DELETE FROM knowledge_edges WHERE source_memory_id IN ({placeholders})",
                                chunk,
                            ).rowcount or 0
                        )
                    counts["knowledge_edges_removed"] = edges_removed
                    if node_ids:
                        counts["knowledge_nodes_removed"] += self._delete_orphan_knowledge_nodes_sync(node_ids)

                for row in timeline_rows:
                    subject_id = clean_text(row["subject_id"], 120)
                    object_id = clean_text(row["object_id"], 120)
                    event_type = clean_text(row["event_type"], 40)
                    if event_type == "bot_response":
                        subject_id, object_id = bot_id, user_id
                    elif event_type == "user_message":
                        subject_id, object_id = user_id, bot_id
                    else:
                        if old_target["user_id"] and subject_id == old_target["user_id"]:
                            subject_id = user_id
                        elif old_target["bot_id"] and subject_id == old_target["bot_id"]:
                            subject_id = bot_id
                        if old_target["user_id"] and object_id == old_target["user_id"]:
                            object_id = user_id
                        elif old_target["bot_id"] and object_id == old_target["bot_id"]:
                            object_id = bot_id
                    metadata = binding_metadata(row["metadata"])
                    metadata["owner_bot_id"] = bot_id
                    metadata["participant_user_id"] = user_id
                    metadata["platform"] = platform
                    self._conn.execute(
                        """
                        UPDATE timeline
                        SET session_id=?, scope='private', subject_id=?, object_id=?, metadata=?
                        WHERE id=? AND import_batch_id=?
                        """,
                        (
                            session_id,
                            subject_id,
                            object_id,
                            json_dumps(metadata),
                            row["id"],
                            batch_id,
                        ),
                    )
                    counts["timeline"] += 1

                for mapping in speaker_map.values():
                    if not isinstance(mapping, dict):
                        continue
                    mapping.setdefault("source_entity_id", clean_text(mapping.get("entity_id"), 120))
                    role = clean_text(mapping.get("role"), 20)
                    if role == "user":
                        mapping["entity_id"] = user_id
                    elif role == "bot":
                        mapping["entity_id"] = bot_id

                stats = json_loads(batch_row["stats"], {})
                if not isinstance(stats, dict):
                    stats = {}
                rebind_entry = {
                    "at": now,
                    "from": old_target,
                    "to": new_target,
                    "backup_path": backup_path,
                }
                history = stats.get("identity_rebind_history")
                if not isinstance(history, list):
                    history = []
                stats["identity_rebind_history"] = [*history, rebind_entry][-12:]
                stats["identity_rebind"] = rebind_entry
                identity_links = stats.get("identity_links")
                if not isinstance(identity_links, dict):
                    identity_links = {}
                try:
                    identity_links_version = int(identity_links.get("version") or 0)
                except (TypeError, ValueError):
                    identity_links_version = 0
                identity_links.update(
                    {
                        "version": max(2, identity_links_version),
                        "target_user_id": user_id,
                        "canonical_session_id": session_id,
                    }
                )
                stats["identity_links"] = identity_links

                batch_cur = self._conn.execute(
                    """
                    UPDATE chat_import_batches
                    SET session_id=?, scope='private', platform=?, user_id=?, user_name=?,
                        bot_id=?, bot_name=?, speaker_map=?, stats=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        session_id,
                        platform,
                        user_id,
                        new_target["user_name"],
                        bot_id,
                        new_target["bot_name"],
                        json_dumps(speaker_map),
                        json_dumps(stats),
                        now,
                        batch_id,
                    ),
                )
                counts["batch"] = int(batch_cur.rowcount or 0)
            self._embedding_candidate_cache.clear()
            self._embedding_candidate_cache_revision = ""
        return counts

    async def repair_chat_import_identity_links(
        self,
        *,
        batch_id: str,
        session_id: str,
        entity_links: dict[str, dict[str, dict[str, str]]] | None = None,
    ) -> dict[str, int]:
        return await self._run_sync(
            self._repair_chat_import_identity_links_sync,
            batch_id,
            session_id,
            entity_links or {},
        )

    def _repair_chat_import_identity_links_sync(
        self,
        batch_id: str,
        session_id: str,
        entity_links: dict[str, dict[str, dict[str, str]]],
    ) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        session_id = clean_text(session_id, 200)
        if not batch_id or not session_id:
            return {"memories": 0, "entities": 0, "timeline": 0, "batch": 0}
        repaired_memories = 0
        repaired_entities = 0
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    "SELECT * FROM memories WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                for row in rows:
                    link = entity_links.get(clean_text(row["id"], 120), {})

                    def resolved(prefix: str) -> tuple[str, str, str, str]:
                        current = (
                            clean_text(row[f"{prefix}_kind"], 40),
                            clean_text(row[f"{prefix}_id"], 120),
                            clean_text(row[f"{prefix}_name"], 80),
                            clean_text(row[f"{prefix}_role"], 80),
                        )
                        candidate = link.get(prefix) if isinstance(link.get(prefix), dict) else {}
                        candidate_id = clean_text(candidate.get("id"), 120)
                        if not candidate_id:
                            return current
                        return (
                            clean_text(candidate.get("kind"), 40) or current[0],
                            candidate_id,
                            clean_text(candidate.get("name"), 80) or current[2],
                            clean_text(candidate.get("role"), 80) or current[3],
                        )

                    subject = resolved("subject")
                    object_ref = resolved("object")
                    entity_changed = (
                        subject != (
                            clean_text(row["subject_kind"], 40), clean_text(row["subject_id"], 120),
                            clean_text(row["subject_name"], 80), clean_text(row["subject_role"], 80),
                        )
                        or object_ref != (
                            clean_text(row["object_kind"], 40), clean_text(row["object_id"], 120),
                            clean_text(row["object_name"], 80), clean_text(row["object_role"], 80),
                        )
                    )
                    session_changed = clean_text(row["session_id"], 200) != session_id
                    if not entity_changed and not session_changed:
                        continue
                    atom = self._memory_atom_record_for_row(
                        row,
                        subject_kind=subject[0],
                        subject_id=subject[1],
                        subject_name=subject[2],
                        subject_role=subject[3],
                        object_kind=object_ref[0],
                        object_id=object_ref[1],
                        object_name=object_ref[2],
                        object_role=object_ref[3],
                        session_id=session_id,
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET subject_kind=?, subject_id=?, subject_name=?, subject_role=?,
                            object_kind=?, object_id=?, object_name=?, object_role=?,
                            session_id=?, canonical_key=?, content_fingerprint=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            *subject,
                            *object_ref,
                            session_id,
                            atom.canonical_key,
                            atom.content_fingerprint,
                            now,
                            row["id"],
                        ),
                    )
                    repaired_memories += 1
                    repaired_entities += int(entity_changed)
                timeline_cur = self._conn.execute(
                    "UPDATE timeline SET session_id=? WHERE import_batch_id=? AND session_id!=?",
                    (session_id, batch_id, session_id),
                )
                batch_cur = self._conn.execute(
                    "UPDATE chat_import_batches SET session_id=?, updated_at=? WHERE id=? AND session_id!=?",
                    (session_id, now, batch_id, session_id),
                )
        return {
            "memories": repaired_memories,
            "entities": repaired_entities,
            "timeline": int(timeline_cur.rowcount or 0),
            "batch": int(batch_cur.rowcount or 0),
        }

    async def neutralize_chat_import_summary_perspective(self, batch_id: str) -> dict[str, int]:
        return await self._run_sync(self._neutralize_chat_import_summary_perspective_sync, batch_id)

    def _neutralize_chat_import_summary_perspective_sync(self, batch_id: str) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        if not batch_id:
            return {"memories": 0, "embeddings_removed": 0}
        updated = 0
        embeddings_removed = 0
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE import_batch_id=? AND memory_type='conversation_summary'
                    """,
                    (batch_id,),
                ).fetchall()
                for row in rows:
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    try:
                        detail_version = int(metadata.get("detail_schema_version") or 0)
                    except (TypeError, ValueError):
                        detail_version = 0
                    if (
                        clean_text(metadata.get("summary_perspective"), 40) == "neutral_third_person"
                        and detail_version >= 1
                    ):
                        continue
                    canonical = clean_text(metadata.get("canonical_summary"), 1600)
                    current = clean_text(row["content"], 4000)
                    if not canonical or canonical == current:
                        continue
                    metadata.setdefault("legacy_perspective_summary", current)
                    metadata["summary_perspective"] = "neutral_third_person"
                    atom = self._memory_atom_record_for_row(
                        row,
                        reset_semantic_keys=True,
                        content=canonical,
                        metadata=json_dumps(metadata),
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET content=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            canonical,
                            json_dumps(metadata),
                            atom.canonical_key,
                            atom.content_fingerprint,
                            now,
                            row["id"],
                        ),
                    )
                    embeddings_removed += int(
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?",
                            (row["id"],),
                        ).rowcount or 0
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed)
                    updated += 1
        return {"memories": updated, "embeddings_removed": embeddings_removed}

    async def update_chat_import_summary_detail(
        self,
        *,
        memory_id: str,
        detailed_summary: str,
        canonical_summary: str,
        detail_schema_version: int,
    ) -> dict[str, int]:
        return await self._run_sync(
            self._update_chat_import_summary_detail_sync,
            memory_id,
            detailed_summary,
            canonical_summary,
            detail_schema_version,
        )

    def _update_chat_import_summary_detail_sync(
        self,
        memory_id: str,
        detailed_summary: str,
        canonical_summary: str,
        detail_schema_version: int,
    ) -> dict[str, int]:
        memory_id = clean_text(memory_id, 120)
        detailed_summary = clean_text(detailed_summary, 2200)
        canonical_summary = clean_text(canonical_summary, 800)
        if not memory_id or not detailed_summary:
            return {"memories": 0, "embeddings_removed": 0}
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE id=? AND source_plugin='historical_chat_import'
                      AND memory_type='conversation_summary'
                    """,
                    (memory_id,),
                ).fetchone()
                if not row:
                    return {"memories": 0, "embeddings_removed": 0}
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                current = clean_text(row["content"], 4000)
                canonical_summary = canonical_summary or clean_text(metadata.get("canonical_summary"), 800) or current
                if current != detailed_summary:
                    metadata.setdefault("legacy_brief_summary", current)
                metadata["canonical_summary"] = canonical_summary
                metadata["summary_perspective"] = "neutral_third_person"
                metadata["detail_schema_version"] = max(1, int(detail_schema_version or 1))
                atom = self._memory_atom_record_for_row(
                    row,
                    reset_semantic_keys=True,
                    content=detailed_summary,
                    metadata=json_dumps(metadata),
                )
                self._conn.execute(
                    """
                    UPDATE memories
                    SET content=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        detailed_summary,
                        json_dumps(metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        memory_id,
                    ),
                )
                removed = int(
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (memory_id,),
                    ).rowcount or 0
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
        return {"memories": 1, "embeddings_removed": removed}

    async def update_chat_import_daily_digest(
        self,
        *,
        batch_id: str,
        date: str,
        detailed_summary: str,
        segment_ids: list[str],
        source_message_ids: list[str],
        detail_schema_version: int,
    ) -> dict[str, int]:
        return await self._run_sync(
            self._update_chat_import_daily_digest_sync,
            batch_id,
            date,
            detailed_summary,
            segment_ids,
            source_message_ids,
            detail_schema_version,
        )

    def _update_chat_import_daily_digest_sync(
        self,
        batch_id: str,
        date: str,
        detailed_summary: str,
        segment_ids: list[str],
        source_message_ids: list[str],
        detail_schema_version: int,
    ) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        date = clean_text(date, 20)
        detailed_summary = clean_text(detailed_summary, 2200)
        if not batch_id or not date or not detailed_summary:
            return {"memories": 0, "embeddings_removed": 0}
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE import_batch_id=? AND memory_type='daily_digest'
                      AND json_valid(metadata) AND json_extract(metadata, '$.date')=?
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (batch_id, date),
                ).fetchone()
                if not row:
                    return {"memories": 0, "embeddings_removed": 0}
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                current = clean_text(row["content"], 4000)
                if current != detailed_summary:
                    metadata.setdefault("legacy_brief_summary", current)
                metadata["segment_ids"] = [clean_text(item, 120) for item in segment_ids if clean_text(item, 120)][:32]
                metadata["source_message_ids"] = [
                    clean_text(item, 120) for item in source_message_ids if clean_text(item, 120)
                ][:64]
                metadata["summary_perspective"] = "neutral_third_person"
                metadata["detail_schema_version"] = max(1, int(detail_schema_version or 1))
                atom = self._memory_atom_record_for_row(
                    row,
                    reset_semantic_keys=True,
                    content=detailed_summary,
                    evidence="；".join(metadata["source_message_ids"]),
                    metadata=json_dumps(metadata),
                )
                evidence = "；".join(metadata["source_message_ids"])
                self._conn.execute(
                    """
                    UPDATE memories
                    SET content=?, evidence=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        detailed_summary,
                        evidence,
                        json_dumps(metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        row["id"],
                    ),
                )
                removed = int(
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (row["id"],),
                    ).rowcount or 0
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                self._upsert_memory_fts_row(refreshed)
        return {"memories": 1, "embeddings_removed": removed}

    async def list_chat_import_memories(self, batch_id: str) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_chat_import_memories_sync,
            batch_id,
        )

    def _list_chat_import_memories_sync(self, batch_id: str) -> list[MemoryRecord]:
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE import_batch_id=? AND lifecycle!='archived'
                ORDER BY importance DESC, {_memory_time_sql()} ASC
                """,
                (clean_text(batch_id, 120),),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def list_chat_import_memories_missing_embeddings(
        self,
        batch_id: str,
        provider_id: str,
        *,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_chat_import_memories_missing_embeddings_sync,
            batch_id,
            provider_id,
            include_pending,
        )

    def _list_chat_import_memories_missing_embeddings_sync(
        self,
        batch_id: str,
        provider_id: str,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        where = "m.import_batch_id=? AND m.lifecycle!='archived'"
        if not include_pending:
            where += " AND m.review_status!='pending'"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT m.* FROM memories m
                LEFT JOIN memory_embeddings e
                  ON e.memory_id=m.id AND e.provider_id=?
                WHERE {where} AND (e.memory_id IS NULL OR e.text_hash='')
                ORDER BY m.importance DESC, {_memory_time_sql('m')} ASC
                """,
                (clean_text(provider_id, 160), clean_text(batch_id, 120)),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    def _rollback_chat_import_batch_sync(self, batch_id: str) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        deleted = {"memories": 0, "timeline": 0, "segments": 0}
        with self._lock:
            with self._transaction_sync():
                memory_rows = self._conn.execute(
                    "SELECT id FROM memories WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                memory_ids = [clean_text(row["id"], 120) for row in memory_rows if clean_text(row["id"], 120)]
                if memory_ids:
                    self._scrub_knowledge_nodes_for_memories_sync(memory_ids)
                for memory_id in memory_ids:
                    self._conn.execute("DELETE FROM review_queue WHERE memory_id=?", (memory_id,))
                    self._conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                    self._conn.execute("DELETE FROM relationship_edges WHERE source_memory_id=?", (memory_id,))
                    self._delete_memory_fts_row(memory_id)
                    deleted["memories"] += int(
                        self._conn.execute("DELETE FROM memories WHERE id=?", (memory_id,)).rowcount or 0
                    )
                timeline_rows = self._conn.execute(
                    "SELECT id FROM timeline WHERE import_batch_id=?", (batch_id,)
                ).fetchall()
                deleted["memories"] += self._delete_memories_referencing_timeline_ids_sync(
                    [row["id"] for row in timeline_rows]
                )
                deleted["timeline"] = int(
                    self._conn.execute("DELETE FROM timeline WHERE import_batch_id=?", (batch_id,)).rowcount or 0
                )
                deleted["segments"] = int(
                    self._conn.execute("DELETE FROM chat_import_segments WHERE batch_id=?", (batch_id,)).rowcount or 0
                )
                self._conn.execute(
                    """
                    UPDATE chat_import_batches
                    SET state='rolled_back', checkpoint_segment=0, completed_segments=0,
                        summary_memory_count=0, important_event_count=0,
                        relationship_observation_count=0, error='', updated_at=?
                    WHERE id=?
                    """,
                    (utc_now(), batch_id),
                )
        return deleted

    async def add_import_batch(
        self,
        *,
        source_plugin: str,
        source_path: str,
        mode: str,
        stats: dict[str, Any],
    ) -> str:
        return await self._run_sync(
            self._add_import_batch_sync, source_plugin, source_path, mode, stats
        )

    def _add_import_batch_sync(
        self, source_plugin: str, source_path: str, mode: str, stats: dict[str, Any]
    ) -> str:
        row_id = new_id("import")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO import_batches(id, source_plugin, source_path, mode, stats, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (row_id, source_plugin, source_path, mode, json_dumps(stats), utc_now()),
            )
            self._conn.commit()
        return row_id

    async def import_batch_ops(self, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """批量导入写入（portable JSONL 导入用），合并为单事务一次 commit。

        ops 为有序写入描述列表，元素形如：
          - {"kind": "memory", "record": MemoryRecord, "review_reason": str}
          - {"kind": "identity", "params": {platform, entity, aliases, profile, confidence}}
          - {"kind": "relationship", "params": {详见 _upsert_relationship_sync 关键字参数}}
          - {"kind": "timeline", "params": {event_type, session_id, scope, subject_id,
             object_id, content, metadata, occurred_at}, "summarize": bool}
          - {"kind": "acl_rule", "params": {owner_scope, owner_id, reader_scope,
             reader_id, effect, enabled, note}}
          - {"kind": "acl_policy", "params": {window_scope, window_id, read_mode,
             share_mode, capture_enabled, recall_enabled}}
        单项失败被 SAVEPOINT 隔离，不拖累整批；全部完成后一次 commit。
        返回与 ops 等长的结果列表，每项为 {"ok": bool, ...}。
        """
        return await self._run_sync(self._import_batch_ops_sync, ops)

    def _import_batch_ops_sync(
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
                        with self._transaction_sync():  # 单项 SAVEPOINT 隔离失败
                            if kind == "memory":
                                memory_id = self._insert_memory_sync(
                                    op["record"],
                                    op.get("review_reason") or "",
                                    _commit=False,
                                )
                                results.append({"ok": True, "memory_id": memory_id})
                            elif kind == "identity":
                                row_id = self._upsert_identity_row_locked(
                                    **op["params"]
                                )
                                results.append({"ok": True, "row_id": row_id})
                            elif kind == "relationship":
                                row_id = self._upsert_relationship_sync(
                                    _commit=False, **op["params"]
                                )
                                results.append({"ok": True, "row_id": row_id})
                            elif kind == "timeline":
                                event_id = self._add_timeline_event_sync(
                                    **op["params"]
                                )
                                if op.get("summarize"):
                                    self._mark_timeline_summarized_sync(
                                        [event_id], _commit=False
                                    )
                                results.append({"ok": True, "event_id": event_id})
                            elif kind == "acl_rule":
                                result = self._upsert_acl_rule_sync(
                                    _commit=False, **op["params"]
                                )
                                results.append({"ok": True, "result": result})
                            elif kind == "acl_policy":
                                result = self._upsert_acl_policy_sync(
                                    _commit=False, **op["params"]
                                )
                                results.append({"ok": True, "result": result})
                            else:
                                results.append(
                                    {"ok": False, "code": f"unknown_batch_op:{kind}"}
                                )
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 批量导入单项失败 index=%s kind=%s error=%s",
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

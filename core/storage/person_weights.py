"""Memory-person links backfill/sync and person weight computation, refresh, caching, and ghost pruning."""
from __future__ import annotations
import hashlib
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Sequence
from ..models import MemoryRecord, clean_text, json_dumps, json_loads, utc_now
from ..person_weight import BAND_LABELS, band_of, clamp_weight, compute_person_weight
from .common import (
    PERSON_WEIGHT_EVIDENCE_LIMIT,
    PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS,
    PERSON_WEIGHT_NEGATIVE_EVENTS,
    PERSON_WEIGHT_POSITIVE_EVENTS,
)


class StorePersonWeightsMixin:
    """Memory-person links backfill/sync and person weight computation, refresh, caching, and ghost pruning."""

    def _resolve_event_speakers_in_tx_sync(
        self,
        event_ids: list[str] | tuple[str, ...] | set[str],
        *,
        batch_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    ) -> tuple[dict[str, str], dict[str, list[str]]]:
        """在当前事务内批量反查事件说话人（timeline UNION message_source_tombstones）。

        返回 ``(speaker_by_event_id, event_ids_by_batch_id)``；仅统计 ``event_type='user_message'``
        的真实用户发言，自动按 400 条分块避免 SQLite 绑定参数上限。
        """
        batch_event_map: dict[str, list[str]] = {}
        needed_ids: list[str] = [
            clean_text(eid, 160) for eid in (event_ids or []) if clean_text(eid, 160)
        ]
        cleaned_batches = [
            clean_text(bid, 160) for bid in (batch_ids or []) if clean_text(bid, 160)
        ]
        if cleaned_batches and self._table_exists_sync("summary_batch_events"):
            for chunk in self._chunk_ids(list(dict.fromkeys(cleaned_batches)), 400):
                marks = ",".join("?" for _ in chunk)
                for row in self._conn.execute(
                    f"SELECT batch_id, event_id FROM summary_batch_events WHERE batch_id IN ({marks})",
                    chunk,
                ).fetchall():
                    bid = clean_text(row["batch_id"], 160)
                    eid = clean_text(row["event_id"], 160)
                    if bid and eid:
                        batch_event_map.setdefault(bid, []).append(eid)
                        needed_ids.append(eid)

        unique_ids = list(dict.fromkeys(needed_ids))
        if not unique_ids:
            return {}, batch_event_map

        speaker_by_event: dict[str, str] = {}
        has_timeline = self._table_exists_sync("timeline")
        has_tombstones = self._table_exists_sync("message_source_tombstones")
        if has_timeline:
            for chunk in self._chunk_ids(unique_ids, 400):
                marks = ",".join("?" for _ in chunk)
                for row in self._conn.execute(
                    f"SELECT id, subject_id FROM timeline "
                    f"WHERE id IN ({marks}) AND event_type='user_message'",
                    chunk,
                ).fetchall():
                    eid = clean_text(row["id"], 160)
                    sid = clean_text(row["subject_id"], 120)
                    if eid and sid:
                        speaker_by_event[eid] = sid
        if has_tombstones:
            missing_ids = [eid for eid in unique_ids if eid not in speaker_by_event]
            for chunk in self._chunk_ids(missing_ids, 400):
                marks = ",".join("?" for _ in chunk)
                for row in self._conn.execute(
                    f"SELECT source_id, subject_id FROM message_source_tombstones "
                    f"WHERE source_id IN ({marks}) AND event_type='user_message'",
                    chunk,
                ).fetchall():
                    eid = clean_text(row["source_id"], 160)
                    sid = clean_text(row["subject_id"], 120)
                    if eid and sid:
                        speaker_by_event[eid] = sid
        return speaker_by_event, batch_event_map

    def _extract_memory_person_link_specs_in_tx_sync(
        self,
        record_or_row: Any,
        *,
        rows: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        source_event_ids: list[str] | tuple[str, ...] | None = None,
        event_speakers: dict[str, str] | None = None,
        batch_events: dict[str, list[str]] | None = None,
        now: str = "",
    ) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
        """从单条 MemoryRecord 或 memories 行提取规范化人物链接。"""
        if isinstance(record_or_row, MemoryRecord):
            memory_id = clean_text(record_or_row.id, 120)
            memory_type = clean_text(record_or_row.memory_type, 80).lower()
            subject_kind = clean_text(getattr(record_or_row.subject, "kind", ""), 40).lower()
            subject_id = clean_text(getattr(record_or_row.subject, "id", ""), 120)
            bot_id = clean_text(record_or_row.owner_bot_id, 120)
            platform = clean_text(record_or_row.platform, 40)
            scope = clean_text(record_or_row.scope, 40).lower()
            group_id = clean_text(record_or_row.group_id, 120)
            occurred_at = clean_text(
                record_or_row.occurred_at or record_or_row.created_at or record_or_row.updated_at or now,
                80,
            )
            created_at = clean_text(record_or_row.created_at or now, 80)
            metadata = record_or_row.metadata if isinstance(record_or_row.metadata, dict) else {}
        else:
            raw = dict(record_or_row) if not isinstance(record_or_row, dict) else record_or_row
            memory_id = clean_text(raw.get("id"), 120)
            memory_type = clean_text(raw.get("memory_type"), 80).lower()
            subject_kind = clean_text(raw.get("subject_kind"), 40).lower()
            subject_id = clean_text(raw.get("subject_id"), 120)
            bot_id = clean_text(raw.get("owner_bot_id"), 120)
            platform = clean_text(raw.get("platform"), 40)
            scope = clean_text(raw.get("scope"), 40).lower()
            group_id = clean_text(raw.get("group_id"), 120)
            occurred_at = clean_text(
                raw.get("occurred_at") or raw.get("created_at") or raw.get("updated_at") or now,
                80,
            )
            created_at = clean_text(raw.get("created_at") or now, 80)
            raw_meta = raw.get("metadata")
            metadata = raw_meta if isinstance(raw_meta, dict) else json_loads(raw_meta, {})
            if not isinstance(metadata, dict):
                metadata = {}

        stamp = clean_text(now, 80) or utc_now()
        common = {
            "memory_id": memory_id,
            "bot_id": bot_id,
            "platform": platform,
            "scope": scope,
            "group_id": group_id,
            "occurred_at": occurred_at or stamp,
            "created_at": created_at or stamp,
            "updated_at": stamp,
        }
        if not memory_id:
            return common, []

        links: list[tuple[str, str, str]] = []
        subject_users: set[str] = set()
        if subject_kind == "user" and subject_id and subject_id not in {"self", "unknown"}:
            links.append((subject_id, "subject", ""))
            subject_users.add(subject_id)

        if scope == "group" and memory_type == "conversation_summary":
            bot_skip = set(self._MPL_SKIP_USER_IDS)
            if bot_id:
                bot_skip.add(bot_id)
            if subject_kind == "bot" and subject_id:
                bot_skip.add(subject_id)

            raw_participants: list[str] = []
            meta_parts = metadata.get("participant_user_ids")
            if isinstance(meta_parts, list):
                for item in meta_parts:
                    uid = clean_text(item, 120)
                    if uid and uid not in bot_skip and uid not in raw_participants:
                        raw_participants.append(uid)
            single_part = clean_text(metadata.get("participant_user_id"), 120)
            if single_part and single_part not in bot_skip and single_part not in raw_participants:
                raw_participants.append(single_part)

            traced_facts = metadata.get("key_facts_with_refs")
            if not isinstance(traced_facts, list):
                traced_facts = []

            speaker_map: dict[str, str] = dict(event_speakers or {})
            row_event_ids: list[str] = []
            if rows:
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if clean_text(row.get("event_type"), 40).lower() != "user_message":
                        continue
                    eid = clean_text(row.get("id"), 160)
                    sid = clean_text(row.get("subject_id"), 120)
                    if eid and sid:
                        speaker_map[eid] = sid
                        row_event_ids.append(eid)
                    elif sid and sid not in bot_skip and sid not in raw_participants:
                        raw_participants.append(sid)

            meta_source_ids = [
                clean_text(eid, 160)
                for eid in (metadata.get("source_event_ids") or [])
                if clean_text(eid, 160)
            ] if isinstance(metadata.get("source_event_ids"), list) else []
            passed_source_ids = [
                clean_text(eid, 160)
                for eid in (source_event_ids or [])
                if clean_text(eid, 160)
            ]
            combined_source_ids = list(dict.fromkeys([*meta_source_ids, *passed_source_ids, *row_event_ids]))
            batch_id = clean_text(metadata.get("summary_batch_id"), 160)
            if not combined_source_ids and batch_id and batch_events and batch_id in batch_events:
                combined_source_ids = list(batch_events[batch_id])

            needs_ref_lookup: list[str] = []
            for item in traced_facts:
                if not isinstance(item, dict):
                    continue
                sids = [
                    clean_text(s, 120)
                    for s in (item.get("subject_ids") or [])
                    if clean_text(s, 120) not in bot_skip
                ] if isinstance(item.get("subject_ids"), list) else []
                if not sids and isinstance(item.get("refs"), list):
                    for ref in item.get("refs") or []:
                        cleaned_ref = clean_text(ref, 160)
                        if cleaned_ref and cleaned_ref not in speaker_map:
                            needs_ref_lookup.append(cleaned_ref)

            needs_part_lookup: list[str] = []
            needs_batch_lookup: list[str] = []
            if not raw_participants:
                for eid in combined_source_ids:
                    if eid not in speaker_map:
                        needs_part_lookup.append(eid)
                if not combined_source_ids and batch_id and not (batch_events and batch_id in batch_events):
                    needs_batch_lookup.append(batch_id)

            if (needs_ref_lookup or needs_part_lookup or needs_batch_lookup) and event_speakers is None:
                resolved, resolved_batches = self._resolve_event_speakers_in_tx_sync(
                    [*needs_ref_lookup, *needs_part_lookup],
                    batch_ids=needs_batch_lookup,
                )
                speaker_map.update(resolved)
                if batch_id and not combined_source_ids and batch_id in resolved_batches:
                    combined_source_ids = list(resolved_batches[batch_id])

            # 1) fact_subject: 明确归属给群友的单条事实（支持 subject_ids 与唯一 refs 说话人反查）
            facts_by_user: dict[str, list[str]] = {}
            for item in traced_facts:
                if not isinstance(item, dict):
                    continue
                fact_text = clean_text(item.get("fact"), 240)
                if not fact_text:
                    continue
                sids = [
                    clean_text(s, 120)
                    for s in (item.get("subject_ids") or [])
                    if clean_text(s, 120) not in bot_skip
                ] if isinstance(item.get("subject_ids"), list) else []
                if not sids and isinstance(item.get("refs"), list):
                    ref_speakers = list(
                        dict.fromkeys(
                            speaker_map[cleaned_ref]
                            for ref in (item.get("refs") or [])
                            if (cleaned_ref := clean_text(ref, 160)) in speaker_map
                            and speaker_map[cleaned_ref] not in bot_skip
                        )
                    )
                    if len(ref_speakers) == 1:
                        sids = ref_speakers
                for uid in dict.fromkeys(sids):
                    if uid in subject_users:
                        continue
                    bucket = facts_by_user.setdefault(uid, [])
                    if fact_text not in bucket:
                        bucket.append(fact_text)

            for uid, fact_list in facts_by_user.items():
                excerpt = clean_text("；".join(fact_list[:3]), 280)
                links.append((uid, "fact_subject", excerpt))

            # 2) participant: 实际发言参与本段群聊的群友
            if not raw_participants and combined_source_ids:
                for eid in combined_source_ids:
                    sid = speaker_map.get(eid, "")
                    if sid and sid not in bot_skip and sid not in raw_participants:
                        raw_participants.append(sid)

            for uid in raw_participants[:64]:
                if uid in subject_users:
                    continue
                links.append((uid, "participant", ""))

        return common, links

    @staticmethod
    def _erased_person_link_key(memory_id: str, user_id: str) -> str:
        digest = hashlib.sha256(f"{memory_id}\0{user_id}".encode("utf-8")).hexdigest()
        return f"erased:{digest}"

    def _sync_memory_person_links_in_tx_sync(
        self,
        record_or_row: Any,
        *,
        rows: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        source_event_ids: list[str] | tuple[str, ...] | None = None,
        event_speakers: dict[str, str] | None = None,
        batch_events: dict[str, list[str]] | None = None,
        now: str = "",
        replace_existing: bool = True,
    ) -> int:
        """单一事务内同步点：将单条记忆的关联关系原子写入 memory_person_links。"""
        if not self._table_exists_sync("memory_person_links"):
            return 0
        common, specs = self._extract_memory_person_link_specs_in_tx_sync(
            record_or_row,
            rows=rows,
            source_event_ids=source_event_ids,
            event_speakers=event_speakers,
            batch_events=batch_events,
            now=now,
        )
        memory_id = common["memory_id"]
        if not memory_id:
            return 0

        bot_id = common["bot_id"]
        suppressed_users: set[str] = set()
        if specs and self._table_exists_sync("memory_person_link_suppressions"):
            for s_row in self._conn.execute(
                "SELECT user_id, bot_id FROM memory_person_link_suppressions WHERE memory_id=?",
                (memory_id,),
            ).fetchall():
                s_uid = clean_text(s_row["user_id"], 120)
                s_bot = clean_text(s_row["bot_id"], 120)
                if s_uid and (s_bot == "" or s_bot == bot_id):
                    suppressed_users.add(s_uid)

        filtered_specs = [
            (uid, role, excerpt)
            for uid, role, excerpt in specs
            if uid not in suppressed_users
            and self._erased_person_link_key(memory_id, uid) not in suppressed_users
        ]

        if replace_existing:
            self._conn.execute(
                "DELETE FROM memory_person_links WHERE memory_id=?",
                (memory_id,),
            )

        if not filtered_specs:
            return 0

        self._conn.executemany(
            """
            INSERT INTO memory_person_links (
                memory_id, user_id, bot_id, platform, scope, group_id,
                link_role, fact_excerpt, occurred_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id, user_id, link_role) DO UPDATE SET
                bot_id=excluded.bot_id,
                platform=excluded.platform,
                scope=excluded.scope,
                group_id=excluded.group_id,
                fact_excerpt=excluded.fact_excerpt,
                occurred_at=excluded.occurred_at,
                updated_at=excluded.updated_at
            """,
            [
                (
                    memory_id,
                    uid,
                    bot_id,
                    common["platform"],
                    common["scope"],
                    common["group_id"],
                    role,
                    excerpt,
                    common["occurred_at"],
                    common["created_at"],
                    common["updated_at"],
                )
                for uid, role, excerpt in filtered_specs
            ],
        )
        return len(filtered_specs)

    def _refresh_person_weights_for_memory_sync(self, memory_id: str) -> int:
        """在总结批次落库提交后，为本条记忆关联的人物执行轻量增量分量刷新（不覆写人工分量）。"""
        mid = clean_text(memory_id, 120)
        if not mid or not self._table_exists_sync("memory_person_links"):
            return 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT user_id, platform, bot_id "
                "FROM memory_person_links WHERE memory_id=?",
                (mid,),
            ).fetchall()
        keys = [
            (
                clean_text(row["user_id"], 120),
                clean_text(row["platform"], 40),
                clean_text(row["bot_id"], 120),
            )
            for row in rows
            if clean_text(row["user_id"], 120)
        ]
        if not keys:
            return 0
        refreshed = 0
        for user_id, platform, bot_id in keys:
            with self._lock:
                existing = self._conn.execute(
                    "SELECT source, correction FROM person_weights "
                    "WHERE bot_id=? AND platform=? AND user_id=?",
                    (bot_id, platform, user_id),
                ).fetchone()
            if existing is not None and (
                clean_text(existing["source"], 40).lower() == "user"
                or int(existing["correction"] or 0) != 0
            ):
                continue
            self._refresh_person_weight_sync(user_id, platform, bot_id)
            refreshed += 1
        return refreshed

    async def backfill_memory_person_links(
        self,
        *,
        force: bool = False,
        refresh_weights: bool = True,
        chunk_size: int = 500,
    ) -> dict[str, Any]:
        """0-Token 幂等历史回溯迁移：为历史记忆与群聊摘要补建 memory_person_links 并刷新自动分量。"""
        return await self._run_sync(
            self.backfill_memory_person_links_sync,
            force=bool(force),
            refresh_weights=bool(refresh_weights),
            chunk_size=int(chunk_size),
        )

    def backfill_memory_person_links_sync(
        self,
        *,
        force: bool = False,
        refresh_weights: bool = True,
        chunk_size: int = 500,
    ) -> dict[str, Any]:
        """分批 500 条让出锁的 0-Token 幂等回溯迁移（memory_person_links_backfill_v1）。

        - 综合 ``participant_user_ids``、``key_facts_with_refs[].subject_ids``、
          ``source_event_ids`` 与 ``timeline UNION message_source_tombstones`` 无损回溯。
        - 绝不调用 LLM、绝不复制 memories 行、绝不覆盖任何 ``source='user'`` 或 ``correction!=0`` 分量。
        """
        started = time.perf_counter()
        key = self.MEMORY_PERSON_LINKS_BACKFILL_KEY
        target_version = self.MEMORY_PERSON_LINKS_BACKFILL_VERSION
        safe_chunk = max(1, min(self.MEMORY_PERSON_LINKS_BACKFILL_CHUNK, int(chunk_size or 500)))

        with self._lock:
            if not self._table_exists_sync("memory_person_links"):
                return {
                    "ok": False,
                    "skipped": True,
                    "reason": "memory_person_links_table_missing",
                }
            marker_row = self._conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?",
                (key,),
            ).fetchone()
            marker = clean_text(marker_row["value"], 240) if marker_row else ""
            version, _, cursor = marker.partition("|")
            if not force and version == target_version and not cursor:
                return {
                    "ok": True,
                    "skipped": True,
                    "version": target_version,
                    "memories_scanned": 0,
                    "group_summaries_scanned": 0,
                    "group_summaries_linked": 0,
                    "links_written": 0,
                    "subject_links": 0,
                    "fact_subject_links": 0,
                    "participant_links": 0,
                    "weights_refreshed": 0,
                    "manual_weights_preserved": 0,
                    "chunks": 0,
                    "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                }
            if force or version != target_version:
                cursor = ""

        memories_scanned = 0
        group_summaries_scanned = 0
        group_summaries_linked = 0
        links_written = 0
        role_counts = {"subject": 0, "fact_subject": 0, "participant": 0}
        chunks = 0

        while True:
            with self._lock, self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT id, memory_type, subject_kind, subject_id, owner_bot_id,
                           platform, scope, group_id, occurred_at, created_at, updated_at, metadata
                    FROM memories
                    WHERE id > ?
                      AND lifecycle != 'archived'
                      AND COALESCE(validity_status, 'active') NOT IN
                          ('archived', 'deleted', 'superseded', 'quarantined')
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (cursor, safe_chunk),
                ).fetchall()
                if not rows:
                    self._conn.execute(
                        """
                        INSERT INTO schema_metadata(key, value, updated_at)
                        VALUES(?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (key, target_version, utc_now()),
                    )
                    break

                chunks += 1
                chunk_now = utc_now()
                # 为本批 500 条中的群聊摘要做一次批量说话人反查（0 N+1）
                parsed_rows: list[dict[str, Any]] = []
                batch_event_ids: list[str] = []
                batch_ids_to_resolve: list[str] = []
                for mem_row in rows:
                    item = dict(mem_row)
                    meta = json_loads(item.get("metadata"), {})
                    if not isinstance(meta, dict):
                        meta = {}
                    item["metadata"] = meta
                    parsed_rows.append(item)
                    if (
                        clean_text(item.get("scope"), 40).lower() == "group"
                        and clean_text(item.get("memory_type"), 80).lower() == "conversation_summary"
                    ):
                        has_parts = bool(
                            (isinstance(meta.get("participant_user_ids"), list) and meta.get("participant_user_ids"))
                            or clean_text(meta.get("participant_user_id"), 120)
                        )
                        if not has_parts:
                            src_ids = meta.get("source_event_ids")
                            if isinstance(src_ids, list) and src_ids:
                                batch_event_ids.extend(
                                    clean_text(eid, 160) for eid in src_ids if clean_text(eid, 160)
                                )
                            else:
                                bid = clean_text(meta.get("summary_batch_id"), 160)
                                if bid:
                                    batch_ids_to_resolve.append(bid)
                        traced = meta.get("key_facts_with_refs")
                        if isinstance(traced, list):
                            for fact_item in traced:
                                if not isinstance(fact_item, dict):
                                    continue
                                if not (
                                    isinstance(fact_item.get("subject_ids"), list)
                                    and fact_item.get("subject_ids")
                                ) and isinstance(fact_item.get("refs"), list):
                                    batch_event_ids.extend(
                                        clean_text(ref, 160)
                                        for ref in fact_item.get("refs") or []
                                        if clean_text(ref, 160)
                                    )

                event_speakers, batch_events = self._resolve_event_speakers_in_tx_sync(
                    batch_event_ids,
                    batch_ids=batch_ids_to_resolve,
                )

                for item in parsed_rows:
                    cursor = clean_text(item.get("id"), 120)
                    memories_scanned += 1
                    is_group_summary = (
                        clean_text(item.get("scope"), 40).lower() == "group"
                        and clean_text(item.get("memory_type"), 80).lower() == "conversation_summary"
                    )
                    if is_group_summary:
                        group_summaries_scanned += 1
                    common, specs = self._extract_memory_person_link_specs_in_tx_sync(
                        item,
                        event_speakers=event_speakers,
                        batch_events=batch_events,
                        now=chunk_now,
                    )
                    written = self._sync_memory_person_links_in_tx_sync(
                        item,
                        event_speakers=event_speakers,
                        batch_events=batch_events,
                        now=chunk_now,
                        replace_existing=force,
                    )
                    if written > 0:
                        links_written += written
                        if is_group_summary:
                            group_summaries_linked += 1
                        for _, role, _ in specs:
                            if role in role_counts:
                                role_counts[role] += 1

                exhausted = len(rows) < safe_chunk
                next_marker = target_version if exhausted else f"{target_version}|{cursor}"
                self._conn.execute(
                    """
                    INSERT INTO schema_metadata(key, value, updated_at)
                    VALUES(?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (key, next_marker, utc_now()),
                )
            if exhausted:
                break
            # 显式让出调度片，避免大库回溯阻塞并发读/写请求
            time.sleep(0)

        weights_refreshed = 0
        manual_preserved = 0
        with self._lock:
            manual_row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM person_weights "
                "WHERE LOWER(COALESCE(NULLIF(TRIM(source), ''), 'auto')) = 'user' "
                "   OR COALESCE(correction, 0) != 0"
            ).fetchone()
            manual_preserved = int(manual_row["n"] or 0) if manual_row else 0
        if refresh_weights and links_written > 0:
            weights_refreshed = self._refresh_person_weights_sync(4000, 0)
        if links_written > 0 or weights_refreshed > 0:
            self.invalidate_registered_caches(reason="backfill_memory_person_links")
        return {
            "ok": True,
            "skipped": False,
            "version": target_version,
            "memories_scanned": memories_scanned,
            "group_summaries_scanned": group_summaries_scanned,
            "group_summaries_linked": group_summaries_linked,
            "links_written": links_written,
            "subject_links": role_counts["subject"],
            "fact_subject_links": role_counts["fact_subject"],
            "participant_links": role_counts["participant"],
            "weights_refreshed": weights_refreshed,
            "manual_weights_preserved": manual_preserved,
            "chunks": chunks,
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    async def unlink_person_memory(
        self,
        *,
        user_id: str,
        memory_id: str,
        bot_id: str = "",
        reason: str = "user_forget",
    ) -> dict[str, Any]:
        """单人维度忘掉/解绑一条记忆：个人记忆放轻，共享群聊摘要仅解绑该人并屏蔽，绝不影响其他群友。"""
        return await self._run_recoverable_database_operation(
            self._unlink_person_memory_sync,
            user_id,
            memory_id,
            bot_id,
            reason,
        )

    def _unlink_person_memory_sync(
        self,
        user_id: str,
        memory_id: str,
        bot_id: str = "",
        reason: str = "user_forget",
    ) -> dict[str, Any]:
        uid = clean_text(user_id, 120)
        mid = clean_text(memory_id, 120)
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        reason_clean = clean_text(reason, 60) or "user_forget"
        if not uid or not mid:
            return {"ok": False, "code": "invalid_params"}
        now = utc_now()
        with self._lock, self._transaction_sync():
            row = self._conn.execute(
                "SELECT id, subject_kind, subject_id, scope, owner_bot_id, durability FROM memories WHERE id=?",
                (mid,),
            ).fetchone()
            if row is None:
                return {"ok": False, "code": "not_found"}
            is_direct_owner = (
                clean_text(row["subject_kind"], 40).lower() == "user"
                and clean_text(row["subject_id"], 120) == uid
            )
            if is_direct_owner:
                self._conn.execute(
                    "UPDATE memories SET durability='short', updated_at=? WHERE id=?",
                    (now, mid),
                )
                return {
                    "ok": True,
                    "mode": "softened",
                    "memory_id": mid,
                    "user_id": uid,
                    "unlinked_rows": 0,
                    "suppressed": False,
                }
            # 共享群聊摘要：仅删除该用户的 memory_person_links 并记录单人屏蔽，绝不改写 memories 本体。
            del_sql = "DELETE FROM memory_person_links WHERE memory_id=? AND user_id=?"
            del_params: list[Any] = [mid, uid]
            if filter_by_bot:
                del_sql += " AND bot_id=?"
                del_params.append(target_bot_id)
            cur = self._conn.execute(del_sql, del_params)
            unlinked_rows = int(cur.rowcount or 0)
            suppress_bot = target_bot_id if filter_by_bot else ""
            self._conn.execute(
                """
                INSERT INTO memory_person_link_suppressions(memory_id, user_id, bot_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(memory_id, user_id, bot_id) DO UPDATE SET
                    reason=excluded.reason,
                    created_at=excluded.created_at
                """,
                (mid, uid, suppress_bot, reason_clean, now),
            )
        self.invalidate_registered_caches(reason="unlink_person_memory")
        return {
            "ok": True,
            "mode": "unlinked",
            "memory_id": mid,
            "user_id": uid,
            "unlinked_rows": unlinked_rows,
            "suppressed": True,
        }

    async def person_weight(
        self,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        max_age_seconds: int | None = None,
    ) -> dict[str, Any]:
        """这个人现在在她心里有多重（缓存过旧就重算）。"""
        return await self._run_sync(
            self._person_weight_sync, user_id, platform, bot_id, max_age_seconds
        )

    @staticmethod
    def _canonical_weight_platform(platform: str = "") -> str:
        from ..scope_envelope import normalize_platform_family

        return normalize_platform_family(clean_text(platform, 40))

    @classmethod
    def _person_weight_platform_match_values(cls, platform: str = "") -> tuple[str, ...]:
        from ..visibility import _platform_family_sql_values

        cleaned = clean_text(platform, 40)
        if not cleaned:
            return ()
        return _platform_family_sql_values(cleaned)

    def _person_weight_family_rows_locked(
        self,
        conn: sqlite3.Connection,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        match_values = self._person_weight_platform_match_values(platform)
        if match_values:
            placeholders = ",".join("?" for _ in match_values)
            rows = conn.execute(
                f"SELECT * FROM person_weights WHERE bot_id=? AND user_id=? AND platform IN ({placeholders})",
                [bot_id, user_id, *match_values],
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM person_weights WHERE bot_id=? AND user_id=?",
                (bot_id, user_id),
            ).fetchall()
        return [dict(row) for row in rows]

    @classmethod
    def _select_best_person_weight_row(
        cls,
        rows: list[dict[str, Any]],
        *,
        canonical_platform: str = "",
        raw_platform: str = "",
    ) -> dict[str, Any] | None:
        if not rows:
            return None
        canon_cf = canonical_platform.casefold()
        raw_cf = clean_text(raw_platform, 40).casefold()

        def _row_mem_count(item: dict[str, Any]) -> int:
            comps = json_loads(item.get("components"), {})
            if isinstance(comps, dict):
                try:
                    return max(0, int(comps.get("memory_count") or 0))
                except (TypeError, ValueError):
                    return 0
            return 0

        def _manual_rank(item: dict[str, Any]) -> tuple[int, int, int, str]:
            r_plat = clean_text(item.get("platform"), 40)
            r_plat_cf = r_plat.casefold()
            r_family = cls._canonical_weight_platform(r_plat)
            same_family = 1 if (canon_cf and r_family == canon_cf) else 0
            exact_plat = 2 if (canon_cf and r_plat_cf == canon_cf) else (1 if (raw_cf and r_plat_cf == raw_cf) else 0)
            non_empty_plat = 1 if r_plat_cf else 0
            return (same_family, exact_plat, non_empty_plat, clean_text(item.get("updated_at"), 80))

        manual_rows = [item for item in rows if cls._is_manual_person_weight_row(item)]
        if manual_rows:
            return max(manual_rows, key=_manual_rank)

        def _auto_rank(item: dict[str, Any]) -> tuple[int, int, int, int, int, str]:
            r_plat = clean_text(item.get("platform"), 40)
            r_plat_cf = r_plat.casefold()
            r_family = cls._canonical_weight_platform(r_plat)
            weight = clamp_weight(item.get("weight"))
            mem_cnt = _row_mem_count(item)
            has_evidence = 1 if (mem_cnt > 0 or weight > 0) else 0
            # When caller asks for a specific platform family (e.g. telegram or qq),
            # prefer rows belonging to that concrete family over unattributed "" rows
            # so a wildcard "" row from another platform never leaks into telegram,
            # while all aliases inside the same family (aiocqhttp/onebot_qq/qq) compete equally by weight.
            same_family = 1 if (canon_cf and r_family == canon_cf) else 0
            exact_canon = 1 if (canon_cf and r_plat_cf == canon_cf) else 0
            return (has_evidence, same_family, weight, mem_cnt, exact_canon, clean_text(item.get("updated_at"), 80))

        return max(rows, key=_auto_rank)

    def _person_weight_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        max_age_seconds: int | None = None,
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        raw_platform = clean_text(platform, 40)
        canon_platform = self._canonical_weight_platform(raw_platform)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return self._empty_person_weight("")
        max_age = (
            self.PERSON_WEIGHT_CACHE_SECONDS
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        with self._lock:
            family_rows = self._person_weight_family_rows_locked(
                self._conn,
                user_id=user_id,
                platform=raw_platform,
                bot_id=bot_id,
            )
        best_existing = self._select_best_person_weight_row(
            family_rows,
            canonical_platform=canon_platform,
            raw_platform=raw_platform,
        )
        if best_existing is not None:
            if self._is_manual_person_weight_row(best_existing):
                return self._person_weight_to_dict(best_existing)
            if self._person_weight_is_fresh(best_existing, max_age):
                return self._person_weight_to_dict(best_existing)
        refreshed = self._refresh_person_weight_sync(user_id, canon_platform, bot_id)
        if (
            clamp_weight(refreshed.get("weight")) == 0
            and int(refreshed.get("correction") or 0) == 0
            and int((refreshed.get("components") or {}).get("memory_count") or 0) == 0
        ):
            if best_existing is not None and clamp_weight(best_existing.get("weight")) > 0:
                return self._person_weight_to_dict(best_existing)
            fallback = self._best_existing_person_weight_fallback_sync(
                user_id, canon_platform, bot_id
            )
            if fallback is not None:
                return fallback
        return refreshed

    def _best_existing_person_weight_fallback_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any] | None:
        """精确 (bot_id, platform, user_id) 未命中且 0 记忆时的只读回退。

        - bot_id 为空（如跨端/桥接调用携带空 bot_id 或合成平台）时，可回退读取该用户
          已有的最高记忆/最高分量行，且绝不写入 person_weights；
        - bot_id 非空时仅在同一个 bot_id 内跨平台回退，保持不同机器人之间的分量隔离。
        """
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return None
        with self._read_conn_sync() as conn:
            if bot_id:
                candidates = [
                    dict(item)
                    for item in conn.execute(
                        "SELECT * FROM person_weights "
                        "WHERE bot_id=? AND user_id=? "
                        "AND (weight > 0 OR correction != 0 OR COALESCE(NULLIF(TRIM(source), ''), 'auto') != 'auto')",
                        (bot_id, user_id),
                    ).fetchall()
                ]
            else:
                candidates = [
                    dict(item)
                    for item in conn.execute(
                        "SELECT * FROM person_weights "
                        "WHERE user_id=? "
                        "AND (weight > 0 OR correction != 0 OR COALESCE(NULLIF(TRIM(source), ''), 'auto') != 'auto')",
                        (user_id,),
                    ).fetchall()
                ]
            if not candidates:
                return None
            by_bot_plat: dict[tuple[str, str], int] = {}
            by_bot: dict[str, int] = {}
            for mem_row in conn.execute(
                """
                SELECT COALESCE(owner_bot_id, '') AS bot_id,
                       COALESCE(platform, '') AS platform,
                       COUNT(*) AS memory_count
                FROM memories
                WHERE subject_kind='user' AND subject_id=?
                  AND lifecycle!='archived'
                  AND COALESCE(validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                GROUP BY COALESCE(owner_bot_id, ''), COALESCE(platform, '')
                """,
                (user_id,),
            ).fetchall():
                m_bot = clean_text(mem_row["bot_id"], 120)
                m_plat = clean_text(mem_row["platform"], 40)
                m_cnt = int(mem_row["memory_count"] or 0)
                by_bot_plat[(m_bot, m_plat)] = m_cnt
                by_bot[m_bot] = by_bot.get(m_bot, 0) + m_cnt

        def _rank(item: dict[str, Any]) -> tuple[int, int, int, int, str]:
            r_bot = clean_text(item.get("bot_id"), 120)
            r_plat = clean_text(item.get("platform"), 40)
            comps = json_loads(item.get("components"), {})
            comp_cnt = int(comps.get("memory_count") or 0) if isinstance(comps, dict) else 0
            live_cnt = by_bot_plat.get((r_bot, r_plat), 0) if r_plat else by_bot.get(r_bot, 0)
            mem_cnt = max(live_cnt, comp_cnt)
            return (
                1 if mem_cnt > 0 else 0,
                clamp_weight(item.get("weight")),
                mem_cnt,
                1 if r_bot else 0,
                clean_text(item.get("updated_at"), 80),
            )

        best = max(candidates, key=_rank)
        return self._person_weight_to_dict(best)

    async def person_weight_map(
        self, *, user_ids: list[str], platform: str = "", bot_id: str = ""
    ) -> dict[str, float]:
        """批量取分量（召回打分用；只读已有行，缺的按 0 算，不触发重算）。"""
        return await self._run_sync(
            self._person_weight_map_sync, list(user_ids or []), platform, bot_id
        )

    async def all_person_weights_map(
        self, *, platform: str = "", bot_id: str = ""
    ) -> dict[str, float]:
        """Return all stored person weights for ``(platform, bot_id)`` so retrieval can fetch concurrently."""
        return await self._run_sync(self._all_person_weights_map_sync, platform, bot_id)

    def _all_person_weights_map_sync(
        self, platform: str = "", bot_id: str = ""
    ) -> dict[str, float]:
        from ..visibility import _platform_family, _platform_family_sql_values

        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        caller_family = _platform_family(platform)
        bot_values = ("", bot_id) if bot_id else ("",)
        bot_placeholders = ",".join("?" for _ in bot_values)
        params: list[Any] = list(bot_values)
        where_parts = [f"bot_id IN ({bot_placeholders})"]
        if platform:
            platform_values = _platform_family_sql_values(platform)
            plat_placeholders = ",".join("?" for _ in platform_values)
            where_parts.append(f"platform IN ({plat_placeholders})")
            params.extend(platform_values)
        sql = (
            "SELECT user_id, bot_id, platform, weight, source, correction "
            "FROM person_weights "
            f"WHERE {' AND '.join(where_parts)}"
        )
        with self._read_conn_sync() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: dict[str, float] = {}
        best_rank: dict[str, tuple[int, int, int, float]] = {}
        platform_cf = platform.casefold()
        for row in rows:
            row_bot = clean_text(row["bot_id"], 120)
            if row_bot not in {"", bot_id}:
                continue
            row_platform = clean_text(row["platform"], 40)
            row_family = _platform_family(row_platform)
            if platform:
                if row_platform.casefold() == platform_cf:
                    plat_spec = 2
                elif caller_family and row_family == caller_family:
                    plat_spec = 1
                elif row_platform == "" or row_family == "":
                    plat_spec = 0
                else:
                    continue
            else:
                plat_spec = 2 if (row_platform == "" or row_family == "") else 1
            bot_spec = 2 if (bot_id and row_bot == bot_id) else (1 if row_bot == "" else 0)
            is_manual = 1 if self._is_manual_person_weight_row(dict(row)) else 0
            weight_val = float(row["weight"] or 0.0)
            same_family = 1 if (caller_family and row_family == caller_family) else 0
            rank = (bot_spec, is_manual, same_family, weight_val)
            user_id = str(row["user_id"])
            prev = best_rank.get(user_id)
            if prev is not None and prev >= rank:
                continue
            best_rank[user_id] = rank
            result[user_id] = weight_val
        return result

    def _person_weight_map_sync(
        self, user_ids: list[str], platform: str = "", bot_id: str = ""
    ) -> dict[str, float]:
        from ..visibility import _platform_family

        ids = [
            key
            for key in dict.fromkeys(
                clean_text(value, 120) for value in user_ids if clean_text(value, 120)
            )
        ][:400]
        if not ids:
            return {}
        platform = clean_text(platform, 40)
        caller_family = _platform_family(platform)
        platform_cf = platform.casefold()
        bot_id = clean_text(bot_id, 120)
        placeholders = ",".join("?" for _ in ids)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT user_id, bot_id, platform, weight, source, correction
                FROM person_weights
                WHERE user_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
        result: dict[str, float] = {}
        best_rank: dict[str, tuple[int, int, int, float]] = {}
        for row in rows:
            row_plat = clean_text(row["platform"], 40)
            row_family = _platform_family(row_plat)
            if platform:
                if row_plat.casefold() == platform_cf:
                    plat_spec = 2
                elif caller_family and row_family == caller_family:
                    plat_spec = 1
                elif row_plat == "" or row_family == "":
                    plat_spec = 0
                else:
                    continue
            else:
                plat_spec = 2 if (row_plat == "" or row_family == "") else 1
            user_id = str(row["user_id"])
            row_bot = clean_text(row["bot_id"], 120)
            if row_bot not in {"", bot_id}:
                continue
            bot_spec = 2 if (bot_id and row_bot == bot_id) else (1 if row_bot == "" else 0)
            is_manual = 1 if self._is_manual_person_weight_row(dict(row)) else 0
            weight = float(row["weight"] or 0.0)
            same_family = 1 if (caller_family and row_family == caller_family) else 0
            rank = (bot_spec, is_manual, same_family, weight)
            prev = best_rank.get(user_id)
            if prev is not None and prev >= rank:
                continue
            best_rank[user_id] = rank
            result[user_id] = weight
        return result

    async def person_weights_batch(
        self, subjects: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], float]:
        """批量读取多个 (bot_id, platform, user_id) 的权重，缺失项单次聚合估算，消除 N+1 查表。"""
        return await self._run_recoverable_database_operation(
            self._person_weights_batch_sync, list(subjects or [])
        )

    def _person_weights_batch_sync(
        self, subjects: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], float]:
        normalized_subjects: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for raw_bot, raw_plat, raw_uid in subjects or []:
            uid = clean_text(raw_uid, 120)
            if not uid:
                continue
            key = (clean_text(raw_bot, 120), clean_text(raw_plat, 40), uid)
            if key not in seen:
                seen.add(key)
                normalized_subjects.append(key)
        if not normalized_subjects:
            return {}
        unique_user_ids = list(dict.fromkeys(uid for _, _, uid in normalized_subjects))
        cached_rows: list[Any] = []
        with self._read_conn_sync() as conn:
            for offset in range(0, len(unique_user_ids), 400):
                chunk = unique_user_ids[offset : offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                cached_rows.extend(
                    conn.execute(
                        f"""
                        SELECT bot_id, platform, user_id, weight, source, correction
                        FROM person_weights
                        WHERE user_id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                )
            from ..visibility import _platform_family

            rows_by_uid: dict[str, list[tuple[str, str, float, int]]] = {}
            for row in cached_rows:
                uid = str(row["user_id"])
                rows_by_uid.setdefault(uid, []).append(
                    (
                        clean_text(row["bot_id"], 120),
                        clean_text(row["platform"], 40),
                        float(row["weight"] or 0.0),
                        1 if self._is_manual_person_weight_row(dict(row)) else 0,
                    )
                )
            result: dict[tuple[str, str, str], float] = {}
            missing_subjects: list[tuple[str, str, str]] = []
            for key in normalized_subjects:
                bot_id, platform, uid = key
                caller_family = _platform_family(platform)
                platform_cf = platform.casefold()
                best_weight: float | None = None
                best_rank: tuple[int, int, int, float] | None = None
                for row_bot, row_plat, weight, is_manual in rows_by_uid.get(uid, ()):
                    row_family = _platform_family(row_plat)
                    if platform:
                        if row_plat.casefold() == platform_cf:
                            plat_spec = 2
                        elif caller_family and row_family == caller_family:
                            plat_spec = 1
                        elif row_plat == "" or row_family == "":
                            plat_spec = 0
                        else:
                            continue
                    else:
                        plat_spec = 2 if (row_plat == "" or row_family == "") else 1
                    if row_bot not in {"", bot_id}:
                        continue
                    bot_spec = 2 if (bot_id and row_bot == bot_id) else (1 if row_bot == "" else 0)
                    same_family = 1 if (caller_family and row_family == caller_family) else 0
                    rank = (bot_spec, is_manual, same_family, weight)
                    if best_rank is None or rank > best_rank:
                        best_rank = rank
                        best_weight = weight
                if best_weight is not None:
                    result[key] = best_weight
                else:
                    missing_subjects.append(key)
            if missing_subjects:
                missing_uids = list(dict.fromkeys(uid for _, _, uid in missing_subjects))
                agg_rows: list[Any] = []
                for offset in range(0, len(missing_uids), 400):
                    chunk = missing_uids[offset : offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    agg_rows.extend(
                        conn.execute(
                            f"""
                            SELECT owner_bot_id, platform, subject_id,
                                   COUNT(*) AS total,
                                   SUM(CASE WHEN durability='pinned' THEN 1 ELSE 0 END) AS imprint,
                                   SUM(CASE WHEN durability='durable' THEN 1 ELSE 0 END) AS important,
                                   COUNT(DISTINCT substr(COALESCE(NULLIF(occurred_at, ''),
                                                                  NULLIF(created_at, ''), updated_at), 1, 10)) AS active_days,
                                   MIN(COALESCE(NULLIF(occurred_at, ''),
                                                NULLIF(created_at, ''), updated_at)) AS first_at,
                                   MAX(COALESCE(NULLIF(occurred_at, ''),
                                                NULLIF(created_at, ''), updated_at)) AS last_at
                            FROM memories
                            WHERE subject_kind='user'
                              AND subject_id IN ({placeholders})
                              AND lifecycle!='archived'
                              AND COALESCE(validity_status, 'active') NOT IN
                                  ('archived', 'deleted', 'superseded', 'quarantined')
                            GROUP BY owner_bot_id, platform, subject_id
                            """,
                            chunk,
                        ).fetchall()
                    )
                stats_by_uid: dict[str, list[dict[str, Any]]] = {}
                for row in agg_rows:
                    item = dict(row)
                    stats_by_uid.setdefault(str(item.get("subject_id") or ""), []).append(item)
                for key in missing_subjects:
                    bot_id, platform, uid = key
                    total = 0
                    imprint = 0
                    important = 0
                    active_days = 0
                    first_at = ""
                    last_at = ""
                    for item in stats_by_uid.get(uid, ()):
                        item_bot = clean_text(item.get("owner_bot_id"), 120)
                        item_plat = clean_text(item.get("platform"), 40)
                        if platform and item_plat not in {"", platform}:
                            continue
                        if bot_id and item_bot not in {"", "self", bot_id}:
                            continue
                        total += int(item.get("total") or 0)
                        imprint += int(item.get("imprint") or 0)
                        important += int(item.get("important") or 0)
                        active_days += int(item.get("active_days") or 0)
                        cand_first = clean_text(item.get("first_at"), 80)
                        cand_last = clean_text(item.get("last_at"), 80)
                        if cand_first and (not first_at or cand_first < first_at):
                            first_at = cand_first
                        if cand_last and (not last_at or cand_last > last_at):
                            last_at = cand_last
                    if total > 0:
                        computed = compute_person_weight(
                            memory_count=total,
                            imprint_count=imprint,
                            important_count=important,
                            active_days=active_days,
                            days_since_first=self._days_since(first_at),
                            days_since_last=self._days_since(last_at),
                        )
                        result[key] = float(
                            self._person_weight_total(computed.get("weight", 0.0), 0, total)
                        )
                    else:
                        result[key] = 0.0
        return result

    @staticmethod
    def _empty_person_weight(user_id: str) -> dict[str, Any]:
        return {
            "user_id": user_id,
            "weight": 0,
            "base": 0.0,
            "correction": 0,
            "band": "stranger",
            "band_label": BAND_LABELS["stranger"],
            "source": "auto",
            "confidence": 1.0,
            "components": {},
            "updated_at": "",
        }

    @staticmethod
    def _person_weight_is_fresh(row: dict[str, Any], max_age_seconds: int) -> bool:
        try:
            max_age = int(max_age_seconds)
        except (TypeError, ValueError):
            max_age = 0
        if max_age <= 0:
            return False
        text = clean_text(row.get("updated_at"), 80)
        if not text:
            return False
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return False
        age = (datetime.now(timezone.utc) - moment.astimezone(timezone.utc)).total_seconds()
        return age <= max_age

    @staticmethod
    def _person_weight_to_dict(row: dict[str, Any]) -> dict[str, Any]:
        components = json_loads(row.get("components"), {})
        if not isinstance(components, dict):
            components = {}
        band = clean_text(row.get("band"), 40) or band_of(row.get("weight"))
        return {
            "user_id": clean_text(row.get("user_id"), 120),
            "weight": clamp_weight(row.get("weight")),
            "base": round(float(row.get("base") or 0.0), 2),
            "correction": int(row.get("correction") or 0),
            "band": band,
            "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
            "source": clean_text(row.get("source"), 40) or "auto",
            "confidence": float(row.get("confidence") or 1.0),
            "components": components,
            "updated_at": clean_text(row.get("updated_at"), 80),
        }

    @staticmethod
    def _is_manual_person_weight_row(row: dict[str, Any] | None) -> bool:
        if not row:
            return False
        source = clean_text(row.get("source"), 40).lower()
        try:
            correction = int(row.get("correction") or 0)
        except (TypeError, ValueError):
            correction = 0
        return source == "user" or correction != 0

    def _refresh_person_weight_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any]:
        """照记忆证据重算一遍。只写这一行，不碰记忆本身，绝不覆盖人工分量。"""
        result, _ = self._refresh_person_weight_with_status_sync(
            user_id, platform, bot_id
        )
        return result

    def _refresh_person_weight_with_status_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> tuple[dict[str, Any], bool]:
        user_id = clean_text(user_id, 120)
        raw_platform = clean_text(platform, 40)
        platform = self._canonical_weight_platform(raw_platform)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return self._empty_person_weight(""), False
        with self._lock:
            pre_family = self._person_weight_family_rows_locked(
                self._conn,
                user_id=user_id,
                platform=raw_platform or platform,
                bot_id=bot_id,
            )
        pre_manual = self._select_best_person_weight_row(
            [row for row in pre_family if self._is_manual_person_weight_row(row)],
            canonical_platform=platform,
            raw_platform=raw_platform,
        )
        if pre_manual is not None:
            return self._person_weight_to_dict(pre_manual), False
        stats = self._person_weight_stats_sync(user_id, platform, bot_id)
        computed = compute_person_weight(**stats)
        now = utc_now()
        with self._lock:
            family_now = self._person_weight_family_rows_locked(
                self._conn,
                user_id=user_id,
                platform=raw_platform or platform,
                bot_id=bot_id,
            )
            manual_now = self._select_best_person_weight_row(
                [row for row in family_now if self._is_manual_person_weight_row(row)],
                canonical_platform=platform,
                raw_platform=raw_platform,
            )
            if manual_now is not None:
                return self._person_weight_to_dict(manual_now), False
            existing = next(
                (row for row in family_now if clean_text(row.get("platform"), 40) == platform),
                None,
            )
            if existing is not None:
                existing_dict = dict(existing)
                if (
                    int(stats.get("memory_count") or 0) == 0
                    and clamp_weight(existing_dict.get("weight")) > 0
                ):
                    return self._person_weight_to_dict(existing_dict), False
                created_at = clean_text(existing_dict.get("created_at"), 80)
            else:
                created_at = ""
            best_legacy_auto = self._select_best_person_weight_row(
                family_now,
                canonical_platform=platform,
                raw_platform=raw_platform,
            )
            if (
                existing is None
                and best_legacy_auto is not None
                and int(stats.get("memory_count") or 0) == 0
                and clamp_weight(best_legacy_auto.get("weight")) > 0
            ):
                return self._person_weight_to_dict(best_legacy_auto), False
            correction = 0
            weight = self._person_weight_total(
                computed["weight"], correction, stats["memory_count"]
            )
            band = band_of(weight)
            if (
                existing is None
                and int(stats.get("memory_count") or 0) == 0
                and weight == 0
                and correction == 0
            ):
                return {
                    "user_id": user_id,
                    "weight": 0,
                    "base": float(computed["weight"]),
                    "correction": 0,
                    "band": band,
                    "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
                    "source": "auto",
                    "confidence": float(computed.get("confidence", 1.0) or 1.0),
                    "components": computed.get("components", {}),
                    "updated_at": now,
                }, False
            self._conn.execute(
                """
                INSERT INTO person_weights (bot_id, platform, user_id, weight, base, correction,
                                            band, source, confidence, components, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, platform, user_id) DO UPDATE SET
                    weight=excluded.weight,
                    base=excluded.base,
                    correction=excluded.correction,
                    band=excluded.band,
                    source=excluded.source,
                    confidence=excluded.confidence,
                    components=excluded.components,
                    updated_at=excluded.updated_at
                """,
                (
                    bot_id,
                    platform,
                    user_id,
                    weight,
                    float(computed["weight"]),
                    correction,
                    band,
                    "auto",
                    float(computed.get("confidence", 1.0) or 1.0),
                    json_dumps(computed.get("components", {})),
                    created_at or now,
                    now,
                ),
            )
            self._conn.commit()
        return {
            "user_id": user_id,
            "weight": weight,
            "base": float(computed["weight"]),
            "correction": correction,
            "band": band,
            "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
            "source": "auto",
            "confidence": float(computed.get("confidence", 1.0) or 1.0),
            "components": computed.get("components", {}),
            "updated_at": now,
        }, True

    @staticmethod
    def _person_weight_total(base: Any, correction: Any, memory_count: Any) -> int:
        total = clamp_weight(float(base or 0) + float(correction or 0))
        try:
            has_memory = int(memory_count or 0) > 0
        except (TypeError, ValueError):
            has_memory = False
        return max(1, total) if has_memory else total

    def _person_weight_evidence_sync(
        self,
        where: str,
        params: list[Any],
        user_id: str,
    ) -> dict[str, Any]:
        """H2：把「这个人对她要紧吗」换成真实证据，而不是关键词计数。

        通过 ``memory_person_links`` 复合索引 ``idx_mpl_user_bot_occ`` 采样最近记忆证据：
          - ``subject`` 权重 1.0、``fact_subject`` 权重 0.45、``participant`` 权重 0.20；
          - 纯私聊/直属记忆用户口径与旧版 100% 一致；
          - 叠加 ``emotion_events`` 真实正负情绪事件。
        """
        positive = 0.0
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT m.content, m.importance, m.confidence, m.durability, m.memory_type,
                       mpl.occurred_at, m.created_at, m.metadata, mpl.link_role
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE {where}
                ORDER BY mpl.occurred_at DESC
                LIMIT ?
                """,
                [*params, PERSON_WEIGHT_EVIDENCE_LIMIT],
            ).fetchall()
            events: list[Any] = []
            if self._table_exists_sync("emotion_events"):
                events = self._conn.execute(
                    """
                    SELECT event_type, origin_kind, intensity, confidence, valence_hint,
                           occurred_at, created_at
                    FROM emotion_events
                    WHERE (json_valid(actor_ref) AND json_extract(actor_ref, '$.id') = ?)
                       OR (json_valid(target_ref) AND json_extract(target_ref, '$.id') = ?)
                    ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                    LIMIT ?
                    """,
                    (user_id, user_id, PERSON_WEIGHT_EVIDENCE_LIMIT),
                ).fetchall()
        for raw_row in rows:
            row = dict(raw_row)
            days = self._days_since(row.get("occurred_at") or row.get("created_at"))
            # 90 天减半，但留 0.05 的底：旧记忆会变淡，不会凭空消失。
            recency = 0.05 if days is None else max(0.05, min(1.0, 0.5 ** (days / 90.0)))
            durability = clean_text(row.get("durability"), 20) or "normal"
            if durability == "pinned":
                durable = 1.0
            elif durability == "durable":
                durable = 0.8
            else:
                durable = 0.45
            metadata = json_loads(row.get("metadata"), {})
            if not isinstance(metadata, dict):
                metadata = {}
            try:
                emotional = float(metadata.get("emotional_weight") or 0.0)
            except (TypeError, ValueError):
                emotional = 0.0
            emotional = max(0.0, min(1.0, emotional))
            try:
                importance = float(row.get("importance") or 0.0)
            except (TypeError, ValueError):
                importance = 0.0
            importance = max(0.0, min(1.0, importance))
            role = clean_text(row.get("link_role"), 24) or "subject"
            role_factor = self._MPL_ROLE_WEIGHTS.get(role, 0.20)
            strength = max(importance, emotional * 0.8)
            positive += role_factor * recency * durable * (0.4 + 0.6 * strength)
        positive_events = 0.0
        negative_events = 0.0
        positive_count = 0
        negative_count = 0
        for raw_event in events:
            event = dict(raw_event)
            days = self._days_since(event.get("occurred_at") or event.get("created_at"))
            if days is not None and days > PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS:
                continue
            recency = 0.05 if days is None else max(0.05, min(1.0, 0.5 ** (days / 120.0)))
            try:
                raw_intensity = abs(float(event.get("intensity") or 0.0))
            except (TypeError, ValueError):
                raw_intensity = 0.0
            # emotion_events.intensity 契约范围是 0..100（部分旧/测试写入为 0..1），统一归一到 0..1。
            norm_intensity = raw_intensity / 100.0 if raw_intensity > 1.0 else raw_intensity
            norm_intensity = max(0.0, min(1.0, norm_intensity))
            try:
                valence = float(event.get("valence_hint") or 0.0)
            except (TypeError, ValueError):
                valence = 0.0
            weight = recency * (0.4 + 0.6 * norm_intensity)
            event_type = clean_text(event.get("event_type"), 48).lower()
            origin_kind = clean_text(event.get("origin_kind"), 48).lower()
            # 被动记忆召回产生的伤痕/负向波动不代表当下冲突，不能反过来压低人物分量。
            if origin_kind == "memory_recall" and (
                event_type == "scar_touched"
                or event_type in PERSON_WEIGHT_NEGATIVE_EVENTS
                or valence <= -0.2
            ):
                continue
            if event_type in PERSON_WEIGHT_NEGATIVE_EVENTS or (
                valence <= -0.2 and event_type != "scar_touched"
            ):
                negative_events += weight
                negative_count += 1
            elif event_type in PERSON_WEIGHT_POSITIVE_EVENTS or valence >= 0.2:
                positive_events += weight
                positive_count += 1
        total_positive = positive + positive_events
        # 饱和归一：证据再多也不会超过 1，避免刷记忆条数就能刷满分量。
        positive_ratio = total_positive / (total_positive + 3.0) if total_positive > 0 else 0.0
        negative_ratio = negative_events / (negative_events + 2.0) if negative_events > 0 else 0.0
        # 负面最多压掉 85%：吵过会轻很多，但不会归零（留下过记忆就不会消失）。
        score = max(0.0, min(1.0, positive_ratio * (1.0 - 0.85 * negative_ratio)))
        return {
            "score": round(score, 4),
            "positive_weight": round(total_positive, 4),
            "negative_weight": round(negative_events, 4),
            "positive_events": positive_count,
            "negative_events": negative_count,
            "sampled_memories": len(rows),
        }

    def _person_weight_stats_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any]:
        where = (
            "mpl.user_id=? "
            f"AND {self._MPL_HIGHEST_ROLE_EXISTS_SQL} "
            "AND m.lifecycle!='archived' "
            "AND COALESCE(m.validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'quarantined')"
        )
        params: list[Any] = [user_id]
        match_platforms = self._person_weight_platform_match_values(platform)
        if match_platforms:
            plat_placeholders = ",".join("?" for _ in match_platforms)
            where += f" AND mpl.platform IN ({plat_placeholders})"
            params.extend(match_platforms)
        cleaned_bot = clean_text(bot_id, 120)
        if cleaned_bot:
            where += " AND mpl.bot_id IN (?, '')"
            params.append(cleaned_bot)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN mpl.link_role='subject' THEN 1 ELSE 0 END) AS subject_count,
                       SUM(CASE WHEN mpl.link_role='fact_subject' THEN 1 ELSE 0 END) AS fact_subject_count,
                       SUM(CASE WHEN mpl.link_role='participant' THEN 1 ELSE 0 END) AS participant_count,
                       SUM(CASE WHEN mpl.link_role='subject' AND m.durability='pinned' THEN 1 ELSE 0 END) AS imprint,
                       SUM(CASE WHEN mpl.link_role='subject' AND m.durability='durable' THEN 1 ELSE 0 END) AS important,
                       COUNT(DISTINCT substr(mpl.occurred_at, 1, 10)) AS active_days,
                       MIN(mpl.occurred_at) AS first_at,
                       MAX(mpl.occurred_at) AS last_at,
                       SUM(CASE WHEN mpl.link_role='subject' AND m.memory_type='relationship_claim' THEN 1 ELSE 0 END) AS rel_claims
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE {where}
                """,
                params,
            ).fetchone()
            assertion_rows = self._conn.execute(
                f"""
                SELECT m.metadata
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE {where}
                  AND mpl.link_role='subject'
                  AND m.memory_type='assertion'
                """,
                params,
            ).fetchall()
        data = dict(row) if row else {}
        commitments = int(data.get("rel_claims") or 0)
        for a_row in assertion_rows:
            meta = json_loads(a_row["metadata"], {})
            if not isinstance(meta, dict):
                continue
            state = clean_text(meta.get("profile_state"), 40).lower()
            dim = clean_text(meta.get("profile_dimension"), 40).lower()
            pol = clean_text(meta.get("profile_polarity"), 40).lower() or "positive"
            if state in ("active", "") and dim in ("commitment", "relation") and pol != "negative":
                commitments += 1
        subject_count = int(data.get("subject_count") or 0)
        fact_subject_count = int(data.get("fact_subject_count") or 0)
        participant_count = int(data.get("participant_count") or 0)
        raw_total = int(data.get("total") or 0)
        if fact_subject_count == 0 and participant_count == 0:
            effective_memory_count = subject_count
        else:
            weighted_total = (
                subject_count * self._MPL_ROLE_WEIGHTS["subject"]
                + fact_subject_count * self._MPL_ROLE_WEIGHTS["fact_subject"]
                + min(
                    self._MPL_PARTICIPANT_EFFECTIVE_CAP,
                    participant_count * self._MPL_ROLE_WEIGHTS["participant"],
                )
            )
            effective_memory_count = max(1, int(round(weighted_total))) if raw_total > 0 else 0
        # H2：冲突与亲密都来自真实证据（记忆 + 情绪事件），不再用 content LIKE 猜。
        evidence = self._person_weight_evidence_sync(where, params, user_id)
        return {
            "memory_count": effective_memory_count,
            "imprint_count": int(data.get("imprint") or 0),
            "important_count": int(data.get("important") or 0),
            "active_days": int(data.get("active_days") or 0),
            "days_since_first": self._days_since(data.get("first_at")),
            "days_since_last": self._days_since(data.get("last_at")),
            "conflict_count": int(evidence.get("negative_events") or 0),
            "commitment_count": commitments,
            "evidence": evidence,
        }

    @staticmethod
    def _days_since(value: Any) -> float | None:
        text = clean_text(value, 80)
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None
        seconds = (datetime.now(timezone.utc) - moment.astimezone(timezone.utc)).total_seconds()
        return max(0.0, seconds / 86400.0)

    async def set_person_weight(
        self,
        *,
        user_id: str,
        weight: int | None = None,
        correction: int | None = None,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any]:
        """她自己改口：用户说「我们没那么熟」时，把分量往下挪。"""
        return await self._run_sync(
            self._set_person_weight_sync, user_id, weight, correction, platform, bot_id
        )

    def _set_person_weight_sync(
        self,
        user_id: str,
        weight: int | None,
        correction: int | None,
        platform: str,
        bot_id: str,
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        platform = self._canonical_weight_platform(platform)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return self._empty_person_weight("")
        with self._lock:
            known_keys = {
                (
                    clean_text(row["bot_id"], 120),
                    self._canonical_weight_platform(row["platform"]),
                )
                for row in self._conn.execute(
                    "SELECT bot_id, platform FROM person_weights WHERE user_id=?",
                    (user_id,),
                ).fetchall()
            }
        clicked_key = (bot_id, platform)
        if clicked_key in known_keys or not known_keys:
            current = self._refresh_person_weight_sync(user_id, platform, bot_id)
        else:
            # 什么都没指定就点开了这个人（合并卡打开的详情不带 bot/平台）：
            # 不为空 key 凭空加一行，按现有各行直接改。
            current = {"correction": 0, "components": {}}
        base = float(current.get("base") or 0.0)
        value = int(current.get("correction") or 0)
        target: int | None = None
        if weight is not None:
            target = clamp_weight(weight)
            value = target - int(round(base))
        elif correction is not None:
            value = int(correction)
        value = max(-100, min(100, int(round(value))))
        now = utc_now()
        # 分量是对「这个人」说的，不是对某一行说的：同一个人因为 bot / 平台不同
        # 会在 person_weights 里占好几行，而合并后的卡取各行里最大的那个分量。
        # 只写一行的话，用户把卡调低会被另一行顶回去，看起来像没生效，
        # 所以这里把同一个人的所有行写成同一个目标。
        with self._lock:
            rows = [
                dict(row)
                for row in self._conn.execute(
                    "SELECT bot_id, platform, base FROM person_weights WHERE user_id=?",
                    (user_id,),
                ).fetchall()
            ]
            if not rows and ((target is not None and target > 0) or value != 0):
                rows = [{"bot_id": bot_id, "platform": platform, "base": base}]
            applied: list[tuple[str, str, int, str]] = []
            for row in rows:
                row_bot = clean_text(row.get("bot_id"), 120)
                row_platform = clean_text(row.get("platform"), 40)
                row_base = float(row.get("base") or 0.0)
                row_correction = (
                    target - int(round(row_base)) if target is not None else value
                )
                row_correction = max(-100, min(100, int(round(row_correction))))
                row_weight = self._person_weight_total(
                    row_base, row_correction, 1 if row_base > 0 else 0
                )
                row_band = band_of(row_weight)
                applied.append((row_bot, row_platform, row_weight, row_band))
                self._conn.execute(
                    """
                    INSERT INTO person_weights (bot_id, platform, user_id, weight, base, correction,
                                                band, source, confidence, components, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?, ?)
                    ON CONFLICT(bot_id, platform, user_id) DO UPDATE SET
                        weight=excluded.weight,
                        correction=excluded.correction,
                        band=excluded.band,
                        source=excluded.source,
                        updated_at=excluded.updated_at
                    """,
                    (
                        row_bot,
                        row_platform,
                        user_id,
                        row_weight,
                        row_base,
                        row_correction,
                        row_band,
                        "user" if row_correction else "auto",
                        json_dumps(current.get("components", {})),
                        now,
                        now,
                    ),
                )
            self._conn.commit()
        # 点开的那一行可能不存在（合并卡的详情不带 bot/平台），这时按这个人
        # 最高的那一行回报，和面板上看到的分量一致。
        matched = [
            item for item in applied if item[0] == bot_id and item[1] == platform
        ]
        if matched:
            chosen = matched[0]
        elif applied:
            chosen = max(applied, key=lambda item: item[2])
        else:
            chosen = (bot_id, platform, 0, band_of(0))
        result = dict(current)
        result.update(
            {
                "weight": chosen[2],
                "correction": value,
                "band": chosen[3],
                "band_label": BAND_LABELS.get(chosen[3], BAND_LABELS["stranger"]),
                "source": "user" if value else "auto",
                "updated_at": now,
            }
        )
        return result

    async def refresh_person_weights_for_keys(
        self,
        keys: Sequence[tuple[str, str, str]],
        *,
        max_age_seconds: int | None = 0,
    ) -> int:
        """按指定 (bot_id, platform, user_id) 键集合增量刷新人物分量，绝不覆盖人工分量。"""
        return await self._run_sync(
            self._refresh_person_weights_for_keys_sync,
            list(keys or ()),
            max_age_seconds,
        )

    def _refresh_person_weights_for_keys_sync(
        self,
        keys: list[tuple[str, str, str]],
        max_age_seconds: int | None = 0,
    ) -> int:
        normalized_keys: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for item in keys or ():
            if not isinstance(item, (tuple, list)) or len(item) != 3:
                continue
            bot_id = clean_text(item[0], 120)
            platform = self._canonical_weight_platform(item[1])
            user_id = clean_text(item[2], 120)
            if not user_id or user_id.casefold() == "self":
                continue
            key = (bot_id, platform, user_id)
            if key not in seen:
                seen.add(key)
                normalized_keys.append(key)
        if not normalized_keys:
            return 0
        effective_max_age = (
            self.PERSON_WEIGHT_CACHE_SECONDS
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        refreshed = 0
        for bot_id, platform, user_id in normalized_keys:
            with self._lock:
                existing = self._conn.execute(
                    "SELECT source, correction, updated_at FROM person_weights"
                    " WHERE bot_id=? AND platform=? AND user_id=?",
                    (bot_id, platform, user_id),
                ).fetchone()
            if existing is not None:
                existing_dict = dict(existing)
                if self._is_manual_person_weight_row(existing_dict):
                    continue
                if effective_max_age > 0 and self._person_weight_is_fresh(
                    existing_dict, effective_max_age
                ):
                    continue
            _, written = self._refresh_person_weight_with_status_sync(
                user_id, platform, bot_id
            )
            if written:
                refreshed += 1
        return refreshed

    async def refresh_person_weights(
        self,
        *,
        limit: int = 200,
        max_age_seconds: int | None = None,
    ) -> int:
        """补齐缺失的活跃用户并刷新过期分量（维护任务用，绝不覆盖人工分量）。"""
        return await self._run_sync(
            self._refresh_person_weights_sync, limit, max_age_seconds
        )

    def _refresh_person_weights_sync(self, limit: int, max_age_seconds: int | None) -> int:
        capped_limit = max(1, int(limit))
        effective_max_age = (
            self.PERSON_WEIGHT_CACHE_SECONDS
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        with self._lock:
            existing_rows = self._conn.execute(
                "SELECT bot_id, platform, user_id, source, correction, updated_at "
                "FROM person_weights"
            ).fetchall()
        existing_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in existing_rows:
            row_dict = dict(item)
            key = (
                clean_text(row_dict.get("bot_id"), 120),
                self._canonical_weight_platform(row_dict.get("platform")),
                clean_text(row_dict.get("user_id"), 120),
            )
            if not key[2]:
                continue
            prev = existing_map.get(key)
            if prev is None or (
                self._is_manual_person_weight_row(row_dict)
                and not self._is_manual_person_weight_row(prev)
            ):
                existing_map[key] = row_dict

        subject_rows = self._person_weight_subject_rows_sync(limit=None)
        missing_keys: list[tuple[str, str, str]] = []
        stale_entries: list[tuple[str, tuple[str, str, str]]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for row in subject_rows:
            user_id = clean_text(row.get("user_id"), 120)
            if not user_id or user_id.casefold() == "self":
                continue
            platform = clean_text(row.get("platform"), 40)
            bot_id = clean_text(row.get("bot_id"), 120)
            key = (bot_id, platform, user_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            existing_row = existing_map.get(key)
            if existing_row is None:
                missing_keys.append(key)
                continue
            if self._is_manual_person_weight_row(existing_row):
                continue
            if effective_max_age > 0 and self._person_weight_is_fresh(
                existing_row, effective_max_age
            ):
                continue
            stale_entries.append(
                (clean_text(existing_row.get("updated_at"), 80), key)
            )

        stale_entries.sort(key=lambda item: item[0])
        targets = (missing_keys + [key for _, key in stale_entries])[:capped_limit]

        refreshed = 0
        for bot_id, platform, user_id in targets:
            _, written = self._refresh_person_weight_with_status_sync(
                user_id, platform, bot_id
            )
            if written:
                refreshed += 1
        self._prune_ghost_person_weights_sync(bot_ids=None, dry_run=False)
        return refreshed

    @staticmethod
    def _is_auto_zero_person_weight_row(row: dict[str, Any]) -> bool:
        return (
            clamp_weight(row.get("weight")) == 0
            and int(row.get("correction") or 0) == 0
            and (clean_text(row.get("source"), 20) or "auto") == "auto"
        )

    def _ghost_person_weight_rows_sync(
        self,
        conn: sqlite3.Connection,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """识别没有任何有效记忆、0 分量、0 修正且 source='auto' 的幽灵人物分量行。

        绝不触碰任何 memory_count > 0、weight > 0、correction != 0 或 source != 'auto' 的行。
        """
        candidates = [
            row
            for row in rows
            if self._is_auto_zero_person_weight_row(row)
            and clean_text(row.get("user_id"), 120)
        ]
        if not candidates:
            return []
        user_ids = sorted(
            {clean_text(row.get("user_id"), 120) for row in candidates}
        )
        by_bot_plat: dict[tuple[str, str, str], int] = {}
        by_bot: dict[tuple[str, str], int] = {}
        for chunk in self._chunk_ids(user_ids):
            placeholders = ",".join("?" for _ in chunk)
            for mem_row in conn.execute(
                f"""
                SELECT mpl.user_id,
                       mpl.bot_id,
                       mpl.platform,
                       COUNT(DISTINCT mpl.memory_id) AS memory_count
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE mpl.user_id IN ({placeholders})
                  AND m.lifecycle!='archived'
                  AND COALESCE(m.validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                GROUP BY mpl.user_id, mpl.bot_id, mpl.platform
                """,
                chunk,
            ).fetchall():
                m_uid = clean_text(mem_row["user_id"], 120)
                m_bot = clean_text(mem_row["bot_id"], 120)
                m_plat = clean_text(mem_row["platform"], 40)
                m_cnt = int(mem_row["memory_count"] or 0)
                by_bot_plat[(m_bot, m_plat, m_uid)] = m_cnt
                by_bot[(m_bot, m_uid)] = by_bot.get((m_bot, m_uid), 0) + m_cnt

        ghosts: list[dict[str, Any]] = []
        for row in candidates:
            r_bot = clean_text(row.get("bot_id"), 120)
            r_plat = clean_text(row.get("platform"), 40)
            r_uid = clean_text(row.get("user_id"), 120)
            mem_cnt = (
                by_bot_plat.get((r_bot, r_plat, r_uid), 0)
                if r_plat
                else by_bot.get((r_bot, r_uid), 0)
            )
            if mem_cnt == 0:
                ghosts.append(row)
        return ghosts

    async def prune_ghost_person_weights(
        self,
        *,
        bot_ids: list[str] | tuple[str, ...] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """幂等清理 0 记忆、0 分量、0 修正且 source='auto' 的幽灵人物分量行。"""
        runner = getattr(self, "_run_sync", None) or self._run_recoverable_database_operation
        return await runner(
            self._prune_ghost_person_weights_sync,
            tuple(bot_ids) if bot_ids is not None else None,
            bool(dry_run),
        )

    def _prune_ghost_person_weights_sync(
        self,
        bot_ids: tuple[str, ...] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        sql = (
            "SELECT bot_id, platform, user_id, weight, correction, source "
            "FROM person_weights "
            "WHERE weight <= 0 AND correction = 0 "
            "AND COALESCE(NULLIF(TRIM(source), ''), 'auto') = 'auto'"
        )
        params: list[Any] = []
        if bot_ids is not None:
            normalized_bots: list[str] = []
            for raw in bot_ids:
                cleaned = clean_text(raw, 120)
                if cleaned == self.EMPTY_BOT_ID_SENTINEL:
                    cleaned = ""
                if cleaned not in normalized_bots:
                    normalized_bots.append(cleaned)
            if not normalized_bots:
                return {
                    "ok": True,
                    "dry_run": bool(dry_run),
                    "pruned_ghost_rows": 0,
                    "affected_people": 0,
                }
            placeholders = ",".join("?" for _ in normalized_bots)
            sql += f" AND bot_id IN ({placeholders})"
            params.extend(normalized_bots)

        with self._lock, self._transaction_sync():
            candidates = [
                dict(row) for row in self._conn.execute(sql, params).fetchall()
            ]
            ghosts = self._ghost_person_weight_rows_sync(self._conn, candidates)
            affected_people = len(
                {
                    clean_text(row.get("user_id"), 120)
                    for row in ghosts
                    if clean_text(row.get("user_id"), 120)
                }
            )
            if dry_run or not ghosts:
                return {
                    "ok": True,
                    "dry_run": bool(dry_run),
                    "pruned_ghost_rows": len(ghosts),
                    "affected_people": affected_people,
                }
            deleted = 0
            for row in ghosts:
                cur = self._conn.execute(
                    "DELETE FROM person_weights "
                    "WHERE bot_id=? AND platform=? AND user_id=? "
                    "AND weight <= 0 AND correction = 0 "
                    "AND COALESCE(NULLIF(TRIM(source), ''), 'auto') = 'auto'",
                    (
                        clean_text(row.get("bot_id"), 120),
                        clean_text(row.get("platform"), 40),
                        clean_text(row.get("user_id"), 120),
                    ),
                )
                deleted += int(cur.rowcount or 0)
        if deleted > 0:
            self.invalidate_registered_caches(reason="prune_ghost_person_weights")
        return {
            "ok": True,
            "dry_run": False,
            "pruned_ghost_rows": deleted,
            "affected_people": affected_people,
        }

    def _seed_person_weights_if_empty_sync(self, limit: int = 500) -> int:
        """分量表还是空的旧库：按已有记忆与关联先把人算一遍（只做一次）。"""
        with self._lock:
            existing = self._conn.execute(
                "SELECT COUNT(*) AS total FROM person_weights"
            ).fetchone()
            if int((dict(existing) if existing else {}).get("total") or 0) > 0:
                return 0
            rows = self._conn.execute(
                "SELECT COUNT(*) AS total FROM memory_person_links"
            ).fetchone()
            if int((dict(rows) if rows else {}).get("total") or 0) <= 0:
                return 0
        return self._refresh_person_weights_sync(max(1, int(limit)), 0)

    def _person_weight_subject_rows_sync(self, limit: int | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT mpl.user_id, mpl.platform, mpl.bot_id,
                   MAX(mpl.occurred_at) AS last_at
            FROM memory_person_links mpl
            JOIN memories m ON m.id = mpl.memory_id
            WHERE mpl.user_id != '' AND m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
            GROUP BY mpl.user_id, mpl.platform, mpl.bot_id
            ORDER BY last_at DESC
        """
        params: tuple[Any, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (max(1, int(limit)),)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        by_user_bot: dict[tuple[str, str], dict[str, str]] = {}
        for row in rows:
            uid = clean_text(row["user_id"], 120)
            bid = clean_text(row["bot_id"], 120)
            if not uid:
                continue
            canon_plat = self._canonical_weight_platform(row["platform"])
            last_at = clean_text(row["last_at"], 80)
            plats = by_user_bot.setdefault((uid, bid), {})
            if canon_plat not in plats or last_at > plats[canon_plat]:
                plats[canon_plat] = last_at
        coalesced: list[dict[str, Any]] = []
        for (uid, bid), plats in by_user_bot.items():
            non_empty = [p for p in plats if p]
            if "" in plats and len(non_empty) == 1:
                only_plat = non_empty[0]
                if plats[""] > plats[only_plat]:
                    plats[only_plat] = plats[""]
                plats.pop("", None)
            for plat, last_at in plats.items():
                coalesced.append(
                    {
                        "user_id": uid,
                        "platform": plat,
                        "bot_id": bid,
                        "last_at": last_at,
                    }
                )
        coalesced.sort(key=lambda item: item["last_at"], reverse=True)
        if limit is not None:
            coalesced = coalesced[: max(1, int(limit))]
        return coalesced

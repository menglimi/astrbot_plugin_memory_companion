"""FTS5 index management/queries, retrieval candidate bundles, core/schedule/window/target-person recall, and light record caching."""
from __future__ import annotations
import re
import sqlite3
import threading
import time
from dataclasses import replace
from typing import Any
from ..astrbot_compat import logger
from ..memory_atom import row_value
from ..models import (
    MemoryRecord,
    clean_text,
    is_memory_placeholder,
    json_dumps,
    json_loads,
    memory_embedding_text_hash,
    normalize_explicit_person_binding,
    utc_now,
)
from .common import (
    _FTS_REBUILD_REGISTRY,
    _RECORD_LIGHT_CACHE_MAX_ENTRIES,
    _RecordLightCacheEntry,
    _memory_time_sql,
    _row_scalar_fields_match,
    _text_fingerprint,
)


class StoreRetrievalMixin:
    """FTS5 index management/queries, retrieval candidate bundles, core/schedule/window/target-person recall, and light record caching."""

    def _create_memory_fts_table_sync(self) -> None:
        """Create rowid-keyed contentless FTS5 table (fallback to regular rowid FTS5 on SQLite < 3.43)."""
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts
                USING fts5(search_text, content='', contentless_delete=1, tokenize='unicode61')
                """
            )
        except sqlite3.OperationalError as exc:
            if "contentless_delete" not in str(exc).lower():
                raise
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts
                USING fts5(search_text, tokenize='unicode61')
                """
            )

    def _reconcile_fts_needs_rebuild_sync(self) -> None:
        """Force rebuild all registered FTS5 tables if a previous VACUUM recorded ``fts_needs_rebuild=1``."""
        try:
            row = self._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='fts_needs_rebuild'"
            ).fetchone()
        except sqlite3.Error:
            return
        if row is None or clean_text(row["value"], 16) != "1":
            return
        all_ok = True
        for spec in _FTS_REBUILD_REGISTRY:
            if not getattr(self, spec.enabled_attr, False):
                continue
            if spec.requires_rowid_flag and not getattr(self, spec.requires_rowid_flag, False):
                continue
            try:
                getattr(self, spec.rebuild_method)()
            except sqlite3.Error as exc:
                all_ok = False
                logger.error(
                    "[MemoryCompanion] 启动补建 FTS5 表 %s 失败: %s",
                    spec.fts_table,
                    exc,
                )
        if all_ok:
            try:
                self._conn.execute("DELETE FROM schema_metadata WHERE key='fts_needs_rebuild'")
            except sqlite3.Error:
                pass

    def _ensure_memory_fts_sync(self) -> None:
        try:
            existing = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
            ).fetchone()
            marker = self._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='memory_fts_schema_version'"
            ).fetchone()
            existing_sql = str(existing["sql"] or "").lower() if existing is not None else ""
            migrated = False
            if (
                existing is None
                or "memory_id" in existing_sql
                or marker is None
                or clean_text(marker["value"], 64) != self.MEMORY_FTS_SCHEMA_VERSION
            ):
                if existing is not None:
                    self._conn.execute("DROP TABLE IF EXISTS memory_fts")
                self._create_memory_fts_table_sync()
                migrated = True
            self._fts_enabled = True
            self._fts_uses_rowid = True
            # Archived rows and placeholder rows are intentionally excluded from memory_fts.
            memory_count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM memories WHERE {self._fts_indexable_memory_sql()}"
                ).fetchone()[0]
                or 0
            )
            fts_count = int(self._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0] or 0)
            if migrated or memory_count != fts_count:
                self._rebuild_memory_fts_sync()
            if migrated:
                self._conn.execute(
                    """INSERT INTO schema_metadata(key,value,updated_at)
                       VALUES('memory_fts_schema_version',?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (self.MEMORY_FTS_SCHEMA_VERSION, utc_now()),
                )
        except sqlite3.Error:
            self._fts_enabled = False

    def _knowledge_cjk_fts_is_misaligned_sync(self) -> bool:
        row = self._conn.execute(
            """
            SELECT 1
            FROM knowledge_label_cjk_fts c
            LEFT JOIN knowledge_nodes n ON n.rowid = c.rowid
            WHERE n.id IS NULL OR n.id != c.node_id
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    def _rebuild_knowledge_cjk_fts_sync(self) -> None:
        self._conn.execute("DELETE FROM knowledge_label_cjk_fts")
        self._conn.execute(
            """
            INSERT INTO knowledge_label_cjk_fts(rowid, node_id, search_text)
            WITH RECURSIVE chars(rid, nid, pos, s, n, seg, bigrams) AS (
                SELECT rowid, id, 1, lower(coalesce(label, '')), min(length(coalesce(label, '')), 160), '', ''
                FROM knowledge_nodes
                UNION ALL
                SELECT
                    rid,
                    nid,
                    pos + 1,
                    s,
                    n,
                    seg || CASE
                        WHEN unicode(substr(s, pos, 1)) BETWEEN 19968 AND 40959
                        THEN ' ' || substr(s, pos, 1) || ' '
                        ELSE substr(s, pos, 1)
                    END,
                    bigrams || CASE
                        WHEN pos < n
                         AND unicode(substr(s, pos, 1)) BETWEEN 19968 AND 40959
                         AND unicode(substr(s, pos + 1, 1)) BETWEEN 19968 AND 40959
                        THEN ' ' || substr(s, pos, 2)
                        ELSE ''
                    END
                FROM chars
                WHERE pos <= n
            )
            SELECT rid, nid, trim(seg || bigrams)
            FROM chars
            WHERE pos = n + 1
            """
        )

    def _ensure_knowledge_trgm_sync(self) -> None:
        """Maintain the trigram index over knowledge node labels."""
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_label_trgm
                USING fts5(label, node_id UNINDEXED, tokenize='trigram')
                """
            )
            self._conn.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_trgm_ai
                AFTER INSERT ON knowledge_nodes
                BEGIN
                    INSERT INTO knowledge_label_trgm(rowid, node_id, label)
                    VALUES(new.rowid, new.id, new.label);
                END;
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_trgm_ad
                AFTER DELETE ON knowledge_nodes
                BEGIN
                    DELETE FROM knowledge_label_trgm WHERE rowid=old.rowid;
                END;
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_trgm_au
                AFTER UPDATE OF label ON knowledge_nodes
                BEGIN
                    DELETE FROM knowledge_label_trgm WHERE rowid=old.rowid;
                    INSERT INTO knowledge_label_trgm(rowid, node_id, label)
                    VALUES(new.rowid, new.id, new.label);
                END;
                """
            )
            self._knowledge_trgm_enabled = True
            if self._knowledge_trgm_is_misaligned_sync():
                self._rebuild_knowledge_label_trgm_sync()
        except sqlite3.Error:
            self._knowledge_trgm_enabled = False

    def _knowledge_trgm_is_misaligned_sync(self) -> bool:
        """Return True if any ``knowledge_label_trgm`` rowid no longer matches ``knowledge_nodes``."""
        if not self._knowledge_trgm_enabled:
            return False
        try:
            node_count = int(
                self._conn.execute("SELECT COUNT(*) FROM knowledge_nodes").fetchone()[0] or 0
            )
            trgm_count = int(
                self._conn.execute("SELECT COUNT(*) FROM knowledge_label_trgm").fetchone()[0] or 0
            )
            if node_count != trgm_count:
                return True
            if trgm_count == 0:
                return False
            bad = self._conn.execute(
                """
                SELECT 1
                FROM knowledge_label_trgm t
                LEFT JOIN knowledge_nodes n ON n.rowid = t.rowid
                WHERE n.id IS NULL OR n.id != t.node_id
                LIMIT 1
                """
            ).fetchone()
            return bad is not None
        except sqlite3.Error:
            return False

    def _rebuild_knowledge_label_trgm_sync(self) -> int:
        """Rebuild ``knowledge_label_trgm`` with exact ``knowledge_nodes.rowid`` bindings."""
        if not self._knowledge_trgm_enabled:
            return 0
        self._conn.execute("DELETE FROM knowledge_label_trgm")
        cur = self._conn.execute(
            """
            INSERT INTO knowledge_label_trgm(rowid, node_id, label)
            SELECT rowid, id, label FROM knowledge_nodes
            """
        )
        return int(cur.rowcount or 0)

    def _rebuild_timeline_source_fts_sync(self) -> int:
        """Rebuild external-content ``timeline_source_fts`` after timeline rowid compaction."""
        if not self._source_fts_enabled:
            return 0
        self._conn.execute(
            "INSERT INTO timeline_source_fts(timeline_source_fts) VALUES('rebuild')"
        )
        return int(self._conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0] or 0)

    def _ensure_knowledge_cjk_fts_sync(self) -> None:
        """Maintain a unicode61 index over CJK unigrams and bigrams in node labels."""
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_label_cjk_fts
                USING fts5(node_id UNINDEXED, search_text, tokenize='unicode61 remove_diacritics 2')
                """
            )
            self._conn.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_cjk_ai
                AFTER INSERT ON knowledge_nodes
                BEGIN
                    INSERT INTO knowledge_label_cjk_fts(rowid, node_id, search_text)
                    WITH RECURSIVE chars(pos, s, n, seg, bigrams) AS (
                        SELECT 1, lower(coalesce(new.label, '')), min(length(coalesce(new.label, '')), 160), '', ''
                        UNION ALL
                        SELECT
                            pos + 1,
                            s,
                            n,
                            seg || CASE
                                WHEN unicode(substr(s, pos, 1)) BETWEEN 19968 AND 40959
                                THEN ' ' || substr(s, pos, 1) || ' '
                                ELSE substr(s, pos, 1)
                            END,
                            bigrams || CASE
                                WHEN pos < n
                                 AND unicode(substr(s, pos, 1)) BETWEEN 19968 AND 40959
                                 AND unicode(substr(s, pos + 1, 1)) BETWEEN 19968 AND 40959
                                THEN ' ' || substr(s, pos, 2)
                                ELSE ''
                            END
                        FROM chars
                        WHERE pos <= n
                    )
                    SELECT new.rowid, new.id, trim(seg || bigrams)
                    FROM chars
                    WHERE pos = n + 1;
                END;
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_cjk_ad
                AFTER DELETE ON knowledge_nodes
                BEGIN
                    DELETE FROM knowledge_label_cjk_fts WHERE rowid=old.rowid;
                END;
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_cjk_au
                AFTER UPDATE OF label ON knowledge_nodes
                BEGIN
                    DELETE FROM knowledge_label_cjk_fts WHERE rowid=old.rowid;
                    INSERT INTO knowledge_label_cjk_fts(rowid, node_id, search_text)
                    WITH RECURSIVE chars(pos, s, n, seg, bigrams) AS (
                        SELECT 1, lower(coalesce(new.label, '')), min(length(coalesce(new.label, '')), 160), '', ''
                        UNION ALL
                        SELECT
                            pos + 1,
                            s,
                            n,
                            seg || CASE
                                WHEN unicode(substr(s, pos, 1)) BETWEEN 19968 AND 40959
                                THEN ' ' || substr(s, pos, 1) || ' '
                                ELSE substr(s, pos, 1)
                            END,
                            bigrams || CASE
                                WHEN pos < n
                                 AND unicode(substr(s, pos, 1)) BETWEEN 19968 AND 40959
                                 AND unicode(substr(s, pos + 1, 1)) BETWEEN 19968 AND 40959
                                THEN ' ' || substr(s, pos, 2)
                                ELSE ''
                            END
                        FROM chars
                        WHERE pos <= n
                    )
                    SELECT new.rowid, new.id, trim(seg || bigrams)
                    FROM chars
                    WHERE pos = n + 1;
                END;
                """
            )
            node_count = int(self._conn.execute("SELECT COUNT(*) FROM knowledge_nodes").fetchone()[0] or 0)
            cjk_count = int(self._conn.execute("SELECT COUNT(*) FROM knowledge_label_cjk_fts").fetchone()[0] or 0)
            if node_count != cjk_count or (
                cjk_count > 0 and self._knowledge_cjk_fts_is_misaligned_sync()
            ):
                self._rebuild_knowledge_cjk_fts_sync()
            self._knowledge_cjk_fts_enabled = True
        except sqlite3.Error:
            self._knowledge_cjk_fts_enabled = False

    def _rebuild_memory_fts_sync(self) -> int:
        if not self._fts_enabled:
            return 0
        self._conn.execute("DELETE FROM memory_fts")
        cursor = self._conn.execute(
            f"SELECT rowid AS _fts_rowid, * FROM memories WHERE {self._fts_indexable_memory_sql()}"
        )
        count = 0
        while True:
            rows = cursor.fetchmany(500)
            if not rows:
                break
            batch: list[tuple[int, str]] = []
            for row in rows:
                search_text = self._memory_fts_text(row)
                # Always write an FTS row (empty string for empty/symbol-only/placeholder
                # records) so COUNT(*) stays equal to indexable memories and never loops
                # full-table rebuilds on cold startup.
                batch.append((int(row["_fts_rowid"]), search_text))
            if batch:
                self._conn.executemany(
                    "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                    batch,
                )
                count += len(batch)
        return count

    async def rebuild_memory_indexes(self) -> dict[str, Any]:
        """Ensure local lexical indexes exist after an external database import."""
        return await self._run_sync(self._rebuild_memory_indexes_sync)

    def _rebuild_memory_indexes_sync(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_memory_fts_sync()
            rebuilt = self._rebuild_memory_fts_sync() if self._fts_enabled else 0
            self._conn.commit()
            return {"fts_enabled": self._fts_enabled, "fts_rebuilt": rebuilt}

    def _memory_rowid_sync(self, memory_id: str) -> int | None:
        row = self._conn.execute(
            "SELECT rowid FROM memories WHERE id=?",
            (memory_id,),
        ).fetchone()
        if row is None:
            return None
        return int(row[0])

    def _upsert_memory_fts_row(self, row: sqlite3.Row | None) -> None:
        if not self._fts_enabled or row is None:
            return
        memory_id = clean_text(row["id"], 120)
        if not memory_id:
            return
        rowid: int | None = None
        for key in ("_fts_rowid", "rowid"):
            val = row_value(row, key, None)
            if isinstance(val, int) and val > 0:
                rowid = val
                break
        if rowid is None:
            rowid = self._memory_rowid_sync(memory_id)
        if rowid is None:
            return
        # Do not index archived rows or storage-only Bot Personal archive references.
        # Keep the exclusion predicate aligned with _fts_indexable_memory_sql() so
        # COUNT(*) never drifts on empty-text or symbol-only rows.
        source_plugin = str(row_value(row, "source_plugin", "") or "")
        raw_content_lower = str(row_value(row, "content", "") or "").lower()
        is_archive_ref_row = bool(
            row_value(row, "is_archive_ref", 0)
            or (raw_content_lower.startswith("bot personal archive reference [") and raw_content_lower.endswith("]"))
        )
        if (
            row_value(row, "lifecycle", "") == "archived"
            or source_plugin == "bot_personal_bridge"
            or is_archive_ref_row
        ):
            self._conn.execute("DELETE FROM memory_fts WHERE rowid=?", (rowid,))
            return
        search_text = self._memory_fts_text(row)
        self._conn.execute("DELETE FROM memory_fts WHERE rowid=?", (rowid,))
        self._conn.execute(
            "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
            (rowid, search_text),
        )

    def _delete_memory_fts_row(self, memory_id: str, *, rowid: int | None = None) -> None:
        if not self._fts_enabled:
            return
        target_rowid = rowid
        if target_rowid is None:
            memory_id = clean_text(memory_id, 120)
            if not memory_id:
                return
            target_rowid = self._memory_rowid_sync(memory_id)
        if target_rowid is not None:
            self._conn.execute("DELETE FROM memory_fts WHERE rowid=?", (int(target_rowid),))

    def _memory_fts_text(self, row: sqlite3.Row) -> str:
        if is_memory_placeholder(MemoryRecord.from_row_light(row)):
            return ""
        metadata = json_loads(row["metadata"], {})
        if not isinstance(metadata, dict):
            metadata = {}
        tags = json_loads(row["tags"], [])
        if not isinstance(tags, list):
            tags = []
        metadata_parts: list[str] = []
        for key in (
            "canonical_summary",
            "persona_summary",
            "memory_reason",
            "title",
            "topic",
            "fact_key",
        ):
            value = metadata.get(key)
            if isinstance(value, dict):
                value = json_dumps(value)
            if value:
                metadata_parts.append(clean_text(value, 800))
        for key in ("key_facts", "routine_check_notes", "topics", "participants", "aliases", "query_anchors"):
            value = metadata.get(key)
            if isinstance(value, list):
                metadata_parts.extend(clean_text(item, 160) for item in value if clean_text(item, 160))
        parts = [
            row["memory_type"],
            row["subject_id"],
            row["subject_name"],
            row["object_id"],
            row["object_name"],
            row["session_id"],
            row["group_id"],
            row["content"],
            row["evidence"],
            " ".join(clean_text(tag, 80) for tag in tags if clean_text(tag, 80)),
            " ".join(metadata_parts),
        ]
        text = clean_text(" ".join(part for part in parts if part), 12000)
        ascii_tokens, bigrams, unigrams = self._dual_track_cjk_tokens(text)
        index_parts: list[str] = []
        if ascii_tokens:
            index_parts.append(" ".join(ascii_tokens))
        if bigrams:
            index_parts.append(" ".join(bigrams))
        if unigrams:
            index_parts.append(" ".join(unigrams))
        if text:
            index_parts.append(text)
        return clean_text(" ".join(index_parts), 24000)

    @staticmethod
    def _dual_track_cjk_tokens(
        text: str,
        *,
        max_bigrams: int = 2048,
        max_unigrams: int = 1024,
        max_ascii: int = 1024,
    ) -> tuple[list[str], list[str], list[str]]:
        """Segment mixed CJK+ASCII text into isolated ASCII tokens, deduplicated CJK bigrams, and CJK unigrams."""
        lowered = clean_text(text, 24000).lower()
        if not lowered:
            return [], [], []
        segments = re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", lowered)
        ascii_tokens: list[str] = []
        ascii_seen: set[str] = set()
        bigrams: list[str] = []
        bigram_seen: set[str] = set()
        unigrams: list[str] = []
        unigram_seen: set[str] = set()
        for seg in segments:
            first_ord = ord(seg[0])
            if 0x4E00 <= first_ord <= 0x9FFF:
                if len(bigrams) < max_bigrams and len(seg) >= 2:
                    for index in range(0, len(seg) - 1):
                        gram = seg[index : index + 2]
                        if gram not in bigram_seen:
                            bigram_seen.add(gram)
                            bigrams.append(gram)
                            if len(bigrams) >= max_bigrams:
                                break
                if len(unigrams) < max_unigrams:
                    for ch in seg:
                        if ch not in unigram_seen:
                            unigram_seen.add(ch)
                            unigrams.append(ch)
                            if len(unigrams) >= max_unigrams:
                                break
            else:
                if len(ascii_tokens) < max_ascii and seg not in ascii_seen:
                    ascii_seen.add(seg)
                    ascii_tokens.append(seg)
        return ascii_tokens, bigrams, unigrams

    @staticmethod
    def _cjk_bigrams(text: str, *, max_bigrams: int = 2048) -> list[str]:
        _ascii, bigrams, _unigrams = StoreRetrievalMixin._dual_track_cjk_tokens(
            text, max_bigrams=max_bigrams
        )
        return bigrams

    async def list_candidate_memories(self, limit: int = 500, include_pending: bool = False) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(self._list_candidate_memories_sync, limit, include_pending)

    def _list_candidate_memories_sync(self, limit: int, include_pending: bool) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._materialized_candidate_rows(conn, limit, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    def _materialized_candidate_rows(
        self,
        conn: sqlite3.Connection,
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        # Bot Personal archive references (including legacy rows identified by
        # their display text) are served by a dedicated bridge and are not
        # ordinary memory documents.
        where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        # 已经作废的记忆不该再进候选池：superseded / expired / quarantined / deleted
        # 要么已经被推翻，要么还在隔离区，被当成事实注入就是错的。
        where += (
            " AND COALESCE(validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'expired', 'quarantined')"
        )
        params: list[Any] = []
        if not include_pending:
            where += " AND review_status != 'pending'"
        budget = max(1, int(limit))
        # 老实现只取「重要度最高的 N 条」：7724 条记忆时就有七成永远进不了候选池，
        # 十万条时是九成八。现在把预算对半分：一半给最重要的，一半给最近的，
        # 让「很久以前但刻骨」和「刚发生、重要度还不高」都进得来。
        important_half = max(1, budget // 2)
        recent_half = max(1, budget - important_half)
        rows = conn.execute(
            f"""
            SELECT * FROM (
                SELECT * FROM memories WHERE {where}
                ORDER BY importance DESC, {_memory_time_sql()} DESC
                LIMIT ?
            )
            UNION ALL
            SELECT * FROM (
                SELECT * FROM memories WHERE {where}
                ORDER BY {_memory_time_sql()} DESC
                LIMIT ?
            )
            """,
            params + [important_half] + params + [recent_half],
        ).fetchall()
        seen: set[str] = set()
        merged: list[Any] = []
        for row in rows:
            row_id = str(row["id"])
            if row_id in seen:
                continue
            seen.add(row_id)
            merged.append(row)
        return merged

    async def list_core_memories(
        self,
        limit: int = 200,
        *,
        include_expired: bool = False,
    ) -> list[MemoryRecord]:
        """Read core blocks without routing them through similarity search."""
        return await self._run_recoverable_database_operation(
            self._list_core_memories_sync,
            limit,
            include_expired,
        )

    def _list_core_memories_sync(
        self,
        limit: int,
        include_expired: bool = False,
    ) -> list[MemoryRecord]:
        now = utc_now()
        limit_val = max(1, min(1000, int(limit or 200)))
        if include_expired:
            sql = """
                SELECT *
                FROM memories
                WHERE memory_type='core_memory'
                  AND lifecycle!='archived'
                  AND review_status!='pending'
                  AND validity_status='active'
                ORDER BY
                    CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.core_priority') AS INTEGER), 50)
                        ELSE 50
                    END DESC,
                    updated_at DESC,
                    id ASC
                LIMIT ?
            """
            params: tuple[Any, ...] = (limit_val,)
        else:
            sql = """
                SELECT *
                FROM memories
                WHERE memory_type='core_memory'
                  AND lifecycle!='archived'
                  AND review_status!='pending'
                  AND validity_status='active'
                  AND (valid_from='' OR julianday(valid_from) IS NULL OR julianday(valid_from)<=julianday(?))
                  AND (valid_to='' OR julianday(valid_to) IS NULL OR julianday(valid_to)>=julianday(?))
                ORDER BY
                    CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.core_priority') AS INTEGER), 50)
                        ELSE 50
                    END DESC,
                    updated_at DESC,
                    id ASC
                LIMIT ?
            """
            params = (now, now, limit_val)
        with self._read_conn_sync() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def save_core_memory(
        self,
        record: MemoryRecord,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._save_core_memory_sync,
            record,
            expected_revision,
        )

    def _save_core_memory_sync(
        self,
        record: MemoryRecord,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        """Atomically create or replace one labeled core-memory block."""
        record.memory_type = "core_memory"
        record.ensure_defaults()
        with self._lock:
            with self._transaction_sync():
                current = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?",
                    (record.id,),
                ).fetchone()
                current_revision = 0
                if current is not None:
                    if clean_text(current["memory_type"], 80) != "core_memory":
                        return {"ok": False, "code": "memory_type_conflict"}
                    current_metadata = json_loads(current["metadata"], {})
                    if isinstance(current_metadata, dict):
                        try:
                            current_revision = max(0, int(current_metadata.get("core_revision") or 0))
                        except (TypeError, ValueError):
                            current_revision = 0
                    record.created_at = clean_text(current["created_at"], 80) or record.created_at
                if expected_revision is not None and int(expected_revision) != current_revision:
                    return {
                        "ok": False,
                        "code": "revision_conflict",
                        "current_revision": current_revision,
                    }

                metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
                next_revision = current_revision + 1
                metadata["core_revision"] = next_revision
                metadata["core_memory"] = True
                record.metadata = metadata
                record.updated_at = utc_now()
                record.canonical_key = ""
                record.content_fingerprint = ""
                data = record.to_db()
                columns = ", ".join(data.keys())
                placeholders = ", ".join(f":{key}" for key in data.keys())
                updates = ", ".join(
                    f"{key}=excluded.{key}" for key in data.keys() if key != "id"
                )
                self._conn.execute(
                    f"INSERT INTO memories ({columns}) VALUES ({placeholders}) "
                    f"ON CONFLICT(id) DO UPDATE SET {updates}",
                    data,
                )
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?",
                    (record.id,),
                ).fetchone()
                self._upsert_memory_fts_row(row)
                self._sync_memory_person_links_in_tx_sync(row)
        if clean_text(record.source_plugin, 80) != "memory_companion_core_auto":
            self._notify_core_memory_mutation_sync(
                reason="save_core_memory", memory_id=record.id if current is not None else "",
            )
        return {"ok": True, "id": record.id, "revision": next_revision}

    async def delete_automatic_core_memory(self, memory_id: str, *, expected_revision: int) -> dict[str, Any]:
        """Remove an empty automatic projection only if it has not been edited."""
        return await self._run_recoverable_database_operation(
            self._delete_automatic_core_memory_sync, memory_id, expected_revision,
        )

    def _delete_automatic_core_memory_sync(self, memory_id: str, expected_revision: int) -> dict[str, Any]:
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT memory_type, source_plugin, metadata FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return {"ok": False, "code": "not_found"}
                metadata = json_loads(row["metadata"], {})
                revision = int(metadata.get("core_revision") or 0) if isinstance(metadata, dict) else 0
                if (
                    row["memory_type"] != "core_memory"
                    or row["source_plugin"] != "memory_companion_core_auto"
                    or revision != expected_revision
                ):
                    return {"ok": False, "code": "revision_conflict"}
                self._delete_memory_cascade_sync([memory_id])
        self._notify_core_memory_mutation_sync(
            reason="delete_automatic_core_memory",
            memory_id=memory_id,
        )
        return {"ok": True}

    async def list_schedule_context_memories(
        self,
        *,
        session_id: str = "",
        user_id: str = "",
        bot_id: str = "",
        limit: int = 36,
        strict_session_only: bool = False,
    ) -> list[MemoryRecord]:
        """Read a small schedule-focused snapshot without waiting on the shared writer lock."""
        return await self._run_sync(
            self._list_schedule_context_memories_sync,
            session_id,
            user_id,
            bot_id,
            limit,
            strict_session_only,
        )

    def _list_schedule_context_memories_sync(
        self,
        session_id: str,
        user_id: str,
        bot_id: str,
        limit: int,
        strict_session_only: bool,
    ) -> list[MemoryRecord]:
        session_id = clean_text(session_id, 200)
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        if not self.db_path.is_file():
            return []
        bot_types = (
            "schedule_fragment",
            "persona_life",
            "self_action",
            "proactive_message",
            "reading_memory",
            "creative_work",
            "search_action",
            "image_action",
            "qzone_action",
            "companion_note",
        )
        profile_types = (
            "user_profile",
            "user_preference",
            "relationship_claim",
        )
        bot_placeholders = ",".join("?" for _ in bot_types)
        profile_placeholders = ",".join("?" for _ in profile_types)
        owner_bot_expr = (
            "CASE "
            "WHEN owner_bot_id!='' THEN owner_bot_id "
            "WHEN metadata LIKE '%\"owner_bot_id\"%' AND json_valid(metadata) "
            "THEN COALESCE(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), '') "
            "ELSE '' END"
        )
        clauses = [
            f"""
            (
                visibility='bot_self'
                AND memory_type IN ({bot_placeholders})
                AND (
                    scope!='private'
                    OR session_id=''
                    OR session_id=?
                    OR (? != '' AND (subject_id=? OR object_id=?))
                )
                AND ({owner_bot_expr}) IN ('', 'self', ?)
                AND (subject_kind!='bot' OR subject_id IN ('', 'self', ?))
                AND (object_kind!='bot' OR object_id IN ('', 'self', ?))
            )
            """
        ]
        params: list[Any] = [
            *bot_types,
            session_id,
            user_id,
            user_id,
            user_id,
            bot_id,
            bot_id,
            bot_id,
        ]
        if user_id:
            clauses.append(
                f"""
                (
                    scope='private'
                    AND visibility IN ('private_pair', 'shareable')
                    AND memory_type IN ({profile_placeholders})
                    AND (session_id=? OR subject_id=? OR object_id=?)
                    AND ({owner_bot_expr}) IN ('', 'self', ?)
                    AND (subject_kind!='bot' OR subject_id IN ('', 'self', ?))
                    AND (object_kind!='bot' OR object_id IN ('', 'self', ?))
                )
                """
            )
            params.extend([*profile_types, session_id, user_id, user_id, bot_id, bot_id, bot_id])
        # This is the dedicated Companion schedule context path; Bot Personal
        # records remain available here and are not part of ordinary recall.
        where = "lifecycle!='archived' AND review_status!='pending' AND (" + " OR ".join(clauses) + ")"
        if strict_session_only:
            if not session_id:
                return []
            where += " AND session_id=?"
            params.append(session_id)
        type_count = max(1, len(bot_types) + (len(profile_types) if user_id else 0))
        per_type_limit = max(2, min(12, (max(1, int(limit or 36)) + type_count - 1) // type_count))
        with self._read_conn_sync() as connection:
            rows = connection.execute(
                f"""
                WITH ranked AS (
                    SELECT
                        memories.*,
                        ROW_NUMBER() OVER (
                            PARTITION BY memory_type
                            ORDER BY
                                {_memory_time_sql(include_updated=True)} DESC,
                                importance DESC
                        ) AS fast_type_rank
                    FROM memories
                    WHERE {where}
                )
                SELECT *
                FROM ranked
                WHERE fast_type_rank<=?
                ORDER BY
                    {_memory_time_sql(include_updated=True)} DESC,
                    importance DESC
                """,
                [*params, per_type_limit],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows[:120]]

    async def list_current_window_candidate_memories(
        self,
        *,
        scope: str,
        session_id: str = "",
        user_id: str = "",
        group_id: str = "",
        limit: int = 600,
        include_pending: bool = False,
        subject_person_id: str = "",
        identity_assurance: str = "",
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_current_window_candidate_memories_sync,
            scope,
            session_id,
            user_id,
            group_id,
            limit,
            include_pending,
            subject_person_id,
            identity_assurance,
        )

    def _list_current_window_candidate_memories_sync(
        self,
        scope: str,
        session_id: str,
        user_id: str,
        group_id: str,
        limit: int,
        include_pending: bool,
        subject_person_id: str = "",
        identity_assurance: str = "",
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._current_window_candidate_rows(
                conn, scope, session_id, user_id, group_id, limit, include_pending,
                subject_person_id, identity_assurance,
            )
        return [self._cached_from_row_light(row) for row in rows]

    def _current_window_candidate_rows(
        self,
        conn: sqlite3.Connection,
        scope: str,
        session_id: str,
        user_id: str,
        group_id: str,
        limit: int,
        include_pending: bool,
        subject_person_id: str = "",
        identity_assurance: str = "",
    ) -> list[Any]:
        scope = clean_text(scope, 40).lower()
        session_id = clean_text(session_id, 200)
        user_id = clean_text(user_id, 120)
        group_id = clean_text(group_id, 120)
        subject_person_id, identity_assurance = normalize_explicit_person_binding(
            subject_person_id,
            identity_assurance,
        )
        branches: list[tuple[str, list[Any]]] = []
        if session_id:
            branches.append(("session_id=?", [session_id]))
        if scope == "group" and group_id:
            branches.append(("scope='group' AND group_id=?", [group_id]))
        elif scope == "private" and user_id:
            branches.append(("scope='private' AND subject_id=?", [user_id]))
            branches.append(("scope='private' AND object_id=?", [user_id]))
            branches.append(("scope='private' AND session_id=?", [f"together_companion:{user_id}"]))
            if subject_person_id:
                branches.append(
                    (
                        "scope='private' AND visibility='private_pair' "
                        "AND subject_person_id=? AND identity_assurance='explicit_linked'",
                        [subject_person_id],
                    )
                )
        if not branches:
            return []
        bounded_limit = max(1, int(limit or 1))
        base_where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        if not include_pending:
            base_where += " AND review_status != 'pending'"
        time_sql = _memory_time_sql(include_updated=True)
        order_by = f"importance DESC, {time_sql} DESC"
        order_params: list[Any] = []
        if subject_person_id:
            order_by = (
                "CASE WHEN subject_person_id=? AND identity_assurance='explicit_linked' "
                "THEN 0 ELSE 1 END, " + order_by
            )
            order_params.append(subject_person_id)

        by_id: dict[str, Any] = {}
        non_empty_branches: list[list[Any]] = []
        for branch_where, branch_params in branches:
            rows = conn.execute(
                f"""
                SELECT *, ({time_sql}) AS _cw_sort_time
                FROM memories
                WHERE {base_where} AND {branch_where}
                ORDER BY {order_by}
                LIMIT ?
                """,
                [*branch_params, *order_params, bounded_limit],
            ).fetchall()
            if not rows:
                continue
            non_empty_branches.append(rows)
            for row in rows:
                row_id = str(row["id"])
                if row_id not in by_id:
                    by_id[row_id] = row
        if not by_id:
            return []
        if len(non_empty_branches) == 1:
            return non_empty_branches[0][:bounded_limit]
        merged = list(by_id.values())
        merged.sort(
            key=lambda row: (
                0
                if (
                    subject_person_id
                    and row["subject_person_id"] == subject_person_id
                    and row["identity_assurance"] == "explicit_linked"
                )
                else 1,
                -float(row["importance"] if row["importance"] is not None else 0.0),
                -float(row["_cw_sort_time"] if row["_cw_sort_time"] is not None else 0.0),
            )
        )
        return merged[:bounded_limit]

    async def list_time_window_candidate_memories(
        self,
        start_at: str,
        end_at: str,
        limit: int = 1200,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_time_window_candidate_memories_sync,
            start_at,
            end_at,
            limit,
            include_pending,
        )

    def _list_time_window_candidate_memories_sync(
        self,
        start_at: str,
        end_at: str,
        limit: int,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._lock:
            rows = self._time_window_candidate_rows(self._conn, start_at, end_at, limit, include_pending)
        return [MemoryRecord.from_row(row) for row in rows]

    def _time_window_candidate_rows(
        self,
        conn: sqlite3.Connection,
        start_at: str,
        end_at: str,
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        start = clean_text(start_at, 80)
        end = clean_text(end_at, 80)
        if not start or not end:
            return []
        # Include superseded historical records whose bitemporal [valid_from, valid_to]
        # interval overlaps the requested past window; lifecycle filtering enforces bounds.
        where = (
            f"(lifecycle != 'archived' OR validity_status = 'superseded') "
            f"AND {self._recallable_memory_sql()}"
        )
        where_m = (
            f"(m.lifecycle != 'archived' OR m.validity_status = 'superseded') "
            f"AND {self._recallable_memory_sql('m')}"
        )
        time_sql = _memory_time_sql(include_updated=False)
        time_sql_m = _memory_time_sql(alias="m", include_updated=False)
        if not include_pending:
            where += " AND review_status != 'pending'"
            where_m += " AND m.review_status != 'pending'"
        params: list[Any] = [start, end, end, start, max(1, int(limit or 1))]
        return conn.execute(
            f"""
            WITH cand_ids AS (
                SELECT id
                FROM memories
                WHERE {where}
                  AND {time_sql} >= julianday(?)
                  AND {time_sql} < julianday(?)
                UNION
                SELECT id
                FROM memories
                WHERE valid_from != ''
                  AND valid_to != ''
                  AND julianday(valid_from) < julianday(?)
                  AND julianday(valid_to) > julianday(?)
            )
            SELECT m.*
            FROM memories AS m
            JOIN cand_ids AS c ON m.id = c.id
            WHERE {where_m}
            ORDER BY
                {time_sql_m} DESC,
                m.importance DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    async def list_authorized_target_identities(
        self,
        *,
        private_user_ids: list[str] | tuple[str, ...] = (),
        allowed_group_ids: list[str] | tuple[str, ...] = (),
        allow_all_groups: bool = False,
        denied_group_ids: list[str] | tuple[str, ...] = (),
        include_group_users: bool = False,
        bot_id: str = "",
        platform: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Load identity metadata ONLY for ACL-authorized private/group user IDs."""
        return await self._run_sync(
            self._list_authorized_target_identities_sync,
            tuple(private_user_ids or ()),
            tuple(allowed_group_ids or ()),
            bool(allow_all_groups),
            tuple(denied_group_ids or ()),
            bool(include_group_users),
            clean_text(bot_id, 120),
            clean_text(platform, 80),
            max(1, min(1000, int(limit or 500))),
        )

    def _list_authorized_target_identities_sync(
        self,
        private_user_ids: tuple[str, ...],
        allowed_group_ids: tuple[str, ...],
        allow_all_groups: bool,
        denied_group_ids: tuple[str, ...],
        include_group_users: bool,
        bot_id: str,
        platform: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        from ..visibility import _platform_family

        caller_family = _platform_family(platform)

        def _platform_compatible(raw_platform: Any) -> bool:
            if not caller_family:
                return True
            row_family = _platform_family(clean_text(raw_platform, 80))
            return not row_family or row_family == caller_family

        private_set = {
            uid
            for raw in private_user_ids
            if (uid := clean_text(raw, 160)) and uid != "self"
        }
        allowed_groups = [gid for raw in allowed_group_ids if (gid := clean_text(raw, 160))]
        denied_groups = [gid for raw in denied_group_ids if (gid := clean_text(raw, 160))]
        group_users: set[str] = set()
        private_matching_users: set[str] = set()
        subject_names_by_uid: dict[str, list[str]] = {}

        with self._read_conn_sync() as conn:
            # 1) Pull subject_name fallback from authorized private memories (scoped by bot + platform family)
            if private_set:
                for chunk in self._chunk_ids(sorted(private_set)):
                    marks = ",".join("?" for _ in chunk)
                    p_clauses = [
                        "lifecycle != 'archived'",
                        "subject_kind = 'user'",
                        f"subject_id IN ({marks})",
                        "(scope = 'private' OR visibility = 'private_pair')",
                    ]
                    p_params: list[Any] = list(chunk)
                    if bot_id and bot_id != "self":
                        p_clauses.append("(COALESCE(owner_bot_id, '') IN ('', 'self', ?))")
                        p_params.append(bot_id)
                    rows = conn.execute(
                        f"""
                        SELECT subject_id, subject_name, platform
                        FROM memories
                        WHERE {' AND '.join(p_clauses)}
                        GROUP BY subject_id, subject_name, platform
                        """,
                        p_params,
                    ).fetchall()
                    for row in rows:
                        if not _platform_compatible(row["platform"]):
                            continue
                        uid = clean_text(row["subject_id"], 160)
                        if not uid:
                            continue
                        private_matching_users.add(uid)
                        sname = clean_text(row["subject_name"], 80)
                        if sname:
                            bucket = subject_names_by_uid.setdefault(uid, [])
                            if sname not in bucket:
                                bucket.append(sname)

            # 2) Pull user IDs visible inside authorized group_public memories only (scoped by bot + platform family)
            if include_group_users and (allow_all_groups or allowed_groups):
                clauses = [
                    "lifecycle != 'archived'",
                    self._recallable_memory_sql(),
                    "subject_kind = 'user'",
                    "subject_id != ''",
                    "subject_id != 'self'",
                    "(scope = 'group' OR visibility = 'group_public')",
                ]
                params: list[Any] = []
                if bot_id and bot_id != "self":
                    clauses.append("(COALESCE(owner_bot_id, '') IN ('', 'self', ?))")
                    params.append(bot_id)
                if not allow_all_groups:
                    marks = ",".join("?" for _ in allowed_groups)
                    clauses.append(f"group_id IN ({marks})")
                    params.extend(allowed_groups)
                if denied_groups:
                    marks = ",".join("?" for _ in denied_groups)
                    clauses.append(f"group_id NOT IN ({marks})")
                    params.extend(denied_groups)
                rows = conn.execute(
                    f"""
                    SELECT subject_id, subject_name, platform
                    FROM memories
                    WHERE {' AND '.join(clauses)}
                    GROUP BY subject_id, subject_name, platform
                    LIMIT ?
                    """,
                    params + [limit * 4],
                ).fetchall()
                for row in rows:
                    if not _platform_compatible(row["platform"]):
                        continue
                    uid = clean_text(row["subject_id"], 160)
                    if not uid:
                        continue
                    group_users.add(uid)
                    sname = clean_text(row["subject_name"], 80)
                    if sname:
                        bucket = subject_names_by_uid.setdefault(uid, [])
                        if sname not in bucket:
                            bucket.append(sname)

            authorized_uids = sorted(private_set | group_users)[:limit]
            if not authorized_uids:
                return []
            identity_rows = self._person_identity_rows_sync(conn, authorized_uids)

        results: list[dict[str, Any]] = []
        for uid in authorized_uids:
            raw_rows = identity_rows.get(uid, [])
            compatible_rows = [row for row in raw_rows if _platform_compatible(row["platform"])]
            # If the user has stored identity rows ONLY on conflicting platforms and no
            # platform-compatible memories, do not leak their cross-platform identity.
            if (
                caller_family
                and raw_rows
                and not compatible_rows
                and uid not in group_users
                and uid not in private_matching_users
            ):
                continue
            ident = self._person_panel_identity(compatible_rows, platform)
            profile = ident.get("profile") if isinstance(ident.get("profile"), dict) else {}
            results.append(
                {
                    "user_id": uid,
                    "display_name": clean_text(ident.get("display_name"), 80),
                    "relation_address": clean_text(profile.get("relation_address"), 60),
                    "aliases": list(ident.get("aliases") or ()),
                    "subject_names": subject_names_by_uid.get(uid, []),
                    "has_private": uid in private_set,
                    "has_group": uid in group_users,
                }
            )
        return results

    async def count_unsummarized_private_timeline(
        self,
        *,
        user_id: str,
        start_at: str,
        end_at: str,
        bot_id: str = "",
        platform: str = "",
    ) -> int:
        """Count unsummarized private timeline events for an authorized user (count only, zero content)."""
        return await self._run_sync(
            self._count_unsummarized_private_timeline_sync,
            clean_text(user_id, 160),
            clean_text(start_at, 80),
            clean_text(end_at, 80),
            clean_text(bot_id, 120),
            clean_text(platform, 80),
        )

    def _count_unsummarized_private_timeline_sync(
        self,
        user_id: str,
        start_at: str,
        end_at: str,
        bot_id: str,
        platform: str = "",
    ) -> int:
        if not user_id or not start_at or not end_at:
            return 0
        from ..visibility import _platform_family

        caller_family = _platform_family(platform)
        time_expr = "julianday(COALESCE(NULLIF(occurred_at, ''), created_at))"
        clauses = [
            "scope = 'private'",
            "COALESCE(summarized_at, '') = ''",
            "event_type IN ('user_message', 'bot_response')",
            "(object_id = ? OR subject_id = ?)",
            f"{time_expr} >= julianday(?)",
            f"{time_expr} < julianday(?)",
        ]
        params: list[Any] = [user_id, user_id, start_at, end_at]
        if bot_id and bot_id != "self":
            meta = "CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END"
            clauses.append(
                f"(COALESCE(bot_id, '') IN ('', 'self', ?) "
                f"AND COALESCE(json_extract({meta}, '$.owner_bot_id'), '') IN ('', 'self', ?))"
            )
            params.extend([bot_id, bot_id])
        with self._read_conn_sync() as conn:
            if not caller_family:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM timeline WHERE {' AND '.join(clauses)}",
                    params,
                ).fetchone()
                return int(row[0] or 0) if row else 0
            # Select ONLY structural routing fields (session_id, metadata) — never read content.
            rows = conn.execute(
                f"SELECT session_id, metadata FROM timeline WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
        matched = 0
        for row in rows:
            meta_dict = json_loads(row["metadata"], {})
            row_platform = (
                clean_text(meta_dict.get("platform"), 80)
                if isinstance(meta_dict, dict)
                else ""
            )
            if not row_platform:
                sid = clean_text(row["session_id"], 200)
                if ":" in sid:
                    row_platform = clean_text(sid.split(":", 1)[0], 80)
            row_family = _platform_family(row_platform)
            if not row_family or row_family == caller_family:
                matched += 1
        return matched

    def _target_person_candidate_rows(
        self,
        conn: sqlite3.Connection,
        target_filter: dict[str, Any] | None,
        include_pending: bool,
    ) -> list[Any]:
        if not isinstance(target_filter, dict):
            return []
        user_id = clean_text(target_filter.get("user_id"), 160)
        if not user_id:
            return []
        allow_private = bool(target_filter.get("allow_private", True))
        allow_group = bool(target_filter.get("allow_group", True))
        if not allow_private and not allow_group:
            return []
        bounded_limit = max(1, min(1200, int(target_filter.get("limit", 600) or 600)))
        base_where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        if not include_pending:
            base_where += " AND review_status != 'pending'"
        scope_clauses: list[str] = []
        if allow_private:
            scope_clauses.append("(scope = 'private' OR visibility = 'private_pair')")
        if allow_group:
            scope_clauses.append("(scope = 'group' OR visibility = 'group_public')")
        scope_sql = "(" + " OR ".join(scope_clauses) + ")"
        time_sql = _memory_time_sql(include_updated=True)

        escaped_uid = user_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        match_clauses = [
            "subject_id = ?",
            "object_id = ?",
            "session_id LIKE ? ESCAPE '\\'",
        ]
        params: list[Any] = [user_id, user_id, f"%:{escaped_uid}"]
        display_name = clean_text(target_filter.get("display_name"), 80)
        if allow_group and len(display_name) >= 2:
            escaped_name = display_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            match_clauses.append(
                "(memory_type = 'conversation_summary' AND (scope = 'group' OR visibility = 'group_public') "
                "AND content LIKE ? ESCAPE '\\')"
            )
            params.append(f"%{escaped_name}%")
        return conn.execute(
            f"""
            SELECT *
            FROM memories
            WHERE {base_where}
              AND {scope_sql}
              AND ({' OR '.join(match_clauses)})
            ORDER BY importance DESC, {time_sql} DESC
            LIMIT ?
            """,
            params + [bounded_limit],
        ).fetchall()

    async def list_target_person_candidate_memories(
        self,
        target_filter: dict[str, Any] | None,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_sync(
            self._list_target_person_candidate_memories_sync,
            target_filter,
            include_pending,
        )

    def _list_target_person_candidate_memories_sync(
        self,
        target_filter: dict[str, Any] | None,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._target_person_candidate_rows(conn, target_filter, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    async def list_retrieval_candidate_bundle(
        self,
        *,
        materialize_limit: int,
        current_window: dict[str, Any] | None,
        fts_terms: list[str],
        fts_limit: int,
        keyword_terms: list[str],
        keyword_limit: int,
        keyword_fallback_min_fts: int,
        time_window: tuple[str, str, int] | None,
        include_pending: bool = False,
        target_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Load all retrieval candidate sources in one read-only pass.

        Replaces four separate ``asyncio.gather`` store calls (each of which
        re-acquired the single write connection lock) with a single threaded
        pass over a dedicated read-only connection. Under WAL this reader runs
        concurrently with writes, so candidate loading no longer serializes
        behind the main lock. Keyword-fallback semantics are preserved: the
        keyword scan only runs when FTS produced too few candidates.

        Corresponds to optimization_plan.md §6.1/§6.2.
        """
        return await self._run_sync(
            self._list_retrieval_candidate_bundle_sync,
            materialize_limit,
            current_window or {},
            fts_terms,
            fts_limit,
            keyword_terms,
            keyword_limit,
            keyword_fallback_min_fts,
            time_window,
            include_pending,
            target_filter,
        )

    def _cached_from_row_light(
        self,
        row: Any,
        *,
        revision: str = "",
        copy: bool = True,
    ) -> MemoryRecord:
        """Parse a stored row via ``MemoryRecord.from_row_light`` with incremental memoization.

        Candidate-bundle and vector-scan reads repeatedly deserialize thousands of
        unchanged rows whose large ``metadata`` JSON dominates ``parse_ms``.
        Entries are retained across ``retrieval_revision`` increments and verified
        per row against ``(updated_at, raw_metadata, raw_tags)`` (plus scalar
        non-counter columns when the revision changed or is empty).  Read-only
        hot paths may pass ``copy=False`` when they never mutate ``metadata`` or
        ``tags``; callers using the default ``copy=True`` receive shallow copies
        so mutations never pollute the cache.
        """
        row_id = str(row_value(row, "id", "") or "")
        if not row_id:
            return MemoryRecord.from_row_light(row)

        updated_at = row_value(row, "updated_at", "")
        raw_metadata = row_value(row, "metadata", "{}")
        raw_tags = row_value(row, "tags", "[]")
        metadata_digest = _text_fingerprint(raw_metadata)
        tags_digest = _text_fingerprint(raw_tags)
        rev = str(revision or "")

        lock = getattr(self, "_record_light_cache_lock", None)
        if lock is None:
            lock = self.__dict__.setdefault("_record_light_cache_lock", threading.Lock())

        with lock:
            cache = self.__dict__.get("_record_light_cache")
            if cache is None:
                cache = {}
                self._record_light_cache = cache
            entry = cache.get(row_id)
            if (
                entry is not None
                and entry.updated_at == updated_at
                and entry.metadata_digest == metadata_digest
                and entry.tags_digest == tags_digest
            ):
                template_record = entry.template
                if (rev and entry.revision == rev) or _row_scalar_fields_match(row, template_record):
                    if rev and entry.revision != rev:
                        entry.revision = rev
                    reinforcement = float(row_value(row, "reinforcement_score", 0.0) or 0.0)
                    injection_count = int(row_value(row, "injection_count", 0) or 0)
                    last_injected_at = row_value(row, "last_injected_at", "")
                    last_accessed_at = row_value(row, "last_accessed_at", "")
                    access_count = int(row_value(row, "access_count", 0) or 0)
                    if not copy:
                        if (
                            reinforcement == template_record.reinforcement_score
                            and injection_count == template_record.injection_count
                            and last_injected_at == template_record.last_injected_at
                            and last_accessed_at == template_record.last_accessed_at
                            and access_count == template_record.access_count
                        ):
                            return template_record
                        return replace(
                            template_record,
                            reinforcement_score=reinforcement,
                            injection_count=injection_count,
                            last_injected_at=last_injected_at,
                            last_accessed_at=last_accessed_at,
                            access_count=access_count,
                        )
                    return replace(
                        template_record,
                        reinforcement_score=reinforcement,
                        injection_count=injection_count,
                        last_injected_at=last_injected_at,
                        last_accessed_at=last_accessed_at,
                        access_count=access_count,
                        metadata=dict(template_record.metadata),
                        tags=list(template_record.tags),
                    )

        rec = MemoryRecord.from_row_light(row)
        template = replace(rec, metadata=dict(rec.metadata), tags=list(rec.tags)) if copy else rec
        with lock:
            cache = self.__dict__.get("_record_light_cache")
            if cache is not None:
                if row_id not in cache and len(cache) >= _RECORD_LIGHT_CACHE_MAX_ENTRIES:
                    cache.pop(next(iter(cache)))
                cache[row_id] = _RecordLightCacheEntry(
                    updated_at,
                    metadata_digest,
                    tags_digest,
                    template,
                    rev,
                )
        return rec

    def _cached_embedding_text_hash(
        self,
        memory: MemoryRecord,
        *,
        max_chars: int = 1200,
        revision: str = "",
    ) -> str:
        """Return ``memory_embedding_text_hash`` memoized on the immutable row cache entry."""
        try:
            limit = max(200, int(max_chars or 1200))
        except (TypeError, ValueError):
            limit = 1200

        row_id = memory.id
        if not row_id:
            return memory_embedding_text_hash(memory, max_chars=limit)

        lock = getattr(self, "_record_light_cache_lock", None)
        cache = self.__dict__.get("_record_light_cache")
        rev = str(revision or "")

        def _entry_matches(entry: _RecordLightCacheEntry) -> bool:
            template = entry.template
            if template is memory:
                return True
            return bool(
                rev
                and entry.revision == rev
                and template.updated_at == memory.updated_at
                and template.content == memory.content
                and template.evidence == memory.evidence
                and template.memory_type == memory.memory_type
                and template.scope == memory.scope
                and template.visibility == memory.visibility
                and (template.tags is memory.tags or template.tags == memory.tags)
                and (template.metadata is memory.metadata or template.metadata == memory.metadata)
            )

        if lock is not None and cache is not None:
            with lock:
                entry = cache.get(row_id)
                if entry is not None and _entry_matches(entry) and entry.embedding_hashes is not None:
                    cached_hash = entry.embedding_hashes.get(limit)
                    if cached_hash is not None:
                        return cached_hash

        digest = memory_embedding_text_hash(memory, max_chars=limit)
        if lock is not None and cache is not None:
            with lock:
                entry = cache.get(row_id)
                if entry is not None and _entry_matches(entry):
                    if entry.embedding_hashes is None:
                        entry.embedding_hashes = {}
                    entry.embedding_hashes[limit] = digest
        return digest

    def _list_retrieval_candidate_bundle_sync(
        self,
        materialize_limit: int,
        current_window: dict[str, Any],
        fts_terms: list[str],
        fts_limit: int,
        keyword_terms: list[str],
        keyword_limit: int,
        keyword_fallback_min_fts: int,
        time_window: tuple[str, str, int] | None,
        include_pending: bool,
        target_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bundle_started = time.perf_counter()
        with self._read_conn_sync() as conn:
            lock_acquired_at = time.perf_counter()
            try:
                rev_row = conn.execute(
                    "SELECT revision FROM retrieval_revision WHERE singleton=1"
                ).fetchone()
                bundle_revision = str(int(rev_row["revision"] or 0)) if rev_row else ""
            except sqlite3.OperationalError:
                bundle_revision = ""
            ranked_rows = self._materialized_candidate_rows(conn, materialize_limit, include_pending)
            current_window_rows = self._current_window_candidate_rows(
                conn,
                clean_text(current_window.get("scope", ""), 40),
                clean_text(current_window.get("session_id", ""), 200),
                clean_text(current_window.get("user_id", ""), 120),
                clean_text(current_window.get("group_id", ""), 120),
                int(current_window.get("limit", 0) or 0),
                include_pending,
                clean_text(current_window.get("subject_person_id", ""), 80),
                clean_text(current_window.get("identity_assurance", ""), 40),
            )
            cw_admin = bool(current_window.get("admin_read_all", False))
            fts_rows = self._fts_candidate_rows(
                conn,
                fts_terms,
                fts_limit,
                include_pending,
                owner_bot_id="" if cw_admin else clean_text(current_window.get("bot_id", ""), 120),
                scope="" if cw_admin else clean_text(current_window.get("scope", ""), 40),
                group_id="" if cw_admin else clean_text(current_window.get("group_id", ""), 120),
                session_id="" if cw_admin else clean_text(current_window.get("session_id", ""), 200),
                user_id="" if cw_admin else clean_text(current_window.get("user_id", ""), 120),
                subject_person_id="" if cw_admin else clean_text(current_window.get("subject_person_id", ""), 80),
                strict_session_only=bool(current_window.get("strict_session_only", False)),
                allow_cross_window=bool(current_window.get("allow_cross_window", False) or cw_admin),
            )
            keyword_fallback_used = len(fts_rows) < max(0, int(keyword_fallback_min_fts or 0))
            keyword_rows = (
                self._keyword_candidate_rows(conn, keyword_terms, keyword_limit, include_pending)
                if keyword_fallback_used
                else []
            )
            time_rows: list[Any] = []
            if time_window is not None:
                start_at, end_at, tw_limit = time_window
                time_rows = self._time_window_candidate_rows(conn, start_at, end_at, tw_limit, include_pending)
            target_rows = (
                self._target_person_candidate_rows(conn, target_filter, include_pending)
                if target_filter
                else []
            )
            queries_done_at = time.perf_counter()
        parsed = {
            "ranked_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in ranked_rows
            ],
            "current_window_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in current_window_rows
            ],
            "fts_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in fts_rows
            ],
            "keyword_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in keyword_rows
            ],
            "keyword_fallback_used": keyword_fallback_used,
            "time_window_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in time_rows
            ],
            "target_person_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in target_rows
            ],
        }
        parsed["_timing"] = {
            "lock_wait_ms": int((lock_acquired_at - bundle_started) * 1000),
            "queries_ms": int((queries_done_at - lock_acquired_at) * 1000),
            "parse_ms": int((time.perf_counter() - queries_done_at) * 1000),
            "inner_total_ms": int((time.perf_counter() - bundle_started) * 1000),
        }
        return parsed

    async def list_fts_candidate_memories(
        self,
        terms: list[str],
        limit: int = 800,
        include_pending: bool = False,
        *,
        owner_bot_id: str = "",
        scope: str = "",
        group_id: str = "",
        session_id: str = "",
        user_id: str = "",
        subject_person_id: str = "",
        strict_session_only: bool = False,
        allow_cross_window: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_fts_candidate_memories_sync,
            terms,
            limit,
            include_pending,
            owner_bot_id,
            scope,
            group_id,
            session_id,
            user_id,
            subject_person_id,
            strict_session_only,
            allow_cross_window,
        )

    def _list_fts_candidate_memories_sync(
        self,
        terms: list[str],
        limit: int,
        include_pending: bool,
        owner_bot_id: str = "",
        scope: str = "",
        group_id: str = "",
        session_id: str = "",
        user_id: str = "",
        subject_person_id: str = "",
        strict_session_only: bool = False,
        allow_cross_window: bool = False,
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._fts_candidate_rows(
                conn,
                terms,
                limit,
                include_pending,
                owner_bot_id=owner_bot_id,
                scope=scope,
                group_id=group_id,
                session_id=session_id,
                user_id=user_id,
                subject_person_id=subject_person_id,
                strict_session_only=strict_session_only,
                allow_cross_window=allow_cross_window,
            )
        return [self._cached_from_row_light(row) for row in rows]

    def _fts_candidate_rows(
        self,
        conn: sqlite3.Connection,
        terms: list[str],
        limit: int,
        include_pending: bool,
        *,
        owner_bot_id: str = "",
        scope: str = "",
        group_id: str = "",
        session_id: str = "",
        user_id: str = "",
        subject_person_id: str = "",
        strict_session_only: bool = False,
        allow_cross_window: bool = False,
    ) -> list[Any]:
        if not self._fts_enabled:
            return []
        query = self._fts_match_query(terms)
        if not query:
            return []
        where = f"m.lifecycle != 'archived' AND {self._recallable_memory_sql('m')}"
        params: list[Any] = [query]
        if not include_pending:
            where += " AND m.review_status != 'pending'"
        norm_bot = clean_text(owner_bot_id, 120)
        if norm_bot and norm_bot.casefold() not in {"self", "bot", "bot_self"}:
            where += " AND COALESCE(m.owner_bot_id, '') IN ('', 'self', ?)"
            params.append(norm_bot)
        norm_session = clean_text(session_id, 200)
        norm_scope = clean_text(scope, 40).lower()
        norm_group = clean_text(group_id, 120)
        norm_user = clean_text(user_id, 120)
        norm_person = clean_text(subject_person_id, 80)
        if strict_session_only and norm_session:
            where += " AND m.session_id = ?"
            params.append(norm_session)
        elif not allow_cross_window and norm_scope:
            if norm_scope == "group" and norm_group:
                group_parts = [
                    "m.group_id = ?",
                    "COALESCE(m.visibility, '') IN ('shareable', 'bot_self', '')",
                    "COALESCE(m.scope, '') = ''",
                ]
                params.append(norm_group)
                if norm_user:
                    group_parts.append("m.subject_id = ?")
                    group_parts.append("m.object_id = ?")
                    params.extend([norm_user, norm_user])
                if norm_person:
                    group_parts.append("m.subject_person_id = ?")
                    params.append(norm_person)
                where += f" AND ({' OR '.join(group_parts)})"
            elif norm_scope == "private" and (norm_session or norm_user or norm_person):
                priv_parts = [
                    "COALESCE(m.visibility, '') IN ('shareable', 'bot_self', '')",
                    "COALESCE(m.scope, '') = ''",
                ]
                if norm_session:
                    priv_parts.append("m.session_id = ?")
                    params.append(norm_session)
                if norm_user:
                    priv_parts.append("m.subject_id = ?")
                    priv_parts.append("m.object_id = ?")
                    params.extend([norm_user, norm_user])
                if norm_person:
                    priv_parts.append("m.subject_person_id = ?")
                    params.append(norm_person)
                where += f" AND ({' OR '.join(priv_parts)})"
        join_clause = (
            "JOIN memories m ON m.rowid = memory_fts.rowid"
            if self._fts_uses_rowid
            else "JOIN memories m ON m.id = memory_fts.memory_id"
        )
        try:
            return conn.execute(
                f"""
                WITH matched AS (
                    SELECT m.rowid AS _rid,
                           bm25(memory_fts) AS _rank,
                           m.importance AS _imp,
                           {_memory_time_sql('m')} AS _ts
                    FROM memory_fts
                    {join_clause}
                    WHERE memory_fts MATCH ?
                      AND {where}
                    ORDER BY _rank, _imp DESC, _ts DESC
                    LIMIT ?
                )
                SELECT m.*
                FROM matched
                JOIN memories m ON m.rowid = matched._rid
                ORDER BY matched._rank, matched._imp DESC, matched._ts DESC
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
        except sqlite3.Error:
            return []

    def _fts_match_query(self, terms: list[str]) -> str:
        clauses: list[str] = []
        seen_clauses: set[str] = set()
        total_tokens = 0
        for term in terms or []:
            text = clean_text(term, 80).lower()
            if not text:
                continue
            tokens = self._fts_term_variants(text)
            if not tokens:
                continue
            if total_tokens + len(tokens) > 48:
                remaining = 48 - total_tokens
                if remaining <= 0:
                    break
                tokens = tokens[:remaining]
            clause = self._fts_clause_from_tokens(tokens)
            if clause and clause not in seen_clauses:
                seen_clauses.add(clause)
                clauses.append(clause)
                total_tokens += len(tokens)
            if len(clauses) >= 24 or total_tokens >= 48:
                break
        return " OR ".join(clauses)

    @classmethod
    def _fts_term_clause(cls, term: str) -> str:
        tokens = cls._fts_term_variants(clean_text(term, 80).lower())
        return cls._fts_clause_from_tokens(tokens)

    @classmethod
    def _fts_clause_from_tokens(cls, tokens: list[str]) -> str:
        if not tokens:
            return ""
        quoted = [cls._quote_fts_term(tok) for tok in tokens if tok]
        if not quoted:
            return ""
        if len(quoted) == 1:
            return quoted[0]
        return "(" + " AND ".join(quoted) + ")"

    @staticmethod
    def _fts_term_variants(term: str) -> list[str]:
        """Segment mixed CJK+ASCII query terms into conjunctive FTS5 index tokens."""
        lowered = clean_text(term, 80).lower()
        if not lowered:
            return []
        segments = re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", lowered)
        if not segments:
            return []
        tokens: list[str] = []
        seen: set[str] = set()
        for seg in segments:
            first_ord = ord(seg[0])
            if 0x4E00 <= first_ord <= 0x9FFF:
                if len(seg) <= 2:
                    if seg not in seen:
                        seen.add(seg)
                        tokens.append(seg)
                else:
                    for index in range(0, len(seg) - 1):
                        gram = seg[index : index + 2]
                        if gram not in seen:
                            seen.add(gram)
                            tokens.append(gram)
                            if len(tokens) >= 16:
                                return tokens
            else:
                if seg not in seen:
                    seen.add(seg)
                    tokens.append(seg)
            if len(tokens) >= 16:
                return tokens
        return tokens

    @staticmethod
    def _quote_fts_term(term: str) -> str:
        return '"' + clean_text(term, 80).replace('"', '""') + '"'

    async def list_keyword_candidate_memories(
        self,
        terms: list[str],
        limit: int = 800,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_keyword_candidate_memories_sync,
            terms,
            limit,
            include_pending,
        )

    def _list_keyword_candidate_memories_sync(
        self,
        terms: list[str],
        limit: int,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._keyword_candidate_rows(conn, terms, limit, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    def _keyword_candidate_rows(
        self,
        conn: sqlite3.Connection,
        terms: list[str],
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        cleaned_terms = []
        for term in terms or []:
            text = clean_text(term, 80).lower()
            if text and text not in cleaned_terms:
                cleaned_terms.append(text)
            if len(cleaned_terms) >= 12:
                break
        if not cleaned_terms:
            return []

        where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        params: list[Any] = []
        if not include_pending:
            where += " AND review_status != 'pending'"

        # Deliberately exclude multi-KB ``metadata`` JSON from LIKE fallback scans:
        # searchable metadata fields are already indexed in ``memory_fts``, and
        # running LIKE across 40+ MiB of overflow metadata pages stalls low-IOPS disks.
        columns = [
            "content",
            "subject_name",
            "object_name",
            "tags",
            "evidence",
            "subject_id",
            "object_id",
            "session_id",
            "group_id",
        ]
        likes = [self._like_pattern(term) for term in cleaned_terms]
        col_clauses: list[str] = []
        for column in columns:
            col_clauses.append(
                "(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for _ in likes) + ")"
            )
            params.extend(likes)
        where += " AND (" + " OR ".join(col_clauses) + ")"

        return conn.execute(
            f"""
            WITH matched AS (
                SELECT rowid AS _rid,
                       CASE WHEN session_id != '' THEN 0 ELSE 1 END AS _s,
                       importance AS _imp,
                       occurred_at AS _occ,
                       created_at AS _cre
                FROM memories
                WHERE {where}
                ORDER BY _s, _imp DESC, _occ DESC, _cre DESC
                LIMIT ?
            )
            SELECT m.*
            FROM matched
            JOIN memories m ON m.rowid = matched._rid
            ORDER BY matched._s, matched._imp DESC, matched._occ DESC, matched._cre DESC
            """,
            params + [max(1, int(limit or 1))],
        ).fetchall()

    @staticmethod
    def _like_pattern(term: str) -> str:
        escaped = clean_text(term, 120).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    async def resolve_search_window_context(
        self,
        *,
        scope: str = "",
        session_id: str = "",
        user_id: str = "",
        group_id: str = "",
        bot_id: str = "",
    ) -> dict[str, str]:
        """Resolve dominant active owner_bot_id and persona_id for a panel search window."""
        return await self._run_recoverable_database_operation(
            self._resolve_search_window_context_sync,
            clean_text(scope, 40).lower(),
            clean_text(session_id, 200),
            clean_text(user_id, 120),
            clean_text(group_id, 120),
            clean_text(bot_id, 120),
        )

    def _resolve_search_window_context_sync(
        self,
        scope: str,
        session_id: str,
        user_id: str,
        group_id: str,
        bot_id: str,
    ) -> dict[str, str]:
        generic_bot_labels = {
            "",
            "self",
            "qq",
            "qqbot",
            "aiocqhttp",
            "onebot",
            "onebot_qq",
            "napcat",
            "go-cqhttp",
            "webchat",
            "telegram",
            "discord",
            "wechat",
        }

        def _specific_owner(raw_bot: Any, raw_platform: Any) -> str:
            candidate = clean_text(raw_bot, 120)
            plat = clean_text(raw_platform, 80)
            if not candidate or candidate.casefold() in generic_bot_labels:
                return ""
            if plat and candidate.casefold() == plat.casefold():
                return ""
            return candidate

        def _pick_dominant(stats: dict[str, tuple[int, str]]) -> str:
            if not stats:
                return ""
            return max(stats.items(), key=lambda item: (item[1][0], item[1][1], item[0]))[0]

        window_clauses: list[str] = ["lifecycle != 'archived'"]
        window_params: list[Any] = []
        or_parts: list[str] = []
        if session_id:
            or_parts.append("session_id = ?")
            window_params.append(session_id)
        if scope == "private" and user_id:
            or_parts.append("(scope = 'private' AND (subject_id = ? OR object_id = ?))")
            window_params.extend([user_id, user_id])
        elif scope == "group" and group_id:
            or_parts.append("((scope = 'group' OR visibility = 'group_public') AND group_id = ?)")
            window_params.append(group_id)
        if or_parts:
            window_clauses.append("(" + " OR ".join(or_parts) + ")")

        window_rows: list[Any] = []
        with self._read_conn_sync() as conn:
            if or_parts:
                window_rows = conn.execute(
                    f"""
                    SELECT owner_bot_id, platform, metadata,
                           COALESCE(NULLIF(occurred_at, ''), created_at) AS ts
                    FROM memories
                    WHERE {' AND '.join(window_clauses)}
                    ORDER BY ts DESC
                    LIMIT 400
                    """,
                    window_params,
                ).fetchall()

            bot_stats: dict[str, tuple[int, str]] = {}
            parsed_rows: list[tuple[str, str, str]] = []
            for row in window_rows:
                meta = json_loads(row["metadata"], {})
                meta_dict = meta if isinstance(meta, dict) else {}
                row_bot = _specific_owner(row["owner_bot_id"], row["platform"]) or _specific_owner(
                    meta_dict.get("owner_bot_id"), row["platform"]
                )
                row_persona = clean_text(meta_dict.get("persona_id"), 96)
                if row_persona == "legacy":
                    row_persona = ""
                row_ts = clean_text(row["ts"], 80)
                parsed_rows.append((row_bot, row_persona, row_ts))
                if row_bot:
                    prev_cnt, prev_ts = bot_stats.get(row_bot, (0, ""))
                    bot_stats[row_bot] = (prev_cnt + 1, max(prev_ts, row_ts))

            resolved_bot = clean_text(bot_id, 120)
            if not resolved_bot:
                resolved_bot = _pick_dominant(bot_stats)
            if not resolved_bot:
                # Fallback to global DB ONLY when there is a single unambiguous specific bot.
                global_bots: set[str] = set()
                for row in conn.execute(
                    """
                    SELECT owner_bot_id, platform
                    FROM memories
                    WHERE lifecycle != 'archived'
                      AND COALESCE(owner_bot_id, '') NOT IN ('', 'self')
                    GROUP BY owner_bot_id, platform
                    LIMIT 20
                    """
                ).fetchall():
                    specific = _specific_owner(row["owner_bot_id"], row["platform"])
                    if specific:
                        global_bots.add(specific)
                if len(global_bots) == 1:
                    resolved_bot = next(iter(global_bots))

            persona_stats: dict[str, tuple[int, str]] = {}
            for row_bot, row_persona, row_ts in parsed_rows:
                if not row_persona:
                    continue
                if resolved_bot and row_bot and row_bot != resolved_bot:
                    continue
                prev_cnt, prev_ts = persona_stats.get(row_persona, (0, ""))
                persona_stats[row_persona] = (prev_cnt + 1, max(prev_ts, row_ts))

            resolved_persona = _pick_dominant(persona_stats)
            if not resolved_persona:
                # Fallback to global DB ONLY when there is a single unambiguous persona.
                p_clauses = [
                    "lifecycle != 'archived'",
                    "json_valid(metadata)",
                    "COALESCE(json_extract(metadata, '$.persona_id'), '') NOT IN ('', 'legacy')",
                ]
                p_params: list[Any] = []
                if resolved_bot:
                    p_clauses.append("COALESCE(owner_bot_id, '') IN ('', 'self', ?)")
                    p_params.append(resolved_bot)
                global_personas: set[str] = set()
                for row in conn.execute(
                    f"""
                    SELECT DISTINCT json_extract(metadata, '$.persona_id') AS persona_id
                    FROM memories
                    WHERE {' AND '.join(p_clauses)}
                    LIMIT 10
                    """,
                    p_params,
                ).fetchall():
                    pid = clean_text(row["persona_id"], 96)
                    if pid and pid != "legacy":
                        global_personas.add(pid)
                if len(global_personas) == 1:
                    resolved_persona = next(iter(global_personas))

        return {"bot_id": resolved_bot, "persona_id": resolved_persona}

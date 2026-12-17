"""Database schema initialization, migrations, table stats, column/tier/atom backfills, and redaction migrations."""
from __future__ import annotations
import sqlite3
from typing import Any
from ..astrbot_compat import logger
from ..memory_tier import classify_tier, durability_for_tier
from ..models import MemoryRecord, clean_text, json_dumps, json_loads, utc_now
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value
from .common import (
    DEFAULT_SQLITE_ANALYSIS_LIMIT,
    SQLITE_IN_CHUNK_SIZE,
    _chunk_sequence,
    _memory_time_sql,
    _run_bounded_pragma_optimize,
    _timeline_time_sql,
)


class StoreSchemaMixin:
    """Database schema initialization, migrations, table stats, column/tier/atom backfills, and redaction migrations."""

    def _recallable_memory_sql(
        self, alias: str = "", *, conn: sqlite3.Connection | None = None
    ) -> str:
        """可索引的召回判定（S4）。

        以前这里是 `lower(content) NOT LIKE 'bot personal archive reference [%]'`：
        函数作用在列上，任何索引都用不上，于是每个调用点都要拼一次字符串，
        全表扫描也躲不掉。现在归档引用由 `is_archive_ref` 生成列预先算好，
        谓词退化成普通的整数比较，配合索引可以直接走索引。

        只读连接打开的是还没跑过迁移的老库时（`initialize` 只读分支不做 ALTER），
        谓词退回旧写法，保证快照/离线工具不因缺列而报错。
        """
        normalized_alias = clean_text(alias, 40)
        prefix = f"{normalized_alias}." if normalized_alias else ""
        if self._memory_archive_ref_available_sync(conn):
            return (
                f"{prefix}source_plugin != 'bot_personal_bridge' AND "
                f"{prefix}is_archive_ref = 0"
            )
        return (
            f"{prefix}source_plugin != 'bot_personal_bridge' AND "
            f"lower({prefix}content) NOT LIKE 'bot personal archive reference [%]'"
        )

    def _memory_archive_ref_available_sync(self, conn: sqlite3.Connection | None = None) -> bool:
        """探测一次 `memories.is_archive_ref` 是否存在，结果缓存。"""
        available = self._archive_ref_column_available
        if available is not None:
            return available
        try:
            # 必须用 table_xinfo：table_info 不返回 VIRTUAL 生成列（hidden=2）。
            available = bool(
                (conn if conn is not None else self._conn).execute(
                    "SELECT 1 FROM pragma_table_xinfo('memories') "
                    "WHERE name='is_archive_ref'"
                ).fetchone()
            )
        except sqlite3.Error:
            available = False
        self._archive_ref_column_available = available
        return available

    def _fts_indexable_memory_sql(
        self, alias: str = "", *, conn: sqlite3.Connection | None = None
    ) -> str:
        normalized_alias = clean_text(alias, 40)
        prefix = f"{normalized_alias}." if normalized_alias else ""
        return f"{prefix}lifecycle != 'archived' AND {self._recallable_memory_sql(alias, conn=conn)}"

    def _ensure_memory_archive_ref_column_sync(self) -> None:
        """S4：老库补生成列 + 索引；新库已在建表语句里带上了。

        VIRTUAL 生成列不重写数据、不占存储，只影响读取时的表达式求值，
        所以对 8000 行的老库也是瞬间完成。
        """
        # PRAGMA table_info 不返回 VIRTUAL 生成列（hidden=2），这里必须用 xinfo，
        # 否则新库里建表语句已经带了列，还会再 ALTER 一次直接 duplicate column。
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_xinfo(memories)").fetchall()
        }
        if "is_archive_ref" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE memories ADD COLUMN is_archive_ref INTEGER "
                    "GENERATED ALWAYS AS (CASE WHEN lower(content) LIKE "
                    "'bot personal archive reference [%]' THEN 1 ELSE 0 END) VIRTUAL"
                )
            except sqlite3.OperationalError as exc:
                # 并发/旧 schema 缓存导致的重复列不算失败，索引照样补。
                if "duplicate column name" not in str(exc).lower():
                    raise
        # Drop redundant prefix index superseded by idx_memories_archive_time_order_nullif.
        self._conn.execute("DROP INDEX IF EXISTS idx_memories_archive_ref")
        time_no_updated_sql = _memory_time_sql(include_updated=False)
        existing_archive_order = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_memories_archive_time_order_nullif'"
        ).fetchone()
        if existing_archive_order is not None:
            existing_sql = str(existing_archive_order["sql"] or "").lower()
            if "created_at desc, id desc" not in existing_sql:
                self._conn.execute("DROP INDEX IF EXISTS idx_memories_archive_time_order_nullif")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_archive_time_order_nullif "
            f"ON memories(is_archive_ref, {time_no_updated_sql} DESC, created_at DESC, id DESC)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_archive_importance_time_nullif "
            f"ON memories(is_archive_ref, importance DESC, {time_no_updated_sql} DESC)"
        )
        self._archive_ref_column_available = True

    def _memory_timeline_ref_available_sync(self) -> bool:
        """探测一次 `memories.has_timeline_ref` 是否存在，结果缓存。"""
        available = self._timeline_ref_column_available
        if available is not None:
            return available
        try:
            available = bool(
                self._conn.execute(
                    "SELECT 1 FROM pragma_table_xinfo('memories') "
                    "WHERE name='has_timeline_ref'"
                ).fetchone()
            )
        except sqlite3.Error:
            available = False
        self._timeline_ref_column_available = available
        return available

    def _ensure_memory_timeline_ref_column_sync(self) -> None:
        """S5：老库补 has_timeline_ref 生成列 + 部分索引。

        时间线引用（metadata 里的 tl_ 事件 id）以前要 SELECT 全表再逐行 json.loads，
        8000 行就是 8000 次解析。生成列把「这行到底有没有时间线引用」变成整数，
        查询侧先 WHERE has_timeline_ref=1 走部分索引，只解析真正可能是引用的行。
        """
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_xinfo(memories)").fetchall()
        }
        if "has_timeline_ref" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE memories ADD COLUMN has_timeline_ref INTEGER "
                    "GENERATED ALWAYS AS (CASE WHEN metadata LIKE '%\"tl_%' "
                    "OR metadata LIKE '%timeline:tl_%' THEN 1 ELSE 0 END) VIRTUAL"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_timeline_ref "
            "ON memories(has_timeline_ref) WHERE has_timeline_ref = 1"
        )
        self._timeline_ref_column_available = True

    def _initialize_recallable_memory_view(self) -> None:
        """Expose the recall filter as a view so no query can omit it.

        ``_recallable_memory_sql`` returns a bare predicate that every caller
        has to remember to splice into its own ``WHERE`` clause, which is why
        list-style queries silently drifted away from recall queries.  The
        view carries the same rule at the data entry point instead, and is
        recreated only when its stored SQL differs from the code predicate.
        """
        expected_sql = (
            f"CREATE VIEW {self.RECALLABLE_MEMORY_VIEW} AS "
            f"SELECT * FROM memories WHERE {self._recallable_memory_sql()}"
        )
        existing = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='view' AND name=?",
            (self.RECALLABLE_MEMORY_VIEW,),
        ).fetchone()
        if existing is not None and str(existing["sql"] or "").strip() == expected_sql:
            return
        self._conn.execute(f"DROP VIEW IF EXISTS {self.RECALLABLE_MEMORY_VIEW}")
        self._conn.execute(expected_sql)

    def initialize(self) -> None:
        if self._read_only:
            with self._lock:
                memories = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                ).fetchone()
                if memories is None:
                    raise sqlite3.DatabaseError(
                        "memory database schema is missing the memories table"
                    )
                fts_row = self._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
                ).fetchone()
                self._fts_enabled = bool(fts_row)
                self._fts_uses_rowid = (
                    "memory_id" not in str(fts_row["sql"] or "").lower()
                    if fts_row is not None
                    else True
                )
                self._source_fts_enabled = bool(self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timeline_source_fts'"
                ).fetchone())
                self._knowledge_trgm_enabled = bool(self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_label_trgm'"
                ).fetchone())
                self._knowledge_cjk_fts_enabled = bool(self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_label_cjk_fts'"
                ).fetchone())
                self._reload_context_checkpoint_sessions_locked()
                self._schema_ready = True
                self._memory_archive_ref_available_sync()
            return
        with self._lock:
            try:
                page_count = int(self._conn.execute("PRAGMA page_count").fetchone()[0] or 0)
                if page_count == 0:
                    self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            except sqlite3.OperationalError:
                pass
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._apply_memory_pragmas(self._conn, role="main")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self.last_schema_backup_path = self._backup_before_schema_upgrade_sync()
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    memory_type TEXT NOT NULL,
                    subject_kind TEXT NOT NULL DEFAULT '',
                    subject_id TEXT NOT NULL DEFAULT '',
                    subject_name TEXT NOT NULL DEFAULT '',
                    subject_role TEXT NOT NULL DEFAULT '',
                    object_kind TEXT NOT NULL DEFAULT '',
                    object_id TEXT NOT NULL DEFAULT '',
                    object_name TEXT NOT NULL DEFAULT '',
                    object_role TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    subject_person_id TEXT NOT NULL DEFAULT '',
                    identity_assurance TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT '',
                    sayability TEXT NOT NULL DEFAULT '',
                    reality_level TEXT NOT NULL DEFAULT '',
                    lifecycle TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    importance REAL NOT NULL DEFAULT 0.3,
                    owner_bot_id TEXT NOT NULL DEFAULT '',
                    validity_status TEXT NOT NULL DEFAULT 'active'
                        CHECK(validity_status IN ('active','superseded','expired','archived','deleted','quarantined')),
                    valid_from TEXT NOT NULL DEFAULT '',
                    valid_to TEXT NOT NULL DEFAULT '',
                    salience REAL NOT NULL DEFAULT 0.3 CHECK(salience >= 0 AND salience <= 1),
                    durability TEXT NOT NULL DEFAULT 'normal'
                        CHECK(durability IN ('ephemeral','short','normal','durable','pinned')),
                    sensitivity TEXT NOT NULL DEFAULT 'private'
                        CHECK(sensitivity IN ('public','internal','private','restricted')),
                    reinforcement_score REAL NOT NULL DEFAULT 0
                        CHECK(reinforcement_score >= 0 AND reinforcement_score <= 1),
                    injection_count INTEGER NOT NULL DEFAULT 0 CHECK(injection_count >= 0),
                    last_injected_at TEXT NOT NULL DEFAULT '',
                    canonical_key TEXT NOT NULL DEFAULT '',
                    review_status TEXT NOT NULL DEFAULT 'auto',
                    tags TEXT NOT NULL DEFAULT '[]',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    last_accessed_at TEXT NOT NULL DEFAULT '',
                    access_count INTEGER NOT NULL DEFAULT 0,
                    source_plugin TEXT NOT NULL DEFAULT '',
                    import_batch_id TEXT NOT NULL DEFAULT '',
                    content_fingerprint TEXT NOT NULL DEFAULT '',
                    merged_count INTEGER NOT NULL DEFAULT 1,
                    supersedes_id TEXT NOT NULL DEFAULT '',
                    is_archive_ref INTEGER GENERATED ALWAYS AS (
                        CASE WHEN lower(content) LIKE 'bot personal archive reference [%]'
                             THEN 1 ELSE 0 END
                    ) VIRTUAL,
                    has_timeline_ref INTEGER GENERATED ALWAYS AS (
                        CASE WHEN metadata LIKE '%"tl_%'
                                   OR metadata LIKE '%timeline:tl_%'
                             THEN 1 ELSE 0 END
                    ) VIRTUAL
                );

                -- is_archive_ref / has_timeline_ref 的索引不在这里建：老库的
                -- memories 表还没有这两个生成列，executescript 里建索引会直接
                -- "no such column"。它们由 _ensure_memory_archive_ref_column_sync /
                -- _ensure_memory_timeline_ref_column_sync 在补列之后建（见 initialize）。
                -- 历史低选择度/冗余索引（idx_memories_scope_session / idx_memories_visibility /
                -- idx_memories_reality）已收敛清理，避免大库写入放大。

                CREATE TABLE IF NOT EXISTS identities (
                    id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL DEFAULT '',
                    entity_kind TEXT NOT NULL DEFAULT 'user',
                    entity_id TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'unknown',
                    aliases TEXT NOT NULL DEFAULT '[]',
                    profile TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(platform, entity_kind, entity_id)
                );

                -- 她心里给这个人留多大位置：一个人一行，自动算，也能被一句话改口。
                CREATE TABLE IF NOT EXISTS person_weights (
                    bot_id TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL,
                    weight INTEGER NOT NULL DEFAULT 0,
                    base REAL NOT NULL DEFAULT 0,
                    correction INTEGER NOT NULL DEFAULT 0,
                    band TEXT NOT NULL DEFAULT 'stranger',
                    source TEXT NOT NULL DEFAULT 'auto',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    components TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (bot_id, platform, user_id)
                );

                -- 记忆与人物的规范化关联索引表：不复制 memories 本体，零向量/FTS 膨胀，
                -- 让私聊摘要、个人断言与群聊摘要中的人物归属统一走复合索引查询。
                CREATE TABLE IF NOT EXISTS memory_person_links (
                    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    bot_id TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    link_role TEXT NOT NULL DEFAULT 'participant'
                        CHECK(link_role IN ('subject', 'fact_subject', 'participant')),
                    fact_excerpt TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (memory_id, user_id, link_role)
                );

                CREATE INDEX IF NOT EXISTS idx_mpl_user_bot_occ
                    ON memory_person_links(user_id, bot_id, occurred_at DESC);
                CREATE INDEX IF NOT EXISTS idx_mpl_bot_role_user
                    ON memory_person_links(bot_id, link_role, user_id);
                CREATE INDEX IF NOT EXISTS idx_mpl_memory
                    ON memory_person_links(memory_id);
                CREATE INDEX IF NOT EXISTS idx_mpl_bot_group_user
                    ON memory_person_links(bot_id, group_id, user_id, occurred_at DESC);

                -- 单人维度的共享群聊记忆解绑/屏蔽记录：忘掉某条共享群聊记忆时只解绑该人，
                -- 绝不删除其他群友共享的群聊摘要本体，也防止后续回溯重新挂回。
                CREATE TABLE IF NOT EXISTS memory_person_link_suppressions (
                    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    bot_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT 'user_forget',
                    created_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (memory_id, user_id, bot_id)
                );

                CREATE INDEX IF NOT EXISTS idx_mpls_user_bot
                    ON memory_person_link_suppressions(user_id, bot_id);

                CREATE TABLE IF NOT EXISTS timeline (
                    id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    subject_id TEXT NOT NULL DEFAULT '',
                    object_id TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    message_id TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    summarized_at TEXT NOT NULL DEFAULT '',
                    retention_class TEXT NOT NULL DEFAULT 'normal',
                    import_batch_id TEXT NOT NULL DEFAULT '',
                    source_sequence INTEGER NOT NULL DEFAULT 0,
                    bot_id TEXT NOT NULL DEFAULT '',
                    llm_checkpoint_id TEXT NOT NULL DEFAULT '',
                    checkpoint_discarded_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS session_revisions (
                    session_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL DEFAULT 0,
                    last_checkpoint_id TEXT NOT NULL DEFAULT '',
                    context_checkpoints_seen INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS summary_failures (
                    session_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL DEFAULT '',
                    start_timeline_id TEXT NOT NULL DEFAULT '',
                    end_timeline_id TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS chat_import_batches (
                    id TEXT PRIMARY KEY,
                    upload_id TEXT NOT NULL DEFAULT '',
                    source_name TEXT NOT NULL DEFAULT '',
                    source_hash TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'prepared',
                    session_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'private',
                    platform TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    user_name TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL DEFAULT '',
                    bot_name TEXT NOT NULL DEFAULT '',
                    speaker_map TEXT NOT NULL DEFAULT '{}',
                    options TEXT NOT NULL DEFAULT '{}',
                    stats TEXT NOT NULL DEFAULT '{}',
                    checkpoint_segment INTEGER NOT NULL DEFAULT 0,
                    total_segments INTEGER NOT NULL DEFAULT 0,
                    completed_segments INTEGER NOT NULL DEFAULT 0,
                    summary_memory_count INTEGER NOT NULL DEFAULT 0,
                    important_event_count INTEGER NOT NULL DEFAULT 0,
                    relationship_observation_count INTEGER NOT NULL DEFAULT 0,
                    backup_path TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS chat_import_segments (
                    id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL DEFAULT '',
                    segment_index INTEGER NOT NULL DEFAULT 0,
                    start_at TEXT NOT NULL DEFAULT '',
                    end_at TEXT NOT NULL DEFAULT '',
                    local_date TEXT NOT NULL DEFAULT '',
                    message_ids TEXT NOT NULL DEFAULT '[]',
                    transcript TEXT NOT NULL DEFAULT '',
                    char_count INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result TEXT NOT NULL DEFAULT '{}',
                    summary_memory_id TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(batch_id, segment_index)
                );

                CREATE TABLE IF NOT EXISTS relationship_edges (
                    id TEXT PRIMARY KEY,
                    subject_kind TEXT NOT NULL DEFAULT '',
                    subject_id TEXT NOT NULL DEFAULT '',
                    subject_name TEXT NOT NULL DEFAULT '',
                    object_kind TEXT NOT NULL DEFAULT '',
                    object_id TEXT NOT NULL DEFAULT '',
                    object_name TEXT NOT NULL DEFAULT '',
                    relation_type TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'internal',
                    evidence TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    review_status TEXT NOT NULL DEFAULT 'auto',
                    source_memory_id TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(subject_kind, subject_id, object_kind, object_id, relation_type, scope, session_id)
                );

                CREATE INDEX IF NOT EXISTS idx_relationship_edges_subject
                    ON relationship_edges(subject_kind, subject_id, relation_type);
                CREATE INDEX IF NOT EXISTS idx_relationship_edges_object
                    ON relationship_edges(object_kind, object_id, relation_type);

                CREATE TABLE IF NOT EXISTS knowledge_nodes (
                    id TEXT PRIMARY KEY,
                    node_type TEXT NOT NULL DEFAULT '',
                    node_key TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    owner_bot_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(node_type, node_key, scope, session_id)
                );

                CREATE TABLE IF NOT EXISTS knowledge_edges (
                    id TEXT PRIMARY KEY,
                    source_node_id TEXT NOT NULL DEFAULT '',
                    target_node_id TEXT NOT NULL DEFAULT '',
                    relation_type TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    owner_bot_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT '',
                    source_memory_id TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    review_status TEXT NOT NULL DEFAULT 'auto',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(source_node_id, target_node_id, relation_type, source_memory_id)
                );

                CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_lookup
                    ON knowledge_nodes(scope, session_id, node_type, label);
                CREATE INDEX IF NOT EXISTS idx_knowledge_edges_source
                    ON knowledge_edges(source_node_id, relation_type);
                CREATE INDEX IF NOT EXISTS idx_knowledge_edges_target
                    ON knowledge_edges(target_node_id, relation_type);

                CREATE TABLE IF NOT EXISTS cross_window_threads (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'open',
                    from_session TEXT NOT NULL DEFAULT '',
                    to_session TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'shareable',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS memory_image_assets (
                    id TEXT PRIMARY KEY,
                    content_sha256 TEXT NOT NULL DEFAULT '',
                    dhash64 TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    owner_bot_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'private_pair',
                    caption TEXT NOT NULL DEFAULT '',
                    embedding_blob BLOB,
                    linked_memory_ids_json TEXT NOT NULL DEFAULT '[]',
                    seen_count INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL DEFAULT '',
                    last_seen_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_mia_scope_dhash
                    ON memory_image_assets(owner_bot_id, persona_id, scope, group_id, session_id, dhash64);
                CREATE INDEX IF NOT EXISTS idx_mia_sha256
                    ON memory_image_assets(content_sha256);
                CREATE INDEX IF NOT EXISTS idx_mia_last_seen
                    ON memory_image_assets(last_seen_at DESC);

                CREATE TABLE IF NOT EXISTS review_queue (
                    id TEXT PRIMARY KEY,
                    memory_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(memory_id, reason)
                );

                CREATE TABLE IF NOT EXISTS injection_logs (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    query TEXT NOT NULL DEFAULT '',
                    selected_memory_ids TEXT NOT NULL DEFAULT '[]',
                    blocked_reasons TEXT NOT NULL DEFAULT '[]',
                    retrieval_info TEXT NOT NULL DEFAULT '{}',
                    injection_chars INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS import_batches (
                    id TEXT PRIMARY KEY,
                    source_plugin TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT '',
                    stats TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS livingmemory_claim_batches (
                    batch_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'applied',
                    created_at TEXT NOT NULL DEFAULT '',
                    reverted_at TEXT NOT NULL DEFAULT '',
                    claimed_count INTEGER NOT NULL DEFAULT 0,
                    target_json TEXT NOT NULL DEFAULT '{}',
                    backup_path TEXT NOT NULL DEFAULT '',
                    backup_file TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS livingmemory_claim_batch_items (
                    batch_id TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    before_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (batch_id, memory_id)
                );

                CREATE INDEX IF NOT EXISTS idx_lm_claim_items_batch
                    ON livingmemory_claim_batch_items(batch_id);

                CREATE TABLE IF NOT EXISTS memory_acl_rules (
                    id TEXT PRIMARY KEY,
                    owner_scope TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    reader_scope TEXT NOT NULL DEFAULT '',
                    reader_id TEXT NOT NULL DEFAULT '',
                    effect TEXT NOT NULL DEFAULT 'allow',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(owner_scope, owner_id, reader_scope, reader_id)
                );

                CREATE TABLE IF NOT EXISTS memory_acl_policies (
                    id TEXT PRIMARY KEY,
                    window_scope TEXT NOT NULL DEFAULT '',
                    window_id TEXT NOT NULL DEFAULT '',
                    read_mode TEXT NOT NULL DEFAULT 'whitelist',
                    share_mode TEXT NOT NULL DEFAULT 'whitelist',
                    capture_enabled INTEGER CHECK(capture_enabled IS NULL OR capture_enabled IN (0, 1)),
                    recall_enabled INTEGER CHECK(recall_enabled IS NULL OR recall_enabled IN (0, 1)),
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(window_scope, window_id)
                );

                CREATE TABLE IF NOT EXISTS memory_embeddings (
                    memory_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL DEFAULT '',
                    text_hash TEXT NOT NULL DEFAULT '',
                    dimension INTEGER NOT NULL DEFAULT 0,
                    vector TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(memory_id, provider_id)
                );

                CREATE TABLE IF NOT EXISTS emotion_events (
                    event_id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    trace_id TEXT NOT NULL DEFAULT '',
                    producer_plugin TEXT NOT NULL DEFAULT '',
                    origin_kind TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    actor_ref TEXT NOT NULL DEFAULT '{}',
                    target_ref TEXT NOT NULL DEFAULT '{}',
                    quoted_target_ref TEXT NOT NULL DEFAULT '{}',
                    event_type TEXT NOT NULL DEFAULT 'neutral',
                    intensity REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    valence_hint REAL NOT NULL DEFAULT 0,
                    arousal_hint REAL NOT NULL DEFAULT 0,
                    vulnerability_hint REAL NOT NULL DEFAULT 0,
                    source_rule TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    payload_hash TEXT NOT NULL DEFAULT '',
                    privacy_level TEXT NOT NULL DEFAULT 'redacted',
                    applied_interaction TEXT NOT NULL DEFAULT '',
                    applied_energy_delta REAL NOT NULL DEFAULT 0,
                    correction_of TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'observed',
                    reason_codes TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(event_id, revision)
                );

                CREATE TABLE IF NOT EXISTS emotion_event_deliveries (
                    event_id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    consumer_id TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    first_delivered_at TEXT NOT NULL DEFAULT '',
                    last_delivered_at TEXT NOT NULL DEFAULT '',
                    acked_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(event_id, revision, consumer_id),
                    FOREIGN KEY(event_id, revision)
                        REFERENCES emotion_events(event_id, revision)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS portrait_people (
                    person_id TEXT PRIMARY KEY,
                    resolved_identity_key TEXT NOT NULL DEFAULT '',
                    projection_revision INTEGER NOT NULL DEFAULT 0,
                    identity_assurance TEXT NOT NULL DEFAULT '',
                    profile_status TEXT NOT NULL DEFAULT '',
                    capability_summary TEXT NOT NULL DEFAULT '{}',
                    portrait_revision INTEGER NOT NULL DEFAULT 0,
                    last_synced_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_scope_capabilities (
                    person_id TEXT NOT NULL DEFAULT '',
                    source_scope TEXT NOT NULL DEFAULT '',
                    capability_summary TEXT NOT NULL DEFAULT '{}',
                    projection_revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(person_id, source_scope)
                );

                CREATE TABLE IF NOT EXISTS portrait_evidence (
                    evidence_hash TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    origin_identity_key TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    statement_fingerprint TEXT NOT NULL DEFAULT '',
                    context_refs TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_facts (
                    id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    dimension TEXT NOT NULL DEFAULT '',
                    normalized_claim_hash TEXT NOT NULL DEFAULT '',
                    claim_summary TEXT NOT NULL DEFAULT '',
                    portrait_tier TEXT NOT NULL DEFAULT '',
                    producer_kind TEXT NOT NULL DEFAULT '',
                    producer_version TEXT NOT NULL DEFAULT '',
                    derivation_kind TEXT NOT NULL DEFAULT '',
                    epistemic_status TEXT NOT NULL DEFAULT '',
                    source_scope TEXT NOT NULL DEFAULT '',
                    usable_scope TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0,
                    sensitivity TEXT NOT NULL DEFAULT 'high',
                    status TEXT NOT NULL DEFAULT 'active',
                    evidence_hashes TEXT NOT NULL DEFAULT '[]',
                    context_refs TEXT NOT NULL DEFAULT '[]',
                    first_evidence_at TEXT NOT NULL DEFAULT '',
                    last_evidence_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    supersedes_id TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    operation_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(person_id, dimension, normalized_claim_hash, portrait_tier, source_scope)
                );

                CREATE TABLE IF NOT EXISTS portrait_suppressions (
                    suppression_key TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    dimension TEXT NOT NULL DEFAULT '',
                    normalized_claim_hash TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    actor TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    origin_identity_key TEXT NOT NULL DEFAULT '',
                    operation_id TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    revoked_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_operations (
                    operation_id TEXT PRIMARY KEY,
                    operation_kind TEXT NOT NULL DEFAULT '',
                    payload_hash TEXT NOT NULL DEFAULT '',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    state TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS profile_repair_operations (
                    operation_id TEXT PRIMARY KEY,
                    rule_version TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT '',
                    backup_path TEXT NOT NULL DEFAULT '',
                    plan_fingerprint TEXT NOT NULL DEFAULT '',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    result TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_learning_queue (
                    queue_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    fact_id TEXT NOT NULL DEFAULT '',
                    evidence_hash TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(person_id, fact_id, evidence_hash)
                );

                CREATE TABLE IF NOT EXISTS portrait_daily_runs (
                    person_id TEXT NOT NULL DEFAULT '',
                    run_day TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    successes INTEGER NOT NULL DEFAULT 0,
                    last_code TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(person_id, run_day)
                );

                CREATE TABLE IF NOT EXISTS identity_relations (
                    platform TEXT NOT NULL DEFAULT '',
                    entity_kind TEXT NOT NULL DEFAULT 'user',
                    entity_id TEXT NOT NULL DEFAULT '',
                    owner_bot_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    relation_label TEXT NOT NULL DEFAULT '',
                    relation_address TEXT NOT NULL DEFAULT '',
                    relation_note TEXT NOT NULL DEFAULT '',
                    relation_source TEXT NOT NULL DEFAULT '',
                    relation_seen_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (platform, entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id)
                );

                CREATE INDEX IF NOT EXISTS idx_identity_relations_lookup
                    ON identity_relations(entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id);

                """
            )
            self._repair_internal_control_tables_sync()
            pre_memory_indexes = self._table_index_names_sync("memories")
            pre_timeline_indexes = self._table_index_names_sync("timeline")
            pre_knowledge_indexes = self._table_index_names_sync("knowledge_nodes")
            pre_embedding_indexes = self._table_index_names_sync("memory_embeddings")
            pre_injection_log_indexes = self._table_index_names_sync("injection_logs")
            pre_mpl_indexes = self._table_index_names_sync("memory_person_links")
            self._ensure_memory_columns_sync()
            try:
                # 旧库第一次启动时补一次"轻重"；失败也只警告，不能挡住她开机。
                self._backfill_memory_tier_sync()
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 旧记忆轻重补档失败（下次启动再试）: %s", exc
                )
            self._ensure_timeline_columns_sync()
            self._ensure_acl_columns_sync()
            self._ensure_portrait_columns_sync()
            self._ensure_injection_log_columns_sync()
            self._ensure_knowledge_graph_columns_sync()
            self._ensure_memory_fts_sync()
            self._ensure_knowledge_trgm_sync()
            self._ensure_knowledge_cjk_fts_sync()
            self._remove_legacy_redaction_tracking_triggers_sync()
            self._ensure_retrieval_revision_sync()
            self._ensure_vector_corpus_delta_sync()
            self._ensure_source_query_indexes_sync()
            self._reconcile_fts_needs_rebuild_sync()
            from ..source_watches import initialize as initialize_life_source_watches
            initialize_life_source_watches(self._conn)
            from ..source_capture import initialize as initialize_capture
            initialize_capture(self._conn)
            from ..source_semantic import initialize as initialize_source_semantic
            initialize_source_semantic(self._conn)
            from ..shadow_embedding import initialize_shadow_embedding_tables
            initialize_shadow_embedding_tables(self._conn)
            from ..external_api import initialize as initialize_external_api
            initialize_external_api(self._conn)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_correction_receipts (
                    scope_ref TEXT NOT NULL, correction_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL, receipt TEXT NOT NULL,
                    PRIMARY KEY(scope_ref, correction_id)
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_fingerprint ON memories(content_fingerprint)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_atom_domain "
                "ON memories(owner_bot_id, platform, scope, validity_status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_validity_time "
                "ON memories(validity_status, valid_from, valid_to)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_canonical_key "
                "ON memories(canonical_key)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_summary ON timeline(session_id, summarized_at, occurred_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized "
                "ON timeline(session_id, scope, occurred_at, created_at) WHERE summarized_at=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_session_checkpoint "
                "ON timeline(session_id, llm_checkpoint_id) WHERE llm_checkpoint_id!=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_checkpoint_discarded "
                "ON timeline(id) WHERE checkpoint_discarded_at!=''"
            )
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_subject_recent")
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_object_recent")
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_scope_recent")
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_session_recent")
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_retention")
            try:
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_timeline_retention_prune "
                    "ON timeline(COALESCE(julianday(NULLIF(occurred_at, '')), "
                    "julianday(NULLIF(created_at, '')), 0)) "
                    "WHERE summarized_at!='' AND retention_class!='historical_archive'"
                )
            except sqlite3.OperationalError:
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_timeline_retention_prune "
                    "ON timeline(occurred_at, created_at) "
                    "WHERE summarized_at!='' AND retention_class!='historical_archive'"
                )
            self._conn.execute("DROP INDEX IF EXISTS idx_memories_content")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_type_lifecycle "
                "ON memories(memory_type, lifecycle, review_status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_updated "
                "ON knowledge_nodes(updated_at DESC, id, label, scope, session_id, group_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_scope_session_updated "
                "ON knowledge_nodes(scope, session_id, updated_at DESC, id DESC, label)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized_retention_prune "
                "ON timeline(COALESCE(NULLIF(occurred_at, ''), created_at) ASC) "
                "WHERE summarized_at='' AND retention_class!='historical_archive'"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_identities_entity_id ON identities(entity_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_person_weights_user_id ON person_weights(user_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_review_queue_status_created "
                "ON review_queue(status, created_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cross_window_threads_status_to_updated "
                "ON cross_window_threads(status, to_session, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_import_batch ON timeline(import_batch_id, source_sequence)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_injection_logs_created ON injection_logs(created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_injection_logs_session_created "
                "ON injection_logs(session_id, created_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_injection_logs_bot_created "
                "ON injection_logs(bot_id, created_at DESC)"
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_timeline_dedupe_key ON timeline(dedupe_key) WHERE dedupe_key!=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_summary_failures_updated ON summary_failures(updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_import_batches_state ON chat_import_batches(state, updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_import_segments_state ON chat_import_segments(batch_id, status, segment_index)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_import_batch ON memories(import_batch_id, memory_type)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_acl_owner ON memory_acl_rules(owner_scope, owner_id, enabled)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_acl_reader ON memory_acl_rules(reader_scope, reader_id, enabled)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_acl_policy_window ON memory_acl_policies(window_scope, window_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_provider ON memory_embeddings(provider_id, updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_provider_dim "
                "ON memory_embeddings(provider_id, dimension)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_trace ON emotion_events(trace_id, revision)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_session ON emotion_events(bot_id, scope, session_id, occurred_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_delivery_domain "
                "ON emotion_events(bot_id, scope, platform, occurred_at DESC, event_id DESC, revision DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_dedupe ON emotion_events(dedupe_key, event_type)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_event_deliveries_pending "
                "ON emotion_event_deliveries(consumer_id, acked_at, last_delivered_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_evidence_person ON portrait_evidence(person_id, created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_facts_person ON portrait_facts(person_id, status, sensitivity, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_scope_capabilities_person "
                "ON portrait_scope_capabilities(person_id, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_suppressions_person ON portrait_suppressions(person_id, status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_learning_queue_person ON portrait_learning_queue(person_id, state, updated_at)"
            )
            # c1: 画像治理/修复按 fact_id 逐条查询，原无索引导致逐 fact 全表扫描
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_learning_queue_fact "
                "ON portrait_learning_queue(fact_id, state)"
            )
            # c2: 回滚/删除按 source_memory_id 批量 IN 查询，原无索引导致全表扫描
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_relationship_edges_source_memory "
                "ON relationship_edges(source_memory_id)"
            )
            self._ensure_full_knowledge_edges_source_memory_index_sync()
            # c3: 仅按 session_id 过滤 emotion 事件时现有索引（前缀 bot_id）无法命中；
            #     修复与上方 idx_emotion_events_session 的重名碰撞。
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_session_only "
                "ON emotion_events(session_id, occurred_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_session_message_id "
                "ON timeline(session_id, message_id)"
            )
            event_time_sql = _timeline_time_sql()
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized_event_time "
                f"ON timeline(session_id, scope, {event_time_sql} ASC, created_at ASC, id ASC) "
                "WHERE summarized_at=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized_session_time "
                f"ON timeline(session_id, {event_time_sql} ASC, created_at ASC, id ASC) "
                "WHERE summarized_at=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_session_event_time "
                f"ON timeline(session_id, scope, {event_time_sql}, created_at, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_scope_event_time "
                f"ON timeline(scope, {event_time_sql}, created_at, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_event_time_order "
                f"ON timeline({event_time_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_subject_event_time "
                f"ON timeline(scope, session_id, subject_id, {event_time_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_object_event_time "
                f"ON timeline(scope, session_id, object_id, {event_time_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_cross_window_subject "
                f"ON timeline(scope, subject_id, event_type, {event_time_sql} DESC, created_at DESC, id DESC)"
            )
            # #47: 时间窗候选查询把列包进 julianday()，普通列索引对表达式无效，
            #      只能全表扫描。给三列各建一个表达式索引，谓词才能走索引。
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_jd_occurred "
                "ON memories(julianday(occurred_at))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_jd_created "
                "ON memories(julianday(created_at))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_jd_updated "
                "ON memories(julianday(updated_at))"
            )
            # 清理已实证严格冗余或已废弃的 memories 索引，降低写放大：
            # - idx_memories_session_id：被 idx_memories_session_order 严格左前缀覆盖；
            # - idx_memories_time_order_nullif：被 idx_memories_list_order 严格左前缀覆盖；
            # - idx_memories_time_order：旧的无 NULLIF 表达式僵尸索引，已无任何查询使用；
            # - idx_memories_reality / idx_memories_visibility / idx_memories_candidate /
            #   idx_memories_updated_at：无热路径查询使用（分别由 idx_memories_type_lifecycle、
            #   idx_memories_archive_importance_time_nullif、idx_memories_session_order 等覆盖）；
            # - idx_memories_scope_session / idx_memories_profile_domain：被
            #   idx_memories_session_order + idx_memories_scope_{group,subject,object,list}_order 覆盖；
            # - idx_memories_subject_person：被 idx_memories_scope_person_order 覆盖；
            # - idx_memories_type_review_created：被 idx_memories_type_lifecycle 覆盖；
            # - idx_memories_archive_ref：被 idx_memories_archive_{time,importance_time}_order_nullif 覆盖。
            for redundant_idx in (
                "idx_memories_session_id",
                "idx_memories_time_order_nullif",
                "idx_memories_time_order",
                "idx_memories_reality",
                "idx_memories_visibility",
                "idx_memories_candidate",
                "idx_memories_scope_session",
                "idx_memories_created_at",
                "idx_memories_updated_at",
                "idx_memories_archive_ref",
                "idx_memories_subject_person",
                "idx_memories_type_review_created",
                "idx_memories_profile_domain",
            ):
                self._conn.execute(f"DROP INDEX IF EXISTS {redundant_idx}")
            time_no_updated_sql = _memory_time_sql(include_updated=False)
            time_with_updated_sql = _memory_time_sql(include_updated=True)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_list_order "
                f"ON memories({time_no_updated_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_bitemporal_window "
                "ON memories(julianday(valid_from), julianday(valid_to)) "
                "WHERE valid_from != '' AND valid_to != ''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_validity_list_order "
                f"ON memories(validity_status, {time_no_updated_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_list_order "
                f"ON memories(scope, {time_no_updated_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_user_subject_active "
                "ON memories(subject_id, owner_bot_id, durability, importance DESC, occurred_at DESC) "
                "WHERE subject_kind='user' AND lifecycle!='archived'"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_updated "
                "ON knowledge_edges(updated_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_empty_content "
                "ON timeline(id) "
                "WHERE trim(COALESCE(content,''),char(9)||char(10)||char(13)||' ')=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_time_order_updated_nullif "
                f"ON memories({time_with_updated_sql})"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_session_order "
                f"ON memories(session_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_group_order "
                f"ON memories(scope, group_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_subject_order "
                f"ON memories(scope, subject_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_object_order "
                f"ON memories(scope, object_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_person_order "
                "ON memories(scope, visibility, subject_person_id, identity_assurance, "
                f"importance DESC, {time_with_updated_sql} DESC)"
            )
            # c5: emotion 投递查询使用 LOWER(scope) 导致 scope 列索引失效，
            #     用表达式索引精确匹配 LOWER(scope) 谓词
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_delivery_scope "
                "ON emotion_events(bot_id, LOWER(scope), platform)"
            )
            self._ensure_memory_archive_ref_column_sync()
            self._ensure_memory_timeline_ref_column_sync()
            self._refresh_memories_stats_if_needed_sync(pre_memory_indexes)
            self._refresh_timeline_stats_if_needed_sync(pre_timeline_indexes)
            self._refresh_knowledge_nodes_stats_if_needed_sync(pre_knowledge_indexes)
            self._refresh_table_stats_if_needed_sync(
                "memory_embeddings",
                pre_embedding_indexes,
                {"idx_memory_embeddings_provider_dim"},
            )
            self._refresh_table_stats_if_needed_sync(
                "injection_logs",
                pre_injection_log_indexes,
                {"idx_injection_logs_session_created"},
            )
            _run_bounded_pragma_optimize(self._conn)
            self._redact_existing_sensitive_rows_sync()
            self._cleanup_placeholder_memory_indexes_sync()
            self._conn.execute(
                """INSERT INTO schema_metadata(key,value,updated_at) VALUES('schema_version',?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (self.SCHEMA_VERSION, utc_now()),
            )
            if self._plugin_version:
                self._conn.execute(
                    """INSERT INTO schema_metadata(key,value,updated_at) VALUES('last_backup_plugin_version',?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (self._plugin_version, utc_now()),
                )
            self._initialize_summary_batches()
            self._initialize_recallable_memory_view()
            from ..mutation_ledger import ensure_mutation_ledger_schema_sync

            ensure_mutation_ledger_schema_sync(self._conn)
            self._conn.commit()
            try:
                from ..proactive_identity_repair import run_startup_auto_heal_sync

                heal_report = run_startup_auto_heal_sync(self)
                if not heal_report.get("skipped") and int(heal_report.get("affected_total") or 0) > 0:
                    logger.info(
                        "[MemoryCompanion] 启动自动无损修复主动消息身份完成: "
                        "proactive=%s summaries=%s text_restored=%s kg_nodes=%s timeline=%s",
                        heal_report.get("proactive_messages_rebound", 0),
                        heal_report.get("summaries_repaired", 0),
                        heal_report.get("summaries_text_restored", 0),
                        heal_report.get("kg_nodes_repaired", 0),
                        heal_report.get("timeline_presettled", 0),
                    )
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 启动自动无损修复主动消息身份失败（不影响正常启动）: %s",
                    exc,
                )
            self._migrate_summary_batch_retry_state_sync()
            self.rebuild_acl_projection_sync()
            self._acl_projection_revision = self._memory_revision_sync()
            self._reload_context_checkpoint_sessions_locked()
            # From here on a reconnect must find this schema, never a fresh file.
            self._schema_ready = True
        try:
            # 0-Token 幂等历史回溯：分批 500 条提交并让出锁，打通群聊人物记忆关联。
            backfill_report = self.backfill_memory_person_links_sync(
                force=False,
                refresh_weights=True,
            )
            if not backfill_report.get("skipped") and int(backfill_report.get("links_written") or 0) > 0:
                logger.info(
                    "[MemoryCompanion] 群聊人物记忆关联历史回溯完成: memories=%s group_summaries=%s/%s links=%s weights_refreshed=%s",
                    backfill_report.get("memories_scanned", 0),
                    backfill_report.get("group_summaries_linked", 0),
                    backfill_report.get("group_summaries_scanned", 0),
                    backfill_report.get("links_written", 0),
                    backfill_report.get("weights_refreshed", 0),
                )
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 人物记忆关联回溯失败（不影响正常启动，下次启动重试）: %s",
                exc,
            )
        with self._lock:
            self._refresh_table_stats_if_needed_sync(
                "memory_person_links",
                pre_mpl_indexes,
                {"idx_mpl_user_bot_occ", "idx_mpl_bot_role_user", "idx_mpl_memory"},
            )
            self._conn.commit()
        try:
            # 旧库升级后若分量表仍为空，先按已有记忆与关联把每个人的分量算出来。
            seeded = self._seed_person_weights_if_empty_sync(500)
            if seeded:
                logger.info(
                    "[MemoryCompanion] 旧记忆里的 %s 个人已先算好分量（人物面板直接能看）",
                    seeded,
                )
        except Exception as exc:
            logger.warning(
                "[MemoryCompanion] 旧记忆分量初始化失败（不影响记忆本身）: %s", exc
            )

    def _table_index_names_sync(self, table_name: str) -> set[str]:
        return {
            row["name"]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?",
                (table_name,),
            ).fetchall()
        }

    def _refresh_table_stats_if_needed_sync(
        self,
        table_name: str,
        pre_indexes: set[str],
        required_stats: set[str],
    ) -> None:
        """Run ANALYZE on a table only when indexes were newly added or stats are missing."""
        if table_name not in {
            "memories",
            "timeline",
            "knowledge_nodes",
            "memory_embeddings",
            "injection_logs",
            "memory_person_links",
        }:
            raise ValueError(f"Unsupported stats refresh table: {table_name}")
        post_indexes = self._table_index_names_sync(table_name)
        needs_analyze = bool(post_indexes - pre_indexes)
        if not needs_analyze:
            try:
                has_rows = (
                    self._conn.execute(f"SELECT 1 FROM {table_name} LIMIT 1").fetchone()
                    is not None
                )
                if has_rows:
                    stat_table = self._conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
                    ).fetchone()
                    if stat_table is None:
                        needs_analyze = True
                    else:
                        analyzed_indexes = {
                            row["idx"]
                            for row in self._conn.execute(
                                "SELECT idx FROM sqlite_stat1 WHERE tbl=?",
                                (table_name,),
                            ).fetchall()
                        }
                        needs_analyze = not required_stats.issubset(analyzed_indexes)
            except sqlite3.OperationalError:
                needs_analyze = True
        if not needs_analyze:
            return
        try:
            self._conn.execute(f"PRAGMA analysis_limit={DEFAULT_SQLITE_ANALYSIS_LIMIT}")
        except sqlite3.OperationalError:
            pass
        try:
            self._conn.execute(f"ANALYZE {table_name}")
        except sqlite3.OperationalError:
            # 只读快照/离线工具打开老库时 sqlite_stat1 不可写，忽略即可。
            pass

    def _refresh_memories_stats_if_needed_sync(self, pre_memory_indexes: set[str]) -> None:
        """Run ANALYZE memories only when indexes were newly added or stats are missing."""
        required_stats = {
            "idx_memories_session_order",
            "idx_memories_list_order",
            "idx_memories_validity_list_order",
            "idx_memories_time_order_updated_nullif",
            "idx_memories_archive_time_order_nullif",
            "idx_memories_archive_importance_time_nullif",
        }
        try:
            has_bitemporal_rows = (
                self._conn.execute(
                    "SELECT 1 FROM memories WHERE valid_from != '' AND valid_to != '' LIMIT 1"
                ).fetchone()
                is not None
            )
            if has_bitemporal_rows:
                required_stats.add("idx_memories_bitemporal_window")
        except sqlite3.OperationalError:
            pass
        self._refresh_table_stats_if_needed_sync(
            "memories",
            pre_memory_indexes,
            required_stats,
        )

    def _refresh_knowledge_nodes_stats_if_needed_sync(self, pre_knowledge_indexes: set[str]) -> None:
        """Run ANALYZE knowledge_nodes only when indexes were newly added or stats are missing."""
        self._refresh_table_stats_if_needed_sync(
            "knowledge_nodes",
            pre_knowledge_indexes,
            {
                "idx_knowledge_nodes_scope_session_updated",
            },
        )

    def _refresh_timeline_stats_if_needed_sync(self, pre_timeline_indexes: set[str]) -> None:
        """Run ANALYZE timeline only when indexes were newly added or stats are missing."""
        self._refresh_table_stats_if_needed_sync(
            "timeline",
            pre_timeline_indexes,
            {
                "idx_timeline_session_event_time",
                "idx_timeline_scope_event_time",
                "idx_timeline_subject_event_time",
                "idx_timeline_object_event_time",
                "idx_timeline_unsummarized",
            },
        )

    def _cleanup_placeholder_memory_indexes_sync(self) -> int:
        """Remove historical placeholder entries from recall-only indexes.

        The memory rows themselves are intentionally retained because the
        Bot Personal bridge reads their structured metadata.  Deleting stale
        FTS/vector entries is sufficient to keep ordinary recall clean and is
        safe to repeat during startup.
        """
        if self._memory_archive_ref_available_sync():
            rows = self._conn.execute(
                "SELECT rowid AS _rid, id FROM memories "
                "WHERE is_archive_ref=1 OR source_plugin='bot_personal_bridge'"
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT rowid AS _rid, id FROM memories WHERE NOT ({self._recallable_memory_sql()})"
            ).fetchall()
        pairs = [
            (int(row["_rid"]), clean_text(row["id"], 120))
            for row in rows
            if clean_text(row["id"], 120)
        ]
        if not pairs:
            return 0
        deleted = 0
        for index in range(0, len(pairs), 500):
            chunk = pairs[index : index + 500]
            chunk_ids = [mid for _rid, mid in chunk]
            chunk_rids = [rid for rid, _mid in chunk]
            marks = ",".join("?" for _ in chunk_ids)
            deleted += int(
                self._conn.execute(
                    f"DELETE FROM memory_embeddings WHERE memory_id IN ({marks})",
                    chunk_ids,
                ).rowcount
                or 0
            )
            if self._fts_enabled:
                if self._fts_uses_rowid:
                    self._conn.execute(
                        f"DELETE FROM memory_fts WHERE rowid IN ({marks})",
                        chunk_rids,
                    )
                else:
                    self._conn.execute(
                        f"DELETE FROM memory_fts WHERE memory_id IN ({marks})",
                        chunk_ids,
                    )
        return deleted

    def _read_schema_meta_value_locked(self, key: str) -> str:
        schema_columns = self._table_column_names_sync("schema_metadata")
        if schema_columns != {"key", "value", "updated_at"}:
            return ""
        row = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?",
            (key,),
        ).fetchone()
        return clean_text(row["value"], 120) if row is not None else ""

    def _backup_before_schema_upgrade_sync(self) -> str:
        """Create a verified rollback snapshot before schema migrations or plugin version changes.

        Fail-closed: if the backup or its ``PRAGMA integrity_check`` fails, this
        method raises so ``initialize()`` aborts before mutating the database schema.
        """
        tables = {
            clean_text(row["name"], 160)
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if not tables:
            return ""

        existing_schema_version = self._read_schema_meta_value_locked("schema_version")
        needs_migration = existing_schema_version != self.SCHEMA_VERSION
        stored_plugin_version = self._read_schema_meta_value_locked("last_backup_plugin_version")
        version_changed = bool(self._plugin_version) and stored_plugin_version != self._plugin_version

        if not needs_migration and not version_changed:
            return ""

        trigger = "pre_migration" if needs_migration else "version_upgrade"
        note = (
            f"schema {existing_schema_version or 'legacy'} -> {self.SCHEMA_VERSION}"
            if needs_migration
            else f"plugin {stored_plugin_version or 'unknown'} -> {self._plugin_version}"
        )
        created = self.backup_manager.create_backup(
            self._conn,
            trigger=trigger,
            plugin_version=self._plugin_version,
            schema_version=existing_schema_version or "legacy",
            note=note,
            auto_prune=True,
            max_total_mb=self._backup_max_total_mb,
            retention_days=self._backup_retention_days,
        )
        return str(created["path"])

    def _table_column_names_sync(self, table: str) -> set[str]:
        return {
            clean_text(row["name"], 160)
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }

    def _repair_internal_control_tables_sync(self) -> None:
        """Canonicalize disposable control tables left by interrupted/foreign upgrades.

        schema_metadata 里存着 schema_version 和一整排 backfill marker，丢了下次
        启动就要重做全库备份 + 全表回填。所以这里不走裸 DROP：先在旧表旁边建好
        新表、把旧表所有行复制过去、再原子替换掉旧表；两处重建整段包在一个事务
        里，异常整体回滚。DROP 之前还会把旧行读进内存，万一回滚也救不回来，就
        照着内存快照把 marker 原样补回去——任何时刻已有的 key 都不能少一条。
        """

        schema_columns = self._table_column_names_sync("schema_metadata")
        revision_columns = self._table_column_names_sync("retrieval_revision")
        schema_needs_repair = bool(schema_columns) and schema_columns != {
            "key",
            "value",
            "updated_at",
        }
        revision_needs_repair = bool(revision_columns) and revision_columns != {
            "singleton",
            "revision",
        }
        if not schema_needs_repair and not revision_needs_repair:
            return

        # DROP 之前先把旧内容完整读进内存：事务/回滚万一失效，还能照着写回。
        schema_snapshot = (
            [
                dict(row)
                for row in self._conn.execute("SELECT * FROM schema_metadata").fetchall()
            ]
            if schema_needs_repair
            else []
        )
        revision_snapshot = (
            [
                dict(row)
                for row in self._conn.execute("SELECT * FROM retrieval_revision").fetchall()
            ]
            if revision_needs_repair
            else []
        )
        try:
            with self._transaction_sync():
                if schema_needs_repair:
                    self._rebuild_schema_metadata_sync(schema_snapshot)
                if revision_needs_repair:
                    self._rebuild_retrieval_revision_sync(revision_snapshot)
        except BaseException:
            # 事务已回滚；若连回滚都没能留下旧表（例如 DDL 被隐式提交），
            # 就用上面的内存快照把 marker 补回原表，宁可多写也不丢一条。
            self._restore_schema_metadata_snapshot_sync(schema_snapshot, schema_columns)
            self._restore_retrieval_revision_snapshot_sync(
                revision_snapshot, revision_columns
            )
            raise

    @staticmethod
    def _control_cell_text(value: Any, limit: int = 0) -> str:
        """Coerce a legacy control-table cell to text without losing content."""

        if value is None:
            return ""
        if isinstance(value, bytes):
            text = value.decode("utf-8", "replace")
        elif isinstance(value, str):
            text = value
        else:
            text = str(value)
        return clean_text(text, limit) if limit else text

    def _rebuild_schema_metadata_sync(self, snapshot: list[dict[str, Any]]) -> None:
        """Copy every legacy key into a freshly created canonical table, then swap."""

        seen: set[str] = set()
        canonical: list[tuple[str, str, str]] = []
        for row in snapshot:
            key = self._control_cell_text(
                row.get("key") if "key" in row else row.get("name"), 160
            )
            if not key or key in seen:
                continue
            seen.add(key)
            canonical.append(
                (
                    key,
                    self._control_cell_text(row.get("value")),
                    self._control_cell_text(row.get("updated_at")),
                )
            )
        self._conn.execute("DROP TABLE IF EXISTS schema_metadata_repaired")
        self._conn.execute(
            """
            CREATE TABLE schema_metadata_repaired (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._conn.executemany(
            "INSERT INTO schema_metadata_repaired(key,value,updated_at) VALUES(?,?,?)",
            canonical,
        )
        self._conn.execute("DROP TABLE schema_metadata")
        self._conn.execute(
            "ALTER TABLE schema_metadata_repaired RENAME TO schema_metadata"
        )

    def _rebuild_retrieval_revision_sync(self, snapshot: list[dict[str, Any]]) -> None:
        """Keep the revision counter across the table swap (it only has one row)."""

        remembered_revision = 0
        for row in snapshot:
            if str(row.get("singleton", 1)).strip() not in {"", "1"}:
                continue
            try:
                remembered_revision = max(0, int(row.get("revision") or 0))
            except (TypeError, ValueError):
                remembered_revision = 0
            break
        self._conn.execute("DROP TABLE IF EXISTS retrieval_revision_repaired")
        self._conn.execute(
            """
            CREATE TABLE retrieval_revision_repaired (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            "INSERT INTO retrieval_revision_repaired(singleton,revision) VALUES(1,?)",
            (remembered_revision,),
        )
        self._conn.execute("DROP TABLE retrieval_revision")
        self._conn.execute(
            "ALTER TABLE retrieval_revision_repaired RENAME TO retrieval_revision"
        )

    def _restore_schema_metadata_snapshot_sync(
        self, snapshot: list[dict[str, Any]], old_columns: set[str]
    ) -> None:
        """Best-effort write-back of the in-memory marker snapshot after a failure."""

        if not snapshot:
            return
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        current = self._table_column_names_sync("schema_metadata")
        if not {"key", "value"}.issubset(current):
            return
        has_updated_at = "updated_at" in current
        existing = {
            self._control_cell_text(row[0], 160)
            for row in self._conn.execute("SELECT key FROM schema_metadata").fetchall()
        }
        for row in snapshot:
            key = self._control_cell_text(
                row.get("key") if "key" in row else row.get("name"), 160
            )
            if not key or key in existing:
                continue
            existing.add(key)
            if has_updated_at:
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_metadata(key,value,updated_at) "
                    "VALUES(?,?,?)",
                    (
                        key,
                        self._control_cell_text(row.get("value")),
                        self._control_cell_text(row.get("updated_at")),
                    ),
                )
            else:
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_metadata(key,value) VALUES(?,?)",
                    (key, self._control_cell_text(row.get("value"))),
                )

    def _restore_retrieval_revision_snapshot_sync(
        self, snapshot: list[dict[str, Any]], old_columns: set[str]
    ) -> None:
        """Best-effort write-back of the revision counter after a failed swap."""

        if not snapshot:
            return
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS retrieval_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        current = self._table_column_names_sync("retrieval_revision")
        if not {"singleton", "revision"}.issubset(current):
            return
        try:
            row = self._conn.execute(
                "SELECT revision FROM retrieval_revision WHERE singleton=1"
            ).fetchone()
            if row is not None and int(row[0] or 0) > 0:
                return
        except (TypeError, ValueError):
            pass
        for item in snapshot:
            try:
                remembered_revision = max(0, int(item.get("revision") or 0))
            except (TypeError, ValueError):
                remembered_revision = 0
            self._conn.execute(
                "INSERT OR IGNORE INTO retrieval_revision(singleton,revision) VALUES(1,?)",
                (remembered_revision,),
            )
            break

    def _redact_existing_sensitive_rows_sync(self) -> None:
        """Idempotently scrub legacy rows before recall, embedding, or export."""
        marker = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='sensitive_redaction_version'"
        ).fetchone()
        if marker is not None and clean_text(marker["value"], 80) == self.SENSITIVE_REDACTION_VERSION:
            return
        rekeyed = False
        for row in self._conn.execute("SELECT id, content, evidence, metadata FROM memories").fetchall():
            content = redact_sensitive_text(row["content"])
            evidence = redact_sensitive_text(row["evidence"])
            metadata = redact_sensitive_value(json_loads(row["metadata"], {}))
            encoded_metadata = json_dumps(metadata)
            if content != row["content"] or evidence != row["evidence"] or encoded_metadata != row["metadata"]:
                content_changed = content != row["content"]
                self._conn.execute(
                    """UPDATE memories
                       SET content=?, evidence=?, metadata=?,
                           canonical_key=CASE WHEN ? THEN '' ELSE canonical_key END,
                           content_fingerprint=CASE WHEN ? THEN '' ELSE content_fingerprint END
                       WHERE id=?""",
                    (content, evidence, encoded_metadata, content_changed, content_changed, row["id"]),
                )
                if content_changed:
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (row["id"],),
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed)
                rekeyed = rekeyed or content_changed
        for row in self._conn.execute("SELECT id, content, metadata FROM timeline").fetchall():
            content = redact_sensitive_text(row["content"])
            metadata = redact_sensitive_value(json_loads(row["metadata"], {}))
            encoded_metadata = json_dumps(metadata)
            if content != row["content"] or encoded_metadata != row["metadata"]:
                self._conn.execute(
                    "UPDATE timeline SET content=?, metadata=? WHERE id=?",
                    (content, encoded_metadata, row["id"]),
                )
        self._redact_legacy_auxiliary_tables_sync()
        if rekeyed:
            self._backfill_memory_atom_v2_sync()
        self._conn.execute(
            """INSERT INTO schema_metadata(key,value,updated_at) VALUES('sensitive_redaction_version',?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (self.SENSITIVE_REDACTION_VERSION, utc_now()),
        )

    def _remove_legacy_redaction_tracking_triggers_sync(self) -> None:
        """Remove legacy triggers that made every safe write rescan the full store.

        Store write APIs redact text and metadata before persistence. The old
        triggers could not distinguish those safe writes from legacy data, so
        one new chat message invalidated the marker and forced an O(N) scan on
        the next startup.
        """
        self._conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_redaction_memories_insert;
            DROP TRIGGER IF EXISTS trg_redaction_memories_update;
            DROP TRIGGER IF EXISTS trg_redaction_timeline_insert;
            DROP TRIGGER IF EXISTS trg_redaction_timeline_update;
            """
        )

    def _redact_legacy_auxiliary_tables_sync(self) -> None:
        """Scrub older secondary projections that can surface memory text."""
        secret_node_ids: list[str] = []
        for row in self._conn.execute("SELECT id,label FROM knowledge_nodes").fetchall():
            if redact_sensitive_text(row["label"]) != row["label"]:
                secret_node_ids.append(row["id"])
        if secret_node_ids:
            for chunk in _chunk_sequence(secret_node_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM knowledge_edges WHERE source_node_id IN ({placeholders}) OR target_node_id IN ({placeholders})",
                    [*chunk, *chunk],
                )
                self._conn.execute(
                    f"DELETE FROM knowledge_nodes WHERE id IN ({placeholders})",
                    chunk,
                )

        secret_fact_ids: list[str] = []
        for row in self._conn.execute("SELECT id,claim_summary FROM portrait_facts").fetchall():
            if redact_sensitive_text(row["claim_summary"]) != row["claim_summary"]:
                secret_fact_ids.append(row["id"])
        if secret_fact_ids:
            for chunk in _chunk_sequence(secret_fact_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM portrait_learning_queue WHERE fact_id IN ({placeholders})",
                    chunk,
                )
                self._conn.execute(
                    f"DELETE FROM portrait_facts WHERE id IN ({placeholders})",
                    chunk,
                )

        table_columns = {
            "identities": ((), ("profile",)),
            "summary_failures": (("last_error",), ("metadata",)),
            "chat_import_batches": (("error",), ("speaker_map", "options", "stats")),
            "chat_import_segments": (("transcript", "error"), ("result",)),
            "relationship_edges": (("evidence",), ("metadata",)),
            "knowledge_nodes": (("label",), ("metadata",)),
            "knowledge_edges": (("evidence",), ("metadata",)),
            "cross_window_threads": (("topic", "content"), ("metadata",)),
            "injection_logs": (("query",), ("blocked_reasons",)),
            "portrait_people": ((), ("capability_summary",)),
            "portrait_facts": (("claim_summary",), ("context_refs",)),
            "portrait_suppressions": (("reason",), ()),
            "portrait_operations": ((), ("snapshot",)),
        }
        for table, (text_columns, json_columns) in table_columns.items():
            columns = [*text_columns, *json_columns]
            if not columns:
                continue
            selected = ",".join(columns)
            rows = self._conn.execute(
                f"SELECT rowid AS _redact_rowid,{selected} FROM {table}"
            ).fetchall()
            for row in rows:
                values: list[str] = []
                changed = False
                for column in text_columns:
                    raw = str(row[column] or "")
                    safe = redact_sensitive_text(raw)
                    values.append(safe)
                    changed = changed or safe != raw
                for column in json_columns:
                    raw = str(row[column] or "")
                    decoded = json_loads(raw, {})
                    safe = json_dumps(redact_sensitive_value(decoded))
                    values.append(safe)
                    changed = changed or safe != raw
                if changed:
                    assignments = ",".join(f"{column}=?" for column in columns)
                    self._conn.execute(
                        f"UPDATE {table} SET {assignments} WHERE rowid=?",
                        [*values, row["_redact_rowid"]],
                    )

    def _ensure_retrieval_revision_sync(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS retrieval_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO retrieval_revision(singleton, revision) VALUES(1, 0);

            CREATE TRIGGER IF NOT EXISTS trg_memories_retrieval_revision_insert
            AFTER INSERT ON memories
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_memories_retrieval_revision_delete
            AFTER DELETE ON memories
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            DROP TRIGGER IF EXISTS trg_memories_retrieval_revision_update;
            CREATE TRIGGER IF NOT EXISTS trg_memories_retrieval_revision_update
            AFTER UPDATE OF
                memory_type, subject_kind, subject_id, subject_name, subject_role,
                object_kind, object_id, object_name, object_role, scope, session_id,
                subject_person_id, identity_assurance,
                platform, message_id, group_id, visibility, sayability, reality_level,
                lifecycle, content, evidence, confidence, importance, review_status,
                tags, metadata, created_at, updated_at, occurred_at, source_plugin,
                import_batch_id, content_fingerprint, merged_count, supersedes_id,
                owner_bot_id, validity_status, valid_from, valid_to, salience,
                durability, sensitivity, canonical_key
            ON memories
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_retrieval_revision_insert
            AFTER INSERT ON memory_acl_rules
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_retrieval_revision_update
            AFTER UPDATE ON memory_acl_rules
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_retrieval_revision_delete
            AFTER DELETE ON memory_acl_rules
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_retrieval_revision_insert
            AFTER INSERT ON memory_acl_policies
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_retrieval_revision_update
            AFTER UPDATE ON memory_acl_policies
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_retrieval_revision_delete
            AFTER DELETE ON memory_acl_policies
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_retrieval_revision_insert
            AFTER INSERT ON memory_embeddings
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_embeddings_retrieval_revision_update
            AFTER UPDATE ON memory_embeddings
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_embeddings_retrieval_revision_delete
            AFTER DELETE ON memory_embeddings
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TABLE IF NOT EXISTS knowledge_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO knowledge_revision(singleton, revision) VALUES(1, 0);

            DROP TRIGGER IF EXISTS trg_knowledge_nodes_retrieval_revision_insert;
            DROP TRIGGER IF EXISTS trg_knowledge_nodes_retrieval_revision_update;
            DROP TRIGGER IF EXISTS trg_knowledge_nodes_retrieval_revision_delete;
            DROP TRIGGER IF EXISTS trg_knowledge_edges_retrieval_revision_insert;
            DROP TRIGGER IF EXISTS trg_knowledge_edges_retrieval_revision_update;
            DROP TRIGGER IF EXISTS trg_knowledge_edges_retrieval_revision_delete;

            CREATE TRIGGER IF NOT EXISTS trg_knowledge_nodes_knowledge_revision_insert
            AFTER INSERT ON knowledge_nodes
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_nodes_knowledge_revision_update
            AFTER UPDATE ON knowledge_nodes
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_nodes_knowledge_revision_delete
            AFTER DELETE ON knowledge_nodes
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_knowledge_edges_knowledge_revision_insert
            AFTER INSERT ON knowledge_edges
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_edges_knowledge_revision_update
            AFTER UPDATE ON knowledge_edges
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_edges_knowledge_revision_delete
            AFTER DELETE ON knowledge_edges
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TABLE IF NOT EXISTS buckets_meta_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO buckets_meta_revision(singleton, revision) VALUES(1, 0);

            CREATE TRIGGER IF NOT EXISTS trg_identities_buckets_meta_revision_insert
            AFTER INSERT ON identities
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_identities_buckets_meta_revision_update
            AFTER UPDATE ON identities
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_identities_buckets_meta_revision_delete
            AFTER DELETE ON identities
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_relationship_edges_buckets_meta_revision_insert
            AFTER INSERT ON relationship_edges
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_relationship_edges_buckets_meta_revision_update
            AFTER UPDATE ON relationship_edges
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_relationship_edges_buckets_meta_revision_delete
            AFTER DELETE ON relationship_edges
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            """
        )

    def _ensure_vector_corpus_delta_sync(self) -> None:
        """Create trigger-backed delta log for incremental VectorCorpus synchronization.

        Only ``memories`` semantic columns (matching ``retrieval_revision``) and
        ``memory_embeddings`` record into ``vector_corpus_changes`` and bump
        ``vector_corpus_revision``. Knowledge-graph and counter-only updates leave
        the corpus revision untouched, while ACL tables bump ``acl_revision`` so
        per-window selection caches invalidate without rescanning vectors.
        """
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS vector_corpus_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO vector_corpus_revision(singleton, revision) VALUES(1, 0);

            CREATE TABLE IF NOT EXISTS vector_corpus_changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_id TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS acl_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO acl_revision(singleton, revision) VALUES(1, 0);

            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_corpus_insert
            AFTER INSERT ON memories
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_corpus_delete
            AFTER DELETE ON memories
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(OLD.id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            DROP TRIGGER IF EXISTS trg_memories_vector_corpus_update;
            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_corpus_update
            AFTER UPDATE OF
                memory_type, subject_kind, subject_id, subject_name, subject_role,
                object_kind, object_id, object_name, object_role, scope, session_id,
                subject_person_id, identity_assurance,
                platform, message_id, group_id, visibility, sayability, reality_level,
                lifecycle, content, evidence, confidence, importance, review_status,
                tags, metadata, created_at, updated_at, occurred_at, source_plugin,
                import_batch_id, content_fingerprint, merged_count, supersedes_id,
                owner_bot_id, validity_status, valid_from, valid_to, salience,
                durability, sensitivity, canonical_key
            ON memories
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id)
                SELECT OLD.id WHERE OLD.id != NEW.id;
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_vector_corpus_insert
            AFTER INSERT ON memory_embeddings
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.memory_id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_vector_corpus_update
            AFTER UPDATE ON memory_embeddings
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id)
                SELECT OLD.memory_id WHERE OLD.memory_id != NEW.memory_id;
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.memory_id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_vector_corpus_delete
            AFTER DELETE ON memory_embeddings
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(OLD.memory_id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_acl_revision_insert
            AFTER INSERT ON memory_acl_rules
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_acl_revision_update
            AFTER UPDATE ON memory_acl_rules
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_acl_revision_delete
            AFTER DELETE ON memory_acl_rules
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_acl_revision_insert
            AFTER INSERT ON memory_acl_policies
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_acl_revision_update
            AFTER UPDATE ON memory_acl_policies
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_acl_revision_delete
            AFTER DELETE ON memory_acl_policies
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            """
        )
        self._ensure_knowledge_cascade_delete_sync()

    def _ensure_knowledge_cascade_delete_sync(self) -> None:
        """Cascade-clean derived knowledge graph rows when memories are deleted directly or via API."""
        if not (
            self._table_exists_sync("memories")
            and self._table_exists_sync("knowledge_nodes")
            and self._table_exists_sync("knowledge_edges")
        ):
            return
        json1_ok = False
        try:
            row = self._conn.execute(
                """SELECT json_valid('{}'), json_extract('{"a":1}', '$.a'), json_remove('{"a":1}', '$.a')"""
            ).fetchone()
            json1_ok = bool(row and row[0] == 1)
        except sqlite3.OperationalError:
            json1_ok = False

        if json1_ok:
            try:
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_source_memory "
                    "ON knowledge_nodes(json_extract(metadata, '$.source_memory_id')) "
                    "WHERE json_valid(metadata) AND json_extract(metadata, '$.source_memory_id') IS NOT NULL"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_memory_id "
                    "ON knowledge_nodes(json_extract(metadata, '$.memory_id')) "
                    "WHERE json_valid(metadata) AND json_extract(metadata, '$.memory_id') IS NOT NULL"
                )
            except sqlite3.OperationalError:
                pass

        rel_edges_sql = (
            "DELETE FROM relationship_edges WHERE source_memory_id = OLD.id;"
            if self._table_exists_sync("relationship_edges")
            else ""
        )
        endpoint_orphan_sql = """
                DELETE FROM knowledge_nodes
                WHERE id IN (
                    SELECT source_node_id FROM knowledge_edges WHERE source_memory_id = OLD.id
                    UNION
                    SELECT target_node_id FROM knowledge_edges WHERE source_memory_id = OLD.id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM knowledge_edges e
                    WHERE (e.source_node_id = knowledge_nodes.id OR e.target_node_id = knowledge_nodes.id)
                      AND e.source_memory_id != OLD.id
                );"""
        if json1_ok:
            trigger_sql = f"""
            DROP TRIGGER IF EXISTS trg_memories_knowledge_cascade_delete;
            CREATE TRIGGER IF NOT EXISTS trg_memories_knowledge_cascade_delete
            AFTER DELETE ON memories
            BEGIN
                {endpoint_orphan_sql}
                DELETE FROM knowledge_edges WHERE source_memory_id = OLD.id;
                {rel_edges_sql}
                DELETE FROM knowledge_edges
                WHERE source_node_id IN (
                    SELECT id FROM knowledge_nodes
                    WHERE json_valid(metadata) AND json_extract(metadata, '$.memory_id') = OLD.id
                )
                OR target_node_id IN (
                    SELECT id FROM knowledge_nodes
                    WHERE json_valid(metadata) AND json_extract(metadata, '$.memory_id') = OLD.id
                );
                DELETE FROM knowledge_nodes
                WHERE json_valid(metadata) AND json_extract(metadata, '$.memory_id') = OLD.id;
                DELETE FROM knowledge_nodes
                WHERE json_valid(metadata)
                  AND json_extract(metadata, '$.source_memory_id') = OLD.id
                  AND NOT EXISTS (
                      SELECT 1 FROM knowledge_edges e
                      WHERE e.source_node_id = knowledge_nodes.id
                         OR e.target_node_id = knowledge_nodes.id
                  );
                UPDATE knowledge_nodes
                SET metadata = json_remove(metadata, '$.source_memory_id')
                WHERE json_valid(metadata)
                  AND json_extract(metadata, '$.source_memory_id') = OLD.id;
            END;
            """
        else:
            trigger_sql = f"""
            DROP TRIGGER IF EXISTS trg_memories_knowledge_cascade_delete;
            CREATE TRIGGER IF NOT EXISTS trg_memories_knowledge_cascade_delete
            AFTER DELETE ON memories
            BEGIN
                {endpoint_orphan_sql}
                DELETE FROM knowledge_edges WHERE source_memory_id = OLD.id;
                {rel_edges_sql}
            END;
            """
        self._conn.executescript(trigger_sql)

    def _ensure_source_query_indexes_sync(self) -> None:
        """Incremental, rebuildable raw-message index and cursor revision."""
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS source_query_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO source_query_revision VALUES(1,0);
            CREATE TRIGGER IF NOT EXISTS trg_source_query_revision_ai AFTER INSERT ON timeline
            BEGIN UPDATE source_query_revision SET revision=revision+1 WHERE singleton=1; END;
            CREATE TRIGGER IF NOT EXISTS trg_source_query_revision_ad AFTER DELETE ON timeline
            BEGIN UPDATE source_query_revision SET revision=revision+1 WHERE singleton=1; END;
            CREATE TRIGGER IF NOT EXISTS trg_source_query_revision_au
            AFTER UPDATE OF id,scope,session_id,subject_id,object_id,event_type,content,metadata,occurred_at,created_at ON timeline
            BEGIN UPDATE source_query_revision SET revision=revision+1 WHERE singleton=1; END;
            CREATE INDEX IF NOT EXISTS idx_timeline_source_page
            ON timeline(scope,session_id,julianday(occurred_at) DESC,created_at DESC,id DESC);
        """)
        initialized = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='timeline_source_fts_version'"
        ).fetchone()
        index_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timeline_source_fts'"
        ).fetchone() is not None
        try:
            self._conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS timeline_source_fts
                USING fts5(content, content='timeline', content_rowid='rowid', tokenize='trigram')
            """)
            self._conn.executescript("""
                CREATE TRIGGER IF NOT EXISTS trg_timeline_source_fts_ai AFTER INSERT ON timeline
                BEGIN INSERT INTO timeline_source_fts(rowid,content) VALUES(new.rowid,new.content); END;
                CREATE TRIGGER IF NOT EXISTS trg_timeline_source_fts_ad AFTER DELETE ON timeline
                BEGIN INSERT INTO timeline_source_fts(timeline_source_fts,rowid,content)
                    VALUES('delete',old.rowid,old.content); END;
                CREATE TRIGGER IF NOT EXISTS trg_timeline_source_fts_au AFTER UPDATE OF content ON timeline
                BEGIN
                    INSERT INTO timeline_source_fts(timeline_source_fts,rowid,content)
                        VALUES('delete',old.rowid,old.content);
                    INSERT INTO timeline_source_fts(rowid,content) VALUES(new.rowid,new.content);
                END;
            """)
            if not index_exists or initialized is None or initialized[0] != "trigram-v1":
                self._conn.execute("INSERT INTO timeline_source_fts(timeline_source_fts) VALUES('rebuild')")
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_metadata(key,value,updated_at) VALUES('timeline_source_fts_version','trigram-v1',?)",
                    (utc_now(),),
                )
            self._source_fts_enabled = True
        except sqlite3.OperationalError as exc:
            if "no such tokenizer" not in str(exc) and "no such module" not in str(exc):
                raise
            self._source_fts_enabled = False

    def _ensure_memory_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        salience_added = "salience" not in existing
        atom_columns_added = False
        additions = {
            "content_fingerprint": "TEXT NOT NULL DEFAULT ''",
            "merged_count": "INTEGER NOT NULL DEFAULT 1",
            "supersedes_id": "TEXT NOT NULL DEFAULT ''",
            "owner_bot_id": "TEXT NOT NULL DEFAULT ''",
            "validity_status": (
                "TEXT NOT NULL DEFAULT 'active' "
                "CHECK(validity_status IN ('active','superseded','expired','archived','deleted','quarantined'))"
            ),
            "valid_from": "TEXT NOT NULL DEFAULT ''",
            "valid_to": "TEXT NOT NULL DEFAULT ''",
            # SQLite cannot reliably add a NOT NULL column with a fractional
            # default to a populated legacy table.  Use an integer default for
            # the ALTER TABLE path; _backfill_memory_atom_v2_sync restores the
            # legacy metadata/importance-derived value immediately afterwards.
            "salience": "REAL NOT NULL DEFAULT 0 CHECK(salience >= 0 AND salience <= 1)",
            "durability": (
                "TEXT NOT NULL DEFAULT 'normal' "
                "CHECK(durability IN ('ephemeral','short','normal','durable','pinned'))"
            ),
            "sensitivity": (
                "TEXT NOT NULL DEFAULT 'private' "
                "CHECK(sensitivity IN ('public','internal','private','restricted'))"
            ),
            "reinforcement_score": (
                "REAL NOT NULL DEFAULT 0 CHECK(reinforcement_score >= 0 AND reinforcement_score <= 1)"
            ),
            "injection_count": "INTEGER NOT NULL DEFAULT 0 CHECK(injection_count >= 0)",
            "last_injected_at": "TEXT NOT NULL DEFAULT ''",
            "canonical_key": "TEXT NOT NULL DEFAULT ''",
            "subject_person_id": "TEXT NOT NULL DEFAULT ''",
            "identity_assurance": "TEXT NOT NULL DEFAULT ''",
        }
        for name, ddl in additions.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")
                if name not in {"subject_person_id", "identity_assurance"}:
                    atom_columns_added = True

        self._conn.execute("DROP INDEX IF EXISTS idx_memories_subject_person")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_active_reinforcement "
            "ON memories(id) WHERE lifecycle != 'archived' AND reinforcement_score > 0"
        )

        marker = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='memory_atom_v2_backfill_version'"
        ).fetchone()
        needs_backfill = (
            atom_columns_added
            or marker is None
            or clean_text(marker["value"], 40) != self.MEMORY_ATOM_BACKFILL_VERSION
        )
        if not needs_backfill:
            return

        self._backfill_memory_atom_v2_sync(restore_legacy_salience=salience_added)
        self._conn.execute(
            """
            INSERT INTO schema_metadata(key,value,updated_at)
            VALUES('memory_atom_v2_backfill_version',?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (self.MEMORY_ATOM_BACKFILL_VERSION, utc_now()),
        )

    def _backfill_memory_atom_v2_sync(self, *, restore_legacy_salience: bool = False) -> int:
        """Populate v2 atom columns without rewriting legacy content or timestamps."""

        rows = self._conn.execute("SELECT * FROM memories").fetchall()
        updated = 0
        columns = (
            "owner_bot_id",
            "validity_status",
            "valid_from",
            "valid_to",
            "salience",
            "durability",
            "sensitivity",
            "reinforcement_score",
            "injection_count",
            "last_injected_at",
            "canonical_key",
            "content_fingerprint",
        )
        for row in rows:
            record = MemoryRecord.from_row(row)
            if restore_legacy_salience and not row["salience"]:
                metadata = json_loads(row["metadata"], {})
                if isinstance(metadata, dict):
                    # The migration default is deliberately zero for SQLite
                    # compatibility; recover the legacy semantic default or
                    # explicit metadata value before writing the atom fields.
                    record.salience = metadata.get("salience", record.importance)
            values = record.to_db()
            current = tuple(row[name] for name in columns)
            desired = tuple(values[name] for name in columns)
            if current == desired:
                continue
            self._conn.execute(
                """
                UPDATE memories
                SET owner_bot_id=?, validity_status=?, valid_from=?, valid_to=?,
                    salience=?, durability=?, sensitivity=?, reinforcement_score=?,
                    injection_count=?, last_injected_at=?, canonical_key=?,
                    content_fingerprint=?
                WHERE id=?
                """,
                [*desired, record.id],
            )
            updated += 1
        return updated

    def _backfill_memory_tier_sync(self) -> int:
        """给旧记忆补一次"她该记多久"的判断（2.3.7）。

        只碰 durability 还是 normal/short/ephemeral 的行：够刻骨的钉住、够要紧的
        留久一点，其余原样不动；正文一个字都不改，也不删任何一行。分块提交，
        几十万行也不会卡住启动；跑完写 schema_metadata 标记，之后启动不再扫。
        """
        key = "memory_tier_backfill_version"
        marker_row = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?", (key,)
        ).fetchone()
        marker = clean_text(marker_row["value"], 240) if marker_row else ""
        version, _, cursor = marker.partition("|")
        if version == self.MEMORY_TIER_BACKFILL_VERSION and not cursor:
            return 0

        retiered = 0
        while True:
            rows = self._conn.execute(
                """
                SELECT id, memory_type, content, durability, importance, tags, metadata
                FROM memories
                WHERE id > ?
                  AND lifecycle != 'archived'
                  AND COALESCE(validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                  AND COALESCE(durability, 'normal') IN ('normal', 'short', 'ephemeral')
                ORDER BY id ASC
                LIMIT ?
                """,
                (cursor, self.MEMORY_TIER_BACKFILL_CHUNK),
            ).fetchall()
            if not rows:
                break
            for memory_row in rows:
                cursor = clean_text(memory_row["id"], 120)
                tags = json_loads(memory_row["tags"], [])
                metadata = json_loads(memory_row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                tier = classify_tier(
                    memory_row["content"],
                    memory_type=clean_text(memory_row["memory_type"], 60),
                    durability=clean_text(memory_row["durability"], 20) or "normal",
                    importance=float(memory_row["importance"] or 0.0),
                    tags=tags if isinstance(tags, list) else [],
                    metadata=metadata,
                )
                if tier not in {"imprint", "important"}:
                    continue
                wanted = durability_for_tier(tier)
                if (
                    metadata.get("memory_tier") == tier
                    and clean_text(memory_row["durability"], 20) == wanted
                ):
                    continue
                metadata["memory_tier"] = tier
                self._conn.execute(
                    "UPDATE memories SET durability=?, metadata=? WHERE id=?",
                    (wanted, json_dumps(metadata), memory_row["id"]),
                )
                retiered += 1
            exhausted = len(rows) < self.MEMORY_TIER_BACKFILL_CHUNK
            next_marker = (
                self.MEMORY_TIER_BACKFILL_VERSION
                if exhausted
                else f"{self.MEMORY_TIER_BACKFILL_VERSION}|{cursor}"
            )
            self._conn.execute(
                """
                INSERT INTO schema_metadata(key,value,updated_at)
                VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, next_marker, utc_now()),
            )
            self._conn.commit()
            if exhausted:
                break
        return retiered

    def _ensure_timeline_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(timeline)").fetchall()
        }
        additions = {
            "summarized_at": "TEXT NOT NULL DEFAULT ''",
            "message_id": "TEXT NOT NULL DEFAULT ''",
            "dedupe_key": "TEXT NOT NULL DEFAULT ''",
            "retention_class": "TEXT NOT NULL DEFAULT 'normal'",
            "import_batch_id": "TEXT NOT NULL DEFAULT ''",
            "source_sequence": "INTEGER NOT NULL DEFAULT 0",
            # 多 bot 隔离：timeline 原先没有归属列，多个 bot 共用同一 session_id
            # 时会互相读到对方的事件。旧库用幂等 ALTER 补列，历史行默认 ''
            # （按「公共」处理，保持旧数据可读）。
            "bot_id": "TEXT NOT NULL DEFAULT ''",
            "llm_checkpoint_id": "TEXT NOT NULL DEFAULT ''",
            "checkpoint_discarded_at": "TEXT NOT NULL DEFAULT ''",
        }
        for name, ddl in additions.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE timeline ADD COLUMN {name} {ddl}")
        if "bot_id" not in existing:
            # 历史行 metadata 里本来就有 owner_bot_id（service 写入时带的），
            # 补列后回填一次，让老数据按真实归属过滤而不是全成了公共数据。
            try:
                self._conn.execute(
                    """UPDATE timeline SET bot_id=COALESCE(json_extract(metadata,'$.owner_bot_id'),'')
                       WHERE bot_id='' AND metadata LIKE '%"owner_bot_id"%'"""
                )
            except sqlite3.OperationalError:
                # 极老的 SQLite 没有 JSON1：保留 ''（公共）语义，绝不阻断启动。
                pass
        if "llm_checkpoint_id" not in existing:
            try:
                self._conn.execute(
                    """UPDATE timeline
                       SET llm_checkpoint_id=COALESCE(json_extract(metadata,'$.llm_checkpoint_id'),'')
                       WHERE llm_checkpoint_id='' AND metadata LIKE '%"llm_checkpoint_id"%'"""
                )
            except sqlite3.OperationalError:
                pass
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_revisions (
                session_id TEXT PRIMARY KEY,
                revision INTEGER NOT NULL DEFAULT 0,
                last_checkpoint_id TEXT NOT NULL DEFAULT '',
                context_checkpoints_seen INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_timeline_session_checkpoint "
            "ON timeline(session_id, llm_checkpoint_id) WHERE llm_checkpoint_id!=''"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_timeline_checkpoint_discarded "
            "ON timeline(id) WHERE checkpoint_discarded_at!=''"
        )

    def _ensure_acl_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(memory_acl_rules)").fetchall()
        }
        if "effect" not in existing:
            self._conn.execute("ALTER TABLE memory_acl_rules ADD COLUMN effect TEXT NOT NULL DEFAULT 'allow'")
        policy_columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(memory_acl_policies)").fetchall()
        }
        if "capture_enabled" not in policy_columns:
            self._conn.execute(
                "ALTER TABLE memory_acl_policies ADD COLUMN capture_enabled INTEGER"
            )
        if "recall_enabled" not in policy_columns:
            self._conn.execute(
                "ALTER TABLE memory_acl_policies ADD COLUMN recall_enabled INTEGER"
            )

    def _ensure_injection_log_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(injection_logs)").fetchall()
        }
        if "user_id" not in existing:
            self._conn.execute(
                "ALTER TABLE injection_logs ADD COLUMN user_id TEXT NOT NULL DEFAULT ''"
            )
        if "bot_id" not in existing:
            self._conn.execute(
                "ALTER TABLE injection_logs ADD COLUMN bot_id TEXT NOT NULL DEFAULT ''"
            )

        if "retrieval_info" not in existing:
            self._conn.execute(
                "ALTER TABLE injection_logs ADD COLUMN retrieval_info TEXT NOT NULL DEFAULT '{}'"
            )

    def _ensure_portrait_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(portrait_evidence)").fetchall()
        }
        if "statement_fingerprint" not in existing:
            self._conn.execute("ALTER TABLE portrait_evidence ADD COLUMN statement_fingerprint TEXT NOT NULL DEFAULT ''")

    def _ensure_knowledge_graph_columns_sync(self) -> None:
        """安全增量迁移知识图谱作用域列（0 破坏兼容旧库），并一次性回填历史边/节点归属。"""
        scope_columns = {
            "owner_bot_id": "TEXT NOT NULL DEFAULT ''",
            "persona_id": "TEXT NOT NULL DEFAULT ''",
            "visibility": "TEXT NOT NULL DEFAULT ''",
        }
        added_any = False
        for table in ("knowledge_nodes", "knowledge_edges"):
            existing = {
                row["name"]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col_name, ddl in scope_columns.items():
                if col_name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {ddl}")
                    added_any = True

        backfill_key = "knowledge_graph_scope_backfill_v1"
        already_done = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?",
            (backfill_key,),
        ).fetchone()
        if added_any or already_done is None:
            backfill_ok = True
            try:
                self._conn.execute(
                    """
                    UPDATE knowledge_edges
                    SET scope = CASE
                            WHEN scope != '' THEN scope
                            ELSE COALESCE((SELECT m.scope FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                        END,
                        group_id = CASE
                            WHEN group_id != '' THEN group_id
                            ELSE COALESCE((SELECT m.group_id FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                        END,
                        session_id = CASE
                            WHEN session_id != '' THEN session_id
                            ELSE COALESCE((SELECT m.session_id FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                        END,
                        owner_bot_id = CASE
                            WHEN owner_bot_id != '' THEN owner_bot_id
                            ELSE COALESCE((SELECT m.owner_bot_id FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                        END,
                        visibility = CASE
                            WHEN visibility != '' THEN visibility
                            ELSE COALESCE((SELECT m.visibility FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                        END,
                        persona_id = CASE
                            WHEN persona_id != '' THEN persona_id
                            ELSE COALESCE(
                                (SELECT CASE WHEN json_valid(m.metadata) THEN COALESCE(json_extract(m.metadata, '$.persona_id'), '') ELSE '' END
                                 FROM memories m WHERE m.id = knowledge_edges.source_memory_id),
                                ''
                            )
                        END
                    WHERE source_memory_id != ''
                      AND (owner_bot_id = '' OR visibility = '' OR persona_id = '' OR scope = '')
                    """
                )
            except sqlite3.OperationalError as exc:
                backfill_ok = False
                logger.warning(
                    "[memory_companion] knowledge_edges scope backfill failed (%s); falling back without JSON1 and deferring completion marker",
                    exc,
                )
                try:
                    self._conn.execute(
                        """
                        UPDATE knowledge_edges
                        SET scope = CASE
                                WHEN scope != '' THEN scope
                                ELSE COALESCE((SELECT m.scope FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                            END,
                            group_id = CASE
                                WHEN group_id != '' THEN group_id
                                ELSE COALESCE((SELECT m.group_id FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                            END,
                            session_id = CASE
                                WHEN session_id != '' THEN session_id
                                ELSE COALESCE((SELECT m.session_id FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                            END,
                            owner_bot_id = CASE
                                WHEN owner_bot_id != '' THEN owner_bot_id
                                ELSE COALESCE((SELECT m.owner_bot_id FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                            END,
                            visibility = CASE
                                WHEN visibility != '' THEN visibility
                                ELSE COALESCE((SELECT m.visibility FROM memories m WHERE m.id = knowledge_edges.source_memory_id), '')
                            END
                        WHERE source_memory_id != ''
                          AND (owner_bot_id = '' OR visibility = '' OR scope = '')
                        """
                    )
                except sqlite3.OperationalError:
                    pass
            try:
                self._conn.execute(
                    """
                    UPDATE knowledge_edges
                    SET visibility = CASE
                        WHEN lower(scope) = 'private' THEN 'private_pair'
                        WHEN lower(scope) = 'group' THEN 'group_public'
                        ELSE visibility
                    END
                    WHERE visibility = '' AND lower(scope) IN ('private', 'group')
                    """
                )
            except sqlite3.OperationalError as exc:
                backfill_ok = False
                logger.warning(
                    "[memory_companion] knowledge_edges visibility backfill failed (%s); will retry on next initialize",
                    exc,
                )
            try:
                self._conn.execute(
                    """
                    UPDATE knowledge_nodes
                    SET owner_bot_id = CASE
                            WHEN owner_bot_id != '' THEN owner_bot_id
                            ELSE COALESCE(
                                (SELECT m.owner_bot_id FROM memories m
                                 WHERE m.id = COALESCE(
                                     NULLIF(json_extract(knowledge_nodes.metadata, '$.memory_id'), ''),
                                     NULLIF(json_extract(knowledge_nodes.metadata, '$.source_memory_id'), '')
                                 )),
                                ''
                            )
                        END,
                        visibility = CASE
                            WHEN visibility != '' THEN visibility
                            ELSE COALESCE(
                                (SELECT m.visibility FROM memories m
                                 WHERE m.id = COALESCE(
                                     NULLIF(json_extract(knowledge_nodes.metadata, '$.memory_id'), ''),
                                     NULLIF(json_extract(knowledge_nodes.metadata, '$.source_memory_id'), '')
                                 )),
                                ''
                            )
                        END,
                        persona_id = CASE
                            WHEN persona_id != '' THEN persona_id
                            ELSE COALESCE(
                                (SELECT CASE WHEN json_valid(m.metadata) THEN COALESCE(json_extract(m.metadata, '$.persona_id'), '') ELSE '' END
                                 FROM memories m
                                 WHERE m.id = COALESCE(
                                     NULLIF(json_extract(knowledge_nodes.metadata, '$.memory_id'), ''),
                                     NULLIF(json_extract(knowledge_nodes.metadata, '$.source_memory_id'), '')
                                 )),
                                ''
                            )
                        END
                    WHERE json_valid(metadata)
                      AND (owner_bot_id = '' OR visibility = '' OR persona_id = '')
                    """
                )
            except sqlite3.OperationalError as exc:
                backfill_ok = False
                logger.warning(
                    "[memory_companion] knowledge_nodes scope backfill failed (%s); completion marker withheld for retry",
                    exc,
                )
            try:
                self._conn.execute(
                    """
                    UPDATE knowledge_nodes
                    SET visibility = CASE
                        WHEN lower(scope) = 'private' THEN 'private_pair'
                        WHEN lower(scope) = 'group' THEN 'group_public'
                        ELSE visibility
                    END
                    WHERE visibility = '' AND lower(scope) IN ('private', 'group')
                    """
                )
            except sqlite3.OperationalError as exc:
                backfill_ok = False
                logger.warning(
                    "[memory_companion] knowledge_nodes visibility backfill failed (%s); will retry on next initialize",
                    exc,
                )
            if backfill_ok:
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_metadata(key, value) VALUES(?, ?)",
                    (backfill_key, utc_now()),
                )

        self._ensure_full_knowledge_edges_source_memory_index_sync()
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_scope_vis "
            "ON knowledge_edges(scope, visibility, group_id, owner_bot_id, persona_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_scope_vis "
            "ON knowledge_nodes(scope, visibility, group_id, owner_bot_id, persona_id)"
        )

    def _ensure_full_knowledge_edges_source_memory_index_sync(self) -> None:
        """Ensure idx_knowledge_edges_source_memory is a full index (upgrade legacy partial index)."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
        ).fetchone()
        if row is not None and "WHERE" in str(row["sql"] or "").upper():
            self._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_source_memory "
            "ON knowledge_edges(source_memory_id)"
        )

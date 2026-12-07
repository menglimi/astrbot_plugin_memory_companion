# -*- coding: utf-8 -*-
"""CI red-line guards: SQLite EXPLAIN QUERY PLAN regression checks on analyzed multi-thousand-row DBs.

Verifies that all indexed hot-path queries across memories, timeline, knowledge graph,
relationships, embeddings, emotion events, portrait facts, ACL rules, identities,
person weights, injection logs, summary batches, and FTS5 indexes stay indexed
(SEARCH / USING INDEX / VIRTUAL TABLE INDEX) without silently degrading into full
table SCANs or unexpected TEMP B-TREE sorts after ANALYZE.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from typing import Any

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import utc_now
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    _memory_time_sql,
    _timeline_time_sql,
)


_PLAIN_SCAN_RE = re.compile(r"\bSCAN\s+([A-Za-z0-9_]+)\b")


@dataclass(frozen=True, slots=True)
class QueryPlanCase:
    name: str
    sql: str
    params: tuple[Any, ...] = ()
    expected_indexes: tuple[str, ...] = ()
    forbid_temp_btree: bool = True
    allow_fts_virtual_scan: bool = False


def explain_query_plan(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def find_unindexed_table_scans(
    plan_steps: list[str],
    *,
    allow_fts_virtual_scan: bool = False,
) -> list[str]:
    """Return any EXPLAIN QUERY PLAN step that performs a raw full table SCAN."""
    violations: list[str] = []
    for step in plan_steps:
        upper = step.upper()
        if not _PLAIN_SCAN_RE.search(step):
            continue
        if "USING INDEX" in upper or "USING COVERING INDEX" in upper or "USING INTEGER PRIMARY KEY" in upper:
            continue
        if allow_fts_virtual_scan and "VIRTUAL TABLE INDEX" in upper:
            continue
        violations.append(step)
    return violations


def _seed_large_synthetic_store(store: MemoryStore) -> None:
    """Populate multi-thousand-row multi-session/identity/graph/timeline/vector data and run ANALYZE."""
    conn = store._conn
    now = utc_now()
    with store._lock, conn:
        mem_rows = []
        emb_rows = []
        for i in range(1800):
            mid = f"mem-{i:05d}"
            scope = "group" if i % 2 == 0 else "private"
            sess = f"qq:GroupMessage:g{i % 12}" if scope == "group" else f"qq:FriendMessage:u{i % 24}"
            gid = f"g{i % 12}" if scope == "group" else ""
            uid = f"u{i % 24}"
            bot = f"b{i % 3}"
            ts = f"2026-{(i % 11) + 1:02d}-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00+00:00"
            mem_rows.append((
                mid,
                "core_memory" if i % 20 == 0 else "fact",
                scope,
                "qq",
                sess,
                gid,
                bot,
                "user",
                uid,
                f"User{i % 24}",
                "bot",
                bot,
                f"Bot{i % 3}",
                f"合成热路径测试记忆 {i} 预约咖啡与旅行计划",
                "active" if i % 10 != 0 else "superseded",
                "approved" if i % 8 != 0 else "pending",
                "stable_memory" if i % 9 != 0 else "archived",
                "group_public" if scope == "group" else "private_pair",
                f"fp-{i:05d}",
                f"ck-{i % 450:04d}",
                f"imp-{i % 10}",
                f"person-{i % 24}",
                "verified",
                "durable" if i % 3 == 0 else "normal",
                round((i % 100) / 100.0, 2),
                ts,
                ts,
                ts,
                "memory_companion",
            ))
            emb_rows.append((
                mid,
                "prov-a" if i % 2 == 0 else "prov-b",
                f"th-{i}",
                32,
                b"\x00" * 64,
                ts,
                ts,
            ))
        conn.executemany(
            """INSERT INTO memories(
                   id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                   subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                   content, validity_status, review_status, lifecycle, visibility,
                   content_fingerprint, canonical_key, import_batch_id,
                   subject_person_id, identity_assurance, durability,
                   importance, occurred_at, created_at, updated_at, source_plugin
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            mem_rows,
        )
        conn.executemany(
            """INSERT INTO memory_embeddings(
                   memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?)""",
            emb_rows,
        )

        tl_rows = []
        for i in range(3000):
            scope = "group" if i % 2 == 0 else "private"
            sess = f"qq:GroupMessage:g{i % 12}" if scope == "group" else f"qq:FriendMessage:u{i % 24}"
            ts = f"2026-{(i % 11) + 1:02d}-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00+00:00"
            # Production-like skew: ~95% summarized in coarse batch stamps, ~5% active unsummarized tail.
            batch_sum_ts = "" if i >= 2850 else "2026-11-29T00:00:00Z"
            content = "" if i % 300 == 0 else f"合成时间线消息 {i} 预约体检与咖啡店行程"
            tl_rows.append((
                f"tl-{i:05d}",
                "user_message",
                sess,
                scope,
                f"u{i % 24}",
                f"g{i % 12}",
                content,
                "{}",
                ts,
                ts,
                batch_sum_ts,
                f"imp-{i % 10}",
                i,
                f"dk-{i:05d}",
                f"ckpt-{i % 12}" if i % 25 == 0 else "",
                ts if i % 150 == 0 else "",
            ))
        conn.executemany(
            """INSERT INTO timeline(
                   id, event_type, session_id, scope, subject_id, object_id,
                   content, metadata, occurred_at, created_at, summarized_at,
                   import_batch_id, source_sequence, dedupe_key,
                   llm_checkpoint_id, checkpoint_discarded_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            tl_rows,
        )

        kn_rows = []
        ke_rows = []
        for i in range(1000):
            scope = "group" if i % 2 == 0 else "private"
            sess = f"qq:GroupMessage:g{i % 12}" if scope == "group" else f"qq:FriendMessage:u{i % 24}"
            ts = f"2026-{(i % 11) + 1:02d}-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00Z"
            kn_rows.append((
                f"kn-{i:05d}",
                "topic",
                f"key-{i:05d}",
                f"知识图谱主题-{i:05d}",
                scope,
                sess,
                f"g{i % 12}",
                ts,
                ts,
            ))
            ke_rows.append((
                f"ke-{i:05d}",
                f"kn-{i:05d}",
                f"kn-{(i + 1) % 1000:05d}",
                "related_to",
                scope,
                sess,
                f"g{i % 12}",
                f"mem-{i:05d}",
                ts,
                ts,
            ))
        conn.executemany(
            """INSERT INTO knowledge_nodes(
                   id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            kn_rows,
        )
        conn.executemany(
            """INSERT INTO knowledge_edges(
                   id, source_node_id, target_node_id, relation_type,
                   scope, session_id, group_id, source_memory_id, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ke_rows,
        )

        conn.executemany(
            """INSERT INTO relationship_edges(
                   id, subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                   relation_type, scope, session_id, group_id, source_memory_id, metadata, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"re-{i:05d}",
                    "user",
                    f"u{i % 24}",
                    "U",
                    "bot",
                    f"b{i % 3}",
                    "B",
                    f"rel_{i // 24}",
                    "private",
                    f"qq:FriendMessage:u{i % 24}",
                    "",
                    f"mem-{i:05d}",
                    "{}",
                    now,
                    now,
                )
                for i in range(1000)
            ],
        )
        conn.executemany(
            """INSERT INTO identities(
                   id, platform, entity_kind, entity_id, display_name, role,
                   aliases, profile, confidence, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (f"id-{i:04d}", "qq", "user", f"u{i:04d}", f"User{i}", "member", "[]", "{}", 0.9, now, now)
                for i in range(600)
            ],
        )
        conn.executemany(
            """INSERT INTO injection_logs(
                   id, session_id, user_id, bot_id, scope, query,
                   selected_memory_ids, blocked_reasons, retrieval_info, injection_chars, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"inj-{i:05d}",
                    f"qq:GroupMessage:g{i % 12}",
                    f"u{i % 24}",
                    f"b{i % 3}",
                    "group",
                    "q",
                    "[]",
                    "[]",
                    "{}",
                    128,
                    f"2026-06-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00Z",
                )
                for i in range(1000)
            ],
        )
        conn.executemany(
            """INSERT INTO emotion_events(
                   event_id, revision, trace_id, producer_plugin, origin_kind, platform, bot_id, scope,
                   session_id, actor_ref, target_ref, quoted_target_ref, event_type,
                   intensity, confidence, valence_hint, arousal_hint, vulnerability_hint,
                   source_rule, occurred_at, expires_at, dedupe_key, payload_hash,
                   privacy_level, applied_interaction, applied_energy_delta, correction_of,
                   status, reason_codes, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"ev-{i:05d}",
                    1,
                    f"tr-{i}",
                    "mc",
                    "user",
                    ("qq", "telegram", "discord")[i % 3],
                    f"b{i % 3}",
                    "group" if i % 2 == 0 else "private",
                    f"qq:GroupMessage:g{i % 12}",
                    "u1",
                    "b0",
                    "",
                    "comfort",
                    0.5,
                    0.8,
                    0.2,
                    0.1,
                    0.0,
                    "rule1",
                    f"2026-06-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00Z",
                    "",
                    f"dk-{i}",
                    "ph",
                    "normal",
                    0,
                    0.0,
                    "",
                    "active",
                    "[]",
                    now,
                )
                for i in range(800)
            ],
        )
        conn.executemany(
            """INSERT INTO portrait_facts(
                   id, person_id, dimension, normalized_claim_hash, claim_summary,
                   portrait_tier, source_scope, status, sensitivity, confidence, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"pf-{i:05d}",
                    f"person-{i % 24}",
                    "preference",
                    f"nh-{i:05d}",
                    f"喜欢喝拿铁 {i}",
                    "stable",
                    "private:s1",
                    "active",
                    "normal",
                    0.8,
                    now,
                    now,
                )
                for i in range(1000)
            ],
        )
        conn.executemany(
            """INSERT INTO memory_acl_rules(
                   id, owner_scope, owner_id, reader_scope, reader_id, effect, enabled, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            [
                (f"acl-{i:04d}", "private", f"u{i // 20}", "group", f"g{i % 20}", "allow", 1, now, now)
                for i in range(400)
            ],
        )
        conn.executemany(
            """INSERT INTO person_weights(
                   bot_id, platform, user_id, weight, base, correction, band,
                   source, confidence, components, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (f"b{i % 3}", "qq", f"u{i:04d}", 50, 50, 0, "mid", "auto", 0.8, "{}", now, now)
                for i in range(600)
            ],
        )
        conn.executemany(
            """INSERT INTO summary_batches(
                   id, session_id, scope, state, automatic_calls, repair_used,
                   next_retry_at, retry_reason, lease_token, lease_expires_at,
                   leased_session_revision, last_error, metadata, memory_id, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"sb-{i:04d}",
                    f"qq:GroupMessage:g{i % 12}",
                    "group",
                    "pending" if i % 4 != 0 else "completed",
                    0,
                    0,
                    now,
                    "",
                    "",
                    "",
                    "",
                    "",
                    "{}",
                    "",
                    now,
                    now,
                )
                for i in range(600)
            ],
        )
        conn.execute("ANALYZE")


class SqlQueryPlanGuardTests(unittest.TestCase):
    _tmp: tempfile.TemporaryDirectory[str]
    store: MemoryStore

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.store = MemoryStore(Path(cls._tmp.name) / "sql_plan_guards.db")
        try:
            cls.store.initialize()
            _seed_large_synthetic_store(cls.store)
        except Exception:
            cls.store.close()
            cls._tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.store.close()
        finally:
            cls._tmp.cleanup()

    def _assert_plan_case(self, case: QueryPlanCase) -> None:
        conn = self.store._conn
        # Execute query once to prove the guarded SQL stays schema-valid.
        conn.execute(case.sql, case.params).fetchmany(5)
        steps = explain_query_plan(conn, case.sql, case.params)
        joined = " | ".join(steps)

        raw_scans = find_unindexed_table_scans(
            steps,
            allow_fts_virtual_scan=case.allow_fts_virtual_scan,
        )
        self.assertEqual(
            [],
            raw_scans,
            f"[{case.name}] full table SCAN detected in plan: {joined}",
        )
        if case.expected_indexes:
            self.assertTrue(
                any(idx in joined for idx in case.expected_indexes),
                f"[{case.name}] expected one of {case.expected_indexes} in plan: {joined}",
            )
        if case.forbid_temp_btree:
            self.assertNotIn(
                "TEMP B-TREE",
                joined.upper(),
                f"[{case.name}] unexpected TEMP B-TREE sort in plan: {joined}",
            )

    def test_memories_hot_paths_stay_indexed_without_temp_btree(self) -> None:
        mt = _memory_time_sql(include_updated=False)
        mtu = _memory_time_sql(include_updated=True)
        cases = (
            QueryPlanCase(
                "memories_list_all_order",
                f"SELECT id FROM memories ORDER BY {mt} DESC, created_at DESC, id DESC LIMIT 50",
                expected_indexes=("idx_memories_list_order",),
            ),
            QueryPlanCase(
                "memories_list_validity_order",
                f"SELECT id FROM memories WHERE validity_status=? "
                f"ORDER BY {mt} DESC, created_at DESC, id DESC LIMIT 50",
                ("active",),
                expected_indexes=("idx_memories_validity_list_order",),
            ),
            QueryPlanCase(
                "memories_list_scope_order",
                f"SELECT id FROM memories WHERE scope=? "
                f"ORDER BY {mt} DESC, created_at DESC, id DESC LIMIT 50",
                ("group",),
                expected_indexes=("idx_memories_scope_list_order",),
            ),
            QueryPlanCase(
                "memories_by_session_order",
                f"SELECT id FROM memories WHERE session_id=? ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                ("qq:GroupMessage:g0",),
                expected_indexes=("idx_memories_session_order",),
            ),
            QueryPlanCase(
                "memories_by_scope_group_order",
                f"SELECT id FROM memories WHERE scope=? AND group_id=? "
                f"ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                ("group", "g0"),
                expected_indexes=("idx_memories_scope_group_order",),
            ),
            QueryPlanCase(
                "memories_by_scope_subject_order",
                f"SELECT id FROM memories WHERE scope=? AND subject_id=? "
                f"ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                ("private", "u1"),
                expected_indexes=("idx_memories_scope_subject_order",),
            ),
            QueryPlanCase(
                "memories_by_scope_object_order",
                f"SELECT id FROM memories WHERE scope=? AND object_id=? "
                f"ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                ("private", "b0"),
                expected_indexes=("idx_memories_scope_object_order",),
            ),
            QueryPlanCase(
                "memories_by_scope_person_order",
                f"SELECT id FROM memories WHERE scope=? AND visibility=? "
                f"AND subject_person_id=? AND identity_assurance=? "
                f"ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                ("private", "private_pair", "person-1", "verified"),
                expected_indexes=("idx_memories_scope_person_order",),
            ),
            QueryPlanCase(
                "memories_by_content_fingerprint",
                "SELECT id FROM memories WHERE content_fingerprint=?",
                ("fp-00010",),
                expected_indexes=("idx_memories_fingerprint",),
            ),
            QueryPlanCase(
                "memories_by_canonical_key",
                "SELECT id FROM memories WHERE canonical_key=?",
                ("ck-0010",),
                expected_indexes=("idx_memories_canonical_key",),
            ),
            QueryPlanCase(
                "memories_by_atom_domain",
                "SELECT id FROM memories WHERE owner_bot_id=? AND platform=? "
                "AND scope=? AND validity_status=? LIMIT 50",
                ("b0", "qq", "group", "active"),
                expected_indexes=("idx_memories_atom_domain",),
            ),
            QueryPlanCase(
                "memories_by_type_lifecycle_review",
                "SELECT id FROM memories WHERE memory_type=? AND lifecycle=? AND review_status=? LIMIT 50",
                ("core_memory", "stable_memory", "approved"),
                expected_indexes=("idx_memories_type_lifecycle",),
            ),
            QueryPlanCase(
                "memories_by_import_batch",
                "SELECT id FROM memories WHERE import_batch_id=? AND memory_type=?",
                ("imp-1", "fact"),
                expected_indexes=("idx_memories_import_batch",),
            ),
            QueryPlanCase(
                "memories_time_window_jd_occurred",
                "SELECT id FROM memories WHERE julianday(occurred_at) BETWEEN julianday(?) AND julianday(?) LIMIT 50",
                ("2026-03-01T00:00:00+00:00", "2026-03-10T00:00:00+00:00"),
                expected_indexes=("idx_memories_jd_occurred",),
            ),
            QueryPlanCase(
                "memories_time_window_jd_created",
                "SELECT id FROM memories WHERE julianday(created_at) BETWEEN julianday(?) AND julianday(?) LIMIT 50",
                ("2026-03-01T00:00:00+00:00", "2026-03-10T00:00:00+00:00"),
                expected_indexes=("idx_memories_jd_created",),
            ),
            QueryPlanCase(
                "memories_time_window_jd_updated",
                "SELECT id FROM memories WHERE julianday(updated_at) BETWEEN julianday(?) AND julianday(?) LIMIT 50",
                ("2026-03-01T00:00:00+00:00", "2026-03-10T00:00:00+00:00"),
                expected_indexes=("idx_memories_jd_updated",),
            ),
            QueryPlanCase(
                "memories_user_subject_active_durability",
                "SELECT id FROM memories WHERE subject_kind='user' AND lifecycle!='archived' "
                "AND subject_id=? AND owner_bot_id=? AND durability=? "
                "ORDER BY importance DESC, occurred_at DESC LIMIT 50",
                ("u1", "b0", "durable"),
                expected_indexes=("idx_memories_user_subject_active",),
            ),
            QueryPlanCase(
                "memories_fts5_inverted_match",
                "SELECT m.id FROM memories m JOIN memory_fts ON m.rowid = memory_fts.rowid "
                "WHERE memory_fts MATCH ? LIMIT 20",
                ('"咖啡"',),
                expected_indexes=("VIRTUAL TABLE INDEX",),
                allow_fts_virtual_scan=True,
            ),
        )
        for case in cases:
            with self.subTest(case=case.name):
                self._assert_plan_case(case)

    def test_timeline_hot_paths_stay_indexed_without_full_scan(self) -> None:
        tt = _timeline_time_sql()
        cases = (
            QueryPlanCase(
                "timeline_unsummarized_plain",
                "SELECT id FROM timeline WHERE session_id=? AND scope=? AND summarized_at='' "
                "ORDER BY occurred_at ASC, created_at ASC LIMIT 50",
                ("qq:GroupMessage:g0", "group"),
                expected_indexes=("idx_timeline_unsummarized",),
            ),
            QueryPlanCase(
                "timeline_unsummarized_event_time_scoped",
                f"SELECT id FROM timeline WHERE session_id=? AND scope=? AND summarized_at='' "
                f"ORDER BY {tt} ASC, created_at ASC, id ASC LIMIT 50",
                ("qq:GroupMessage:g0", "group"),
                expected_indexes=("idx_timeline_unsummarized_event_time",),
            ),
            QueryPlanCase(
                "timeline_unsummarized_event_time_session_only",
                f"SELECT id FROM timeline WHERE session_id=? AND summarized_at='' "
                f"ORDER BY {tt} ASC, created_at ASC, id ASC LIMIT 50",
                ("qq:GroupMessage:g0",),
                expected_indexes=("idx_timeline_unsummarized_session_time",),
            ),
            QueryPlanCase(
                "timeline_withdraw_lookup",
                "SELECT id FROM timeline WHERE session_id=? AND message_id=? ORDER BY rowid DESC LIMIT 50",
                ("qq:GroupMessage:g0", "m-00010"),
                expected_indexes=("idx_timeline_session_message_id",),
            ),
            QueryPlanCase(
                "timeline_session_checkpoint_partial",
                "SELECT id FROM timeline WHERE session_id=? AND llm_checkpoint_id=? AND llm_checkpoint_id!=''",
                ("qq:GroupMessage:g0", "ckpt-0"),
                expected_indexes=("idx_timeline_session_checkpoint",),
            ),
            QueryPlanCase(
                "timeline_checkpoint_discarded_partial",
                "SELECT COUNT(*) FROM timeline WHERE checkpoint_discarded_at!=''",
                expected_indexes=("idx_timeline_checkpoint_discarded",),
            ),
            QueryPlanCase(
                "timeline_dedupe_key_partial",
                "SELECT id FROM timeline WHERE dedupe_key=? AND dedupe_key!=''",
                ("dk-00010",),
                expected_indexes=("idx_timeline_dedupe_key",),
            ),
            QueryPlanCase(
                "timeline_import_batch_sequence",
                "SELECT id FROM timeline WHERE import_batch_id=? ORDER BY source_sequence ASC LIMIT 50",
                ("imp-1",),
                expected_indexes=("idx_timeline_import_batch",),
            ),
            QueryPlanCase(
                "timeline_empty_content_partial",
                "SELECT COUNT(*) FROM timeline WHERE trim(COALESCE(content,''),char(9)||char(10)||char(13)||' ')=''",
                expected_indexes=("idx_timeline_empty_content",),
            ),
            QueryPlanCase(
                "timeline_source_page_keyset",
                "SELECT id FROM timeline WHERE scope=? AND session_id=? AND julianday(occurred_at) IS NOT NULL "
                "ORDER BY julianday(occurred_at) DESC, created_at DESC, id DESC LIMIT 12",
                ("group", "qq:GroupMessage:g0"),
                expected_indexes=("idx_timeline_source_page",),
            ),
            QueryPlanCase(
                "timeline_session_event_time",
                f"SELECT id FROM timeline WHERE session_id=? AND scope=? "
                f"ORDER BY {tt} DESC, created_at DESC, id DESC LIMIT 50",
                ("qq:GroupMessage:g0", "group"),
                expected_indexes=("idx_timeline_session_event_time",),
            ),
            QueryPlanCase(
                "timeline_scope_event_time",
                f"SELECT id FROM timeline WHERE scope=? "
                f"ORDER BY {tt} DESC, created_at DESC, id DESC LIMIT 50",
                ("group",),
                expected_indexes=("idx_timeline_scope_event_time",),
            ),
            QueryPlanCase(
                "timeline_subject_event_time",
                f"SELECT id FROM timeline WHERE scope=? AND session_id=? AND subject_id=? "
                f"ORDER BY {tt} DESC, created_at DESC, id DESC LIMIT 50",
                ("group", "qq:GroupMessage:g0", "u0"),
                expected_indexes=("idx_timeline_subject_event_time",),
            ),
            QueryPlanCase(
                "timeline_object_event_time",
                f"SELECT id FROM timeline WHERE scope=? AND session_id=? AND object_id=? "
                f"ORDER BY {tt} DESC, created_at DESC, id DESC LIMIT 50",
                ("group", "qq:GroupMessage:g0", "g0"),
                expected_indexes=("idx_timeline_object_event_time",),
            ),
            QueryPlanCase(
                "timeline_cross_window_subject",
                f"SELECT id FROM timeline WHERE scope=? AND subject_id=? AND event_type=? "
                f"ORDER BY {tt} DESC, created_at DESC, id DESC LIMIT 50",
                ("group", "u0", "user_message"),
                expected_indexes=("idx_timeline_cross_window_subject",),
            ),
            QueryPlanCase(
                "timeline_retention_prune",
                "SELECT id FROM timeline WHERE summarized_at!='' "
                "AND retention_class!='historical_archive' "
                "AND COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) < julianday(?) "
                "ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) ASC LIMIT 50",
                ("2026-11-29T00:00:00Z",),
                expected_indexes=("idx_timeline_retention_prune",),
            ),
            QueryPlanCase(
                "timeline_summary_lookup",
                "SELECT id FROM timeline WHERE session_id=? AND summarized_at=? "
                "ORDER BY occurred_at ASC LIMIT 50",
                ("qq:GroupMessage:g0", "2026-11-29T00:00:00Z"),
                expected_indexes=("idx_timeline_summary",),
            ),
            QueryPlanCase(
                "timeline_source_fts_trigram",
                "SELECT rowid FROM timeline_source_fts WHERE timeline_source_fts MATCH ? LIMIT 20",
                ('"预约体检"',),
                expected_indexes=("VIRTUAL TABLE INDEX",),
                allow_fts_virtual_scan=True,
            ),
        )
        for case in cases:
            with self.subTest(case=case.name):
                self._assert_plan_case(case)

    def test_knowledge_graph_and_relationship_hot_paths_stay_indexed(self) -> None:
        cases = (
            QueryPlanCase(
                "knowledge_nodes_scope_session_updated",
                "SELECT id, label FROM knowledge_nodes WHERE scope=? AND session_id=? "
                "ORDER BY updated_at DESC, id DESC LIMIT 50",
                ("group", "qq:GroupMessage:g0"),
                expected_indexes=("idx_knowledge_nodes_scope_session_updated",),
            ),
            QueryPlanCase(
                "knowledge_nodes_type_key_lookup",
                "SELECT id FROM knowledge_nodes WHERE node_type=? AND node_key=?",
                ("topic", "key-00010"),
                expected_indexes=("sqlite_autoindex_knowledge_nodes", "idx_knowledge_nodes_lookup"),
            ),
            QueryPlanCase(
                "knowledge_nodes_trgm_match",
                "SELECT rowid FROM knowledge_label_trgm WHERE knowledge_label_trgm MATCH ? LIMIT 20",
                ('"知识图谱"',),
                expected_indexes=("VIRTUAL TABLE INDEX",),
                allow_fts_virtual_scan=True,
            ),
            QueryPlanCase(
                "knowledge_edges_by_source_node",
                "SELECT id FROM knowledge_edges WHERE source_node_id=?",
                ("kn-00010",),
                expected_indexes=("idx_knowledge_edges_source",),
            ),
            QueryPlanCase(
                "knowledge_edges_by_target_node",
                "SELECT id FROM knowledge_edges WHERE target_node_id=?",
                ("kn-00010",),
                expected_indexes=("idx_knowledge_edges_target",),
            ),
            QueryPlanCase(
                "knowledge_edges_by_source_memory",
                "SELECT id FROM knowledge_edges WHERE source_memory_id=?",
                ("mem-00010",),
                expected_indexes=("idx_knowledge_edges_source_memory",),
            ),
            QueryPlanCase(
                "knowledge_edges_recent_order",
                "SELECT id FROM knowledge_edges ORDER BY updated_at DESC, id DESC LIMIT 50",
                expected_indexes=("idx_knowledge_edges_updated",),
            ),
            QueryPlanCase(
                "relationship_edges_by_subject",
                "SELECT id FROM relationship_edges WHERE subject_kind=? AND subject_id=?",
                ("user", "u1"),
                expected_indexes=("idx_relationship_edges_subject", "sqlite_autoindex_relationship_edges"),
            ),
            QueryPlanCase(
                "relationship_edges_by_object",
                "SELECT id FROM relationship_edges WHERE object_kind=? AND object_id=?",
                ("bot", "b0"),
                expected_indexes=("idx_relationship_edges_object",),
            ),
            QueryPlanCase(
                "relationship_edges_by_source_memory",
                "SELECT id FROM relationship_edges WHERE source_memory_id=?",
                ("mem-00010",),
                expected_indexes=("idx_relationship_edges_source_memory",),
            ),
        )
        for case in cases:
            with self.subTest(case=case.name):
                self._assert_plan_case(case)

    def test_embeddings_acl_emotion_portrait_identity_and_queue_hot_paths(self) -> None:
        cases = (
            QueryPlanCase(
                "embeddings_provider_join_memories",
                "SELECT m.id, e.dimension FROM memory_embeddings e "
                "JOIN memories m ON m.id=e.memory_id WHERE e.provider_id=?",
                ("prov-a",),
                expected_indexes=("idx_memory_embeddings_provider",),
            ),
            QueryPlanCase(
                "embeddings_point_batch_lookup",
                "SELECT memory_id, vector FROM memory_embeddings "
                "WHERE provider_id=? AND memory_id IN ('mem-00000','mem-00002')",
                ("prov-a",),
                expected_indexes=("sqlite_autoindex_memory_embeddings", "idx_memory_embeddings_provider"),
            ),
            QueryPlanCase(
                "emotion_events_bot_scope_session",
                "SELECT event_id FROM emotion_events WHERE bot_id=? AND scope=? AND session_id=? "
                "ORDER BY occurred_at DESC LIMIT 50",
                ("b0", "group", "qq:GroupMessage:g0"),
                expected_indexes=("idx_emotion_events_session",),
            ),
            QueryPlanCase(
                "emotion_events_session_only",
                "SELECT event_id FROM emotion_events WHERE session_id=? ORDER BY occurred_at DESC LIMIT 50",
                ("qq:GroupMessage:g0",),
                expected_indexes=("idx_emotion_events_session_only",),
            ),
            QueryPlanCase(
                "emotion_events_trace_lookup",
                "SELECT event_id FROM emotion_events WHERE trace_id=?",
                ("tr-10",),
                expected_indexes=("idx_emotion_events_trace",),
            ),
            QueryPlanCase(
                "emotion_events_delivery_lower_scope",
                "SELECT * FROM emotion_events WHERE bot_id=? AND LOWER(scope)=? AND platform=? LIMIT 50",
                ("b0", "group", "qq"),
                expected_indexes=("idx_emotion_events_delivery_scope",),
            ),
            QueryPlanCase(
                "portrait_facts_person_active",
                "SELECT id FROM portrait_facts WHERE person_id=? AND status=? AND sensitivity=? "
                "ORDER BY updated_at DESC LIMIT 50",
                ("person-1", "active", "normal"),
                expected_indexes=("idx_portrait_facts_person",),
            ),
            QueryPlanCase(
                "acl_rules_by_owner",
                "SELECT id FROM memory_acl_rules WHERE owner_scope=? AND owner_id=? AND enabled=1",
                ("private", "u1"),
                expected_indexes=("idx_memory_acl_owner", "sqlite_autoindex_memory_acl_rules"),
            ),
            QueryPlanCase(
                "acl_rules_by_reader",
                "SELECT id FROM memory_acl_rules WHERE reader_scope=? AND reader_id=? AND enabled=1",
                ("group", "g0"),
                expected_indexes=("idx_memory_acl_reader",),
            ),
            QueryPlanCase(
                "identities_natural_key_lookup",
                "SELECT id FROM identities WHERE platform=? AND entity_kind=? AND entity_id=?",
                ("qq", "user", "u0001"),
                expected_indexes=("sqlite_autoindex_identities",),
            ),
            QueryPlanCase(
                "person_weights_primary_key_lookup",
                "SELECT weight FROM person_weights WHERE bot_id=? AND platform=? AND user_id=?",
                ("b0", "qq", "u0001"),
                expected_indexes=("sqlite_autoindex_person_weights",),
            ),
            QueryPlanCase(
                "injection_logs_recent_created",
                "SELECT id FROM injection_logs ORDER BY created_at DESC LIMIT 50",
                expected_indexes=("idx_injection_logs_created",),
            ),
            QueryPlanCase(
                "summary_batches_session_queue",
                "SELECT id FROM summary_batches WHERE session_id=? AND state=? "
                "ORDER BY next_retry_at ASC LIMIT 20",
                ("qq:GroupMessage:g0", "pending"),
                expected_indexes=("idx_summary_batches_queue",),
            ),
            QueryPlanCase(
                "summary_batches_global_queue",
                "SELECT id FROM summary_batches WHERE state=? "
                "ORDER BY next_retry_at ASC, created_at ASC LIMIT 20",
                ("pending",),
                expected_indexes=("idx_summary_batches_global_queue",),
            ),
        )
        for case in cases:
            with self.subTest(case=case.name):
                self._assert_plan_case(case)

    def test_live_store_hot_methods_emit_indexed_sql(self) -> None:
        """Trace real MemoryStore sync methods and verify their emitted SELECTs avoid full table scans."""
        traced_selects: list[str] = []

        def _capture(sql: str) -> None:
            stripped = sql.strip()
            if stripped.upper().startswith("SELECT ") and "sqlite_master" not in stripped.lower():
                traced_selects.append(stripped)

        with self.store._read_conn_sync() as read_conn:
            read_conn.set_trace_callback(_capture)
            try:
                self.store._list_memories_sync(
                    limit=20,
                    offset=0,
                    include_pending=True,
                    query="",
                    memory_type="",
                    scope="group",
                    visibility="",
                    review_status="",
                    lifecycle="",
                    session_id="",
                    group_id="",
                    entity_id="",
                    memory_types=None,
                    lifecycle_values=None,
                    visibility_values=None,
                    source_plugin_exclude="",
                )
                self.store._list_memories_sync(
                    limit=20,
                    offset=0,
                    include_pending=True,
                    query="",
                    memory_type="",
                    scope="",
                    visibility="",
                    review_status="",
                    lifecycle="",
                    session_id="qq:GroupMessage:g0",
                    group_id="",
                    entity_id="",
                    memory_types=None,
                    lifecycle_values=None,
                    visibility_values=None,
                    source_plugin_exclude="",
                )
                self.store._list_emotion_events_sync("b0", "qq:GroupMessage:g0", 20)
            finally:
                read_conn.set_trace_callback(None)

        self.assertGreaterEqual(len(traced_selects), 3)
        for sql in traced_selects:
            steps = explain_query_plan(self.store._conn, sql)
            raw_scans = find_unindexed_table_scans(steps)
            self.assertEqual([], raw_scans, f"Live SQL degraded to full SCAN:\nSQL: {sql}\nPLAN: {steps}")

    def test_live_timeline_hot_methods_emit_indexed_sql(self) -> None:
        """Trace live MemoryStore timeline reader paths and confirm zero full table SCANs."""
        traced_selects: list[str] = []

        def _capture(sql: str) -> None:
            stripped = sql.strip()
            if stripped.upper().startswith("SELECT ") and "sqlite_master" not in stripped.lower():
                traced_selects.append(stripped)

        tconn, tlock = self.store._timeline_read_connection()
        with tlock:
            tconn.set_trace_callback(_capture)
            try:
                self.store._recent_timeline_sync(20, "group", "qq:GroupMessage:g0", "", 0)
                self.store._recent_timeline_sync(20, "group", "qq:GroupMessage:g0", "u0", 0)
            finally:
                tconn.set_trace_callback(None)

        self.assertGreaterEqual(len(traced_selects), 3)
        for sql in traced_selects:
            steps = explain_query_plan(self.store._conn, sql)
            raw_scans = find_unindexed_table_scans(steps)
            self.assertEqual([], raw_scans, f"Live timeline SQL degraded to full SCAN:\nSQL: {sql}\nPLAN: {steps}")

    def test_legacy_partial_idx_knowledge_edges_source_memory_upgrades_and_stays_indexed(self) -> None:
        """Old DBs holding a partial idx_knowledge_edges_source_memory (WHERE ...) must upgrade to full index."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "legacy_partial_ke_idx.db"
            store = MemoryStore(db_path)
            store.initialize()
            try:
                _seed_large_synthetic_store(store)
                with store._lock, store._conn:
                    store._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
                    store._conn.execute(
                        "CREATE INDEX idx_knowledge_edges_source_memory "
                        "ON knowledge_edges(source_memory_id) WHERE source_memory_id != ''"
                    )
                    store._conn.execute("ANALYZE")
                    legacy_sql = store._conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='index' "
                        "AND name='idx_knowledge_edges_source_memory'"
                    ).fetchone()[0]
                    self.assertIn("WHERE", str(legacy_sql).upper())
                    before_plan = explain_query_plan(
                        store._conn,
                        "SELECT id FROM knowledge_edges WHERE source_memory_id=?",
                        ("mem-00010",),
                    )
                    self.assertTrue(
                        find_unindexed_table_scans(before_plan),
                        f"Expected partial index to fail matching parameterized equality: {before_plan}",
                    )
            finally:
                store.close()

            reopened = MemoryStore(db_path)
            try:
                reopened.initialize()
                with reopened._lock, reopened._conn:
                    reopened._conn.execute("ANALYZE")
                upgraded_sql = reopened._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' "
                    "AND name='idx_knowledge_edges_source_memory'"
                ).fetchone()[0]
                self.assertNotIn("WHERE", str(upgraded_sql).upper())
                after_plan = explain_query_plan(
                    reopened._conn,
                    "SELECT id FROM knowledge_edges WHERE source_memory_id=?",
                    ("mem-00010",),
                )
                self.assertEqual([], find_unindexed_table_scans(after_plan), after_plan)
                joined = " | ".join(after_plan)
                self.assertIn("idx_knowledge_edges_source_memory", joined)
                self.assertNotIn("TEMP B-TREE", joined.upper())
            finally:
                reopened.close()


if __name__ == "__main__":
    unittest.main()

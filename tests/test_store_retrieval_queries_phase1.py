"""Parity, AST-isolation, and edge-case tests for extracted retrieval query helpers."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import store as store_mod  # noqa: E402
from astrbot_plugin_memory_companion.core import storage as storage_pkg  # noqa: E402
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord  # noqa: E402
from astrbot_plugin_memory_companion.core.storage import retrieval_queries as rq  # noqa: E402
from astrbot_plugin_memory_companion.core.store import MemoryStore  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


class RetrievalQueriesFacadeParityTests(unittest.TestCase):
    def test_exact_reexport_and_identity_parity_across_storage_and_store(self) -> None:
        self.assertTrue(rq.__all__)
        self.assertEqual(set(rq.__all__), set(storage_pkg.__all__))
        for name in rq.__all__:
            self.assertTrue(hasattr(storage_pkg, name), f"core.storage missing {name}")
            self.assertTrue(hasattr(store_mod, name), f"core.store missing {name}")
            extracted_obj = getattr(rq, name)
            self.assertIs(
                getattr(storage_pkg, name),
                extracted_obj,
                f"core.storage.{name} identity mismatch",
            )
            self.assertIs(
                getattr(store_mod, name),
                extracted_obj,
                f"core.store.{name} identity mismatch",
            )

    def test_memory_store_facade_staticmethods_and_constants_match_extracted_module(self) -> None:
        static_aliases = (
            "_dual_track_cjk_tokens",
            "_cjk_bigrams",
            "_fts_term_variants",
            "_quote_fts_term",
            "_like_pattern",
            "_like_id",
            "_escape_like_suffix",
            "_quote_sqlite_ident",
            "_bot_scope_clause",
        )
        for name in static_aliases:
            self.assertIs(
                getattr(MemoryStore, name),
                getattr(rq, name),
                f"MemoryStore.{name} must resolve to the exact extracted function",
            )
        self.assertEqual(rq.MEMORY_FTS_SCHEMA_VERSION, MemoryStore.MEMORY_FTS_SCHEMA_VERSION)
        self.assertEqual(rq.SQLITE_IN_CHUNK_SIZE, store_mod.SQLITE_IN_CHUNK_SIZE)
        self.assertEqual(4, len(store_mod._FTS_REBUILD_REGISTRY))
        self.assertEqual(
            {
                "memory_fts",
                "timeline_source_fts",
                "knowledge_label_trgm",
                "knowledge_label_cjk_fts",
            },
            {spec.fts_table for spec in store_mod._FTS_REBUILD_REGISTRY},
        )

    def test_ast_confirms_zero_circular_imports_back_to_core_store(self) -> None:
        files = (
            ROOT / "core" / "storage" / "__init__.py",
            ROOT / "core" / "storage" / "retrieval_queries.py",
        )
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        self.assertNotIn("store", parts, f"{path} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    parts = [p for p in mod.split(".") if p]
                    self.assertNotIn("store", parts, f"{path} imports from {mod}")
                    for alias in node.names:
                        self.assertNotEqual("store", alias.name, f"{path} imports store symbol")

    def test_memory_store_monkeypatching_still_propagates_through_facades(self) -> None:
        class _SubStore(MemoryStore):
            pass

        with patch.object(_SubStore, "_quote_fts_term", staticmethod(lambda tok: f"<{tok}>")):
            self.assertEqual("(<alpha> AND <beta>)", _SubStore._fts_clause_from_tokens(["alpha", "beta"]))
            self.assertEqual("(<买> AND <iphone16>)", _SubStore._fts_term_clause("买iPhone16"))

        dummy = MemoryStore.__new__(MemoryStore)
        with patch.object(dummy, "_fts_term_variants", return_value=["tok_a", "tok_b"]):
            self.assertEqual('("tok_a" AND "tok_b")', dummy._fts_match_query(["anything"]))


class TokenizationAndFtsBuilderTests(unittest.TestCase):
    def test_dual_track_cjk_tokens_mixed_cjk_ascii_and_dedup(self) -> None:
        self.assertEqual(([], [], []), rq._dual_track_cjk_tokens(""))
        self.assertEqual(([], [], []), rq._dual_track_cjk_tokens("   !!!---...   "))

        ascii_tokens, bigrams, unigrams = rq._dual_track_cjk_tokens(
            "去B站看番 买iPhone16 Python3.12 火锅火锅吃火锅"
        )
        self.assertEqual(["b", "iphone16", "python3", "12"], ascii_tokens)
        self.assertEqual(["站看", "看番", "火锅", "锅火", "锅吃", "吃火"], bigrams)
        self.assertEqual(["去", "站", "看", "番", "买", "火", "锅", "吃"], unigrams)
        self.assertEqual(bigrams, rq._cjk_bigrams("去B站看番 买iPhone16 Python3.12 火锅火锅吃火锅"))

    def test_dual_track_cjk_tokens_respects_caps_and_single_cjk_char(self) -> None:
        ascii_tokens, bigrams, unigrams = rq._dual_track_cjk_tokens("猫")
        self.assertEqual([], ascii_tokens)
        self.assertEqual([], bigrams)
        self.assertEqual(["猫"], unigrams)

        cjk_run = "".join(chr(0x4E00 + i) for i in range(60))
        ascii_run = " ".join(f"w{i}" for i in range(30))
        a, b, u = rq._dual_track_cjk_tokens(
            f"{cjk_run} {ascii_run}",
            max_bigrams=5,
            max_unigrams=7,
            max_ascii=4,
        )
        self.assertEqual(4, len(a))
        self.assertEqual(5, len(b))
        self.assertEqual(7, len(u))

    def test_fts_term_variants_and_clause_building_normal_and_adversarial(self) -> None:
        self.assertEqual([], rq._fts_term_variants(""))
        self.assertEqual([], rq._fts_term_variants("!!! *** ()"))
        self.assertEqual(["猫"], rq._fts_term_variants("猫"))
        self.assertEqual(["火锅"], rq._fts_term_variants("火锅"))
        self.assertEqual(["成都", "都旅", "旅游"], rq._fts_term_variants("成都旅游"))
        self.assertEqual(["买", "iphone16"], rq._fts_term_variants("买iPhone16"))

        long_cjk = "".join(chr(0x4E00 + i) for i in range(40))
        self.assertEqual(rq.FTS_TERM_MAX_VARIANTS, len(rq._fts_term_variants(long_cjk)))

        self.assertEqual('""', rq._quote_fts_term(""))
        self.assertEqual('"a""b""c"', rq._quote_fts_term('a"b"c'))
        self.assertEqual("", rq._fts_clause_from_tokens([]))
        self.assertEqual('"hello"', rq._fts_clause_from_tokens(["hello"]))
        self.assertEqual('("成都" AND "都旅" AND "旅游")', rq._fts_term_clause("成都旅游"))

    def test_fts_match_query_dedup_caps_and_adversarial_operators(self) -> None:
        self.assertEqual("", rq._fts_match_query(None))
        self.assertEqual("", rq._fts_match_query(["", "   ", "!!!"]))
        self.assertEqual(
            '"火锅" OR ("成都" AND "都旅" AND "旅游")',
            rq._fts_match_query(["火锅", "火锅", "成都旅游", "  火锅  "]),
        )

        # Clause cap (24)
        many_single_terms = [f"term{i}" for i in range(40)]
        q_many = rq._fts_match_query(many_single_terms)
        self.assertEqual(rq.FTS_MATCH_MAX_CLAUSES, len(q_many.split(" OR ")))

        # Token budget cap (48): 6 terms x 10 bigrams each -> clipped to 48 total tokens
        long_terms = ["".join(chr(0x4E00 + base + i) for i in range(11)) for base in range(0, 80, 12)]
        q_budget = rq._fts_match_query(long_terms)
        token_count = sum(part.count('"') // 2 for part in q_budget.split(" OR "))
        self.assertLessEqual(token_count, rq.FTS_MATCH_MAX_TOKENS)
        self.assertEqual(rq.FTS_MATCH_MAX_TOKENS, token_count)

        # Adversarial FTS5 syntax tokens must be safely quoted and executable against real FTS5
        adversarial = [
            'foo" OR 1=1 --',
            "NOT NEAR/2 *",
            "column:value ^prefix",
            '"""((()))"""',
            "AND OR NOT",
        ]
        adv_query = rq._fts_match_query(adversarial)
        self.assertTrue(adv_query)
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(search_text, tokenize='unicode61')")
            conn.execute("INSERT INTO t(search_text) VALUES (?)", ("foo column value prefix",))
            rows = conn.execute("SELECT rowid FROM t WHERE t MATCH ?", (adv_query,)).fetchall()
            self.assertEqual([(1,)], rows)
        finally:
            conn.close()

    def test_memory_fts_text_handles_normal_placeholder_metadata_and_associations(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                """
                CREATE TABLE memories (
                    id TEXT, memory_type TEXT, scope TEXT, session_id TEXT, group_id TEXT,
                    visibility TEXT, subject_kind TEXT, subject_id TEXT, subject_name TEXT,
                    object_kind TEXT, object_id TEXT, object_name TEXT, content TEXT,
                    evidence TEXT, confidence REAL, importance REAL, review_status TEXT,
                    lifecycle TEXT, source_plugin TEXT, owner_bot_id TEXT, platform TEXT,
                    occurred_at TEXT, created_at TEXT, updated_at TEXT, tags TEXT, metadata TEXT
                )
                """
            )
            meta = {
                "canonical_summary": "周末约去吃重庆火锅",
                "persona_summary": "喜欢在周五晚上看Python源码",
                "title": "成都美食记",
                "key_facts": ["喜欢微辣红油锅底"],
                "query_anchors": ["火锅清单"],
                "associations": [{"cue": "九宫格", "content": "毛肚鸭肠配菜"}],
            }
            conn.execute(
                """
                INSERT INTO memories VALUES (
                    'm1', 'important_event', 'private', 'qq:private:u1', '',
                    'private_pair', 'user', 'u1', '小满',
                    'bot', 'b1', '伴侣', '喜欢在周五晚上看Python源码',
                    '聊天记录', 0.9, 0.8, 'auto',
                    'stable_memory', 'memory_companion', 'b1', 'qq',
                    '2026-09-01T10:00:00+00:00', '2026-09-01T10:00:00+00:00', '2026-09-01T10:00:00+00:00',
                    ?, ?
                )
                """,
                (json.dumps(["聚餐", "编程"], ensure_ascii=False), json.dumps(meta, ensure_ascii=False)),
            )
            # Bot Personal archive placeholder should return "" even with non-empty content
            conn.execute(
                """
                INSERT INTO memories VALUES (
                    'm_placeholder', 'fact', 'private', 'qq:private:u1', '',
                    'private_pair', 'user', 'u1', '小满',
                    'bot', 'b1', '伴侣', 'Bot Personal archive reference [arc_1]',
                    '', 0.5, 0.5, 'auto',
                    'stable_memory', 'bot_personal_bridge', 'b1', 'qq',
                    '', '', '', '[]', '{}'
                )
                """
            )
            # All-empty row with malformed JSON tags/metadata should also return ""
            conn.execute(
                """
                INSERT INTO memories VALUES (
                    'm_empty', '', '', '', '',
                    '', '', '', '',
                    '', '', '', '',
                    '', 0.5, 0.5, 'auto',
                    'stable_memory', '', '', '',
                    '', '', '', 'bad-json', 'bad-json'
                )
                """
            )
            row1 = conn.execute("SELECT * FROM memories WHERE id='m1'").fetchone()
            row_placeholder = conn.execute("SELECT * FROM memories WHERE id='m_placeholder'").fetchone()
            row_empty = conn.execute("SELECT * FROM memories WHERE id='m_empty'").fetchone()

            fts_text = rq._memory_fts_text(row1)
            self.assertIn("python", fts_text)
            self.assertIn("火锅", fts_text)
            self.assertIn("红油", fts_text)
            self.assertIn("九宫格", fts_text)
            self.assertEqual("", rq._memory_fts_text(row_placeholder))
            self.assertEqual("", rq._memory_fts_text(row_empty))

            # Verify custom tokenizer injection works cleanly
            called = []

            def _fake_tok(text: str):
                called.append(text)
                return ["tok_ascii"], ["双字"], ["单"]

            custom = rq._memory_fts_text(row1, tokenizer=_fake_tok)
            self.assertEqual(1, len(called))
            self.assertTrue(custom.startswith("tok_ascii 双字 单 "))
        finally:
            conn.close()


class SqlEscapingCursorAndQueryBuilderTests(unittest.TestCase):
    def test_like_escaping_sqlite_ident_and_chunk_sequence(self) -> None:
        self.assertEqual(r"%100\%\_ready\\now%", rq._like_pattern(r"100%_ready\now"))
        self.assertEqual(r"%a\%b\_c\\d", rq._like_id(r"a%b_c\d"))
        self.assertEqual(r"abc\%\_\\", rq._escape_like_suffix(r"  ABC%_\  "))
        self.assertEqual('"my""table"', rq._quote_sqlite_ident('my"table'))

        self.assertEqual([], rq._chunk_sequence([]))
        self.assertEqual([450, 450, 100], [len(c) for c in rq._chunk_sequence(list(range(1000)))])
        self.assertEqual([500, 10], [len(c) for c in rq._chunk_sequence(list(range(510)), chunk_size=9999)])
        self.assertEqual([[1], [2]], rq._chunk_sequence((1, 2), chunk_size=0))

    def test_time_sql_order_key_and_keyset_cursor_roundtrip(self) -> None:
        self.assertEqual(
            "COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0)",
            rq._timeline_time_sql(),
        )
        self.assertEqual(
            "COALESCE(julianday(NULLIF(t.occurred_at, '')), julianday(NULLIF(t.created_at, '')), 0)",
            rq._timeline_time_sql("t"),
        )
        self.assertEqual(
            "COALESCE(julianday(NULLIF(m.valid_from, '')), julianday(NULLIF(m.occurred_at, '')), "
            "julianday(NULLIF(m.updated_at, '')), julianday(NULLIF(m.created_at, '')), 0)",
            rq._memory_time_sql("m", include_updated=True, include_valid_from=True),
        )

        k1 = rq._timeline_order_key({"occurred_at": "2026-09-01T12:00:00Z", "created_at": "2026-09-01T12:00:01Z", "id": "t1"})
        k2 = rq._timeline_order_key({"occurred_at": "not-a-date", "created_at": "2026-09-01T12:00:00", "id": "t2"})
        k3 = rq._timeline_order_key({"occurred_at": "", "created_at": "", "id": "t3"})
        self.assertEqual(k1[0], k2[0])
        self.assertEqual(float("-inf"), k3[0])

        token = rq.encode_time_keyset_cursor(
            occurred_at="2026-09-01T12:00:00+00:00",
            created_at="2026-09-01T12:00:05+00:00",
            row_id="mem_42",
        )
        self.assertEqual(
            ("2026-09-01T12:00:00+00:00", "2026-09-01T12:00:05+00:00", "mem_42"),
            rq.decode_time_keyset_cursor(token),
        )
        self.assertEqual(("o", "c", "i"), rq.decode_time_keyset_cursor(("o", "c", "i")))
        self.assertIsNone(rq.decode_time_keyset_cursor(("o", "c", "")))
        self.assertIsNone(rq.decode_time_keyset_cursor("not-valid-base64!!!"))
        self.assertIsNone(rq.decode_time_keyset_cursor(""))

        conn = sqlite3.connect(":memory:")
        try:
            self.assertEqual(("", []), rq._keyset_seek_predicate(conn, rq._memory_time_sql(), None))
            clause, params = rq._keyset_seek_predicate(conn, rq._memory_time_sql(), token)
            self.assertIn("<= ?", clause)
            self.assertIn("created_at = ? AND id < ?", clause)
            self.assertEqual(5, len(params))
            self.assertEqual("mem_42", params[-1])
        finally:
            conn.close()

    def test_bot_scope_clause_fail_closed_and_identifier_guard(self) -> None:
        self.assertEqual((" AND COALESCE(owner_bot_id, '')=''", []), rq._bot_scope_clause("owner_bot_id", ""))
        self.assertEqual(("", []), rq._bot_scope_clause("owner_bot_id", "", allow_all_when_empty=True))
        self.assertEqual(
            (" AND (m.owner_bot_id=? OR m.owner_bot_id='')", ["bot_1"]),
            rq._bot_scope_clause("m.owner_bot_id", "bot_1"),
        )
        self.assertEqual(("", []), rq._bot_scope_clause("owner_bot_id; DROP TABLE memories", "bot_1"))
        self.assertEqual(("", []), rq._bot_scope_clause("", "bot_1"))

    def test_build_fts_and_keyword_candidate_queries_and_live_store_parity(self) -> None:
        self.assertEqual(("", []), rq.build_fts_candidate_query("", "m.is_archive_ref = 0", limit=10, include_pending=False))
        self.assertEqual(("", []), rq.build_keyword_candidate_query([], "is_archive_ref = 0", limit=10, include_pending=False))
        self.assertEqual(("", []), rq.build_keyword_candidate_query(["  "], "is_archive_ref = 0", limit=10, include_pending=False))

        sql_group, params_group = rq.build_fts_candidate_query(
            '"火锅"',
            "m.is_archive_ref = 0",
            limit=25,
            include_pending=False,
            owner_bot_id="bot_9",
            scope="group",
            group_id="g_100",
            user_id="u_1",
            subject_person_id="p_1",
            light_projection=True,
        )
        self.assertIn("JOIN memories m ON m.rowid = memory_fts.rowid", sql_group)
        self.assertIn("m.review_status != 'pending'", sql_group)
        self.assertIn("m.group_id = ?", sql_group)
        self.assertIn("m.subject_person_id = ?", sql_group)
        self.assertIn("m.reinforcement_score", sql_group)
        self.assertNotIn("SELECT m.*", sql_group)
        self.assertEqual(['"火锅"', "bot_9", "g_100", "u_1", "u_1", "p_1", 25], params_group)

        sql_legacy, params_legacy = rq.build_fts_candidate_query(
            '"火锅"',
            "m.is_archive_ref = 0",
            limit=0,
            include_pending=True,
            owner_bot_id="self",
            scope="private",
            session_id="qq:private:u1",
            strict_session_only=True,
            fts_uses_rowid=False,
        )
        self.assertIn("JOIN memories m ON m.id = memory_fts.memory_id", sql_legacy)
        self.assertNotIn("review_status != 'pending'", sql_legacy)
        self.assertNotIn("owner_bot_id", sql_legacy)
        self.assertIn("m.session_id = ?", sql_legacy)
        self.assertEqual(['"火锅"', "qq:private:u1", 1], params_legacy)

        many_kw = [f"kw_{i}" for i in range(20)] + ["kw_0", "KW_1"]
        sql_kw, params_kw = rq.build_keyword_candidate_query(
            many_kw,
            "is_archive_ref = 0",
            limit=15,
            include_pending=False,
        )
        self.assertNotIn("metadata LIKE", sql_kw)
        self.assertIn("ESCAPE '\\'", sql_kw)
        # 12 deduplicated terms * 9 columns + 1 limit param
        self.assertEqual(rq.KEYWORD_CANDIDATE_MAX_TERMS * len(rq._KEYWORD_CANDIDATE_COLUMNS) + 1, len(params_kw))
        self.assertEqual(15, params_kw[-1])

        # Live MemoryStore round-trip with FTS5 + keyword LIKE fallback
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "phase1.db")
            store.initialize()
            try:
                _run(
                    store.insert_memory(
                        MemoryRecord(
                            id="mem_hotpot",
                            scope="private",
                            session_id="qq:private:u1",
                            subject=EntityRef(kind="user", id="u1"),
                            content="周末在成都吃重庆火锅 100%_pure",
                            tags=["美食", "成都"],
                        )
                    )
                )
                fts_hits = _run(store.list_fts_candidate_memories(["成都", "火锅"], limit=10))
                self.assertEqual(["mem_hotpot"], [m.id for m in fts_hits])

                kw_hits = _run(store.list_keyword_candidate_memories(["100%_pure"], limit=10))
                self.assertEqual(["mem_hotpot"], [m.id for m in kw_hits])

                kw_miss = _run(store.list_keyword_candidate_memories(["100Xpure"], limit=10))
                self.assertEqual([], kw_miss)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

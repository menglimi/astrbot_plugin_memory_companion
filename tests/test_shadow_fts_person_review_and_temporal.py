"""Comprehensive backend tests for asymmetric embedding prefixes, SQLite WAL safety
probe, cross-day summary splitting, atomic contentless shadow FTS5 rebuild,
structured sub-fact pruning, stream-only fallback, dual-pool reservation, and
bot/platform-isolated person pending review."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gc
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion import page_api as page_api_module
from astrbot_plugin_memory_companion.core.dual_pool_reservation import apply_dual_pool_reservation
from astrbot_plugin_memory_companion.core.embedding_preprocess import (
    apply_embedding_prefix,
    compose_fingerprint_revision,
    fit_text_for_embedding,
    prefix_revision_token,
    query_prefix_cache_tag,
)
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SearchResult, SessionContext, clean_text
from astrbot_plugin_memory_companion.core.person_review import (
    extract_social_traits,
    list_person_pending_reviews_sync,
    query_person_traits_and_pending_counts_sync,
    resolve_pending_review_sync,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.shadow_embedding import (
    compare_embedding_fingerprints,
    provider_fingerprint,
)
from astrbot_plugin_memory_companion.core.shadow_fts_rebuild import (
    rebuild_memory_fts_atomic_shadow_sync,
    resolve_fts_rebuild_batch_size,
)
from astrbot_plugin_memory_companion.core.sqlite_wal_probe import (
    detect_mount_filesystem,
    probe_sqlite_wal_safety,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.stream_fallback import (
    call_text_chat_with_stream_fallback,
    clear_stream_only_cache,
    invoke_text_chat_stream_accumulated,
    is_provider_marked_stream_only,
    mark_provider_stream_only,
)
from astrbot_plugin_memory_companion.core.subfact_pruning import (
    UNDISCLOSED_BOT_SELF_NOTICE,
    build_linked_assertion_refs,
    format_epistemic_boundary_notice,
    prune_expired_subfacts,
)
from astrbot_plugin_memory_companion.core.summary_window_split import (
    find_cross_day_or_gap_split_index,
    is_idle_short_chat_ready,
    split_window_by_day_and_gap,
)
from astrbot_plugin_memory_companion.core.summary_worthiness_gate import assess_summary_batch_worthiness
from astrbot_plugin_memory_companion.core.topic_segmentation import (
    memory_embedding_text_hash_v2,
    memory_embedding_text_v2,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code


class EmbeddingPreprocessAndHashStabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_default_empty_prefixes_keep_fingerprint_and_long_v2_hash_lossless(self) -> None:
        provider = SimpleNamespace(model_name="bge-m3", embedding_dim=1024)
        fp_default = provider_fingerprint(provider, "emb_p1", 1024)
        fp_empty = provider_fingerprint(provider, "emb_p1", 1024, doc_prefix="")
        self.assertEqual(fp_default.normalized_key, fp_empty.normalized_key)
        self.assertEqual("", prefix_revision_token(""))
        self.assertEqual("", query_prefix_cache_tag(""))
        self.assertTrue(query_prefix_cache_tag("query: ").startswith("qpfx:"))

        fp_prefixed = provider_fingerprint(provider, "emb_p1", 1024, doc_prefix="passage: ")
        self.assertNotEqual(fp_default.normalized_key, fp_prefixed.normalized_key)
        self.assertIn("dpfx:", fp_prefixed.revision)
        cmp_res = compare_embedding_fingerprints(fp_default, fp_prefixed, active_vector_count=100)
        self.assertTrue(cmp_res["mismatch"])

        rev_combined = compose_fingerprint_revision("v2", doc_prefix="passage: ")
        self.assertTrue(rev_combined.startswith("v2|dpfx:"))

        # Long (>limit) memory text/hash must remain byte-for-byte identical to clean_text (no silent churn).
        long_content = "开头内容" + ("甲乙丙丁" * 120) + "结尾结论"
        long_facts = [f"要点{i}：" + ("测试内容" * 30) for i in range(6)]
        rec = MemoryRecord(
            id="m_long",
            memory_type="conversation_summary",
            content=long_content,
            metadata={"key_facts": long_facts},
        )
        v2_default = memory_embedding_text_v2(rec, max_chars=260)
        v2_smart = memory_embedding_text_v2(rec, max_chars=260, smart_head_tail=True)
        self.assertNotIn(" ... ", v2_default)
        self.assertTrue(v2_default.endswith("…"))
        self.assertIn(" ... ", v2_smart)
        self.assertNotEqual(v2_default, v2_smart)
        self.assertTrue(memory_embedding_text_hash_v2(rec, max_chars=1200))

    def test_smart_60_40_head_tail_truncation_preserves_opening_and_closing(self) -> None:
        opening = "OPENING_ANCHOR_" + ("A" * 200)
        middle = "MIDDLE_NOISE_" + ("M" * 600)
        closing = ("Z" * 180) + "_CLOSING_RESOLUTION"
        full = f"{opening} {middle} {closing}"
        fitted = fit_text_for_embedding(full, max_chars=240, head_ratio=0.60)
        self.assertLessEqual(len(fitted), 240)
        self.assertIn("OPENING_ANCHOR_", fitted)
        self.assertIn("_CLOSING_RESOLUTION", fitted)
        self.assertIn(" ... ", fitted)

        prefixed = apply_embedding_prefix(full, "query: ", max_chars=240)
        self.assertTrue(prefixed.startswith("query: "))
        self.assertLessEqual(len(prefixed), 240)
        self.assertIn("OPENING_ANCHOR_", prefixed)
        self.assertIn("_CLOSING_RESOLUTION", prefixed)

    async def test_query_prefix_cache_isolation_and_outer_l1_cache_hit(self) -> None:
        class _PrefixAwareEmbeddingProvider:
            def __init__(self) -> None:
                self.calls: list[str] = []

            async def get_embedding(self, text: str) -> list[float]:
                self.calls.append(text)
                if text.startswith("query: "):
                    return [0.0, 0.0, 1.0, 0.0]
                return [1.0, 0.0, 0.0, 0.0]

        class _AlwaysOpenBreaker:
            def allow_request(self, *_args, **_kwargs):
                return False, False

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "qpfx_cache.db")
            store.initialize()
            try:
                m_plain = MemoryRecord(
                    id="mem_plain_space",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    owner_bot_id="b1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    memory_type="conversation_summary",
                    content="未加前缀向量空间的京都日出记忆",
                )
                m_prefixed = MemoryRecord(
                    id="mem_prefixed_space",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    owner_bot_id="b1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    memory_type="conversation_summary",
                    content="加查询前缀向量空间的京都日出记忆",
                )
                await store.insert_memory(m_plain)
                await store.insert_memory(m_prefixed)
                await store.upsert_memory_embedding(
                    memory_id=m_plain.id,
                    provider_id="shared_emb",
                    text_hash=memory_embedding_text_hash_v2(m_plain),
                    vector=[1.0, 0.0, 0.0, 0.0],
                )
                await store.upsert_memory_embedding(
                    memory_id=m_prefixed.id,
                    provider_id="shared_emb",
                    text_hash=memory_embedding_text_hash_v2(m_prefixed),
                    vector=[0.0, 0.0, 1.0, 0.0],
                )
                ctx = SessionContext(
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u1",
                    user_id="u1",
                    bot_id="b1",
                )
                provider = _PrefixAwareEmbeddingProvider()
                engine_plain = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    embedding_enabled=True,
                    embedding_provider=provider,
                    embedding_provider_id="shared_emb",
                    embedding_score_threshold=0.5,
                    query_vector_cache_ttl_seconds=60.0,
                    embedding_query_prefix="",
                )
                engine_prefixed = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    embedding_enabled=True,
                    embedding_provider=provider,
                    embedding_provider_id="shared_emb",
                    embedding_score_threshold=0.5,
                    query_vector_cache_ttl_seconds=60.0,
                    embedding_query_prefix="query: ",
                )

                # 1. Warm the shared process-wide query cache under unprefixed mode.
                mems1, scores1, info1 = await engine_plain._embedding_candidate_memories(
                    "京都日出摄影", ctx, include_pending=False
                )
                self.assertEqual(["mem_plain_space"], [m.id for m in mems1])
                self.assertAlmostEqual(1.0, scores1["mem_plain_space"], places=5)
                self.assertEqual(["京都日出摄影"], provider.calls)
                self.assertFalse(info1.get("embedding_query_cache_hit", False))

                # 2. Same provider with embedding_query_prefix="query: " MUST NOT be poisoned by
                # the cached unprefixed vector! It must invoke the provider with "query: 京都日出摄影".
                mems2, scores2, info2 = await engine_prefixed._embedding_candidate_memories(
                    "京都日出摄影", ctx, include_pending=False
                )
                self.assertEqual(["mem_prefixed_space"], [m.id for m in mems2])
                self.assertAlmostEqual(1.0, scores2["mem_prefixed_space"], places=5)
                self.assertEqual(["京都日出摄影", "query: 京都日出摄影"], provider.calls)
                self.assertFalse(info2.get("embedding_query_cache_hit", False))

                # 3. Repeat prefixed query MUST hit the outer L1 cache (even if circuit breaker is open!)
                # with 0 additional provider calls.
                engine_prefixed.embedding_circuit_breaker = _AlwaysOpenBreaker()
                mems3, scores3, info3 = await engine_prefixed._embedding_candidate_memories(
                    "京都日出摄影", ctx, include_pending=False
                )
                self.assertEqual(["mem_prefixed_space"], [m.id for m in mems3])
                self.assertAlmostEqual(1.0, scores3["mem_prefixed_space"], places=5)
                self.assertTrue(info3.get("embedding_query_cache_hit"))
                self.assertEqual(2, len(provider.calls))

                # 4. Direct _cached_query_vector (used by multi-turn window) stays strictly isolated per prefix.
                self.assertEqual([1.0, 0.0, 0.0, 0.0], engine_plain._cached_query_vector("京都日出摄影"))
                self.assertEqual([0.0, 0.0, 1.0, 0.0], engine_prefixed._cached_query_vector("京都日出摄影"))
            finally:
                store.close()


class SqliteWalProbeAndReadOnlySafetyTests(unittest.TestCase):
    def test_local_disk_wal_healthy_readonly_no_disk_writes_and_unsafe_mount_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            ok = probe_sqlite_wal_safety(db_path, requested_mode="auto")
            self.assertTrue(ok.wal_mode)
            self.assertEqual("WAL", ok.journal_mode)
            self.assertTrue(ok.healthy)
            self.assertEqual("WAL 高速并发模式", ok.label_zh)

            # Simulate Docker virtiofs mount via synthetic mountinfo
            mi = Path(tmp) / "mountinfo"
            mi.write_text(
                "36 35 0:31 / / rw,relatime - overlay overlay rw\n"
                "48 36 0:42 / /data rw,relatime - virtiofs hostshare rw\n",
                encoding="utf-8",
            )
            # Explicit mountinfo_path override works even on Windows without patching sys.platform.
            self.assertEqual("virtiofs", detect_mount_filesystem("/data/plugin/memory.db", mountinfo_path=mi))
            with patch("astrbot_plugin_memory_companion.core.sqlite_wal_probe.sys.platform", "linux"):
                fs = detect_mount_filesystem("/data/plugin/memory.db", mountinfo_path=mi)
                self.assertEqual("virtiofs", fs)
                degraded = probe_sqlite_wal_safety(
                    "/data/plugin/memory.db",
                    requested_mode="auto",
                    mountinfo_path=mi,
                )
                self.assertFalse(degraded.wal_mode)
                self.assertEqual("DELETE", degraded.journal_mode)
                self.assertFalse(degraded.healthy)
                self.assertEqual("unsafe_filesystem:virtiofs", degraded.fallback_reason)
                self.assertEqual("安全降级模式 (DELETE)", degraded.label_zh)

            # UNC network path immediately falls back to DELETE
            unc = probe_sqlite_wal_safety(r"\\nas-server\share\memory.db", requested_mode="auto")
            self.assertFalse(unc.wal_mode)
            self.assertEqual("DELETE", unc.journal_mode)
            self.assertEqual("unc_network_path", unc.fallback_reason)

            # Live WAL probe failure falls back cleanly, drains idle read pool, and caps read pool to 1
            with patch(
                "astrbot_plugin_memory_companion.core.sqlite_wal_probe._run_wal_lock_probe",
                return_value=(False, "sqlite_error:OperationalError"),
            ):
                store = MemoryStore(db_path)
                store.initialize()
                try:
                    health = store.wal_health_status()
                    self.assertFalse(health["wal_mode"])
                    self.assertEqual("DELETE", health["journal_mode"])
                    self.assertEqual(1, store._read_pool_max)
                    jmode = str(store._conn.execute("PRAGMA journal_mode").fetchone()[0]).upper()
                    self.assertEqual("DELETE", jmode)
                    self.assertEqual(2, store._conn.execute("PRAGMA synchronous").fetchone()[0])
                    self.assertEqual(10000, store._conn.execute("PRAGMA busy_timeout").fetchone()[0])
                finally:
                    store.close()

            # Read-only MemoryStore must never run live disk probe when calling wal_health_status().
            ro_store = MemoryStore(db_path, read_only=True)
            try:
                with patch(
                    "astrbot_plugin_memory_companion.core.sqlite_wal_probe._run_wal_lock_probe",
                    side_effect=AssertionError("read_only store must not write probe files"),
                ):
                    ro_health = ro_store.wal_health_status()
                self.assertEqual("DELETE", ro_health["journal_mode"])
                self.assertEqual([], list(Path(tmp).glob(".wal_probe_*")))
            finally:
                ro_store.close()


class SummaryWindowSplitAndIdleTests(unittest.TestCase):
    def test_cross_day_and_long_gap_splitting_including_single_day1_message(self) -> None:
        tz8 = timezone(timedelta(hours=8))
        rows = [
            {"id": "t1", "occurred_at": "2026-12-25T23:40:00+08:00", "content": "昨晚聊音乐"},
            {"id": "t2", "occurred_at": "2026-12-25T23:50:00+08:00", "content": "晚安明天见"},
            {"id": "t3", "occurred_at": "2026-12-26T08:15:00+08:00", "content": "早安准备去买咖啡"},
            {"id": "t4", "occurred_at": "2026-12-26T08:20:00+08:00", "content": "顺路买了可颂"},
            {"id": "t5", "occurred_at": "2026-12-26T15:30:00+08:00", "content": "下午面试很顺利"},
            {"id": "t6", "occurred_at": "2026-12-26T15:35:00+08:00", "content": "晚上庆祝一下"},
        ]
        idx = find_cross_day_or_gap_split_index(rows, split_by_day=True, gap_minutes=180, tz=tz8)
        self.assertEqual(2, idx)
        segs = split_window_by_day_and_gap(rows, split_by_day=True, gap_minutes=180, tz=tz8)
        self.assertEqual(3, len(segs))
        self.assertEqual(["t1", "t2"], [r["id"] for r in segs[0]])
        self.assertEqual(["t3", "t4"], [r["id"] for r in segs[1]])
        self.assertEqual(["t5", "t6"], [r["id"] for r in segs[2]])

        # Single message on Day 1 must not silently merge into all of Day 2.
        day1_single = [
            {"id": "d1_only", "occurred_at": "2026-12-25T23:55:00+08:00", "content": "睡前说一句"},
            {"id": "d2_a", "occurred_at": "2026-12-26T09:00:00+08:00", "content": "早上好"},
            {"id": "d2_b", "occurred_at": "2026-12-26T09:05:00+08:00", "content": "去吃早饭"},
        ]
        self.assertEqual(1, find_cross_day_or_gap_split_index(day1_single, split_by_day=True, gap_minutes=180, tz=tz8))
        day1_segs = split_window_by_day_and_gap(day1_single, split_by_day=True, gap_minutes=180, tz=tz8)
        self.assertEqual([["d1_only"], ["d2_a", "d2_b"]], [[r["id"] for r in s] for s in day1_segs])

    def test_idle_short_chat_catchup_and_worthiness_gate_zero_llm_chatter_skip(self) -> None:
        now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        idle_win = {
            "total": 2,
            "last_occurred_at": "2026-12-26T10:00:00+00:00",
            "rows": [
                {"event_type": "user_message", "content": "嗯"},
                {"event_type": "assistant_message", "content": "嗯"},
            ],
        }
        self.assertTrue(is_idle_short_chat_ready(idle_win, idle_flush_minutes=90, now=now))
        self.assertFalse(is_idle_short_chat_ready(idle_win, idle_flush_minutes=180, now=now))
        decision = assess_summary_batch_worthiness(idle_win["rows"])
        self.assertEqual("skip_chatter", decision.tier)


class AtomicContentlessShadowFtsRebuildTests(unittest.IsolatedAsyncioTestCase):
    async def test_shadow_fts_preserves_contentless_schema_outer_tx_and_empty_watermark(self) -> None:
        self.assertEqual(400, resolve_fts_rebuild_batch_size("eco"))
        self.assertEqual(1500, resolve_fts_rebuild_batch_size("balanced"))
        self.assertEqual(4000, resolve_fts_rebuild_batch_size("turbo"))

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "fts.db")
            store.initialize()
            try:
                orig_sql = str(
                    store._conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
                    ).fetchone()[0]
                    or ""
                ).lower()
                orig_is_contentless = "content=''" in orig_sql

                for i in range(12):
                    await store.insert_memory(
                        MemoryRecord(
                            id=f"m_fts_{i}",
                            scope="private",
                            session_id="s1",
                            platform="qq",
                            owner_bot_id="b1",
                            visibility="private_pair",
                            lifecycle="summary",
                            memory_type="conversation_summary",
                            content=f"抹茶拿铁记忆条目编号 {i} 独一无二关键词alpha{i}",
                        )
                    )

                mid_build_hits: list[int] = []

                def _during_batch(batch_no: int) -> None:
                    row = store._conn.execute(
                        "SELECT COUNT(*) FROM memory_fts WHERE memory_fts MATCH 'alpha0'"
                    ).fetchone()
                    mid_build_hits.append(int(row[0] or 0))
                    if batch_no == 1:
                        store._conn.execute(
                            """
                            INSERT INTO memories (
                                id, memory_type, scope, session_id, platform, owner_bot_id,
                                visibility, lifecycle, content, updated_at, created_at
                            ) VALUES (
                                'm_concurrent_new', 'conversation_summary', 'private', 's1', 'qq', 'b1',
                                'private_pair', 'summary', '并发写入的新记忆 beta_concurrent_token',
                                '2099-01-01T00:00:00+00:00', '2099-01-01T00:00:00+00:00'
                            )
                            """
                        )
                        store._conn.commit()

                report = rebuild_memory_fts_atomic_shadow_sync(
                    store._conn,
                    store._lock,
                    indexable_where_sql=store._fts_indexable_memory_sql(),
                    text_builder=store._memory_fts_text,
                    batch_size=100,
                    shadow_threshold=5,
                    on_batch_hook=_during_batch,
                )
                self.assertEqual("shadow_swap", report["mode"])
                self.assertTrue(all(h >= 1 for h in mid_build_hits))
                self.assertGreaterEqual(report["replayed"], 1)

                # After shadow swap, contentless FTS5 schema must be preserved.
                after_sql = str(
                    store._conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
                    ).fetchone()[0]
                    or ""
                ).lower()
                if orig_is_contentless:
                    self.assertIn("content=''", after_sql)
                    self.assertIn("contentless_delete=1", after_sql)

                found_new = store._conn.execute(
                    "SELECT COUNT(*) FROM memory_fts WHERE memory_fts MATCH 'beta_concurrent_token'"
                ).fetchone()[0]
                self.assertEqual(1, int(found_new))

                # Empty start_watermark must not re-insert the entire table during delta replay.
                with store._lock:
                    store._conn.execute("UPDATE memories SET updated_at=''")
                    store._conn.commit()
                rep_empty_wm = await store.rebuild_memory_fts_shadow(batch_size=100, shadow_threshold=5)
                self.assertEqual("shadow_swap", rep_empty_wm["mode"])
                self.assertEqual(0, rep_empty_wm["replayed"])

                # Inside an outer transaction, rebuild must stay inline and never break rollback atomicity.
                with store._lock:
                    store._conn.execute("BEGIN")
                    store._conn.execute(
                        """
                        INSERT INTO memories (
                            id, memory_type, scope, session_id, platform, owner_bot_id,
                            visibility, lifecycle, content, updated_at, created_at
                        ) VALUES (
                            'm_tx_uncommitted', 'conversation_summary', 'private', 's1', 'qq', 'b1',
                            'private_pair', 'summary', '未提交事务里的记忆 tx_rollback_probe',
                            '2026-12-27T00:00:00+00:00', '2026-12-27T00:00:00+00:00'
                        )
                        """
                    )
                    tx_rep = rebuild_memory_fts_atomic_shadow_sync(
                        store._conn,
                        store._lock,
                        indexable_where_sql=store._fts_indexable_memory_sql(),
                        text_builder=store._memory_fts_text,
                        batch_size=100,
                        shadow_threshold=5,
                    )
                    self.assertEqual("inline", tx_rep["mode"])
                    self.assertTrue(store._conn.in_transaction)
                    store._conn.rollback()
                self.assertIsNone(
                    store._conn.execute("SELECT 1 FROM memories WHERE id='m_tx_uncommitted'").fetchone()
                )

                # Failure mid-build leaves live memory_fts 100% intact
                def _boom(_b: int) -> None:
                    raise RuntimeError("injected_shadow_failure")

                with self.assertRaises(RuntimeError):
                    rebuild_memory_fts_atomic_shadow_sync(
                        store._conn,
                        store._lock,
                        indexable_where_sql=store._fts_indexable_memory_sql(),
                        text_builder=store._memory_fts_text,
                        batch_size=100,
                        shadow_threshold=5,
                        on_batch_hook=_boom,
                    )
                still_ok = store._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0]
                self.assertEqual(13, int(still_ok))
            finally:
                store.close()


class SubfactPruningAndEpistemicBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_assertion_status_map_and_chinese_substring_safety(self) -> None:
        self.assertEqual(26, len(UNDISCLOSED_BOT_SELF_NOTICE))
        now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        refs = build_linked_assertion_refs(
            [
                {"id": "a_perm", "claim": "喜欢喝无糖抹茶拿铁", "valid_to": "", "durability": "durable"},
                {"id": "a_exp", "claim": "明早10点去城东医院复诊", "valid_to": "2026-12-25T10:00:00+00:00", "durability": "short"},
                {"id": "a_live_sup", "claim": "周末去海边露营", "status": "active", "durability": "normal"},
                {"id": "a_venue_exp", "claim": "昨天在星巴克咖啡店忘拿伞", "status": "expired", "durability": "short"},
            ]
        )
        parent = MemoryRecord(
            id="sum_parent_1",
            memory_type="conversation_summary",
            content="聊了喜欢抹茶、复诊、海边露营和星巴克看书",
            metadata={
                "key_facts": [
                    "喜欢喝无糖抹茶拿铁",
                    "明早10点去城东医院复诊",
                    "周末去海边露营",
                    "平时常去星巴克咖啡店看书写代码",
                ],
                "linked_assertion_refs": refs,
            },
        )
        # Live assertion_status_map prunes a_live_sup without falsely pruning unrelated CJK fact sharing "星巴克咖啡店".
        live_status_map = {"a_live_sup": {"validity_status": "superseded"}}
        kept, all_expired = prune_expired_subfacts(
            parent,
            parent.metadata["key_facts"],
            now=now,
            assertion_status_map=live_status_map,
        )
        self.assertEqual(["喜欢喝无糖抹茶拿铁", "平时常去星巴克咖啡店看书写代码"], kept)
        self.assertFalse(all_expired)

        # InjectionComposer.compose passes assertion_status_map through cleanly!
        composer = InjectionComposer()
        ctx = SessionContext(scope="private", platform="qq", session_id="s1", user_id="u1", bot_id="b1")
        injected = composer.compose(
            ctx,
            [SearchResult(memory=parent, score=0.9, reason="test")],
            max_chars=1200,
            assertion_status_map=live_status_map,
        )
        self.assertIn("喜欢喝无糖抹茶拿铁", injected)
        self.assertNotIn("周末去海边露营", injected)

        # Store helper persists linked_assertion_refs cleanly onto parent summary.
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "subfacts.db")
            store.initialize()
            try:
                await store.insert_memory(
                    MemoryRecord(id="sum_db_1", memory_type="conversation_summary", content="总结测试", metadata={})
                )
                ok = await store.attach_summary_linked_assertion_refs("sum_db_1", refs[:2])
                self.assertTrue(ok)
                loaded = await store.get_memory("sum_db_1")
                self.assertEqual(2, len(loaded.metadata["linked_assertion_refs"]))
            finally:
                store.close()

        # Undisclosed bot_self gets exact 26-char epistemic boundary framing; legacy records unchanged
        diary_undisclosed = MemoryRecord(
            id="bot_diary_1",
            visibility="bot_self",
            memory_type="persona_life",
            content="一个人去琴房练了两个小时肖邦",
            metadata={"disclosed": False},
        )
        diary_legacy = MemoryRecord(
            id="bot_diary_legacy",
            visibility="bot_self",
            memory_type="persona_life",
            content="旧版未标 disclosed 字段的记录",
            metadata={},
        )
        self.assertEqual(UNDISCLOSED_BOT_SELF_NOTICE, format_epistemic_boundary_notice(diary_undisclosed))
        self.assertEqual("", format_epistemic_boundary_notice(diary_legacy))
        self.assertIn(UNDISCLOSED_BOT_SELF_NOTICE, InjectionComposer._ownership_hint(diary_undisclosed))
        self.assertEqual("归属：Bot自身记录", InjectionComposer._ownership_hint(diary_legacy))


class StreamFallbackDualPoolAndPersonReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_fallback_preserves_tools_usage_cumulative_chunks_and_weak_cache(self) -> None:
        clear_stream_only_cache()

        class _StreamOnlyRelay:
            def __init__(self):
                self.id = "relay_stream_only"
                self.non_stream_calls = 0
                self.stream_calls = 0

            async def text_chat(self, **kwargs):
                self.non_stream_calls += 1
                raise RuntimeError("400 Bad Request: stream must be set to true for this relay")

            async def text_chat_stream(self, **kwargs):
                self.stream_calls += 1
                # Emit cumulative chunks + explicit is_chunk=False final + OpenAI delta tool_calls + usage!
                yield SimpleNamespace(
                    completion_text='{"ok":',
                    is_chunk=True,
                    choices=[{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "emit_json", "arguments": '{"a":'}}]}}],
                )
                yield SimpleNamespace(
                    completion_text='{"ok": true}',
                    is_chunk=True,
                    choices=[{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": ' 42}'}}]}}],
                )
                yield SimpleNamespace(
                    completion_text='{"ok": true}',
                    is_chunk=False,
                    usage={"prompt_tokens": 12, "completion_tokens": 8},
                )

        relay = _StreamOnlyRelay()
        resp1 = await call_text_chat_with_stream_fallback(relay, {"prompt": "hi", "system_prompt": "sys"})
        # Cumulative chunks must not corrupt into '{"ok":{"ok": true}'.
        self.assertEqual('{"ok": true}', resp1.completion_text)
        self.assertEqual(["emit_json"], resp1.tools_call_name)
        self.assertEqual([{"a": 42}], resp1.tools_call_args)
        self.assertEqual({"prompt_tokens": 12, "completion_tokens": 8}, resp1.usage)
        self.assertEqual(1, relay.non_stream_calls)
        self.assertEqual(1, relay.stream_calls)
        self.assertTrue(is_provider_marked_stream_only(relay))

        # Second call bypasses non-stream directly thanks to cache.
        resp2 = await call_text_chat_with_stream_fallback(relay, {"prompt": "hi2", "system_prompt": "sys"})
        self.assertEqual('{"ok": true}', resp2.completion_text)
        self.assertEqual(1, relay.non_stream_calls)
        self.assertEqual(2, relay.stream_calls)

        # Repeated 1-char delta tokens (e.g. "```" or "\n\n") must never be dropped.
        class _ShortDeltaRelay:
            async def text_chat_stream(self, **kwargs):
                for tok in ("`", "`", "`", "json", "\n", "\n", '{"x":1}'):
                    yield SimpleNamespace(delta=tok, is_chunk=True)

        short_resp = await invoke_text_chat_stream_accumulated(_ShortDeltaRelay(), {"prompt": "hi"})
        self.assertEqual('```json\n\n{"x":1}', short_resp.completion_text)

        # Anonymous provider uses WeakKeyDictionary (never id() string key).
        class _AnonProvider:
            pass

        anon = _AnonProvider()
        mark_provider_stream_only(anon)
        self.assertTrue(is_provider_marked_stream_only(anon))
        del anon
        gc.collect()
        fresh_anon = _AnonProvider()
        self.assertFalse(is_provider_marked_stream_only(fresh_anon))

    def test_dual_pool_reservation_excludes_bot_self_and_enforces_wildcard_deny(self) -> None:
        def _mk(mid: str, scope: str, vis: str, score: float) -> SearchResult:
            return SearchResult(
                memory=MemoryRecord(id=mid, scope=scope, visibility=vis, content=mid),
                score=score,
                reason="test",
            )

        # bot_self must never hijack the private-chat reservation slot.
        ranked_with_bot_self = [
            _mk("g1", "group", "group_public", 0.95),
            _mk("g2", "group", "group_public", 0.90),
            _mk("g3", "group", "group_public", 0.85),
            _mk("g4", "group", "group_public", 0.80),
            _mk("bs1", "private", "bot_self", 0.78),
        ]
        out_bs = apply_dual_pool_reservation(
            ranked_with_bot_self, top_k=4, current_scope="group", trusted_private_to_group_enabled=True
        )
        self.assertEqual(["g1", "g2", "g3", "g4"], [r.memory.id for r in out_bs])

        ranked = [
            _mk("g1", "group", "group_public", 0.95),
            _mk("g2", "group", "group_public", 0.90),
            _mk("g3", "group", "group_public", 0.85),
            _mk("g4", "group", "group_public", 0.80),
            _mk("p1", "private", "private_pair", 0.75),
        ]
        out_trusted = apply_dual_pool_reservation(
            ranked, top_k=4, current_scope="group", trusted_private_to_group_enabled=True
        )
        self.assertEqual(["g1", "g2", "g3", "p1"], [r.memory.id for r in out_trusted])

    async def test_acl_wildcard_deny_and_empty_uid_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "acl_dual_pool.db")
            store.initialize()
            try:
                engine = RetrievalEngine(
                    store,
                    VisibilityPolicy(enable_acl_rules=True),
                    retrieval_mode="basic",
                    embedding_enabled=False,
                    knowledge_graph_enabled=False,
                    dual_pool_reservation_enabled=True,
                )
                grp_ctx = SessionContext(
                    session_id="qq:GroupMessage:g_trusted",
                    scope="group",
                    platform="qq",
                    group_id="g_trusted",
                    user_id="u_speaker",
                    bot_id="b1",
                )
                anon_grp_ctx = SessionContext(
                    session_id="qq:GroupMessage:g_trusted",
                    scope="group",
                    platform="qq",
                    group_id="g_trusted",
                    user_id="",
                    bot_id="b1",
                )
                allow_rules = [
                    {
                        "owner_scope": "private",
                        "owner_id": "u_speaker",
                        "reader_scope": "group",
                        "reader_id": "g_trusted",
                        "effect": "allow",
                    }
                ]
                allow_state = engine._build_acl_state(allow_rules, [])
                self.assertTrue(engine._group_has_private_to_group_acl(grp_ctx, allow_state))

                # Empty user_id must fail closed against user-specific allow rules.
                self.assertFalse(engine._group_has_private_to_group_acl(anon_grp_ctx, allow_state))

                # Wildcard DENY ("private", "*", "group", gid) and ("private", "*", "group", "*") must override allow.
                wild_deny_gid = engine._build_acl_state(
                    allow_rules + [{"owner_scope": "private", "owner_id": "*", "reader_scope": "group", "reader_id": "g_trusted", "effect": "deny"}],
                    [],
                )
                self.assertFalse(engine._group_has_private_to_group_acl(grp_ctx, wild_deny_gid))

                wild_deny_all = engine._build_acl_state(
                    allow_rules + [{"owner_scope": "private", "owner_id": "*", "reader_scope": "group", "reader_id": "*", "effect": "deny"}],
                    [],
                )
                self.assertFalse(engine._group_has_private_to_group_acl(grp_ctx, wild_deny_all))
            finally:
                store.close()

    async def test_person_review_bot_platform_isolation_no_limit500_and_idor_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "people.db")
            store.initialize()
            try:
                # Bot b1 / qq pending memory for u42
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_b1_pending",
                        scope="private",
                        session_id="qq:FriendMessage:u42",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        memory_type="user_profile",
                        subject=EntityRef(kind="user", id="u42", name="小夏"),
                        content="也许对香菜有点纠结",
                        confidence=0.52,
                        review_status="pending",
                        metadata={"dimension": "preference"},
                    )
                )
                # Bot b2 / telegram pending memory for same numeric u42 -> MUST NOT leak into b1/qq!
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_b2_other_bot",
                        scope="private",
                        session_id="telegram:FriendMessage:u42",
                        platform="telegram",
                        owner_bot_id="b2",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        memory_type="user_profile",
                        subject=EntityRef(kind="user", id="u42", name="小夏TG"),
                        content="其他Bot的待审阅印象",
                        confidence=0.50,
                        review_status="pending",
                        metadata={"dimension": "preference"},
                    )
                )
                # Approved memory -> MUST NOT be mutable via /person/pending-review!
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_already_approved",
                        scope="private",
                        session_id="qq:FriendMessage:u42",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        memory_type="user_profile",
                        subject=EntityRef(kind="user", id="u42", name="小夏"),
                        content="已批准的重要记忆",
                        confidence=0.95,
                        review_status="approved",
                    )
                )

                # Insert 550 filler portrait_facts for unrelated users + 1 pending & 1 social_vibe for u42 past row 500!
                with store._lock:
                    store._conn.executemany(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES (?, ?, 'social_vibe', ?, 'filler', 'active', '2026-01-01', '2026-01-01')",
                        [(f"pf_fill_{i}", f"qq:other_{i}", f"h_{i}") for i in range(550)],
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_u42_pending', 'qq:u42', 'recurring_memes', 'h_u42_p', '半夜发猫猫图', 'pending', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_u42_vibe', 'qq:u42', 'social_vibe', 'h_u42_v', '熟人轻松互怼', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_tg_u42', 'telegram:u42', 'social_vibe', 'h_tg_v', 'TG跨平台不应泄露', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.commit()

                # Strict bot and platform isolation on list_person_pending_reviews_sync.
                pending_b1 = list_person_pending_reviews_sync(
                    store._conn, store._lock, user_id="u42", bot_id="b1", platform="qq"
                )
                pending_ids = {item["id"] for item in pending_b1}
                self.assertEqual({"mem_b1_pending", "pf_u42_pending"}, pending_ids)

                # Batch traits and counts avoid LIMIT 500 truncation and isolate by bot/platform.
                with store._read_conn_sync() as rconn:
                    counts_b1 = query_person_traits_and_pending_counts_sync(
                        rconn, None, ["u42"], bot_id="b1", platform="qq"
                    )
                self.assertEqual(2, counts_b1["u42"]["pending_review_count"])
                self.assertEqual(["熟人轻松互怼"], counts_b1["u42"]["social_vibe"])

                # __empty__ sentinel strictly isolates untagged-bot pending rows from bot b1.
                with store._read_conn_sync() as rconn:
                    counts_empty = query_person_traits_and_pending_counts_sync(
                        rconn, None, ["u42"], bot_id="__empty__", platform="qq"
                    )
                self.assertEqual(1, counts_empty["u42"]["pending_review_count"])  # portrait_fact only, NOT mem_b1_pending!

                # Ownership and non-pending precondition guards.
                wrong_user = resolve_pending_review_sync(
                    store._conn, store._lock, item_id="mem_b1_pending", action="approve", user_id="u_attacker"
                )
                self.assertFalse(wrong_user["ok"])
                self.assertEqual(403, wrong_user["status"])

                wrong_bot = resolve_pending_review_sync(
                    store._conn, store._lock, item_id="mem_b1_pending", action="approve", user_id="u42", bot_id="b2"
                )
                self.assertFalse(wrong_bot["ok"])
                self.assertEqual(403, wrong_bot["status"])

                already_approved = resolve_pending_review_sync(
                    store._conn, store._lock, item_id="mem_already_approved", action="dismiss", user_id="u42", bot_id="b1"
                )
                self.assertFalse(already_approved["ok"])
                self.assertEqual(409, already_approved["status"])

                # Resolving portrait_fact returns actual DB status ('active'/'revoked'), not 'approved'/'rejected'.
                pf_ok = resolve_pending_review_sync(
                    store._conn, store._lock, item_id="pf_u42_pending", action="approve", kind="portrait_fact", user_id="u42", platform="qq"
                )
                self.assertTrue(pf_ok["ok"])
                self.assertEqual("portrait_fact", pf_ok["kind"])
                self.assertEqual("active", pf_ok["review_status"])

                # Page API handler resolves pending memory AND invalidates person card + atlas caches!
                invalidate_cards = MagicMock()
                service = SimpleNamespace(store=store, _invalidate_person_card_cache=invalidate_cards)
                api = page_api_module.PluginPageApi(SimpleNamespace(service=service, context=SimpleNamespace(), terminated=False))
                req_approve = SimpleNamespace(
                    args={},
                    method="POST",
                    get_json=AsyncMock(return_value={"id": "mem_b1_pending", "action": "approve", "user_id": "u42", "bot_id": "b1", "platform": "qq"}),
                )
                with patch.object(page_api_module, "request", req_approve), patch.object(
                    page_api_module, "jsonify", side_effect=lambda p=None, **kw: _FakeResponse(p or kw)
                ), patch.object(api, "_invalidate_atlas_policy_cache") as inv_atlas:
                    r1 = await api.person_pending_review()
                self.assertEqual(200, r1.status_code)
                self.assertEqual("approved", r1.payload["review_status"])
                self.assertEqual(0, r1.payload["remaining_count"])
                invalidate_cards.assert_called_once()
                inv_atlas.assert_called_once()
            finally:
                store.close()

    async def test_list_person_cards_preserves_traits_and_pending_counts_across_multiple_platforms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "people_multiplatform.db")
            store.initialize()
            try:
                await store.upsert_identity(
                    platform="qq",
                    entity=EntityRef(kind="user", id="u_qq", name="阿青"),
                    profile={
                        "social_vibe": ["熟人轻松互怼"],
                        "recurring_memes": ["半夜发猫猫图"],
                    },
                )
                await store.upsert_identity(
                    platform="telegram",
                    entity=EntityRef(kind="user", id="u_tg", name="米卡"),
                    profile={
                        "social_vibe": ["深夜电台感"],
                        "recurring_memes": ["咖啡续命"],
                    },
                )
                # Higher-weight QQ user (iterated earlier in person_weights)
                for idx in range(3):
                    await store.insert_memory(
                        MemoryRecord(
                            id=f"mem_qq_ok_{idx}",
                            scope="private",
                            session_id="qq:FriendMessage:u_qq",
                            platform="qq",
                            owner_bot_id="b1",
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            subject=EntityRef(kind="user", id="u_qq", name="阿青"),
                            content=f"QQ聊过的话题 {idx}",
                            review_status="approved",
                        )
                    )
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_qq_pending",
                        scope="private",
                        session_id="qq:FriendMessage:u_qq",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        memory_type="user_profile",
                        subject=EntityRef(kind="user", id="u_qq", name="阿青"),
                        content="可能对折耳根有点犹豫",
                        confidence=0.48,
                        review_status="pending",
                    )
                )
                # Lower-weight Telegram user (iterated last in person_weights)
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_tg_pending",
                        scope="private",
                        session_id="telegram:FriendMessage:u_tg",
                        platform="telegram",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        memory_type="user_profile",
                        subject=EntityRef(kind="user", id="u_tg", name="米卡"),
                        content="也许习惯周末睡懒觉",
                        confidence=0.49,
                        review_status="pending",
                    )
                )
                await store.person_weight(user_id="u_qq", platform="qq", bot_id="b1")
                await store.person_weight(user_id="u_tg", platform="telegram", bot_id="b1")

                with store._lock:
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_qq_pending', 'qq:u_qq', 'preference', 'h_qq_p', '爱喝乌龙茶', 'pending', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_qq_vibe', 'qq:u_qq', 'social_vibe', 'h_qq_v', '默契吐槽', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_qq_meme', 'qq:u_qq', 'recurring_memes', 'h_qq_m', '周五大排档', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_tg_cross_leak', 'telegram:u_qq', 'social_vibe', 'h_tg_leak', '跨平台不应混入QQ单平台卡', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_tg_vibe', 'telegram:u_tg', 'social_vibe', 'h_tg_v', '安静听歌', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.execute(
                        "INSERT INTO portrait_facts(id, person_id, dimension, normalized_claim_hash, claim_summary, status, created_at, updated_at) "
                        "VALUES ('pf_tg_meme', 'telegram:u_tg', 'recurring_memes', 'h_tg_m', '黑胶唱片', 'active', '2026-01-02', '2026-01-02')"
                    )
                    store._conn.commit()

                for query_bot in ("b1", ""):
                    listing = await store.list_person_cards(bot_id=query_bot, sort="weight")
                    self.assertEqual("ok", listing["state"])
                    by_uid = {item["user_id"]: item for item in listing["items"]}
                    self.assertIn("u_qq", by_uid)
                    self.assertIn("u_tg", by_uid)

                    qq_card = by_uid["u_qq"]
                    self.assertEqual(2, qq_card["pending_review_count"])
                    self.assertIn("熟人轻松互怼", qq_card["social_vibe"])
                    self.assertIn("默契吐槽", qq_card["social_vibe"])
                    self.assertNotIn("跨平台不应混入QQ单平台卡", qq_card["social_vibe"])
                    self.assertIn("半夜发猫猫图", qq_card["recurring_memes"])
                    self.assertIn("周五大排档", qq_card["recurring_memes"])

                    tg_card = by_uid["u_tg"]
                    self.assertEqual(1, tg_card["pending_review_count"])
                    self.assertIn("深夜电台感", tg_card["social_vibe"])
                    self.assertIn("安静听歌", tg_card["social_vibe"])
                    self.assertIn("咖啡续命", tg_card["recurring_memes"])
                    self.assertIn("黑胶唱片", tg_card["recurring_memes"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

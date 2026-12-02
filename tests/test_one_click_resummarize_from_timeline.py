"""Tests for PR mc-38: One-click re-summarize from preserved timeline rows + atomic rollback."""

from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

page_api = importlib.import_module("astrbot_plugin_memory_companion.page_api")
from astrbot_plugin_memory_companion.core.memory_revision import MemoryRevisionError, memory_ref
from astrbot_plugin_memory_companion.core.models import (
    json_dumps,
    json_loads,
    utc_now,
)
from astrbot_plugin_memory_companion.core.source_evidence import message_source_version
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.summarizer import SummaryFormatError


def _make_service(tmpdir: str, raw_cfg: dict | None = None) -> MemoryCompanionService:
    root = Path(tmpdir)
    return MemoryCompanionService(
        context=SimpleNamespace(),
        config=raw_cfg or {},
        plugin_root=root,
        data_dir=root,
        defer_database_initialization=False,
    )


def _seed_memory_with_timeline(
    service: MemoryCompanionService,
    *,
    memory_id: str = "mem_demo_resum_1",
    session_id: str = "demo_platform:FriendMessage:user_alpha",
    scope: str = "private",
    timeline_count: int = 3,
    link_mode: str = "source_event_ids",
) -> list[str]:
    """Seed a synthetic conversation_summary backed by preserved timeline rows."""
    now = utc_now()
    conn = service.store._conn
    event_ids: list[str] = []
    batch_id = f"sb_{memory_id}"
    samples = [
        ("user_message", "user_alpha", "bot_primary", "这周把肖邦夜曲第一段练顺了，右手踏板稳了很多。"),
        ("bot_response", "self", "user_alpha", "真棒呀，坚持慢练果然见效！周末打算录一段听听吗？"),
        ("user_message", "user_alpha", "bot_primary", "嗯，打算周六晚上把后半段也合完再一起录。"),
        ("bot_response", "self", "user_alpha", "好耶，周六晚上等你分享录音。"),
    ]
    for idx in range(timeline_count):
        ev_type, subj, obj, text = samples[idx % len(samples)]
        eid = f"tl_{memory_id}_{idx + 1}"
        event_ids.append(eid)
        ts = f"2026-06-10T10:0{idx}:00+00:00"
        summarized_marker = memory_id if link_mode == "summarized_at" else ""
        conn.execute(
            """
            INSERT INTO timeline (
                id, event_type, session_id, scope, subject_id, object_id,
                content, bot_id, metadata, created_at, occurred_at, summarized_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'bot_primary', ?, ?, ?, ?)
            """,
            (
                eid,
                ev_type,
                session_id,
                scope,
                subj,
                obj,
                text,
                json_dumps({"platform": "demo_platform", "sender_name": "阿禾" if subj == "user_alpha" else "小伴"}),
                ts,
                ts,
                summarized_marker,
            ),
        )

    # Also seed an unrelated session's timeline event to prove strict session isolation
    conn.execute(
        """
        INSERT INTO timeline (
            id, event_type, session_id, scope, subject_id, object_id,
            content, bot_id, metadata, created_at, occurred_at, summarized_at
        ) VALUES (
            ?, 'user_message', 'demo_platform:FriendMessage:user_other', 'private',
            'user_other', 'bot_primary', '别人的私密消息绝不能混进来', 'bot_primary', '{}', ?, ?, ?
        )
        """,
        (f"tl_other_{memory_id}", now, now, memory_id if link_mode == "summarized_at" else ""),
    )

    meta: dict = {
        "persona_id": "persona_main",
        "owner_bot_id": "bot_primary",
        "pinned": True,
        "tier": "core",
        "canonical_summary": "旧版粗糙摘要：聊了练琴。",
        "persona_summary": "旧版粗糙摘要：聊了练琴。",
        "summary": "旧版粗糙摘要：聊了练琴。",
        "topics": ["旧话题"],
        "key_facts": ["旧事实：练琴"],
        "summary_provider_id": "legacy_small_model",
    }
    if link_mode == "source_event_ids":
        meta["source_event_ids"] = list(event_ids)
    elif link_mode == "summary_batch_events":
        meta["summary_batch_id"] = batch_id
        conn.execute(
            """
            INSERT INTO summary_batches (
                id, session_id, scope, state, automatic_calls,
                created_at, updated_at, metadata, memory_id
            ) VALUES (?, ?, ?, 'completed', 1, ?, ?, '{}', ?)
            """,
            (batch_id, session_id, scope, now, now, memory_id),
        )
        for eid in event_ids:
            conn.execute(
                "INSERT INTO summary_batch_events (event_id, batch_id) VALUES (?, ?)",
                (eid, batch_id),
            )

    conn.execute(
        """
        INSERT INTO memories (
            id, memory_type, scope, visibility, session_id, platform, group_id, owner_bot_id,
            subject_kind, subject_id, subject_name, subject_role,
            object_kind, object_id, object_name, object_role,
            content, evidence, importance, confidence, salience,
            lifecycle, validity_status, durability, sensitivity, review_status,
            tags, metadata, content_fingerprint, canonical_key,
            created_at, updated_at, occurred_at
        ) VALUES (
            ?, 'conversation_summary', ?, 'private_pair', ?, 'demo_platform', '', 'bot_primary',
            'user', 'user_alpha', '阿禾', 'conversation_partner',
            'bot', 'bot_primary', '小伴', 'self',
            '旧版粗糙摘要：聊了练琴。', '旧证据文本', 0.92, 0.88, 0.91,
            'stable_memory', 'active', 'pinned', 'internal', 'auto',
            ?, ?, 'fp_orig_001', 'ck_orig_001',
            '2026-06-10T10:10:00+00:00', '2026-06-10T10:10:00+00:00', '2026-06-10T10:05:00+00:00'
        )
        """,
        (
            memory_id,
            scope,
            session_id,
            json_dumps(["summary", "long_term", "private", "手动保留标签", "旧话题"]),
            json_dumps(meta),
        ),
    )
    refreshed = conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
    service.store._upsert_memory_fts_row(refreshed)
    conn.execute(
        """
        INSERT INTO memory_embeddings (
            memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
        ) VALUES (?, 'emb_main', 'old_hash', 2, '[0.25, 0.75]', ?, ?)
        """,
        (memory_id, now, now),
    )
    conn.commit()
    return event_ids


class OneClickResummarizeStoreAndServiceTests(unittest.IsolatedAsyncioTestCase):
    """Verify source timeline discovery, preview/apply/revert lineage, and strict preservation."""

    async def test_resolve_source_timeline_rows_supports_all_three_link_modes_and_session_isolation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                _seed_memory_with_timeline(service, memory_id="mem_by_ids", timeline_count=3, link_mode="source_event_ids")
                _seed_memory_with_timeline(service, memory_id="mem_by_batch", timeline_count=2, link_mode="summary_batch_events")
                _seed_memory_with_timeline(service, memory_id="mem_by_sum_at", timeline_count=3, link_mode="summarized_at")
                _seed_memory_with_timeline(service, memory_id="mem_too_few", timeline_count=1, link_mode="source_event_ids")

                r1 = await service.store.resolve_memory_source_timeline_rows("mem_by_ids")
                self.assertTrue(r1["resummarize_eligible"])
                self.assertEqual(3, r1["source_event_count"])
                discarded_id = r1["rows"][0]["id"]
                with service.store._lock, service.store._transaction_sync():
                    service.store._conn.execute(
                        "UPDATE timeline SET checkpoint_discarded_at=? WHERE id=?",
                        (utc_now(), discarded_id),
                    )
                with self.assertRaises(MemoryRevisionError):
                    await service.store.apply_memory_resummarize(
                        "mem_by_ids", content="updated", evidence="", metadata_updates={},
                        expected_memory_version=memory_ref(r1["memory"])["version"],
                        expected_source_versions={row["id"]: message_source_version(row) for row in r1["rows"]},
                    )
                resolved = await service.store.resolve_memory_source_timeline_rows("mem_by_ids")
                self.assertNotIn(discarded_id, resolved["source_event_ids"])

                r2 = await service.store.resolve_memory_source_timeline_rows("mem_by_batch")
                self.assertTrue(r2["resummarize_eligible"])
                self.assertEqual(2, r2["source_event_count"])

                r3 = await service.store.resolve_memory_source_timeline_rows("mem_by_sum_at")
                self.assertTrue(r3["resummarize_eligible"])
                self.assertEqual(3, r3["source_event_count"])
                # Other-session timeline event with matching summarized_at MUST NOT leak!
                self.assertTrue(all("tl_other_" not in eid for eid in r3["source_event_ids"]))

                r4 = await service.store.resolve_memory_source_timeline_rows("mem_too_few")
                self.assertFalse(r4["resummarize_eligible"])
                self.assertEqual(1, r4["source_event_count"])
            finally:
                await service.aclose()

    async def test_preview_apply_lineage_preserves_identity_and_reverts_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                _seed_memory_with_timeline(service, memory_id="mem_e2e", timeline_count=3, link_mode="source_event_ids")
                before_row = dict(
                    service.store._conn.execute("SELECT * FROM memories WHERE id='mem_e2e'").fetchone()
                )
                cache_cleared = []
                service.store.register_invalidation("test_resum_observer", lambda: cache_cleared.append(1))
                service._injection_cache["k"] = (0.0, "v", "h")

                fake_provider = SimpleNamespace(id="strong_llm_v2")
                service._summary_provider_attempts = AsyncMock(
                    return_value=[{"provider": fake_provider, "provider_id": "strong_llm_v2", "source": "config"}]
                )
                payload_v1 = {
                    "summary": "阿禾把肖邦夜曲第一段右手踏板练稳了，计划周六晚上合完后半段后录音分享。",
                    "canonical_summary": "肖邦夜曲第一段右手踏板稳定，计划周六晚合完后半段录音。",
                    "persona_summary": "阿禾开心地说肖邦夜曲第一段终于稳啦，约好周六晚录音给我听。",
                    "topics": ["钢琴练习", "肖邦夜曲"],
                    "key_facts": ["肖邦夜曲第一段右手踏板稳定", "计划周六晚上合完后半段并录音"],
                    "key_facts_with_refs": [
                        {"fact": "肖邦夜曲第一段右手踏板稳定", "refs": ["tl_mem_e2e_1"]},
                        {"fact": "计划周六晚上合完后半段并录音", "refs": ["tl_mem_e2e_3"]},
                    ],
                    "summary_refs": ["tl_mem_e2e_1", "tl_mem_e2e_3"],
                    "participants": ["阿禾", "小伴"],
                    "sentiment": "positive",
                }
                payload_v2 = {
                    "summary": "阿禾精进了肖邦夜曲第一段踏板控制，约定周六晚录制完整演奏。",
                    "canonical_summary": "肖邦夜曲练习取得进展，周六晚录音。",
                    "persona_summary": "阿禾周末准备录肖邦夜曲完整版。",
                    "topics": ["音乐演奏"],
                    "key_facts": ["肖邦夜曲踏板控制明显进步", "周六晚录制演奏"],
                    "key_facts_with_refs": [
                        {"fact": "肖邦夜曲踏板控制明显进步", "refs": ["tl_mem_e2e_1"]},
                        {"fact": "周六晚录制演奏", "refs": ["tl_mem_e2e_3"]},
                    ],
                    "summary_refs": ["tl_mem_e2e_1", "tl_mem_e2e_3"],
                    "participants": ["阿禾", "小伴"],
                    "sentiment": "positive",
                }
                service.summarizer.summarize_with_provider = AsyncMock(side_effect=[payload_v1, payload_v1, payload_v2])

                # 1) PREVIEW: must return before/after and mutate ZERO DB rows or embeddings!
                prev = await service.resummarize_memory_from_timeline("mem_e2e", action="preview")
                self.assertTrue(prev["ok"])
                self.assertEqual("preview", prev["action"])
                self.assertEqual(3, prev["source_event_count"])
                self.assertIn("旧版粗糙摘要", prev["before"]["content"])
                self.assertIn("肖邦夜曲", prev["after"]["content"])
                self.assertFalse(prev["can_revert_resummarize"])
                still_orig = service.store._conn.execute("SELECT content FROM memories WHERE id='mem_e2e'").fetchone()
                self.assertEqual(before_row["content"], still_orig["content"])
                emb_cnt = service.store._conn.execute(
                    "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id='mem_e2e'"
                ).fetchone()[0]
                self.assertEqual(1, emb_cnt)

                # 2) APPLY #1: atomic update, lineage recorded, identity/flags preserved, FTS + embedding synced
                applied1 = await service.resummarize_memory_from_timeline("mem_e2e", action="apply")
                self.assertTrue(applied1["ok"])
                self.assertEqual("apply", applied1["action"])
                self.assertEqual("mem_e2e", applied1["previous_id"])
                self.assertTrue(applied1["revision_id"].startswith("rsum_"))
                self.assertTrue(applied1["can_revert_resummarize"])
                self.assertEqual(1, applied1["history_count"])
                self.assertGreaterEqual(len(cache_cleared), 1)
                self.assertEqual({}, service._injection_cache)

                after1 = dict(
                    service.store._conn.execute("SELECT * FROM memories WHERE id='mem_e2e'").fetchone()
                )
                self.assertIn("肖邦夜曲", after1["content"])
                # Strictly preserved fields
                for preserved_col in (
                    "session_id",
                    "scope",
                    "platform",
                    "owner_bot_id",
                    "visibility",
                    "lifecycle",
                    "validity_status",
                    "durability",
                    "sensitivity",
                    "importance",
                    "confidence",
                    "salience",
                    "created_at",
                    "occurred_at",
                    "subject_id",
                    "object_id",
                ):
                    self.assertEqual(before_row[preserved_col], after1[preserved_col], f"Column {preserved_col} mutated!")
                after1_meta = json_loads(after1["metadata"], {})
                self.assertEqual("persona_main", after1_meta["persona_id"])
                self.assertTrue(after1_meta["pinned"])
                self.assertEqual("core", after1_meta["tier"])
                self.assertEqual("mem_e2e", after1_meta["previous_id"])
                self.assertEqual(1, after1_meta["resummarize_count"])
                self.assertEqual("strong_llm_v2", after1_meta["summary_provider_id"])
                after1_tags = json_loads(after1["tags"], [])
                self.assertIn("手动保留标签", after1_tags)
                self.assertIn("钢琴练习", after1_tags)
                self.assertNotIn("旧话题", after1_tags)

                # Stale embedding deleted & FTS updated
                emb_cnt_after = service.store._conn.execute(
                    "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id='mem_e2e'"
                ).fetchone()[0]
                self.assertEqual(0, emb_cnt_after)
                fts_hit = service.store._conn.execute(
                    """
                    SELECT m.id
                    FROM memory_fts f
                    JOIN memories m ON m.rowid = f.rowid
                    WHERE f.search_text MATCH '肖邦夜曲' AND m.id='mem_e2e'
                    """
                ).fetchone()
                self.assertIsNotNone(fts_hit)

                # 3) APPLY #2: chained lineage previous_id -> revision 1
                applied2 = await service.resummarize_memory_from_timeline("mem_e2e", action="apply")
                self.assertEqual(applied1["revision_id"], applied2["previous_id"])
                self.assertEqual(2, applied2["history_count"])

                # 4) REVERT #1 -> restores version 1 cleanly
                rev1 = await service.resummarize_memory_from_timeline("mem_e2e", action="revert")
                self.assertTrue(rev1["ok"])
                self.assertEqual(applied2["revision_id"], rev1["reverted_revision_id"])
                self.assertTrue(rev1["can_revert_resummarize"])
                self.assertEqual(1, rev1["history_count"])
                mid_row = service.store._conn.execute("SELECT content FROM memories WHERE id='mem_e2e'").fetchone()
                self.assertEqual(after1["content"], mid_row["content"])

                # 5) REVERT #2 -> restores ORIGINAL memory byte-for-byte!
                rev2 = await service.resummarize_memory_from_timeline("mem_e2e", action="revert")
                self.assertTrue(rev2["ok"])
                self.assertFalse(rev2["can_revert_resummarize"])
                self.assertEqual(0, rev2["history_count"])
                restored_row = dict(
                    service.store._conn.execute("SELECT * FROM memories WHERE id='mem_e2e'").fetchone()
                )
                for col in (
                    "content",
                    "evidence",
                    "tags",
                    "review_status",
                    "content_fingerprint",
                    "canonical_key",
                    "updated_at",
                    "importance",
                    "confidence",
                    "visibility",
                    "owner_bot_id",
                ):
                    self.assertEqual(before_row[col], restored_row[col], f"Revert mismatch on {col}")
                self.assertEqual(json_loads(before_row["metadata"], {}), json_loads(restored_row["metadata"], {}))

                # 6) REVERT #3 -> raises ValueError cleanly
                with self.assertRaises(ValueError):
                    await service.resummarize_memory_from_timeline("mem_e2e", action="revert")
            finally:
                await service.aclose()

    async def test_fail_closed_guards_and_format_repair_retry(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                _seed_memory_with_timeline(service, memory_id="mem_one", timeline_count=1)
                _seed_memory_with_timeline(service, memory_id="mem_guard", timeline_count=2)

                # Fewer than 2 preserved timeline rows -> ValueError
                with self.assertRaises(ValueError):
                    await service.resummarize_memory_from_timeline("mem_one", action="apply")

                # Missing memory -> LookupError
                with self.assertRaises(LookupError):
                    await service.resummarize_memory_from_timeline("mem_missing_999", action="preview")

                # No provider configured -> RuntimeError, original row untouched
                service._summary_provider_attempts = AsyncMock(return_value=[])
                with self.assertRaises(RuntimeError):
                    await service.resummarize_memory_from_timeline("mem_guard", action="apply")

                # Provider returns valid no_memory -> 1 call only, fails closed with dedicated message
                fake_provider = SimpleNamespace(id="p_retry")
                service._summary_provider_attempts = AsyncMock(
                    return_value=[{"provider": fake_provider, "provider_id": "p_retry", "source": "config"}]
                )
                service.summarizer.summarize_with_provider = AsyncMock(
                    return_value={
                        "outcome": "no_memory",
                        "no_memory_reason": "仅为简短问候，无长期记忆价值",
                        "summary_refs": ["tl_mem_guard_1"],
                    }
                )
                with self.assertRaises(RuntimeError) as cm_nomem:
                    await service.resummarize_memory_from_timeline("mem_guard", action="apply")
                self.assertIn("无长期记忆价值", str(cm_nomem.exception))
                self.assertEqual(1, service.summarizer.summarize_with_provider.await_count)
                still_untouched = service.store._conn.execute(
                    "SELECT content FROM memories WHERE id='mem_guard'"
                ).fetchone()
                self.assertIn("旧版粗糙摘要", still_untouched["content"])

                # Hard validation_errors (missing summary_refs / untraced key_facts) -> MUST fail closed, never overwrite!
                service.summarizer.summarize_with_provider = AsyncMock(
                    return_value={
                        "summary": "没有来源引用的悬空总结内容，绝对不能覆盖健康的长期记忆。",
                        "key_facts": ["悬空无引用事实"],
                        "key_facts_with_refs": [],
                        "summary_refs": [],
                    }
                )
                with self.assertRaises(RuntimeError):
                    await service.resummarize_memory_from_timeline("mem_guard", action="apply")
                still_untouched2 = service.store._conn.execute(
                    "SELECT content FROM memories WHERE id='mem_guard'"
                ).fetchone()
                self.assertIn("旧版粗糙摘要", still_untouched2["content"])

                # Contradictory outcome='no_memory' with non-empty summary -> MUST fail closed, never overwrite!
                service.summarizer.summarize_with_provider = AsyncMock(
                    return_value={
                        "outcome": "no_memory",
                        "no_memory_reason": "矛盾载荷测试",
                        "summary": "矛盾的非空正文内容，不应绕过门禁覆盖原记忆。",
                        "summary_refs": ["tl_mem_guard_1"],
                    }
                )
                with self.assertRaises(RuntimeError):
                    await service.resummarize_memory_from_timeline("mem_guard", action="apply")
                still_untouched3 = service.store._conn.execute(
                    "SELECT content FROM memories WHERE id='mem_guard'"
                ).fetchone()
                self.assertIn("旧版粗糙摘要", still_untouched3["content"])

                # Round 1 SummaryFormatError -> Round 2 repair succeeds cleanly!
                service.summarizer.summarize_with_provider = AsyncMock(
                    side_effect=[
                        SummaryFormatError("not json"),
                        {
                            "summary": "修复重试后成功生成的完整摘要内容，清晰记录练琴计划。",
                            "canonical_summary": "修复后摘要。",
                            "topics": ["重试成功"],
                            "key_facts": ["修复成功"],
                            "key_facts_with_refs": [{"fact": "修复成功", "refs": ["tl_mem_guard_1"]}],
                            "summary_refs": ["tl_mem_guard_1"],
                        },
                    ]
                )
                ok_res = await service.resummarize_memory_from_timeline("mem_guard", action="preview")
                self.assertTrue(ok_res["ok"])
                self.assertIn("修复重试后成功生成", ok_res["after"]["content"])
            finally:
                await service.aclose()

    async def test_session_bot_isolation_bridge_rejection_query_plans_and_haystack_cache_clear(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                now = utc_now()
                conn = service.store._conn
                _seed_memory_with_timeline(service, memory_id="mem_iso", timeline_count=2, link_mode="source_event_ids")

                # Add 3 tricky timeline rows linked via source_event_ids:
                # (1) blank session_id='' -> MUST be rejected
                # (2) same session_id, different bot_id='bot_other' -> MUST be rejected
                # (3) same session_id, legacy blank bot_id='' -> MUST be allowed
                conn.execute(
                    """
                    INSERT INTO timeline (
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, bot_id, metadata, created_at, occurred_at, summarized_at
                    ) VALUES
                        ('tl_blank_sess', 'user_message', '', 'private', 'user_alpha', 'bot_primary',
                         '空会话消息不应混入', 'bot_primary', '{}', ?, ?, 'mem_iso'),
                        ('tl_other_bot', 'user_message', 'demo_platform:FriendMessage:user_alpha', 'private', 'user_alpha', 'bot_other',
                         '其他 Bot 消息不应混入', 'bot_other', '{}', ?, ?, 'mem_iso'),
                        ('tl_legacy_bot', 'user_message', 'demo_platform:FriendMessage:user_alpha', 'private', 'user_alpha', 'bot_primary',
                         '旧版无 bot_id 历史消息应兼容保留', '', '{}', ?, ?, 'mem_iso')
                    """,
                    (now, now, now, now, now, now),
                )
                iso_meta = json_loads(
                    conn.execute("SELECT metadata FROM memories WHERE id='mem_iso'").fetchone()["metadata"],
                    {},
                )
                iso_meta["source_event_ids"] = [
                    "tl_mem_iso_1",
                    "tl_mem_iso_2",
                    "tl_blank_sess",
                    "tl_other_bot",
                    "tl_legacy_bot",
                ]
                conn.execute("UPDATE memories SET metadata=? WHERE id='mem_iso'", (json_dumps(iso_meta),))

                # Blank session_id memory -> fail closed ineligible
                _seed_memory_with_timeline(service, memory_id="mem_no_sess", session_id="", timeline_count=2)

                # bot_personal_bridge memory with >=2 timeline rows -> ineligible + dedicated ValueError
                _seed_memory_with_timeline(service, memory_id="mem_bridge_2", timeline_count=2)
                conn.execute("UPDATE memories SET source_plugin='bot_personal_bridge' WHERE id='mem_bridge_2'")
                conn.commit()

                iso_info = await service.store.resolve_memory_source_timeline_rows("mem_iso")
                self.assertEqual(3, iso_info["source_event_count"])
                self.assertNotIn("tl_blank_sess", iso_info["source_event_ids"])
                self.assertNotIn("tl_other_bot", iso_info["source_event_ids"])
                self.assertIn("tl_legacy_bot", iso_info["source_event_ids"])

                no_sess_info = await service.store.resolve_memory_source_timeline_rows("mem_no_sess")
                self.assertFalse(no_sess_info["resummarize_eligible"])
                self.assertEqual(0, no_sess_info["source_event_count"])
                with self.assertRaises(ValueError) as cm_nosess:
                    await service.resummarize_memory_from_timeline("mem_no_sess", action="preview")
                self.assertIn("session_id", str(cm_nosess.exception))

                bridge_info = await service.store.resolve_memory_source_timeline_rows("mem_bridge_2")
                self.assertFalse(bridge_info["resummarize_eligible"])
                self.assertEqual(2, bridge_info["source_event_count"])
                with self.assertRaises(ValueError) as cm_bridge:
                    await service.resummarize_memory_from_timeline("mem_bridge_2", action="preview")
                self.assertIn("桥接", str(cm_bridge.exception))

                # EXPLAIN QUERY PLAN: zero full table scans on timeline or summary_batch_events!
                plan_tl = [
                    r["detail"]
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM timeline WHERE session_id=? AND summarized_at=?",
                        ("demo_platform:FriendMessage:user_alpha", "mem_iso"),
                    ).fetchall()
                ]
                self.assertTrue(any("SEARCH timeline USING INDEX" in line for line in plan_tl), f"Unexpected plan: {plan_tl}")
                self.assertFalse(any("SCAN timeline" in line for line in plan_tl), f"Full scan detected: {plan_tl}")

                plan_sb = [
                    r["detail"]
                    for r in conn.execute(
                        """
                        EXPLAIN QUERY PLAN
                        SELECT t.*
                        FROM summary_batches b
                        JOIN summary_batch_events e ON e.batch_id=b.id
                        JOIN timeline t ON t.id=e.event_id
                        WHERE b.session_id=? AND b.memory_id=?
                        """,
                        ("demo_platform:FriendMessage:user_alpha", "mem_iso"),
                    ).fetchall()
                ]
                self.assertFalse(any("SCAN e" in line or "SCAN summary_batch_events" in line for line in plan_sb), f"Full scan detected: {plan_sb}")

                # Same-second haystack_cache clear on apply and revert
                if hasattr(service.store, "haystack_cache"):
                    service.store.haystack_cache.put(("mem_iso", now), "stale haystack")
                    fake_provider = SimpleNamespace(id="p_hc")
                    service._summary_provider_attempts = AsyncMock(
                        return_value=[{"provider": fake_provider, "provider_id": "p_hc", "source": "config"}]
                    )
                    service.summarizer.summarize_with_provider = AsyncMock(
                        return_value={
                            "summary": "同一秒内更新后的新摘要内容，验证 haystack 缓存被立即清空。",
                            "canonical_summary": "更新后摘要。",
                            "topics": ["测试"],
                            "key_facts": ["缓存清空"],
                            "key_facts_with_refs": [{"fact": "缓存清空", "refs": ["tl_mem_iso_1"]}],
                            "summary_refs": ["tl_mem_iso_1"],
                        }
                    )
                    await service.resummarize_memory_from_timeline("mem_iso", action="apply")
                    self.assertEqual(0, len(service.store.haystack_cache))
                    service.store.haystack_cache.put(("mem_iso", now), "stale haystack 2")
                    await service.resummarize_memory_from_timeline("mem_iso", action="revert")
                    self.assertEqual(0, len(service.store.haystack_cache))
            finally:
                await service.aclose()


class OneClickResummarizePageApiTests(unittest.IsolatedAsyncioTestCase):
    """Verify GET /memory metadata enrichment and POST /memory/resummarize guards & envelope."""

    async def test_get_memory_and_post_memory_resummarize_endpoints(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                _seed_memory_with_timeline(service, memory_id="mem_api_ok", timeline_count=3)
                _seed_memory_with_timeline(service, memory_id="mem_api_few", timeline_count=1)

                fake_provider = SimpleNamespace(id="api_llm")
                service._summary_provider_attempts = AsyncMock(
                    return_value=[{"provider": fake_provider, "provider_id": "api_llm", "source": "config"}]
                )
                service.summarizer.summarize_with_provider = AsyncMock(
                    return_value={
                        "summary": "通过接口重新总结的清晰回忆，完整保留练琴进展与周末约定。",
                        "canonical_summary": "清晰回忆。",
                        "topics": ["钢琴"],
                        "key_facts": ["练习进展顺利"],
                        "key_facts_with_refs": [{"fact": "练习进展顺利", "refs": ["tl_mem_api_ok_1"]}],
                        "summary_refs": ["tl_mem_api_ok_1"],
                    }
                )

                plugin = SimpleNamespace(context=SimpleNamespace(), service=service, memory_companion=None)
                api = page_api.PluginPageApi(plugin)

                orig_jsonify = page_api.jsonify
                orig_request = getattr(page_api, "request", None)

                class _DummyResponse:
                    def __init__(self, payload: dict):
                        self.payload = payload
                        self.status_code = 200

                page_api.jsonify = lambda data: _DummyResponse(data)
                try:
                    # 1) GET /memory exposes resummarize_eligible & source_event_count
                    page_api.request = SimpleNamespace(args={"id": "mem_api_ok"})
                    detail_resp = await api.memory_detail()
                    self.assertEqual(200, detail_resp.status_code)
                    mem_doc = detail_resp.payload["memory"]
                    self.assertTrue(mem_doc["resummarize_eligible"])
                    self.assertEqual(3, mem_doc["source_event_count"])
                    self.assertFalse(mem_doc["can_revert_resummarize"])

                    page_api.request = SimpleNamespace(args={"id": "mem_api_few"})
                    few_resp = await api.memory_detail()
                    self.assertFalse(few_resp.payload["memory"]["resummarize_eligible"])
                    self.assertEqual(1, few_resp.payload["memory"]["source_event_count"])

                    # 2) Non-admin rejected 403
                    api._dashboard_admin_state = lambda: "denied"
                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_api_ok", "action": "preview"}))
                    self.assertEqual(403, (await api.memory_resummarize()).status_code)

                    # 3) Admin validation errors: missing id / invalid action / unknown id / insufficient events
                    api._dashboard_admin_state = lambda: "allowed"
                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"action": "preview"}))
                    self.assertEqual(400, (await api.memory_resummarize()).status_code)

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_api_ok", "action": "drop_table"}))
                    self.assertEqual(400, (await api.memory_resummarize()).status_code)

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_nope", "action": "preview"}))
                    self.assertEqual(404, (await api.memory_resummarize()).status_code)

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_api_few", "action": "apply"}))
                    self.assertEqual(400, (await api.memory_resummarize()).status_code)

                    # 4) Admin preview -> apply -> revert all 200 OK with serialized memory payload
                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_api_ok", "action": "preview"}))
                    r_prev = await api.memory_resummarize()
                    self.assertEqual(200, r_prev.status_code)
                    self.assertEqual("preview", r_prev.payload["data"]["action"])
                    self.assertIn("通过接口重新总结", r_prev.payload["data"]["after"]["content"])

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_api_ok", "action": "apply"}))
                    r_app = await api.memory_resummarize()
                    self.assertEqual(200, r_app.status_code)
                    self.assertTrue(r_app.payload["data"]["can_revert_resummarize"])
                    self.assertIn("通过接口重新总结", r_app.payload["data"]["memory"]["content"])
                    self.assertTrue(r_app.payload["data"]["memory"]["can_revert_resummarize"])

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"id": "mem_api_ok", "action": "revert"}))
                    r_rev = await api.memory_resummarize()
                    self.assertEqual(200, r_rev.status_code)
                    self.assertFalse(r_rev.payload["data"]["can_revert_resummarize"])
                    self.assertIn("旧版粗糙摘要", r_rev.payload["data"]["memory"]["content"])
                finally:
                    page_api.jsonify = orig_jsonify
                    page_api.request = orig_request
            finally:
                await service.aclose()


if __name__ == "__main__":
    unittest.main()

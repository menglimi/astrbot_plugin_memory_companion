from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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

import importlib

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi

from astrbot_plugin_memory_companion.core.commands import MemoryCompanionCommandHandler
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.livingmemory_repair import LivingMemoryOrphanRepairer
from astrbot_plugin_memory_companion.core.migration_livingmemory import (
    BindingTarget,
    LivingMemoryMigrator,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _create_synthetic_livingmemory_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY,
                text TEXT,
                session_id TEXT,
                persona_id TEXT,
                created_at TEXT,
                metadata TEXT
            )
            """
        )
        conn.execute(
            "CREATE TABLE memory_atoms (id INTEGER PRIMARY KEY, text TEXT, status TEXT)"
        )
        conn.executemany(
            "INSERT INTO documents(text, session_id, persona_id, created_at, metadata) VALUES (?, ?, ?, ?, ?)",
            [
                (
                    "用户最喜欢的深夜饮品是热柚子茶，每次加班都会泡一杯。",
                    "livingmemory:global",
                    "",
                    "2026-01-10T10:00:00+00:00",
                    json.dumps({"scope": "global", "topics": ["热柚子茶"]}),
                ),
                (
                    "约定好今年秋天一起去京都看枫叶和逛旧书店。",
                    "",
                    "",
                    "2026-01-12T10:00:00+00:00",
                    json.dumps({"is_global": True}),
                ),
                (
                    "无归属孤儿记忆：曾经在北海道海边捡过一块透明蓝玻璃。",
                    "",
                    "",
                    "2026-01-15T10:00:00+00:00",
                    json.dumps({}),
                ),
                (
                    "另一位用户的小秘密：喜欢周五晚上去打羽毛球。",
                    "aiocqhttp:FriendMessage:other_u2",
                    "",
                    "2026-01-16T10:00:00+00:00",
                    json.dumps({"scope": "private", "user_id": "other_u2"}),
                ),
                (
                    "公开群聊记忆：周五群里组织了观影活动讨论科幻片。",
                    "livingmemory:group:aiocqhttp:g999",
                    "",
                    "2026-01-17T10:00:00+00:00",
                    json.dumps({"scope": "group", "group_id": "g999"}),
                ),
            ],
        )
        conn.execute(
            "INSERT INTO memory_atoms(text, status) VALUES (?, ?)",
            ("派生碎片不应被导入", "active"),
        )
        conn.commit()
    finally:
        conn.close()


class LivingMemoryBindingAndRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_import_with_binding_target_eliminates_unknown_and_recalls_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_db = root / "livingmemory.db"
            _create_synthetic_livingmemory_db(source_db)

            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                migrator = LivingMemoryMigrator(store, root, root)

                # Preview reports global/orphan rows accurately without mutating store.
                preview = migrator.preview(str(source_db))
                self.assertEqual(1, preview["count"])
                cand = preview["candidates"][0]
                self.assertEqual(5, cand["importable_rows"])
                self.assertEqual(3, cand["orphan_or_global_rows"])
                self.assertEqual(2, cand["global_rows"])
                self.assertEqual(1, cand["unknown_rows"])
                self.assertEqual(2, cand["bound_rows"])

                target = BindingTarget(
                    scope="private_pair",
                    identity_id="u_tg_1001",
                    user_name="阿宁",
                    owner_bot_id="bot_alpha",
                    persona_id="persona_star",
                    session_id="telegram:FriendMessage:u_tg_1001",
                    platform="telegram",
                )
                result = await migrator.import_data(
                    configured_path=str(source_db),
                    binding_target=target,
                )
                self.assertEqual(5, result["imported"])
                self.assertEqual(3, result["bound_orphans"])
                self.assertEqual(0, result["unbound_orphans"])
                self.assertEqual(2, result["preserved_scoped"])
                self.assertTrue(result["fts_enabled"])

                # Strictly zero unknown / internal residue after bound import.
                with store._read_conn_sync() as conn:
                    unknown_cnt = conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE scope IN ('', 'unknown', 'global')"
                    ).fetchone()[0]
                    internal_cnt = conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE visibility='internal'"
                    ).fetchone()[0]
                    all_rows = [dict(r) for r in conn.execute("SELECT * FROM memories").fetchall()]
                self.assertEqual(0, unknown_cnt)
                self.assertEqual(0, internal_cnt)
                self.assertEqual(5, len(all_rows))

                # Verify provenance preserved and zero cross-user/group contamination.
                by_keyword = {
                    "柚子茶": next(r for r in all_rows if "热柚子茶" in r["content"]),
                    "蓝玻璃": next(r for r in all_rows if "透明蓝玻璃" in r["content"]),
                    "羽毛球": next(r for r in all_rows if "羽毛球" in r["content"]),
                    "科幻片": next(r for r in all_rows if "科幻片" in r["content"]),
                }
                yuzu = by_keyword["柚子茶"]
                yuzu_meta = json.loads(yuzu["metadata"])
                self.assertEqual("private", yuzu["scope"])
                self.assertEqual("private_pair", yuzu["visibility"])
                self.assertEqual("u_tg_1001", yuzu["subject_id"])
                self.assertEqual("u_tg_1001", yuzu["object_id"])
                self.assertEqual("telegram:FriendMessage:u_tg_1001", yuzu["session_id"])
                self.assertEqual("telegram", yuzu["platform"])
                self.assertEqual("bot_alpha", yuzu["owner_bot_id"])
                self.assertEqual("persona_star", yuzu_meta["persona_id"])
                self.assertEqual("global", yuzu_meta["source_scope"])
                self.assertEqual("livingmemory_global", yuzu_meta["origin_kind"])
                self.assertEqual("livingmemory:global", yuzu_meta["livingmemory_original_session_id"])

                glass = by_keyword["蓝玻璃"]
                glass_meta = json.loads(glass["metadata"])
                self.assertEqual("unknown", glass_meta["source_scope"])
                self.assertEqual("livingmemory_orphan", glass_meta["origin_kind"])

                # Other user & group memories must remain completely isolated.
                other_user = by_keyword["羽毛球"]
                self.assertEqual("private", other_user["scope"])
                self.assertEqual("other_u2", other_user["object_id"])
                self.assertEqual("aiocqhttp:FriendMessage:other_u2", other_user["session_id"])
                self.assertNotEqual("bot_alpha", other_user["owner_bot_id"])

                group_row = by_keyword["科幻片"]
                self.assertEqual("group", group_row["scope"])
                self.assertEqual("group_public", group_row["visibility"])
                self.assertEqual("g999", group_row["group_id"])

                # Real recall chain hits 100% for target private chat and leaks 0% to others.
                engine = RetrievalEngine(store, VisibilityPolicy())
                target_ctx = SessionContext(
                    scope="private",
                    user_id="u_tg_1001",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_tg_1001",
                    bot_id="bot_alpha",
                    persona_id="persona_star",
                )
                hits, _blocked = await engine.search_with_diagnostics("热柚子茶", target_ctx, top_k=5)
                self.assertTrue(any("热柚子茶" in item.memory.content for item in hits))

                hits_orphan, _ = await engine.search_with_diagnostics("透明蓝玻璃", target_ctx, top_k=5)
                self.assertTrue(any("透明蓝玻璃" in item.memory.content for item in hits_orphan))

                # Different user must NOT see u_tg_1001's bound global memory.
                other_ctx = SessionContext(
                    scope="private",
                    user_id="other_u2",
                    platform="aiocqhttp",
                    session_id="aiocqhttp:FriendMessage:other_u2",
                    bot_id="bot_alpha",
                    persona_id="persona_star",
                )
                other_hits, _ = await engine.search_with_diagnostics("热柚子茶", other_ctx, top_k=5)
                self.assertFalse(any("热柚子茶" in item.memory.content for item in other_hits))

                # Different persona must NOT see persona_star's bound memory.
                wrong_persona_ctx = SessionContext(
                    scope="private",
                    user_id="u_tg_1001",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_tg_1001",
                    bot_id="bot_alpha",
                    persona_id="persona_other",
                )
                wrong_persona_hits, _ = await engine.search_with_diagnostics("热柚子茶", wrong_persona_ctx, top_k=5)
                self.assertFalse(any("热柚子茶" in item.memory.content for item in wrong_persona_hits))

                # Group chat must NOT see bound private memory.
                group_ctx = SessionContext(
                    scope="group",
                    user_id="u_tg_1001",
                    group_id="g999",
                    platform="aiocqhttp",
                    session_id="aiocqhttp:GroupMessage:g999",
                )
                group_hits, _ = await engine.search_with_diagnostics("热柚子茶", group_ctx, top_k=5)
                self.assertFalse(any("热柚子茶" in item.memory.content for item in group_hits))
            finally:
                store.close()

    async def test_reversible_orphan_claim_dry_run_apply_recall_and_exact_undo(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                # Seed historical LivingMemory rows: 2 orphans + 1 bound other user + 1 bound group.
                orphan_1 = MemoryRecord(
                    id="imported_orphan_1",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="unknown", id="", role="imported_subject"),
                    object=EntityRef(kind="user", id="", role="imported_target"),
                    scope="unknown",
                    session_id="livingmemory:global",
                    platform="",
                    visibility="internal",
                    lifecycle="stable_memory",
                    content="历史孤儿记忆甲：最喜欢下雨天听爵士乐和手冲咖啡。",
                    evidence="历史孤儿记忆甲：最喜欢下雨天听爵士乐和手冲咖啡。",
                    metadata={"source_table": "documents", "livingmemory_metadata": {"scope": "global"}},
                    source_plugin="livingmemory",
                    import_batch_id="batch_old_1",
                )
                orphan_2 = MemoryRecord(
                    id="imported_orphan_2",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="unknown", id="", role="imported_subject"),
                    object=EntityRef(kind="user", id="", role="imported_target"),
                    scope="unknown",
                    session_id="",
                    platform="",
                    visibility="internal",
                    lifecycle="stable_memory",
                    content="历史孤儿记忆乙：猫咪的名字叫团子，很爱晒太阳。",
                    evidence="历史孤儿记忆乙：猫咪的名字叫团子，很爱晒太阳。",
                    metadata={"source_table": "documents"},
                    source_plugin="livingmemory",
                    import_batch_id="batch_old_1",
                )
                other_private = MemoryRecord(
                    id="imported_other_user",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id="u_other", role="imported_user"),
                    object=EntityRef(kind="user", id="u_other", role="imported_target"),
                    scope="private",
                    session_id="aiocqhttp:FriendMessage:u_other",
                    platform="aiocqhttp",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    content="别人的私聊记忆：下周去深圳出差。",
                    evidence="别人的私聊记忆：下周去深圳出差。",
                    metadata={"source_table": "documents"},
                    source_plugin="livingmemory",
                    import_batch_id="batch_old_1",
                )
                other_group = MemoryRecord(
                    id="imported_group_row",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="unknown", id="", role="imported_subject"),
                    object=EntityRef(kind="group", id="g777", role="imported_target"),
                    scope="group",
                    group_id="g777",
                    session_id="aiocqhttp:GroupMessage:g777",
                    platform="aiocqhttp",
                    visibility="group_public",
                    lifecycle="stable_memory",
                    content="群里的公开记忆：周末约桌游。",
                    evidence="群里的公开记忆：周末约桌游。",
                    metadata={"source_table": "documents"},
                    source_plugin="livingmemory",
                    import_batch_id="batch_old_1",
                )
                for rec in (orphan_1, orphan_2, other_private, other_group):
                    await store.insert_memory(rec)
                # Also attach a real vector embedding to orphan_1 so we prove vector
                # index + cache visibility updates immediately on claim and undo.
                fake_vec = [0.6, 0.8, 0.0, 0.0]
                await store.upsert_memory_embedding(
                    memory_id=orphan_1.id,
                    provider_id="fake_embed",
                    text_hash=memory_embedding_text_hash(orphan_1),
                    vector=fake_vec,
                )
                await store.upsert_identity(
                    platform="telegram",
                    entity=EntityRef(kind="user", id="u_target", name="阿青", role="user"),
                )

                # Snapshot exact DB state before dry_run.
                def _snapshot_memories() -> dict[str, dict]:
                    with store._read_conn_sync() as conn:
                        rows = conn.execute("SELECT * FROM memories ORDER BY id").fetchall()
                        return {str(r["id"]): dict(r) for r in rows}

                before_state = _snapshot_memories()
                before_rev = await store.memory_revision()

                repairer = LivingMemoryOrphanRepairer(store)
                status = await repairer.inspect()
                self.assertEqual(4, status["total_livingmemory"])
                self.assertEqual(2, status["orphan_total"])
                self.assertEqual(1, status["global_orphan_total"])

                # Target catalog includes our real telegram identity.
                catalog = await repairer.list_binding_targets()
                self.assertTrue(any(t["user_id"] == "u_target" for t in catalog["targets"]))

                target = BindingTarget(
                    scope="private",
                    user_id="u_target",
                    owner_bot_id="bot_main",
                    persona_id="persona_qing",
                    platform="telegram",
                )

                # 1) dry_run=True preview must perform ZERO DB writes!
                preview = await repairer.claim(target, dry_run=True)
                self.assertTrue(preview["ok"])
                self.assertTrue(preview["dry_run"])
                self.assertEqual(2, preview["candidate_count"])
                self.assertEqual(2, preview["unaffected_count"])
                self.assertEqual(2, len(preview["samples"]))
                self.assertNotIn("_candidate_ids", preview)
                self.assertEqual(before_state, _snapshot_memories())
                self.assertEqual(before_rev, await store.memory_revision())
                with store._read_conn_sync() as conn:
                    tbl = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='livingmemory_claim_batches'"
                    ).fetchone()
                    self.assertIsNotNone(tbl)
                    batch_cnt = conn.execute(
                        "SELECT COUNT(*) FROM livingmemory_claim_batches"
                    ).fetchone()[0]
                    item_cnt = conn.execute(
                        "SELECT COUNT(*) FROM livingmemory_claim_batch_items"
                    ).fetchone()[0]
                    self.assertEqual(0, batch_cnt)
                    self.assertEqual(0, item_cnt)

                class _FakeEmbeddingProvider:
                    async def get_embedding(self, _text: str) -> list[float]:
                        return list(fake_vec)

                # Before claim, real recall (both FTS5 and vector) cannot retrieve orphan memories.
                engine = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    embedding_provider=_FakeEmbeddingProvider(),
                    embedding_provider_id="fake_embed",
                    embedding_enabled=True,
                )
                ctx = SessionContext(
                    scope="private",
                    user_id="u_target",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_target",
                    bot_id="bot_main",
                    persona_id="persona_qing",
                )
                pre_hits, _ = await engine.search_with_diagnostics("手冲咖啡", ctx, top_k=5)
                self.assertEqual([], pre_hits)

                # 2) Execute reversible batch claim (auto-backup + batch_id + FTS/vector cache sync).
                claimed = await repairer.claim(target, dry_run=False, create_backup=True)
                self.assertTrue(claimed["ok"])
                self.assertFalse(claimed["dry_run"])
                self.assertEqual(2, claimed["claimed"])
                batch_id = claimed["batch_id"]
                self.assertTrue(batch_id.startswith("lmclaim_"))
                backup_path = Path(claimed["backup_path"])
                self.assertTrue(backup_path.is_file())
                # Verify backup is a readable SQLite database (closed cleanly via closing).
                with contextlib.closing(sqlite3.connect(str(backup_path))) as bconn:
                    self.assertEqual(4, bconn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

                # Other user & group rows must remain byte-for-byte untouched!
                after_claim_state = _snapshot_memories()
                self.assertEqual(before_state["imported_other_user"], after_claim_state["imported_other_user"])
                self.assertEqual(before_state["imported_group_row"], after_claim_state["imported_group_row"])

                # Real recall now hits BOTH claimed orphan memories 100% (FTS5 + vector)!
                hits_coffee, _ = await engine.search_with_diagnostics("手冲咖啡", ctx, top_k=5)
                self.assertTrue(any(item.memory.id == "imported_orphan_1" for item in hits_coffee))
                # Semantic-only query (zero keyword overlap) proves vector index is live immediately!
                hits_vec_only, _ = await engine.search_with_diagnostics("完全不重叠的语义向量探测词", ctx, top_k=5)
                self.assertTrue(any(item.memory.id == "imported_orphan_1" for item in hits_vec_only))
                hits_cat, _ = await engine.search_with_diagnostics("团子", ctx, top_k=5)
                self.assertTrue(any(item.memory.id == "imported_orphan_2" for item in hits_cat))

                # 3) Undo batch_id -> exact byte-for-byte restoration!
                undone = await repairer.undo(batch_id)
                self.assertTrue(undone["ok"])
                self.assertEqual("reverted", undone["status"])
                self.assertEqual(2, undone["reverted"])
                self.assertEqual(0, undone["missing"])

                after_undo_state = _snapshot_memories()
                self.assertEqual(before_state, after_undo_state)

                # Real recall (both FTS5 and vector) immediately stops hitting reverted memories!
                post_undo_hits, _ = await engine.search_with_diagnostics("手冲咖啡", ctx, top_k=5)
                self.assertEqual([], post_undo_hits)
                post_undo_vec, _ = await engine.search_with_diagnostics("完全不重叠的语义向量探测词", ctx, top_k=5)
                self.assertEqual([], post_undo_vec)

                # Second undo on same batch fails gracefully.
                with self.assertRaises(ValueError):
                    await repairer.undo(batch_id)
            finally:
                store.close()

    async def test_corrupt_external_db_releases_handle_for_immediate_unlink_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                migrator = LivingMemoryMigrator(store, root, root)

                # 1) preview() on corrupt DB closes handle immediately.
                corrupt_1 = root / "corrupt_preview.db"
                corrupt_1.write_bytes(b"definitely not a sqlite database header!!")
                report = migrator.preview(str(corrupt_1))
                self.assertEqual(1, report["count"])
                self.assertTrue(report["candidates"][0].get("error"))
                os.unlink(corrupt_1)
                self.assertFalse(corrupt_1.exists())

                # 2) import_data() on corrupt DB raises sqlite3.DatabaseError and closes handle immediately.
                corrupt_2 = root / "corrupt_import.db"
                corrupt_2.write_bytes(b"\x00\xffcorrupt-sqlite-bytes-for-handle-check")
                with self.assertRaises(sqlite3.DatabaseError):
                    await migrator.import_data(configured_path=str(corrupt_2))
                os.unlink(corrupt_2)
                self.assertFalse(corrupt_2.exists())

                # 3) repair_imported_content() on corrupt DB releases handle immediately.
                corrupt_3 = root / "corrupt_repair.db"
                corrupt_3.write_bytes(b"broken-db-for-content-repair")
                repair_res = await migrator.repair_imported_content(str(corrupt_3))
                self.assertTrue(repair_res.get("error"))
                os.unlink(corrupt_3)
                self.assertFalse(corrupt_3.exists())
            finally:
                store.close()

    async def test_cli_bind_current_and_reversible_claim_commands(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_db = root / "livingmemory.db"
            _create_synthetic_livingmemory_db(source_db)

            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                service = MemoryCompanionService.__new__(MemoryCompanionService)
                service.store = store
                service.plugin_root = root
                service.data_dir = root
                service.config = ConfigView({"maintenance": {"backup_before_import": False}})
                service._retrieval_result_cache = {}
                service.migrator = LivingMemoryMigrator(store, root, root)
                service.livingmemory_repairer = LivingMemoryOrphanRepairer(store)
                ctx = SessionContext(
                    scope="private",
                    user_id="u_cli_1",
                    user_name="小林",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_cli_1",
                    bot_id="bot_cli",
                    persona_id="persona_cli",
                )
                service.identity = SimpleNamespace(
                    resolve_event_context=AsyncMock(return_value=ctx),
                    resolve_persona_id=AsyncMock(return_value="persona_cli"),
                )
                commands = MemoryCompanionCommandHandler(service, "2.6.15")

                # 1) /mcomp import_livingmemory run <db> --bind-current
                ev_import = SimpleNamespace(
                    message_str=f'/mcomp import_livingmemory run "{source_db}" --bind-current'
                )
                out_import = await commands.import_livingmemory("run", str(source_db), event=ev_import)
                self.assertIn("LivingMemory 导入完成：5 条", out_import)
                self.assertIn("已将 3 条 global/无归属记忆绑定至", out_import)

                # 2) Seed 1 extra historical orphan, then run CLI claim_status -> claim_preview -> claim -> undo
                await store.insert_memory(
                    MemoryRecord(
                        id="imported_cli_orphan",
                        memory_type="conversation_summary",
                        scope="unknown",
                        visibility="internal",
                        lifecycle="stable_memory",
                        content="CLI 孤儿测试记忆：收藏了黑胶唱片。",
                        evidence="CLI 孤儿测试记忆：收藏了黑胶唱片。",
                        source_plugin="livingmemory",
                    )
                )
                out_status = await commands.import_livingmemory("claim_status")
                self.assertIn("待认领孤儿 1 条", out_status)

                ev_preview = SimpleNamespace(
                    message_str="/mcomp import_livingmemory claim_preview --bind-current"
                )
                out_preview = await commands.import_livingmemory("claim_preview", "--bind-current", event=ev_preview)
                self.assertIn("预计认领 1 条孤儿/全局记忆", out_preview)

                ev_claim = SimpleNamespace(
                    message_str="/mcomp import_livingmemory claim --bind-current"
                )
                out_claim = await commands.import_livingmemory("claim", "--bind-current", event=ev_claim)
                self.assertIn("LivingMemory 孤儿认领完成：已认领 1 条", out_claim)
                batch_line = next(line for line in out_claim.splitlines() if line.startswith("认领批次号："))
                batch_id = batch_line.split("：", 1)[1].strip()
                self.assertTrue(batch_id.startswith("lmclaim_"))

                ev_undo = SimpleNamespace(message_str=f"/mcomp import_livingmemory undo {batch_id}")
                out_undo = await commands.import_livingmemory("undo", batch_id, event=ev_undo)
                self.assertIn(f"已撤销认领批次 {batch_id}", out_undo)
                self.assertIn("共将 1 条记忆完整还原回认领前状态", out_undo)
            finally:
                store.close()

    async def test_page_api_orphan_status_claim_undo_and_corrupt_import_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                await store.insert_memory(
                    MemoryRecord(
                        id="imported_api_orphan",
                        memory_type="conversation_summary",
                        scope="unknown",
                        visibility="internal",
                        lifecycle="stable_memory",
                        content="API 孤儿记忆：最爱抹茶千层蛋糕。",
                        evidence="API 孤儿记忆：最爱抹茶千层蛋糕。",
                        source_plugin="livingmemory",
                    )
                )
                await store.upsert_identity(
                    platform="telegram",
                    entity=EntityRef(kind="user", id="u_api_1", name="小月", role="user"),
                )

                service = MemoryCompanionService.__new__(MemoryCompanionService)
                service.store = store
                service.plugin_root = root
                service.data_dir = root
                service.config = ConfigView({"maintenance": {"backup_before_import": False}})
                service._retrieval_result_cache = {}
                service.migrator = LivingMemoryMigrator(store, root, root)
                service.livingmemory_repairer = LivingMemoryOrphanRepairer(store)

                api = PluginPageApi(SimpleNamespace(service=service))

                async def _call(handler, *, args=None, payload=None, method="GET"):
                    fake_req = SimpleNamespace(
                        args=args or {},
                        method=method,
                        get_json=AsyncMock(return_value=payload if payload is not None else {}),
                    )
                    with patch.object(page_api_module, "request", fake_req), patch.object(
                        page_api_module, "jsonify", side_effect=_fake_jsonify
                    ):
                        return await handler()

                # Denied admin must be rejected with 403 on all 3 endpoints.
                with patch.object(api, "_dashboard_admin_state", return_value="denied"):
                    r_denied = await _call(api.livingmemory_orphans_status, method="GET")
                    self.assertEqual(403, r_denied.status_code)
                    r_denied_claim = await _call(api.livingmemory_orphans_claim, method="POST", payload={})
                    self.assertEqual(403, r_denied_claim.status_code)
                    r_denied_undo = await _call(api.livingmemory_orphans_undo, method="POST", payload={})
                    self.assertEqual(403, r_denied_undo.status_code)

                # 1) GET status
                res_status = await _call(api.livingmemory_orphans_status, method="GET")
                self.assertEqual(200, res_status.status_code)
                data_status = res_status.payload["data"]
                self.assertEqual(1, data_status["orphan_status"]["orphan_total"])
                self.assertTrue(any(t["user_id"] == "u_api_1" for t in data_status["binding_targets"]))

                # 2) POST claim preview (dry_run=True)
                res_prev = await _call(
                    api.livingmemory_orphans_claim,
                    method="POST",
                    payload={
                        "dry_run": True,
                        "target": {"scope": "private", "user_id": "u_api_1", "platform": "telegram"},
                    },
                )
                self.assertEqual(200, res_prev.status_code)
                self.assertEqual(1, res_prev.payload["data"]["candidate_count"])

                # 3) POST claim apply (dry_run=False)
                res_apply = await _call(
                    api.livingmemory_orphans_claim,
                    method="POST",
                    payload={
                        "dry_run": False,
                        "create_backup": True,
                        "target": {"scope": "private", "user_id": "u_api_1", "platform": "telegram"},
                    },
                )
                self.assertEqual(200, res_apply.status_code)
                batch_id = res_apply.payload["data"]["batch_id"]
                self.assertEqual(1, res_apply.payload["data"]["claimed"])
                self.assertTrue(batch_id.startswith("lmclaim_"))

                # 4) POST undo
                res_undo = await _call(
                    api.livingmemory_orphans_undo,
                    method="POST",
                    payload={"batch_id": batch_id},
                )
                self.assertEqual(200, res_undo.status_code)
                self.assertEqual(1, res_undo.payload["data"]["reverted"])

                # 5) POST /import/livingmemory/run on corrupt DB returns friendly Chinese 400 and unlocks file
                corrupt_db = root / "bad_api_import.db"
                corrupt_db.write_bytes(b"corrupt-file-payload")
                res_bad = await _call(
                    api.import_run,
                    method="POST",
                    payload={"path": str(corrupt_db)},
                )
                self.assertEqual(400, res_bad.status_code)
                self.assertIn("已损坏或无法读取", res_bad.payload["error"])
                os.unlink(corrupt_db)
                self.assertFalse(corrupt_db.exists())

                # 6) _read_rows on a missing table degrades cleanly to [] and closes the DB handle
                empty_db = root / "missing_table.db"
                conn = sqlite3.connect(str(empty_db))
                try:
                    conn.execute("CREATE TABLE other_table (id INTEGER PRIMARY KEY)")
                    conn.commit()
                finally:
                    conn.close()
                migrator = service.migrator
                self.assertEqual([], migrator._read_rows(empty_db, "nonexistent_table", [], 10))
                os.unlink(empty_db)
                self.assertFalse(empty_db.exists())
            finally:
                store.close()

    async def test_apply_claim_survives_active_savepoint_and_legacy_missing_tables(self) -> None:
        """[P0-10] _apply_claim_sync must never call executescript inside _transaction_sync."""
        import threading

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                await store.insert_memory(
                    MemoryRecord(
                        id="orphan_sp_1",
                        memory_type="conversation_summary",
                        scope="unknown",
                        visibility="internal",
                        lifecycle="stable_memory",
                        content="SAVEPOINT 事务回归测试记忆。",
                        evidence="SAVEPOINT 事务回归测试记忆。",
                        source_plugin="livingmemory",
                    )
                )
                # Drop claim tables to simulate a legacy DB that has not run new initialize().
                with store._lock:
                    store._conn.execute("DROP TABLE IF EXISTS livingmemory_claim_batch_items")
                    store._conn.execute("DROP TABLE IF EXISTS livingmemory_claim_batches")
                    store._conn.commit()

                repairer = LivingMemoryOrphanRepairer(store)
                target = BindingTarget(
                    scope="private",
                    user_id="u_sp",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_sp",
                ).normalized()

                # dry_run=True on a legacy DB without claim tables must still perform zero DDL.
                prev = await repairer.claim(target, dry_run=True)
                self.assertEqual(1, prev["candidate_count"])
                with store._read_conn_sync() as conn:
                    self.assertIsNone(
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='livingmemory_claim_batches'"
                        ).fetchone()
                    )

                # Run _apply_claim_sync inside an active outer transaction (forcing SAVEPOINT).
                with store._lock:
                    store._conn.execute("BEGIN IMMEDIATE")
                    self.assertTrue(store._conn.in_transaction)
                    applied = repairer._apply_claim_sync(
                        target,
                        candidate_ids=["orphan_sp_1"],
                        backup_path="",
                        backup_file="",
                        sample_limit=5,
                        note="savepoint_test",
                    )
                    self.assertEqual(1, applied["claimed"])
                    # Outer transaction must remain intact (not implicitly committed by executescript).
                    self.assertTrue(store._conn.in_transaction)
                    # Rolling back the outer transaction must roll back the claim!
                    store._conn.rollback()

                with store._read_conn_sync() as conn:
                    row = conn.execute(
                        "SELECT scope, visibility FROM memories WHERE id='orphan_sp_1'"
                    ).fetchone()
                self.assertEqual("unknown", row["scope"])
                self.assertEqual("internal", row["visibility"])

                # Also test normal claim when _ensure_memory_fts_sync leaves an open transaction.
                orig_ensure_fts = store._ensure_memory_fts_sync

                def _ensure_fts_leaving_tx() -> None:
                    orig_ensure_fts()
                    store._conn.execute(
                        "INSERT OR REPLACE INTO schema_metadata(key, value, updated_at) VALUES('sp_probe', '1', '')"
                    )
                    self.assertTrue(store._conn.in_transaction)

                with patch.object(store, "_ensure_memory_fts_sync", side_effect=_ensure_fts_leaving_tx):
                    applied2 = await repairer.claim(target, dry_run=False, create_backup=False)
                self.assertEqual(1, applied2["claimed"])
                self.assertFalse(store._conn.in_transaction)
                self.assertIsNotNone(threading.get_ident())
            finally:
                store.close()

    async def test_chunked_in_query_supports_1200_orphans_without_variable_limit_error(self) -> None:
        """[P0-10] >999 candidate IDs must be chunked in both preview and apply."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                total = 1200
                all_ids = [f"lm_bulk_{idx:04d}" for idx in range(total)]
                now = "2026-02-01T00:00:00+00:00"
                with store._lock:
                    with store._transaction_sync():
                        store._conn.executemany(
                            """
                            INSERT INTO memories(
                                id, memory_type, scope, session_id, visibility,
                                lifecycle, validity_status, content, evidence,
                                source_plugin, created_at, updated_at, occurred_at
                            )
                            VALUES(?, 'conversation_summary', 'unknown', 'livingmemory:global', 'internal',
                                   'stable_memory', 'active', ?, ?, 'livingmemory', ?, ?, ?)
                            """,
                            [(mid, f"批量孤儿记忆 {mid}", f"批量孤儿记忆 {mid}", now, now, now) for mid in all_ids],
                        )

                repairer = LivingMemoryOrphanRepairer(store)
                target = BindingTarget(
                    scope="private",
                    user_id="u_bulk",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_bulk",
                )
                preview = await repairer.claim(target, dry_run=True, memory_ids=all_ids, sample_limit=3)
                self.assertEqual(total, preview["candidate_count"])
                self.assertEqual(3, len(preview["samples"]))

                applied = await repairer.claim(
                    target,
                    dry_run=False,
                    create_backup=False,
                    memory_ids=all_ids,
                    sample_limit=3,
                )
                self.assertEqual(total, applied["claimed"])
                self.assertTrue(applied["batch_id"].startswith("lmclaim_"))

                undone = await repairer.undo(applied["batch_id"])
                self.assertEqual(total, undone["reverted"])
            finally:
                store.close()

    async def test_cache_invalidation_epoch_layer2_callback_and_run_store_sync(self) -> None:
        """[P1-4 & P1-11] Repairer routes through _run_store_sync and bumps vector epoch + Layer 2."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                await store.insert_memory(
                    MemoryRecord(
                        id="orphan_cache_1",
                        memory_type="conversation_summary",
                        scope="unknown",
                        visibility="internal",
                        lifecycle="stable_memory",
                        content="缓存纪元验证记忆。",
                        evidence="缓存纪元验证记忆。",
                        source_plugin="livingmemory",
                    )
                )
                repairer = LivingMemoryOrphanRepairer(store)
                target = BindingTarget(
                    scope="private",
                    user_id="u_cache",
                    platform="telegram",
                    session_id="telegram:FriendMessage:u_cache",
                )

                # 1) Standalone store without invalidate_vector_caches_sync bumps _vector_cache_epoch.
                store._vector_search_cache[("k",)] = "stale"
                store._vector_corpus_cache[("c",)] = "stale"
                store._vector_cache_sync_sig = "sig_old"
                epoch_before = int(getattr(store, "_vector_cache_epoch", 0) or 0)

                # Verify _run_recoverable_database_operation is used when _run_sync is absent.
                store_runner = store._run_sync
                recoverable_calls: list[str] = []

                async def _spy_recoverable(op, *args, **kwargs):
                    recoverable_calls.append(getattr(op, "__name__", "op"))
                    return await store_runner(op, *args, **kwargs)

                with (
                    patch.object(store, "_run_sync", None, create=True),
                    patch.object(store, "_run_recoverable_database_operation", side_effect=_spy_recoverable),
                ):
                    res_inspect = await repairer.inspect()
                    self.assertEqual(1, res_inspect["orphan_total"])
                    res_claim = await repairer.claim(target, dry_run=False, create_backup=False)
                self.assertIn("_inspect_sync", recoverable_calls)
                self.assertIn("_plan_claim_sync", recoverable_calls)
                self.assertIn("_apply_claim_sync", recoverable_calls)
                self.assertEqual({}, store._vector_search_cache)
                self.assertEqual({}, store._vector_corpus_cache)
                self.assertIsNone(store._vector_cache_sync_sig)
                self.assertEqual(epoch_before + 1, store._vector_cache_epoch)

                # 2) When store exposes _run_sync, invalidate_vector_caches_sync, and Layer 2 hook,
                #    all three must be preferred and invoked.
                run_sync_calls: list[str] = []
                vec_inv_calls: list[int] = []
                core_notify_reasons: list[str] = []

                async def _fake_run_sync(op, *args, **kwargs):
                    run_sync_calls.append(getattr(op, "__name__", "op"))
                    return await asyncio.to_thread(op, *args, **kwargs)

                def _fake_invalidate_vec() -> int:
                    store._vector_cache_epoch = int(getattr(store, "_vector_cache_epoch", 0) or 0) + 1
                    vec_inv_calls.append(store._vector_cache_epoch)
                    return store._vector_cache_epoch

                def _fake_notify_core(*, reason: str = "") -> None:
                    core_notify_reasons.append(reason)

                store._run_sync = _fake_run_sync
                store.invalidate_vector_caches_sync = _fake_invalidate_vec
                store._notify_core_memory_mutation_sync = _fake_notify_core

                batches = await repairer.list_batches()
                self.assertEqual(1, len(batches))
                undone = await repairer.undo(res_claim["batch_id"])
                self.assertEqual(1, undone["reverted"])
                self.assertGreaterEqual(len(run_sync_calls), 2)
                self.assertEqual([epoch_before + 2], vec_inv_calls)
                self.assertEqual(["livingmemory_orphan_undo"], core_notify_reasons)
            finally:
                store.close()

    async def test_millisecond_timestamps_like_escape_mode_ro_and_worker_thread_reads(self) -> None:
        """[P1-4, P1-11, P2-4] Verify ms timestamps, LIKE escaping, mode=ro URI, and off-loop reads."""
        import stat
        import threading
        from astrbot_plugin_memory_companion.core.migration_livingmemory import open_external_sqlite

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = MemoryStore(root / "memory.db")
            store.initialize()
            try:
                migrator = LivingMemoryMigrator(store, root, root)

                # 1) 13-digit millisecond timestamps (int and str) must not raise OSError on Windows.
                self.assertEqual("2023-11-14T22:13:20+00:00", migrator._normalize_time(1700000000000))
                self.assertEqual("2023-11-14T22:13:20.123000+00:00", migrator._normalize_time("1700000000123"))
                self.assertEqual("2023-11-14T22:13:20+00:00", migrator._normalize_time(1700000000))
                self.assertEqual("", migrator._normalize_time(float("nan")))
                self.assertEqual("", migrator._normalize_time(float("inf")))
                self.assertEqual("", migrator._normalize_time(True))

                # 2) open_external_sqlite uses mode=ro URI: missing file raises without creating file.
                missing_db = root / "does_not_exist.db"
                with self.assertRaises(sqlite3.OperationalError):
                    with open_external_sqlite(missing_db):
                        pass
                self.assertFalse(missing_db.exists())

                # Read-only DB in a path with Chinese chars, '#', and spaces opens read-only cleanly.
                tricky_dir = root / "中文#dir with space"
                tricky_dir.mkdir(parents=True, exist_ok=True)
                ro_db = tricky_dir / "lm#1.db"
                _create_synthetic_livingmemory_db(ro_db)
                os.chmod(ro_db, stat.S_IREAD)
                try:
                    with open_external_sqlite(ro_db) as ext_conn:
                        cnt = ext_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
                        self.assertEqual(5, cnt)
                        with self.assertRaises(sqlite3.OperationalError):
                            ext_conn.execute("DELETE FROM documents")

                    # Verify import_data executes preview() and _read_rows() off the event loop thread.
                    loop_tid = threading.get_ident()
                    seen_tids: dict[str, int] = {}
                    orig_preview = migrator.preview
                    orig_read_rows = migrator._read_rows

                    def _spy_preview(*args, **kwargs):
                        seen_tids["preview"] = threading.get_ident()
                        return orig_preview(*args, **kwargs)

                    def _spy_read_rows(*args, **kwargs):
                        seen_tids["read_rows"] = threading.get_ident()
                        return orig_read_rows(*args, **kwargs)

                    with patch.object(migrator, "preview", side_effect=_spy_preview), patch.object(
                        migrator, "_read_rows", side_effect=_spy_read_rows
                    ):
                        res_imp = await migrator.import_data(configured_path=str(ro_db))
                    self.assertEqual(5, res_imp["imported"])
                    self.assertNotEqual(loop_tid, seen_tids["preview"])
                    self.assertNotEqual(loop_tid, seen_tids["read_rows"])
                finally:
                    os.chmod(ro_db, stat.S_IWRITE | stat.S_IREAD)

                # 3) _enrich_target_sync LIKE must escape '_' and '%' so 'tg_1' never matches 'tgX1'.
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_like_other",
                        memory_type="conversation_summary",
                        scope="private",
                        session_id="telegram:FriendMessage:tgX1",
                        platform="telegram",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        subject=EntityRef(kind="user", id="tgX1", role="user"),
                        object=EntityRef(kind="user", id="tgX1", role="user"),
                        content="tgX1 的私聊记忆。",
                        evidence="tgX1 的私聊记忆。",
                    )
                )
                repairer = LivingMemoryOrphanRepairer(store)
                with store._read_conn_sync() as conn:
                    enriched_miss = repairer._enrich_target_sync(
                        conn, BindingTarget(scope="private", user_id="tg_1")
                    )
                self.assertNotEqual("telegram:FriendMessage:tgX1", enriched_miss.session_id)

                await store.insert_memory(
                    MemoryRecord(
                        id="mem_like_exact",
                        memory_type="conversation_summary",
                        scope="private",
                        session_id="telegram:FriendMessage:tg_1",
                        platform="telegram",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        subject=EntityRef(kind="user", id="tg_1", role="user"),
                        object=EntityRef(kind="user", id="tg_1", role="user"),
                        content="tg_1 的真实私聊记忆。",
                        evidence="tg_1 的真实私聊记忆。",
                    )
                )
                with store._read_conn_sync() as conn:
                    enriched_hit = repairer._enrich_target_sync(
                        conn, BindingTarget(scope="private", user_id="tg_1")
                    )
                self.assertEqual("telegram:FriendMessage:tg_1", enriched_hit.session_id)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

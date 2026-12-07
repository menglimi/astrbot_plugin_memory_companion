"""Tests for the unified reversible memory mutation ledger (记忆时光机账本)."""

from __future__ import annotations

import ast
import importlib
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.importance import ImportanceEvaluator
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, utc_now
from astrbot_plugin_memory_companion.core.mutation_ledger import (
    DEFAULT_MUTATION_LEDGER_TTL_DAYS,
    MUTATION_LEDGER_TABLE,
    OP_KIND_DECAY_ARCHIVE,
    OP_KIND_DEDUP_MERGE,
    OP_KIND_ORPHAN_CLAIM,
    OP_KIND_RESUMMARIZE,
    SQL_IN_CHUNK_SIZE,
    list_mutation_batches_sync,
    prune_expired_mutation_batches_sync,
    record_mutation_batch_sync,
    rollback_mutation_batch_sync,
    snapshot_memory_rows_sync,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi

BROWSER_HEADERS = {"Origin": "http://127.0.0.1:6185"}


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class _FakeDecayProvider:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)

    async def text_chat(self, **_kwargs):
        text = self.responses.pop(0) if self.responses else ""
        return SimpleNamespace(completion_text=text)


def _make_memory(
    memory_id: str,
    *,
    content: str = "昨晚一起在公园散步聊天。",
    scope: str = "private",
    session_id: str = "qq:FriendMessage:u1",
    owner_bot_id: str = "bot-1",
    visibility: str = "private_pair",
    lifecycle: str = "stable_memory",
    importance: float = 0.55,
    metadata: dict | None = None,
    occurred_at: str = "2026-01-01T10:00:00+00:00",
    memory_type: str = "conversation_summary",
) -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id="u1", name="小木"),
        object=EntityRef(kind="bot", id=owner_bot_id or "self"),
        scope=scope,
        session_id=session_id,
        platform="qq",
        visibility=visibility,
        lifecycle=lifecycle,
        owner_bot_id=owner_bot_id,
        importance=importance,
        content=content,
        evidence=f"原文证据：{content}",
        occurred_at=occurred_at,
        metadata=dict(metadata or {}),
    )


class MutationLedgerCoreTests(unittest.IsolatedAsyncioTestCase):
    def _make_store(self) -> MemoryStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MemoryStore(Path(tmp.name) / "memory_companion.db")
        store.initialize()
        self.addCleanup(store.close)
        return store

    def _make_service(self) -> tuple[MemoryCompanionService, MemoryStore]:
        store = self._make_store()
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service.store = store
        service.summarizer = MemorySummarizer()
        service.importance = ImportanceEvaluator()
        service._injection_cache = {"k": "v"}
        service._retrieval_result_cache = {"r": "v"}
        service._query_vector_cache = {"q": "v"}
        service._person_card_cache = {"p": "v"}
        service.config = SimpleNamespace(
            int=lambda _k, d=0: d,
            bool=lambda _k, d=False: d,
        )
        service._provider_runtime_id = MethodType(lambda _s, _p: "fake-provider", service)
        service._record_token_usage = MethodType(lambda _s, **_kw: None, service)
        service._schedule_memory_embedding = MethodType(lambda _s, *_a, **_kw: None, service)
        service.invalidate_retrieval_cache = MethodType(
            lambda s: (s._retrieval_result_cache.clear(), s._query_vector_cache.clear()),
            service,
        )
        service._invalidate_person_card_cache = MethodType(
            lambda s: s._person_card_cache.clear(),
            service,
        )
        store.register_invalidation("injection", service._injection_cache.clear)
        store.register_invalidation("person_card", service._invalidate_person_card_cache)
        return service, store

    def test_schema_indexes_and_redline_hygiene(self) -> None:
        store = self._make_store()
        # Idempotent re-initialization
        store.initialize()
        with store._lock:
            table_row = store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (MUTATION_LEDGER_TABLE,),
            ).fetchone()
            self.assertIsNotNone(table_row)
            cols = {
                row["name"]
                for row in store._conn.execute(f"PRAGMA table_info({MUTATION_LEDGER_TABLE})").fetchall()
            }
            self.assertEqual(
                {
                    "batch_id",
                    "op_kind",
                    "actor",
                    "summary_text",
                    "affected_count",
                    "before_json",
                    "after_ids_json",
                    "metadata_json",
                    "created_at",
                    "expires_at",
                    "rolled_back_at",
                },
                cols,
            )
            indexes = {
                row["name"]
                for row in store._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?",
                    (MUTATION_LEDGER_TABLE,),
                ).fetchall()
            }
            self.assertIn("idx_memory_mutation_ledger_created_at", indexes)
            self.assertIn("idx_memory_mutation_ledger_expires_at", indexes)

        ledger_source = (ROOT / "core" / "mutation_ledger.py").read_text(encoding="utf-8")
        tree = ast.parse(ledger_source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                self.assertNotEqual("executescript", node.func.attr)
                self.assertNotEqual("to_thread", node.func.attr)
        self.assertLessEqual(SQL_IN_CHUNK_SIZE, 450)

    async def test_30_day_rolling_ttl_pruning_and_expiry_guard(self) -> None:
        store = self._make_store()
        now_dt = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        now_iso = now_dt.isoformat(timespec="seconds")
        old_created = (now_dt - timedelta(days=35)).isoformat(timespec="seconds")
        old_expires = (now_dt - timedelta(days=5)).isoformat(timespec="seconds")
        fresh_created = (now_dt - timedelta(days=2)).isoformat(timespec="seconds")

        await store.insert_memory(_make_memory("ttl-m1", content="三十五天前的旧记忆"))
        with store._lock:
            snap = snapshot_memory_rows_sync(store._conn, ["ttl-m1"])

        expired_entry = record_mutation_batch_sync(
            store,
            op_kind=OP_KIND_DECAY_ARCHIVE,
            actor="sleep_decay",
            before_rows=snap,
            after_ids=[],
            created_at=old_created,
            expires_at=old_expires,
            auto_prune=False,
        )
        fresh_entry = record_mutation_batch_sync(
            store,
            op_kind=OP_KIND_DECAY_ARCHIVE,
            actor="sleep_decay",
            before_rows=snap,
            after_ids=[],
            created_at=fresh_created,
            ttl_days=DEFAULT_MUTATION_LEDGER_TTL_DAYS,
            auto_prune=False,
        )

        # list_mutation_batches_sync hides expired entries by default
        visible = list_mutation_batches_sync(store, now=now_iso)
        self.assertEqual([fresh_entry["batch_id"]], [row["batch_id"] for row in visible])

        # Rolling back an expired batch fails cleanly
        with self.assertRaises(ValueError):
            rollback_mutation_batch_sync(store, expired_entry["batch_id"], now=now_iso)

        # Explicit prune removes expired record while preserving fresh record
        pruned = await store.prune_mutation_ledger(now=now_iso)
        self.assertEqual(1, pruned)
        remaining = list_mutation_batches_sync(store, include_expired=True, now=now_iso)
        self.assertEqual([fresh_entry["batch_id"]], [row["batch_id"] for row in remaining])

    async def test_decay_archive_end_to_end_and_idempotent_rollback(self) -> None:
        service, store = self._make_service()
        rec1 = _make_memory("dec-1", content="一月初在街角买到很好吃的烤红薯。", importance=0.4)
        rec2 = _make_memory("dec-2", content="一月中旬聊起想再去那家红薯摊。", importance=0.45)
        await store.insert_memory(rec1)
        await store.insert_memory(rec2)

        provider = _FakeDecayProvider(
            [
                json.dumps(
                    {
                        "summary": "一月期间两次聊起街角那家烤红薯摊，打算再去光顾。",
                        "sensitivity": "private",
                        "memory_tier": "normal",
                        "open_loops": [],
                    },
                    ensure_ascii=False,
                )
            ]
        )

        async def _attempts(_self, _ctx):
            return [{"provider": provider, "provider_id": "fake", "source": "test"}]

        service._summary_provider_attempts = MethodType(_attempts, service)

        decay_res = await service._summarize_decay_group(
            {
                "bucket": "qq|bot-1|default|private|u1|private_pair",
                "items": [
                    {"record": rec1, "score": 0.2},
                    {"record": rec2, "score": 0.25},
                ],
            }
        )
        summary_id = decay_res["summary_id"]
        batch_id = decay_res["ledger_batch_id"]
        self.assertTrue(summary_id)
        self.assertTrue(batch_id)
        self.assertEqual(2, decay_res["archived"])

        # Sources are archived, summary is active
        after_decay = await store.get_memories_by_ids(["dec-1", "dec-2", summary_id])
        self.assertEqual("archived", after_decay["dec-1"].lifecycle)
        self.assertEqual("archived", after_decay["dec-2"].lifecycle)
        self.assertEqual("", after_decay["dec-1"].supersedes_id)
        self.assertEqual(summary_id, after_decay["dec-1"].metadata["superseded_by"])
        self.assertEqual("dec-1", after_decay[summary_id].supersedes_id)
        self.assertEqual("stable_memory", after_decay[summary_id].lifecycle)

        # Ledger timeline lists human-friendly Chinese summary
        timeline = await service.list_mutation_ledger()
        self.assertEqual(1, timeline["total"])
        entry = timeline["items"][0]
        self.assertEqual(batch_id, entry["batch_id"])
        self.assertEqual(OP_KIND_DECAY_ARCHIVE, entry["op_kind"])
        self.assertIn("整理并归档了 2 条旧琐事，凝练成 1 条回忆", entry["summary_text"])
        self.assertTrue(entry["can_rollback"])

        # Seed a spy cache & embedding for the summary to confirm invalidation/cleanup
        cache_hits: list[str] = []
        store.register_invalidation("spy_cache", lambda: cache_hits.append("cleared"))
        service._injection_cache["k"] = "stale"
        with store._lock:
            store._embedding_candidate_cache[("k",)] = ([], 0)
            store._conn.execute(
                """
                INSERT OR REPLACE INTO memory_embeddings
                (memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at)
                VALUES (?, 'fake', 'h1', 2, '[1.0,0.0]', ?, ?)
                """,
                (summary_id, utc_now(), utc_now()),
            )
            store._conn.commit()

        # First rollback restores original memories and safely archives condensed summary
        rb1 = await service.rollback_mutation_batch(batch_id, actor="panel_admin")
        self.assertTrue(rb1["ok"])
        self.assertEqual("rolled_back", rb1["status"])
        self.assertFalse(rb1["already_rolled_back"])
        self.assertEqual(2, rb1["restored_count"])
        self.assertEqual(1, rb1["archived_after_count"])
        self.assertEqual([summary_id], rb1["archived_after_ids"])
        self.assertIn("spy_cache", rb1["caches_invalidated"])
        self.assertEqual(["cleared"], cache_hits)
        self.assertEqual({}, service._injection_cache)
        self.assertEqual({}, store._embedding_candidate_cache)

        restored = await store.get_memories_by_ids(["dec-1", "dec-2", summary_id])
        self.assertEqual("stable_memory", restored["dec-1"].lifecycle)
        self.assertEqual("active", restored["dec-1"].validity_status)
        self.assertEqual("", restored["dec-1"].supersedes_id)
        self.assertNotIn("decay_archived", restored["dec-1"].metadata)
        self.assertEqual("stable_memory", restored["dec-2"].lifecycle)
        self.assertEqual("archived", restored[summary_id].lifecycle)
        self.assertEqual("archived", restored[summary_id].validity_status)
        self.assertIn("mutation_ledger_rollback", restored[summary_id].metadata)

        # Summary embedding was deleted and FTS has sources restored without summary
        with store._lock:
            emb_row = store._conn.execute(
                "SELECT 1 FROM memory_embeddings WHERE memory_id=?",
                (summary_id,),
            ).fetchone()
            self.assertIsNone(emb_row)
            if store._fts_enabled:
                fts_rows = store._conn.execute(
                    "SELECT m.id FROM memory_fts f JOIN memories m ON m.rowid = f.rowid"
                ).fetchall()
                fts_ids = {r["id"] for r in fts_rows}
                self.assertIn("dec-1", fts_ids)
                self.assertIn("dec-2", fts_ids)
                self.assertNotIn(summary_id, fts_ids)

        # Second rollback is strictly idempotent
        rb2 = await service.rollback_mutation_batch(batch_id, actor="panel_admin")
        self.assertTrue(rb2["ok"])
        self.assertEqual("already_rolled_back", rb2["status"])
        self.assertTrue(rb2["already_rolled_back"])
        self.assertEqual(rb1["rolled_back_at"], rb2["rolled_back_at"])
        self.assertEqual(0, rb2["restored_count"])

    async def test_orphan_claim_primitive_handles_over_450_ids_and_rolls_back(self) -> None:
        store = self._make_store()
        total = 465  # > 450 to exercise SQL IN chunking end-to-end
        updates: list[dict[str, object]] = []
        with store._lock, store._transaction_sync():
            for idx in range(total):
                mid = f"orphan-{idx:04d}"
                rec = _make_memory(
                    mid,
                    content=f"旧版本孤儿记忆编号 {idx}",
                    owner_bot_id="",
                    session_id="",
                    scope="unknown",
                    visibility="public",
                )
                store._insert_memory_sync(rec, _commit=False)
                updates.append(
                    {
                        "id": mid,
                        "owner_bot_id": "bot-main",
                        "session_id": "qq:FriendMessage:u1",
                        "scope": "private",
                        "visibility": "private_pair",
                        "metadata": {"orphan_claimed": True},
                    }
                )

        claim_res = await store.apply_orphan_claim_batch(
            updates,
            actor="livingmemory_repair",
            metadata={"source": "test"},
        )
        self.assertEqual(total, claim_res["claimed"])
        batch_id = claim_res["batch_id"]
        self.assertTrue(batch_id)

        sample_after = (await store.get_memories_by_ids(["orphan-0000", "orphan-0464"]))
        self.assertEqual("bot-main", sample_after["orphan-0000"].owner_bot_id)
        self.assertTrue(sample_after["orphan-0464"].metadata.get("orphan_claimed"))

        rb = await store.rollback_mutation_batch(batch_id)
        self.assertEqual("rolled_back", rb["status"])
        self.assertEqual(total, rb["restored_count"])
        self.assertEqual(0, rb["archived_after_count"])

        sample_restored = await store.get_memories_by_ids(["orphan-0000", "orphan-0464"])
        self.assertEqual("", sample_restored["orphan-0000"].owner_bot_id)
        self.assertEqual("", sample_restored["orphan-0000"].session_id)
        self.assertEqual("unknown", sample_restored["orphan-0000"].scope)
        self.assertNotIn("orphan_claimed", sample_restored["orphan-0464"].metadata)

        rb_again = await store.rollback_mutation_batch(batch_id)
        self.assertEqual("already_rolled_back", rb_again["status"])
        self.assertTrue(rb_again["already_rolled_back"])

    async def test_dedup_merge_maintenance_and_inline_rollback(self) -> None:
        store = self._make_store()
        # 1) Maintenance repair dedup merge
        m1 = _make_memory("dup-keep", content="她非常喜欢在雨天喝热可可。", importance=0.75)
        m2 = _make_memory("dup-drop", content="她非常喜欢在雨天喝热可可。", importance=0.6)
        await store.insert_memory(m1)
        # Insert second row directly with identical fingerprint to simulate legacy duplicates
        m2.ensure_defaults()
        with store._lock, store._transaction_sync():
            data = m2.to_db()
            data["content_fingerprint"] = (
                store._conn.execute("SELECT content_fingerprint FROM memories WHERE id='dup-keep'").fetchone()[0]
            )
            cols = ", ".join(data.keys())
            marks = ", ".join(f":{k}" for k in data.keys())
            store._conn.execute(f"INSERT INTO memories ({cols}) VALUES ({marks})", data)

        repair_res = await store.maintenance_repair()
        self.assertEqual(1, repair_res["duplicates_archived"])
        batch_id = repair_res["dedup_ledger_batch_id"]
        self.assertTrue(batch_id)

        merged_state = await store.get_memories_by_ids(["dup-keep", "dup-drop"])
        self.assertEqual("archived", merged_state["dup-drop"].lifecycle)
        self.assertEqual(2, merged_state["dup-keep"].merged_count)

        rb = await store.rollback_mutation_batch(batch_id)
        self.assertEqual("rolled_back", rb["status"])
        self.assertEqual(2, rb["restored_count"])
        restored = await store.get_memories_by_ids(["dup-keep", "dup-drop"])
        self.assertEqual("stable_memory", restored["dup-drop"].lifecycle)
        self.assertEqual("active", restored["dup-drop"].validity_status)
        self.assertEqual("", restored["dup-drop"].supersedes_id)
        self.assertEqual(1, restored["dup-keep"].merged_count)
        self.assertAlmostEqual(0.75, restored["dup-keep"].importance, places=3)

        # 2) Inline insert dedup merge
        inline_dup = _make_memory("dup-inline-new", content="她非常喜欢在雨天喝热可可。", importance=0.88)
        kept_id = await store.insert_memory(inline_dup)
        self.assertIn(kept_id, {"dup-keep", "dup-drop"})
        ledger_items = await store.list_mutation_ledger(op_kind=OP_KIND_DEDUP_MERGE)
        inline_batch = next(item for item in ledger_items if item["actor"] == "auto_dedup")
        rb_inline = await store.rollback_mutation_batch(inline_batch["batch_id"])
        self.assertEqual("rolled_back", rb_inline["status"])
        restored_kept = (await store.get_memories_by_ids([kept_id]))[kept_id]
        self.assertEqual(1, restored_kept.merged_count)

    async def test_resummarize_records_ledger_and_rolls_back_byte_exact(self) -> None:
        store = self._make_store()
        rec = _make_memory(
            "rsum-1",
            content="旧版摘要：昨天聊到周末计划。",
            metadata={"topics": ["周末"], "canonical_summary": "旧版摘要"},
        )
        await store.insert_memory(rec)
        applied = await store.apply_memory_resummarize(
            "rsum-1",
            content="新版精准摘要：约定周六下午一起去看海边画展。",
            evidence="原文：周六下午去看海边画展",
            metadata_updates={"canonical_summary": "约定周六下午看海边画展", "topics": ["画展"]},
            topics=["画展"],
            provider_id="strong-llm",
            provider_source="summary",
            source_event_ids=["tl_1", "tl_2"],
        )
        batch_id = applied["ledger_batch_id"]
        self.assertTrue(batch_id)

        updated = (await store.get_memories_by_ids(["rsum-1"]))["rsum-1"]
        self.assertIn("海边画展", updated.content)
        self.assertEqual(1, updated.metadata.get("resummarize_count"))

        ledger_items = await store.list_mutation_ledger(op_kind=OP_KIND_RESUMMARIZE)
        self.assertEqual(batch_id, ledger_items[0]["batch_id"])
        self.assertIn("重新总结", ledger_items[0]["summary_text"])

        rb = await store.rollback_mutation_batch(batch_id)
        self.assertEqual("rolled_back", rb["status"])
        restored = (await store.get_memories_by_ids(["rsum-1"]))["rsum-1"]
        self.assertEqual("旧版摘要：昨天聊到周末计划。", restored.content)
        self.assertEqual("旧版摘要", restored.metadata.get("canonical_summary"))
        self.assertNotIn("resummarize_history", restored.metadata)
        self.assertNotIn("resummarize_count", restored.metadata)


class MutationLedgerPageApiSecurityTests(unittest.IsolatedAsyncioTestCase):
    def _make_stack(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MemoryStore(Path(tmp.name) / "memory_companion.db")
        store.initialize()
        self.addCleanup(store.close)
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service.store = store
        service.data_dir = tmp.name
        service._injection_cache = {}
        context = SimpleNamespace(get_config=lambda: {"dashboard": {"username": "admin"}})
        plugin = SimpleNamespace(service=service, context=context)
        api = PluginPageApi(plugin)
        return api, service, store

    async def _invoke(
        self,
        api: PluginPageApi,
        route: str,
        *,
        method: str = "GET",
        args: dict | None = None,
        payload: dict | None = None,
        headers: dict | None = None,
        username: str | None = "admin",
    ):
        specs = {path: handler for path, handler, _m, _d in api._route_specs()}
        handler = specs[route]
        guarded = api._wrap_route(route, handler)
        fake_request = SimpleNamespace(
            args=args or {},
            method=method,
            headers=headers if headers is not None else {},
            get_json=AsyncMock(return_value=payload if payload is not None else {}),
        )
        bound_web_req = SimpleNamespace(username=username) if username is not None else None
        with (
            patch.object(page_api_module, "request", fake_request),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
            patch.object(page_api_module, "astrbot_web_request", bound_web_req),
        ):
            return await guarded()

    def test_route_policy_registration(self) -> None:
        self.assertIn("/maintenance/mutation-ledger", page_api_module.UI_READ_ENDPOINTS)
        self.assertNotIn("/maintenance/mutation-ledger/rollback", page_api_module.UI_READ_ENDPOINTS)
        self.assertIn("/maintenance/mutation-ledger/rollback", page_api_module.UI_DANGEROUS_ENDPOINTS)
        self.assertIn("/maintenance/mutation-ledger/rollback", page_api_module.UI_DANGEROUS_REASONS)

    async def test_get_ledger_and_post_rollback_enforce_csrf_admin_and_confirm(self) -> None:
        api, _service, store = self._make_stack()
        await store.insert_memory(_make_memory("api-m1", content="接口测试原记忆"))
        commit = await store.commit_decay_compression(
            ["api-m1"],
            summary_record=_make_memory("api-sum-1", content="接口测试压缩回忆", memory_type="memory_decay_summary"),
            reason="sleep_decay_consolidated",
        )
        batch_id = commit["ledger_batch_id"]
        self.assertTrue(batch_id)

        # 1) GET rejects non-admin & unbound caller
        res_guest = await self._invoke(api, "/maintenance/mutation-ledger", method="GET", username="guest")
        self.assertEqual(403, res_guest.status_code)
        self.assertEqual("admin_required", res_guest.payload["error"])

        res_unbound = await self._invoke(api, "/maintenance/mutation-ledger", method="GET", username=None)
        self.assertEqual(403, res_unbound.status_code)
        self.assertEqual("admin_required", res_unbound.payload["error"])

        # 2) GET succeeds for bound dashboard admin
        res_list = await self._invoke(api, "/maintenance/mutation-ledger", method="GET", username="admin")
        self.assertEqual(200, res_list.status_code)
        self.assertTrue(res_list.payload["success"])
        items = res_list.payload["data"]["items"]
        self.assertEqual(1, len(items))
        self.assertEqual(batch_id, items[0]["batch_id"])
        self.assertTrue(items[0]["can_rollback"])
        self.assertIn("整理并归档了 1 条旧琐事，凝练成 1 条回忆", items[0]["summary_text"])

        # 3) POST rollback in browser context without CSRF -> 403 csrf_required
        res_no_csrf = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={"batch_id": batch_id},
            headers=BROWSER_HEADERS,
            username="admin",
        )
        self.assertEqual(403, res_no_csrf.status_code)
        self.assertEqual("csrf_required", res_no_csrf.payload["error"])

        # Acquire real CSRF token
        csrf_res = await self._invoke(api, "/ui/csrf", method="GET", headers=BROWSER_HEADERS, username="admin")
        csrf_token = csrf_res.payload["token"]
        self.assertTrue(csrf_token)

        # 4) POST rollback with CSRF as non-admin -> 403 admin_required
        res_non_admin = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={"batch_id": batch_id, "csrf_token": csrf_token},
            headers=BROWSER_HEADERS,
            username="guest",
        )
        self.assertEqual(403, res_non_admin.status_code)
        self.assertEqual("admin_required", res_non_admin.payload["error"])

        # 5) POST rollback with CSRF + admin but missing confirm -> 400 confirm_required
        res_no_confirm = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={"batch_id": batch_id, "csrf_token": csrf_token},
            headers=BROWSER_HEADERS,
            username="admin",
        )
        self.assertEqual(400, res_no_confirm.status_code)
        self.assertEqual("confirm_required", res_no_confirm.payload["error"])

        # 6) Acquire one-time confirmation nonce and execute real rollback -> 200
        nonce_res = await self._invoke(
            api,
            "/ui/confirm-nonce",
            method="POST",
            payload={
                "route": "/maintenance/mutation-ledger/rollback",
                "payload": {"batch_id": batch_id},
                "csrf_token": csrf_token,
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        confirm_nonce = nonce_res.payload["confirm"]
        self.assertTrue(confirm_nonce.startswith("CONFIRM:/maintenance/mutation-ledger/rollback:"))

        res_ok = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={
                "batch_id": batch_id,
                "csrf_token": csrf_token,
                "confirm": confirm_nonce,
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        self.assertEqual(200, res_ok.status_code)
        self.assertTrue(res_ok.payload["success"])
        self.assertEqual("rolled_back", res_ok.payload["data"]["status"])
        self.assertEqual(1, res_ok.payload["data"]["restored_count"])

        # Replaying the same nonce is rejected (400 confirm_required)
        res_replay = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={
                "batch_id": batch_id,
                "csrf_token": csrf_token,
                "confirm": confirm_nonce,
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        self.assertEqual(400, res_replay.status_code)
        self.assertEqual("confirm_required", res_replay.payload["error"])

        # Fresh nonce on already rolled back batch returns idempotent already_rolled_back
        nonce_res_2 = await self._invoke(
            api,
            "/ui/confirm-nonce",
            method="POST",
            payload={
                "route": "/maintenance/mutation-ledger/rollback",
                "payload": {"batch_id": batch_id},
                "csrf_token": csrf_token,
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        res_second = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={
                "batch_id": batch_id,
                "csrf_token": csrf_token,
                "confirm": nonce_res_2.payload["confirm"],
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        self.assertEqual(200, res_second.status_code)
        self.assertEqual("already_rolled_back", res_second.payload["data"]["status"])
        self.assertTrue(res_second.payload["data"]["already_rolled_back"])

        # Nonexistent batch -> 404
        nonce_res_404 = await self._invoke(
            api,
            "/ui/confirm-nonce",
            method="POST",
            payload={
                "route": "/maintenance/mutation-ledger/rollback",
                "payload": {"batch_id": "ml_missing"},
                "csrf_token": csrf_token,
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        res_404 = await self._invoke(
            api,
            "/maintenance/mutation-ledger/rollback",
            method="POST",
            payload={
                "batch_id": "ml_missing",
                "csrf_token": csrf_token,
                "confirm": nonce_res_404.payload["confirm"],
            },
            headers=BROWSER_HEADERS,
            username="admin",
        )
        self.assertEqual(404, res_404.status_code)


if __name__ == "__main__":
    unittest.main()

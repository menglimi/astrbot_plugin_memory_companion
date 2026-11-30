# -*- coding: utf-8 -*-
"""Clean-room tests for structured embedding fingerprints and shadow index rebuild."""
from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
import sys
import tempfile
import time
import types
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

if "quart" not in sys.modules:
    quart_stub = types.ModuleType("quart")
    quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    quart_stub.request = SimpleNamespace(args={}, method="GET")
    quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = quart_stub

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.shadow_embedding import (
    ACTIVE_FINGERPRINT_METADATA_KEY,
    MAX_CUTOVER_FAILURE_RATE,
    build_embedding_fingerprint,
    compare_embedding_fingerprints,
    extract_provider_dimension,
    extract_provider_model_name,
    get_active_embedding_fingerprint_sync,
    set_active_embedding_fingerprint_sync,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeEmbeddingProvider:
    """Deterministic embedding provider stub with configurable model, dim, failures, and gating."""

    def __init__(
        self,
        *,
        provider_id: str,
        model_name: str,
        vector: list[float],
        declare_dim: bool = True,
        fail_pred=None,
        on_embed=None,
    ) -> None:
        self.provider_id = provider_id
        self.model_name = model_name
        self._vector = list(vector)
        self._declare_dim = declare_dim
        self._fail_pred = fail_pred
        self._on_embed = on_embed
        self.calls: list[str] = []
        self.provider_config = {
            "id": provider_id,
            "model": model_name,
        }
        if declare_dim:
            self.provider_config["embedding_dimensions"] = len(vector)

    def meta(self) -> dict[str, object]:
        data: dict[str, object] = {"id": self.provider_id, "model": self.model_name}
        if self._declare_dim:
            data["dim"] = len(self._vector)
        return data

    async def get_embedding(self, text: str) -> list[float]:
        self.calls.append(text)
        if callable(self._on_embed):
            maybe = self._on_embed(text, len(self.calls))
            if asyncio.iscoroutine(maybe):
                await maybe
        if callable(self._fail_pred) and self._fail_pred(text, len(self.calls)):
            raise RuntimeError("simulated_embedding_provider_failure")
        return list(self._vector)


class _FakeContext:
    def __init__(self, provider: _FakeEmbeddingProvider | None = None) -> None:
        self.provider = provider
        self._config = {"dashboard": {"username": "admin"}}

    def get_config(self) -> dict[str, object]:
        return self._config

    def get_embedding_provider_by_id(self, provider_id: str):
        if self.provider is not None and self.provider.provider_id == provider_id:
            return self.provider
        return None

    def get_all_embedding_providers(self):
        return [self.provider] if self.provider is not None else []


def _make_memory(memory_id: str, content: str, *, lifecycle: str = "stable_memory") -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        memory_type="stable_fact",
        subject=EntityRef(kind="user", id="u1", name="用户A"),
        object=EntityRef(kind="bot", id="bot1", name="伙伴"),
        platform="qq",
        scope="private",
        session_id="private:u1",
        visibility="private_pair",
        lifecycle=lifecycle,
        owner_bot_id="bot1",
        content=content,
        importance=0.8,
        confidence=0.9,
        review_status="approved",
    )


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class ShadowEmbeddingRebuildTests(unittest.IsolatedAsyncioTestCase):
    def _build_runtime(
        self,
        tmpdir: str,
        provider: _FakeEmbeddingProvider | None,
        *,
        configured_provider_id: str = "",
    ) -> tuple[MemoryStore, MemoryCompanionService, _FakeContext]:
        cfg = {
            "retrieval": {
                "mode": "auto",
                "embedding_provider_id": configured_provider_id,
                "embedding_index_pending": False,
            },
        }
        ctx = _FakeContext(provider)
        service = MemoryCompanionService(
            context=ctx,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(tmpdir),
        )
        return service.store, service, ctx

    async def test_same_dimension_model_switch_flags_mismatch_without_corrupting_live_vectors(self) -> None:
        # Pure helper check for two distinct 4096D models
        fp_a = build_embedding_fingerprint("emb-shared", "bge-m3-4096", 4096)
        fp_b = build_embedding_fingerprint("emb-shared", "qwen3-embed-4096", 4096)
        cmp_same_dim = compare_embedding_fingerprints(fp_a, fp_b)
        self.assertTrue(cmp_same_dim["mismatch"])
        self.assertEqual("model_changed_same_dim", cmp_same_dim["reason"])

        with tempfile.TemporaryDirectory() as tmpdir:
            vec_a = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            vec_b = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            prov_a = _FakeEmbeddingProvider(
                provider_id="emb-shared",
                model_name="model-alpha-4096",
                vector=vec_a,
            )
            store, service, ctx = self._build_runtime(tmpdir, prov_a, configured_provider_id="emb-shared")
            try:
                self.assertEqual("model-alpha-4096", extract_provider_model_name(prov_a))
                self.assertEqual(8, extract_provider_dimension(prov_a))

                rec1 = _make_memory("m01", "喜欢在雨天喝热拿铁")
                rec2 = _make_memory("m02", "周末喜欢去书店看建筑画册")
                await store.insert_memory(rec1)
                await store.insert_memory(rec2)

                self.assertTrue(await service._embed_memory_record(prov_a, "emb-shared", rec1))
                self.assertTrue(await service._embed_memory_record(prov_a, "emb-shared", rec2))

                stored_fp = get_active_embedding_fingerprint_sync(store)
                self.assertIsNotNone(stored_fp)
                assert stored_fp is not None
                self.assertEqual("emb-shared", stored_fp.provider_id)
                self.assertEqual("model-alpha-4096", stored_fp.model_name)
                self.assertEqual(8, stored_fp.dim)
                self.assertEqual("emb-shared::model-alpha-4096::8", stored_fp.normalized_key)

                status_ok = await service.shadow_embedding_status()
                self.assertFalse(status_ok["model_fingerprint_mismatch"])
                self.assertEqual("matched", status_ok["mismatch_reason"])

                # Switch provider to a SAME-DIMENSION different model under the same provider_id
                prov_b = _FakeEmbeddingProvider(
                    provider_id="emb-shared",
                    model_name="model-beta-4096",
                    vector=vec_b,
                )
                ctx.provider = prov_b

                status_mismatch = await service.shadow_embedding_status()
                self.assertTrue(status_mismatch["model_fingerprint_mismatch"])
                self.assertEqual("model_changed_same_dim", status_mismatch["mismatch_reason"])
                self.assertEqual("model-alpha-4096", status_mismatch["active_fingerprint"]["model_name"])
                self.assertEqual("model-beta-4096", status_mismatch["live_fingerprint"]["model_name"])

                # Live write with mismatched model must NOT corrupt live memory_embeddings
                rec3 = _make_memory("m03", "新写的一条记忆不应污染旧向量空间")
                await store.insert_memory(rec3)
                wrote = await service._embed_memory_record(prov_b, "emb-shared", rec3)
                self.assertFalse(wrote)

                rows = store._conn.execute(
                    "SELECT memory_id FROM memory_embeddings ORDER BY memory_id"
                ).fetchall()
                self.assertEqual(["m01", "m02"], [r["memory_id"] for r in rows])
                still_fp = get_active_embedding_fingerprint_sync(store)
                self.assertEqual("model-alpha-4096", still_fp.model_name if still_fp else "")
            finally:
                service.close()

    async def test_live_recall_and_dirty_replay_during_shadow_rebuild_then_atomic_cutover(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_a = [1.0, 0.0, 0.0, 0.0]
            vec_b = [0.0, 1.0, 0.0, 0.0]
            prov_a = _FakeEmbeddingProvider(
                provider_id="prov-a",
                model_name="embed-v1",
                vector=vec_a,
            )
            store, service, ctx = self._build_runtime(tmpdir, prov_a)
            try:
                for idx in range(1, 7):
                    rec = _make_memory(f"m0{idx}", f"旧记忆内容第{idx}条")
                    await store.insert_memory(rec)
                    self.assertTrue(await service._embed_memory_record(prov_a, "prov-a", rec))

                invalidations: list[str] = []
                store.register_invalidation("test_probe", lambda: invalidations.append("fired"))
                rev_before = store._conn.execute(
                    "SELECT revision FROM vector_corpus_revision WHERE singleton = 1"
                ).fetchone()["revision"]

                # Prepare gated Model B provider that pauses after embedding 2 rows (m01, m02)
                batch1_done = asyncio.Event()
                release_batch2 = asyncio.Event()

                async def on_embed(_text: str, call_num: int) -> None:
                    if call_num == 2:
                        batch1_done.set()
                    if call_num == 3:
                        await release_batch2.wait()

                prov_b = _FakeEmbeddingProvider(
                    provider_id="prov-b",
                    model_name="embed-v2",
                    vector=vec_b,
                    on_embed=on_embed,
                )
                ctx.provider = prov_b

                start_res = await service.control_shadow_embedding(
                    "start",
                    batch_size=2,
                    batch_delay_ms=0,
                    wait_for_completion=False,
                )
                self.assertTrue(start_res["ok"])
                await asyncio.wait_for(batch1_done.wait(), timeout=5.0)
                # Give batch 1 a tick to persist its shadow rows
                await asyncio.sleep(0.05)

                # 1) Live vector recall MUST still work against active prov-a vectors mid-build!
                recalled, _scores, _diag = await store.search_memory_embeddings(
                    provider_id="prov-a",
                    query=vec_a,
                    expected_revision=await store.memory_revision(),
                    authorization_key="test:live",
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=0.5,
                    batch_size=20,
                    max_text_chars=1200,
                    selection_time=time.time(),
                )
                self.assertGreaterEqual(len(recalled), 4)

                # 2) Live writes while shadow rebuild is running:
                #    - Update m01 (already behind cursor!)
                #    - Insert m00_new (ID < cursor!)
                #    - Delete m02 (already written into shadow!)
                await store.update_memory_payload("m01", content="更新后的 m01 记忆内容")
                await store.insert_memory(_make_memory("m00_new", "构建期间新写入的 m00_new"))
                await store.delete_memory("m02")

                dirty_rows = store._conn.execute(
                    "SELECT memory_id, op FROM shadow_rebuild_dirty ORDER BY memory_id"
                ).fetchall()
                dirty_map = {r["memory_id"]: r["op"] for r in dirty_rows}
                self.assertEqual("upsert", dirty_map.get("m00_new"))
                self.assertEqual("upsert", dirty_map.get("m01"))
                self.assertEqual("delete", dirty_map.get("m02"))

                # Release worker to finish main pass + dirty replay + atomic cutover
                release_batch2.set()
                task = service.shadow_embedding_rebuilder._task
                self.assertIsNotNone(task)
                await asyncio.wait_for(task, timeout=10.0)

                final_status = await service.shadow_embedding_status()
                self.assertEqual("completed", final_status["status"])
                self.assertFalse(final_status["model_fingerprint_mismatch"])
                self.assertEqual("prov-b", final_status["active_fingerprint"]["provider_id"])
                self.assertEqual("embed-v2", final_status["active_fingerprint"]["model_name"])
                self.assertEqual(4, final_status["active_fingerprint"]["dim"])
                self.assertGreaterEqual(final_status["dirty_replayed_count"], 3)
                self.assertEqual(0, final_status["shadow_vector_count"])
                self.assertEqual(0, final_status["dirty_pending_count"])

                # Active memory_embeddings must reflect prov-b, updated m01, new m00_new, and NO deleted m02!
                active_rows = store._conn.execute(
                    "SELECT memory_id, provider_id, text_hash FROM memory_embeddings ORDER BY memory_id"
                ).fetchall()
                active_ids = [r["memory_id"] for r in active_rows]
                self.assertEqual(["m00_new", "m01", "m03", "m04", "m05", "m06"], active_ids)
                self.assertTrue(all(r["provider_id"] == "prov-b" for r in active_rows))

                m01_rec = await store.get_memory("m01")
                assert m01_rec is not None
                m01_row = [r for r in active_rows if r["memory_id"] == "m01"][0]
                self.assertEqual(service._memory_embedding_text_hash(m01_rec), m01_row["text_hash"])

                rev_after = store._conn.execute(
                    "SELECT revision FROM vector_corpus_revision WHERE singleton = 1"
                ).fetchone()["revision"]
                self.assertGreater(rev_after, rev_before)
                self.assertIn("fired", invalidations)

                # Live recall on prov-b works immediately after cutover
                recalled_b, _scores_b, _diag_b = await store.search_memory_embeddings(
                    provider_id="prov-b",
                    query=vec_b,
                    expected_revision=await store.memory_revision(),
                    authorization_key="test:post-cutover",
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=10,
                    threshold=0.5,
                    batch_size=20,
                    max_text_chars=1200,
                    selection_time=time.time(),
                )
                recalled_b_ids = {m.id for m in recalled_b}
                self.assertIn("m00_new", recalled_b_ids)
                self.assertIn("m01", recalled_b_ids)
                self.assertNotIn("m02", recalled_b_ids)
            finally:
                service.close()

    async def test_checkpoint_resume_across_simulated_restart_skips_completed_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_b = [0.0, 0.0, 1.0, 0.0]
            first_batch_persisted = asyncio.Event()
            block_second_batch = asyncio.Event()

            async def on_embed_part1(_text: str, call_num: int) -> None:
                if call_num == 3:
                    first_batch_persisted.set()
                    await block_second_batch.wait()

            prov_b1 = _FakeEmbeddingProvider(
                provider_id="prov-resume",
                model_name="embed-resume-v2",
                vector=vec_b,
                on_embed=on_embed_part1,
            )
            store1, service1, _ctx1 = self._build_runtime(tmpdir, prov_b1)
            try:
                for idx in range(1, 7):
                    await store1.insert_memory(_make_memory(f"m0{idx}", f"断点续建记忆第{idx}条"))

                await service1.control_shadow_embedding("start", batch_size=2, batch_delay_ms=0)
                await asyncio.wait_for(first_batch_persisted.wait(), timeout=5.0)
                # Simulate process shutdown mid-build (batch 1 checkpointed on disk, batch 2 interrupted)
                service1.close()
            finally:
                service1.close()

            # Process 2 boots cleanly against the exact same SQLite database
            prov_b2 = _FakeEmbeddingProvider(
                provider_id="prov-resume",
                model_name="embed-resume-v2",
                vector=vec_b,
            )
            store2, service2, _ctx2 = self._build_runtime(tmpdir, prov_b2)
            try:
                st_before = await service2.shadow_embedding_status()
                self.assertTrue(st_before["can_resume"])
                self.assertEqual("interrupted", st_before["status"])
                self.assertEqual("m02", st_before["cursor_memory_id"])
                self.assertEqual(2, st_before["shadow_vector_count"])

                resumed = await service2.control_shadow_embedding(
                    "resume",
                    batch_size=2,
                    batch_delay_ms=0,
                    wait_for_completion=True,
                )
                self.assertTrue(resumed["ok"])
                self.assertEqual("completed", resumed["status"])
                # m01 & m02 were already checkpointed; Process 2 must only embed m03..m06 (4 calls)!
                self.assertEqual(4, len(prov_b2.calls))
                self.assertFalse(any("第1条" in c or "第2条" in c for c in prov_b2.calls))

                active_count = store2._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memory_embeddings WHERE provider_id = 'prov-resume'"
                ).fetchone()["cnt"]
                self.assertEqual(6, active_count)
            finally:
                service2.close()

    async def test_cutover_guard_aborts_above_2_percent_and_allows_at_or_below_2_percent(self) -> None:
        self.assertEqual(0.02, MAX_CUTOVER_FAILURE_RATE)
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_a = [1.0, 0.0, 0.0, 0.0]
            vec_b = [0.0, 1.0, 0.0, 0.0]
            prov_a = _FakeEmbeddingProvider(
                provider_id="prov-a",
                model_name="stable-v1",
                vector=vec_a,
            )
            store, service, ctx = self._build_runtime(tmpdir, prov_a)
            try:
                for idx in range(1, 51):
                    rec = _make_memory(f"m{idx:03d}", f"门槛测试记忆 {idx:03d}")
                    await store.insert_memory(rec)
                    self.assertTrue(await service._embed_memory_record(prov_a, "prov-a", rec))

                # 2 failures out of 50 => 4% > 2% => MUST ABORT and keep all 50 prov-a vectors intact!
                prov_b_fail4pct = _FakeEmbeddingProvider(
                    provider_id="prov-b",
                    model_name="target-v2",
                    vector=vec_b,
                    fail_pred=lambda text, _n: (" 010" in text or " 020" in text),
                )
                ctx.provider = prov_b_fail4pct
                aborted = await service.control_shadow_embedding(
                    "start",
                    batch_size=10,
                    batch_delay_ms=0,
                    wait_for_completion=True,
                )
                self.assertEqual("aborted", aborted["status"])
                self.assertTrue(aborted["abort_reason"].startswith("failure_rate_exceeded:"))
                self.assertAlmostEqual(0.04, aborted["failure_rate"], places=4)

                # Verify live memory_embeddings and active fingerprint are 100% UNTOUCHED
                active_rows = store._conn.execute(
                    "SELECT provider_id FROM memory_embeddings"
                ).fetchall()
                self.assertEqual(50, len(active_rows))
                self.assertTrue(all(r["provider_id"] == "prov-a" for r in active_rows))
                fp_after_abort = get_active_embedding_fingerprint_sync(store)
                self.assertIsNotNone(fp_after_abort)
                assert fp_after_abort is not None
                self.assertEqual("prov-a", fp_after_abort.provider_id)
                self.assertEqual("stable-v1", fp_after_abort.model_name)

                # 1 failure out of 50 => exactly 2.0% <= 2% => MUST CUTOVER atomically!
                prov_b_fail2pct = _FakeEmbeddingProvider(
                    provider_id="prov-b",
                    model_name="target-v2",
                    vector=vec_b,
                    fail_pred=lambda text, _n: (" 010" in text),
                )
                ctx.provider = prov_b_fail2pct
                succeeded = await service.control_shadow_embedding(
                    "start",
                    batch_size=10,
                    batch_delay_ms=0,
                    wait_for_completion=True,
                )
                self.assertEqual("completed", succeeded["status"])
                self.assertAlmostEqual(0.02, succeeded["failure_rate"], places=4)
                self.assertFalse(succeeded["model_fingerprint_mismatch"])
                active_after = store._conn.execute(
                    "SELECT provider_id FROM memory_embeddings"
                ).fetchall()
                self.assertEqual(49, len(active_after))
                self.assertTrue(all(r["provider_id"] == "prov-b" for r in active_after))
                fp_after_ok = get_active_embedding_fingerprint_sync(store)
                assert fp_after_ok is not None
                self.assertEqual("prov-b", fp_after_ok.provider_id)
                self.assertEqual("target-v2", fp_after_ok.model_name)
            finally:
                service.close()

    async def test_pause_and_cancel_preserve_live_vectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_a = [1.0, 0.0, 0.0, 0.0]
            vec_b = [0.0, 1.0, 0.0, 0.0]
            prov_a = _FakeEmbeddingProvider(provider_id="prov-a", model_name="v1", vector=vec_a)
            store, service, ctx = self._build_runtime(tmpdir, prov_a)
            try:
                for idx in range(1, 7):
                    rec = _make_memory(f"m0{idx}", f"取消保护记忆 {idx}")
                    await store.insert_memory(rec)
                    await service._embed_memory_record(prov_a, "prov-a", rec)

                entered_second = asyncio.Event()
                gate = asyncio.Event()

                async def gated_embed(_text: str, call_num: int) -> None:
                    if call_num == 2:
                        entered_second.set()
                        await gate.wait()

                ctx.provider = _FakeEmbeddingProvider(
                    provider_id="prov-b",
                    model_name="v2",
                    vector=vec_b,
                    on_embed=gated_embed,
                )
                await service.control_shadow_embedding("start", batch_size=2, batch_delay_ms=0)
                await asyncio.wait_for(entered_second.wait(), timeout=5.0)
                gate.set()
                paused = await service.control_shadow_embedding("pause")
                self.assertEqual("paused", paused["status"])
                self.assertTrue(paused["can_resume"])

                cancelled = await service.control_shadow_embedding("cancel")
                self.assertEqual("cancelled", cancelled["status"])
                self.assertEqual(0, cancelled["shadow_vector_count"])
                self.assertEqual(0, cancelled["dirty_pending_count"])

                # Active prov-a vectors remain 100% intact
                rows = store._conn.execute("SELECT provider_id FROM memory_embeddings").fetchall()
                self.assertEqual(6, len(rows))
                self.assertTrue(all(r["provider_id"] == "prov-a" for r in rows))
            finally:
                service.close()

    async def test_page_api_shadow_embedding_admin_csrf_and_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            prov = _FakeEmbeddingProvider(
                provider_id="prov-api",
                model_name="api-model-v1",
                vector=[1.0, 0.0, 0.0, 0.0],
            )
            store, service, ctx = self._build_runtime(tmpdir, prov)
            try:
                await store.insert_memory(_make_memory("m01", "接口契约测试记忆"))
                plugin = SimpleNamespace(context=ctx, service=service)
                api = PluginPageApi(plugin)
                wrapped = api._wrap_route("/maintenance/shadow-embedding", api.shadow_embedding_maintenance)

                # 1) Non-admin user must be blocked (403)
                req_non_admin = SimpleNamespace(
                    args={},
                    method="POST",
                    headers={"Origin": "http://127.0.0.1:6185"},
                    get_json=AsyncMock(return_value={"action": "status"}),
                )
                with patch.object(page_api_module, "request", req_non_admin), patch.object(
                    page_api_module, "jsonify", side_effect=_fake_jsonify
                ), patch.object(
                    page_api_module, "astrbot_web_request", SimpleNamespace(username="guest")
                ):
                    res = await wrapped()
                    self.assertEqual(403, res.status_code)

                # 2) Browser request as admin WITHOUT CSRF token must be blocked (403)
                with patch.object(page_api_module, "request", req_non_admin), patch.object(
                    page_api_module, "jsonify", side_effect=_fake_jsonify
                ), patch.object(
                    page_api_module, "astrbot_web_request", SimpleNamespace(username="admin")
                ):
                    res_no_csrf = await wrapped()
                    self.assertEqual(403, res_no_csrf.status_code)
                    self.assertEqual("csrf_required", res_no_csrf.payload["error"])

                # 3) Admin WITH valid CSRF token can query status, reject invalid action, and start rebuild
                csrf_token, _ttl = api._issue_csrf_token()
                authed_headers = {
                    "Origin": "http://127.0.0.1:6185",
                    page_api_module.UI_CSRF_HEADER: csrf_token,
                }

                async def post_action(body: dict[str, object]):
                    req = SimpleNamespace(
                        args={},
                        method="POST",
                        headers=authed_headers,
                        get_json=AsyncMock(return_value=body),
                    )
                    with patch.object(page_api_module, "request", req), patch.object(
                        page_api_module, "jsonify", side_effect=_fake_jsonify
                    ), patch.object(
                        page_api_module, "astrbot_web_request", SimpleNamespace(username="admin")
                    ):
                        return await wrapped()

                st_res = await post_action({"action": "status"})
                self.assertEqual(200, st_res.status_code)
                self.assertTrue(st_res.payload["success"])
                self.assertEqual("prov-api", st_res.payload["data"]["live_fingerprint"]["provider_id"])

                bad_res = await post_action({"action": "drop_all"})
                self.assertEqual(400, bad_res.status_code)

                start_res = await post_action({"action": "start", "batch_size": 4, "batch_delay_ms": 0})
                self.assertEqual(200, start_res.status_code)
                task = service.shadow_embedding_rebuilder._task
                if task is not None:
                    await asyncio.wait_for(task, timeout=5.0)

                done_res = await post_action({"action": "status"})
                self.assertEqual(200, done_res.status_code)
                self.assertEqual("completed", done_res.payload["data"]["status"])
                self.assertEqual("api-model-v1", done_res.payload["data"]["active_fingerprint"]["model_name"])
            finally:
                service.close()

    async def test_legacy_db_without_stored_fingerprint_blocks_mismatched_live_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_a = [1.0, 0.0, 0.0, 0.0]
            vec_b = [0.0, 1.0, 0.0, 0.0]
            prov_b = _FakeEmbeddingProvider(
                provider_id="prov-b",
                model_name="new-model",
                vector=vec_b,
            )
            store, service, _ctx = self._build_runtime(tmpdir, prov_b, configured_provider_id="prov-b")
            try:
                rec1 = _make_memory("m01", "旧版数据库已有向量的记忆")
                rec2 = _make_memory("m02", "升级后新产生的记忆不应污染旧向量")
                await store.insert_memory(rec1)
                await store.insert_memory(rec2)
                # Simulate legacy v2.6.10 DB: memory_embeddings populated by prov-a,
                # with NO active_embedding_fingerprint row in schema_metadata.
                await store.upsert_memory_embedding(
                    memory_id="m01",
                    provider_id="prov-a",
                    text_hash=service._memory_embedding_text_hash(rec1),
                    vector=vec_a,
                )
                self.assertIsNone(get_active_embedding_fingerprint_sync(store))

                st_before = await service.shadow_embedding_status()
                self.assertTrue(st_before["model_fingerprint_mismatch"])
                self.assertEqual("legacy_provider_changed", st_before["mismatch_reason"])

                wrote = await service._embed_memory_record(prov_b, "prov-b", rec2)
                self.assertFalse(wrote)

                rows = store._conn.execute(
                    "SELECT memory_id, provider_id FROM memory_embeddings ORDER BY memory_id"
                ).fetchall()
                self.assertEqual([("m01", "prov-a")], [(r["memory_id"], r["provider_id"]) for r in rows])
                self.assertIsNone(get_active_embedding_fingerprint_sync(store))

                st_after = await service.shadow_embedding_status()
                self.assertTrue(st_after["model_fingerprint_mismatch"])
                self.assertEqual("legacy_provider_changed", st_after["mismatch_reason"])

                # Same provider_id but legacy dimension mismatch (4D -> 8D) must also be blocked
                prov_a_8d = _FakeEmbeddingProvider(
                    provider_id="prov-a",
                    model_name="model-8d",
                    vector=[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                )
                wrote_dim = await service._embed_memory_record(prov_a_8d, "prov-a", rec2)
                self.assertFalse(wrote_dim)
                rows_after_dim = store._conn.execute(
                    "SELECT memory_id, provider_id FROM memory_embeddings ORDER BY memory_id"
                ).fetchall()
                self.assertEqual(
                    [("m01", "prov-a")],
                    [(r["memory_id"], r["provider_id"]) for r in rows_after_dim],
                )
            finally:
                service.close()

    async def test_atomic_cutover_clears_service_query_vector_and_retrieval_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_a = [1.0, 0.0, 0.0, 0.0]
            vec_b = [0.0, 1.0, 0.0, 0.0]
            prov_a = _FakeEmbeddingProvider(
                provider_id="emb-shared",
                model_name="model-a",
                vector=vec_a,
            )
            store, service, ctx = self._build_runtime(tmpdir, prov_a, configured_provider_id="emb-shared")
            try:
                rec1 = _make_memory("m01", "喜欢喝冰美式")
                await store.insert_memory(rec1)
                self.assertTrue(await service._embed_memory_record(prov_a, "emb-shared", rec1))

                # Seed service-level query vector and retrieval caches with old model-a entries
                service._query_vector_cache[("emb-shared", "favorite drink")] = (time.monotonic(), vec_a)
                service._retrieval_result_cache["sess:1"] = {"cached": True}

                ctx.provider = _FakeEmbeddingProvider(
                    provider_id="emb-shared",
                    model_name="model-b",
                    vector=vec_b,
                )
                done = await service.control_shadow_embedding(
                    "start",
                    batch_size=4,
                    batch_delay_ms=0,
                    wait_for_completion=True,
                )
                self.assertEqual("completed", done["status"])
                self.assertEqual({}, service._query_vector_cache)
                self.assertEqual({}, service._retrieval_result_cache)
            finally:
                service.close()

    async def test_clear_all_memory_data_mid_build_stops_worker_and_stays_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_b = [0.0, 1.0, 0.0, 0.0]
            entered_second = asyncio.Event()
            gate = asyncio.Event()

            async def gated_embed(_text: str, call_num: int) -> None:
                if call_num == 2:
                    entered_second.set()
                    await gate.wait()

            prov_b = _FakeEmbeddingProvider(
                provider_id="prov-clear",
                model_name="model-clear",
                vector=vec_b,
                on_embed=gated_embed,
            )
            store, service, _ctx = self._build_runtime(tmpdir, prov_b)
            try:
                for idx in range(1, 6):
                    await store.insert_memory(_make_memory(f"m0{idx}", f"清库并发测试记忆 {idx}"))

                await service.control_shadow_embedding("start", batch_size=2, batch_delay_ms=0)
                await asyncio.wait_for(entered_second.wait(), timeout=5.0)
                gen_before_clear = store._conn.execute(
                    "SELECT generation FROM shadow_rebuild_state WHERE singleton = 1"
                ).fetchone()["generation"]

                # Call clear_all_memory_data while shadow rebuild is actively blocked mid-build
                await service.clear_all_memory_data()
                gate.set()
                await asyncio.sleep(0.05)

                st = await service.shadow_embedding_status()
                self.assertEqual("idle", st["status"])
                self.assertFalse(st["worker_active"])
                self.assertGreater(st["generation"], gen_before_clear)
                self.assertIsNone(st["active_fingerprint"])
                self.assertEqual(0, st["active_vector_count"])
                self.assertEqual(0, st["shadow_vector_count"])
                self.assertEqual(0, st["dirty_pending_count"])

                # Stale checkpoint write from old generation must be rejected (returns False)
                stale_ok = service.shadow_embedding_rebuilder._save_checkpoint_sync(
                    generation=gen_before_clear,
                    status="running",
                    target_fp=build_embedding_fingerprint("prov-clear", "model-clear", 4),
                    cursor_memory_id="m02",
                    total_candidates=5,
                    processed_count=2,
                    succeeded_count=2,
                    failed_count=0,
                    dirty_replayed_count=0,
                    last_error="",
                )
                self.assertFalse(stale_ok)
                self.assertEqual(
                    "idle",
                    store._conn.execute(
                        "SELECT status FROM shadow_rebuild_state WHERE singleton = 1"
                    ).fetchone()["status"],
                )
            finally:
                service.close()

    async def test_dirty_replay_and_cutover_enforce_recallable_and_include_pending_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_b = [0.0, 1.0, 0.0, 0.0]
            batch1_done = asyncio.Event()
            release_batch2 = asyncio.Event()

            async def on_embed(_text: str, call_num: int) -> None:
                if call_num == 2:
                    batch1_done.set()
                if call_num == 3:
                    await release_batch2.wait()

            prov_b = _FakeEmbeddingProvider(
                provider_id="prov-filter",
                model_name="filter-v2",
                vector=vec_b,
                on_embed=on_embed,
            )
            store, service, _ctx = self._build_runtime(tmpdir, prov_b)
            try:
                for idx in range(1, 5):
                    await store.insert_memory(_make_memory(f"m0{idx}", f"正常可召回记忆 {idx}"))

                await service.control_shadow_embedding("start", batch_size=2, batch_delay_ms=0)
                await asyncio.wait_for(batch1_done.wait(), timeout=5.0)
                await asyncio.sleep(0.05)

                # Mid-build: insert non-recallable bot_personal_bridge row, pending review row,
                # valid new row, and demote already-indexed m01 to review_status='pending'.
                bridge_rec = MemoryRecord(
                    id="m00_bridge",
                    memory_type="stable_fact",
                    subject=EntityRef(kind="user", id="u1", name="用户A"),
                    object=EntityRef(kind="bot", id="bot1", name="伙伴"),
                    platform="qq",
                    scope="private",
                    session_id="private:u1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    owner_bot_id="bot1",
                    content="Bot personal archive reference [2026-11-30]",
                    source_plugin="bot_personal_bridge",
                    review_status="approved",
                )
                pending_rec = MemoryRecord(
                    id="m00_pending",
                    memory_type="stable_fact",
                    subject=EntityRef(kind="user", id="u1", name="用户A"),
                    object=EntityRef(kind="bot", id="bot1", name="伙伴"),
                    platform="qq",
                    scope="private",
                    session_id="private:u1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    owner_bot_id="bot1",
                    content="待审核状态的记忆不应进入向量库",
                    review_status="pending",
                )
                good_rec = _make_memory("m00_good", "构建期间合法新增记忆")
                await store.insert_memory(bridge_rec)
                await store.insert_memory(pending_rec)
                await store.insert_memory(good_rec)
                await store.update_memory_payload("m01", review_status="pending")

                release_batch2.set()
                task = service.shadow_embedding_rebuilder._task
                self.assertIsNotNone(task)
                await asyncio.wait_for(task, timeout=10.0)

                done = await service.shadow_embedding_status()
                self.assertEqual("completed", done["status"])
                active_ids = [
                    r["memory_id"]
                    for r in store._conn.execute(
                        "SELECT memory_id FROM memory_embeddings ORDER BY memory_id"
                    ).fetchall()
                ]
                self.assertEqual(["m00_good", "m02", "m03", "m04"], active_ids)
                self.assertNotIn("m00_bridge", active_ids)
                self.assertNotIn("m00_pending", active_ids)
                self.assertNotIn("m01", active_ids)
            finally:
                service.close()

    async def test_resume_preserves_explicit_zero_batch_delay_ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vec_b = [0.0, 1.0, 0.0, 0.0]
            entered_second = asyncio.Event()
            gate = asyncio.Event()

            async def gated_embed(_text: str, call_num: int) -> None:
                if call_num == 2:
                    entered_second.set()
                    await gate.wait()

            prov_b = _FakeEmbeddingProvider(
                provider_id="prov-zero-delay",
                model_name="zero-delay-v2",
                vector=vec_b,
                on_embed=gated_embed,
            )
            store, service, _ctx = self._build_runtime(tmpdir, prov_b)
            try:
                for idx in range(1, 7):
                    await store.insert_memory(_make_memory(f"m0{idx}", f"零间隔续建测试记忆 {idx}"))

                await service.control_shadow_embedding("start", batch_size=2, batch_delay_ms=0)
                await asyncio.wait_for(entered_second.wait(), timeout=5.0)
                gate.set()
                paused = await service.control_shadow_embedding("pause")
                self.assertEqual("paused", paused["status"])
                self.assertEqual(0, paused["batch_delay_ms"])

                # Resume WITHOUT passing batch_delay_ms: 0 must NOT revert to DEFAULT_BATCH_DELAY_MS (250)
                resumed = await service.control_shadow_embedding("resume", wait_for_completion=True)
                self.assertEqual("completed", resumed["status"])
                self.assertEqual(0, resumed["batch_delay_ms"])
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()

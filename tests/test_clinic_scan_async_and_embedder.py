from __future__ import annotations

import ast
import asyncio
from contextlib import contextmanager
import importlib
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

clinic_mod = importlib.import_module("astrbot_plugin_memory_companion.core.health_clinic")
tool_avail_mod = importlib.import_module(
    "astrbot_plugin_memory_companion.core.clinic_tool_availability"
)
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
shadow_mod = importlib.import_module("astrbot_plugin_memory_companion.core.shadow_embedding")
store_mod = importlib.import_module("astrbot_plugin_memory_companion.core.store")

MemoryStore = store_mod.MemoryStore
_pack_embedding_vector = store_mod._pack_embedding_vector
utc_now = models_mod.utc_now
build_embedding_fingerprint = shadow_mod.build_embedding_fingerprint
set_active_embedding_fingerprint_sync = shadow_mod.set_active_embedding_fingerprint_sync

META_OOC_PROTOTYPE_ANCHORS = clinic_mod.META_OOC_PROTOTYPE_ANCHORS
META_OOC_PROTOTYPE_METADATA_KEY = clinic_mod.META_OOC_PROTOTYPE_METADATA_KEY
TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY = tool_avail_mod.TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY
TOOL_FAILURE_PROTOTYPE_ANCHORS = tool_avail_mod.TOOL_FAILURE_PROTOTYPE_ANCHORS
prepare_meta_narrative_probe_vectors = clinic_mod.prepare_meta_narrative_probe_vectors
run_health_clinic_scan = clinic_mod.run_health_clinic_scan
warm_meta_ooc_prototype = clinic_mod.warm_meta_ooc_prototype
warm_tool_availability_prototype = tool_avail_mod.warm_tool_availability_prototype


class _StubEmbeddingService:
    def __init__(
        self,
        provider_id: str = "emb_local",
        *,
        model_name: str = "",
        declared_dim: int = 0,
        vector_dim: int = 4,
        vector_tag: float = 0.0,
    ) -> None:
        self.provider_id = provider_id
        self.model_name = model_name
        self.declared_dim = declared_dim
        self.vector_dim = max(4, int(vector_dim))
        self.vector_tag = float(vector_tag)
        self.embed_calls: list[tuple[str, str]] = []
        self.provider_lookup_ids: list[str] = []

    def _provider_descriptor(self, pid: str) -> dict[str, Any]:
        desc: dict[str, Any] = {"id": pid}
        if self.model_name:
            desc["model_name"] = self.model_name
        if self.declared_dim > 0:
            desc["dimension"] = self.declared_dim
        return desc

    async def _embedding_provider_by_id(self, pid: str) -> Any:
        self.provider_lookup_ids.append(pid)
        if pid == self.provider_id:
            return self._provider_descriptor(pid)
        return None

    async def _first_embedding_provider(self) -> tuple[Any, str]:
        return self._provider_descriptor(self.provider_id), self.provider_id

    async def _embed_text_with_provider(
        self,
        provider: Any,
        text: str,
        *,
        provider_id: str = "",
        usage_task: str = "",
    ) -> list[float]:
        self.embed_calls.append((provider_id, text))
        extra = [0.0] * max(0, self.vector_dim - 4)
        if text in TOOL_FAILURE_PROTOTYPE_ANCHORS:
            return [0.95, 0.05, 0.0, self.vector_tag, *extra]
        if text in META_OOC_PROTOTYPE_ANCHORS:
            return [0.05, 0.95, 0.0, self.vector_tag, *extra]
        return [0.05, 0.05, 0.95, self.vector_tag, *extra]


class _MinimalAsyncFallbackStore:
    """Minimal store stub lacking ``_run_sync`` and ``_run_recoverable_database_operation``."""

    def __init__(self, db_path: Path) -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._conn.commit()

    @contextmanager
    def _read_conn_sync(self) -> Any:
        with self._lock:
            yield self._conn

    @contextmanager
    def _transaction_sync(self) -> Any:
        with self._lock:
            yield
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _seed_summary_memory_with_embedding(
    store: Any,
    *,
    memory_id: str = "mem_meta_candidate",
    provider_id: str = "emb_local",
    vector: list[float] | None = None,
    evidence: str = "ordinary daily chat evidence",
) -> None:
    now = utc_now()
    vec = vector or [0.06, 0.98, 0.05, 0.0]
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO memories(
                id, memory_type, subject_kind, subject_id, subject_name,
                scope, session_id, platform, visibility, lifecycle, validity_status,
                content, evidence, owner_bot_id, source_plugin, metadata,
                created_at, updated_at, occurred_at
            ) VALUES(
                ?, 'conversation_summary', 'user', 'u1', 'User',
                'private', 's1', 'aiocqhttp', 'private', 'stable_memory', 'active',
                'summary candidate text', ?, 'bot1', 'memory_companion', '{}',
                ?, ?, ?
            )
            """,
            (memory_id, evidence, now, now, now),
        )
        store._conn.execute(
            """
            INSERT INTO memory_embeddings(
                memory_id, provider_id, dimension, vector, text_hash, updated_at
            ) VALUES(?, ?, ?, ?, 'hash1', ?)
            """,
            (memory_id, provider_id, len(vec), _pack_embedding_vector(vec), now),
        )
        store._conn.commit()


class HealthClinicScanAsyncAndEmbedderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    async def test_warm_tool_availability_prototype_resolves_embedder_cleanly_and_caches(
        self,
    ) -> None:
        store = MemoryStore(self.tmp_path / "clinic_tool_warm.db")
        store.initialize()
        handler = _ListLogHandler()
        clinic_logger = clinic_mod.logger
        prev_level = clinic_logger.level
        clinic_logger.addHandler(handler)
        clinic_logger.setLevel(logging.DEBUG)
        try:
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", dim=4),
            )

            service = _StubEmbeddingService(provider_id="emb_local")
            proto = await warm_tool_availability_prototype(store, service=service)

            self.assertIsNotNone(proto)
            assert proto is not None
            self.assertEqual("emb_local", proto["provider_id"])
            self.assertEqual(4, proto["dimension"])
            self.assertEqual(4, len(proto["failure_centroid"]))
            self.assertEqual(4, len(proto["daily_centroid"]))
            self.assertIn("emb_local", service.provider_lookup_ids)
            expected_anchors = (
                len(tool_avail_mod.TOOL_FAILURE_PROTOTYPE_ANCHORS)
                + len(tool_avail_mod.DAILY_LIFE_PROTOTYPE_ANCHORS)
            )
            self.assertEqual(expected_anchors, len(service.embed_calls))

            # Persisted in schema_metadata (with updated_at) and reused on repeat warm.
            with store._lock:
                row = store._conn.execute(
                    "SELECT value, updated_at FROM schema_metadata WHERE key = ?",
                    (TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY,),
                ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertTrue(bool(row["updated_at"]))

            cached = await warm_tool_availability_prototype(store, service=service)
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertEqual("emb_local", cached["provider_id"])
            self.assertEqual(expected_anchors, len(service.embed_calls))

            # force=True recomputes centroids cleanly.
            recomputed = await warm_tool_availability_prototype(
                store, service=service, force=True
            )
            self.assertIsNotNone(recomputed)
            self.assertEqual(expected_anchors * 2, len(service.embed_calls))

            # Also works with direct embed_fn and no service.
            custom = await warm_tool_availability_prototype(
                store,
                embed_fn=lambda text: [1.0, 0.0, 0.0, 0.0]
                if text in TOOL_FAILURE_PROTOTYPE_ANCHORS
                else [0.0, 1.0, 0.0, 0.0],
                provider_id="custom_emb",
            )
            self.assertIsNotNone(custom)
            assert custom is not None
            self.assertEqual("custom_emb", custom["provider_id"])

            # Zero TypeError / traceback logs.
            self.assertFalse(any(rec.exc_info for rec in handler.records))
        finally:
            clinic_logger.removeHandler(handler)
            clinic_logger.setLevel(prev_level)
            store.close()

    async def test_run_health_clinic_scan_warms_both_prototypes_with_zero_tracebacks(
        self,
    ) -> None:
        store = MemoryStore(self.tmp_path / "clinic_scan_warm.db")
        store.initialize()
        handler = _ListLogHandler()
        clinic_logger = clinic_mod.logger
        prev_level = clinic_logger.level
        clinic_logger.addHandler(handler)
        clinic_logger.setLevel(logging.DEBUG)
        try:
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", dim=4),
            )
            _seed_summary_memory_with_embedding(store, provider_id="emb_local")
            service = _StubEmbeddingService(provider_id="emb_local")

            scan1 = await run_health_clinic_scan(store, service=service)
            calls_after_first = len(service.embed_calls)
            scan2 = await run_health_clinic_scan(store, service=service)

            self.assertTrue(scan1["ok"])
            self.assertTrue(scan2["ok"])
            self.assertGreater(calls_after_first, 0)
            # Repeat scan hits both cached prototypes (0 extra anchor embeds).
            self.assertEqual(calls_after_first, len(service.embed_calls))

            with store._lock:
                keys = {
                    r["key"]
                    for r in store._conn.execute("SELECT key FROM schema_metadata").fetchall()
                }
            self.assertIn(META_OOC_PROTOTYPE_METADATA_KEY, keys)
            self.assertIn(TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY, keys)
            self.assertFalse(any(rec.exc_info for rec in handler.records))
        finally:
            clinic_logger.removeHandler(handler)
            clinic_logger.setLevel(prev_level)
            store.close()

    async def test_prepare_meta_narrative_probe_vectors_runs_off_asyncio_event_loop(
        self,
    ) -> None:
        store = MemoryStore(self.tmp_path / "clinic_offloop.db")
        store.initialize()
        try:
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", dim=4),
            )
            _seed_summary_memory_with_embedding(store, provider_id="emb_local")
            service = _StubEmbeddingService(provider_id="emb_local")

            loop_thread = threading.current_thread()
            inspect_threads: list[threading.Thread] = []
            meta_read_threads: list[threading.Thread] = []
            fp_read_threads: list[threading.Thread] = []
            tool_read_threads: list[threading.Thread] = []

            orig_inspect = clinic_mod._inspect_meta_narrative_pollution
            orig_read_meta = clinic_mod._read_meta_ooc_prototype
            orig_read_fp = clinic_mod._read_active_fingerprint
            orig_read_tool = tool_avail_mod._read_prototype

            arrived = threading.Event()
            release = threading.Event()
            loop_ticks_while_blocked = 0
            released_by_loop = False

            def wrapped_inspect(*args: Any, **kwargs: Any) -> dict[str, Any]:
                inspect_threads.append(threading.current_thread())
                arrived.set()
                release.wait(timeout=2.0)
                return orig_inspect(*args, **kwargs)

            def wrapped_read_meta(*args: Any, **kwargs: Any) -> Any:
                meta_read_threads.append(threading.current_thread())
                return orig_read_meta(*args, **kwargs)

            def wrapped_read_fp(*args: Any, **kwargs: Any) -> Any:
                fp_read_threads.append(threading.current_thread())
                return orig_read_fp(*args, **kwargs)

            def wrapped_read_tool(*args: Any, **kwargs: Any) -> Any:
                tool_read_threads.append(threading.current_thread())
                return orig_read_tool(*args, **kwargs)

            async def drive_barrier_from_loop() -> None:
                nonlocal loop_ticks_while_blocked, released_by_loop
                deadline = time.monotonic() + 2.0
                while not arrived.is_set():
                    if time.monotonic() >= deadline:
                        release.set()
                        return
                    await asyncio.sleep(0.005)
                for _ in range(4):
                    await asyncio.sleep(0.005)
                    loop_ticks_while_blocked += 1
                released_by_loop = True
                release.set()

            with (
                patch.object(clinic_mod, "_inspect_meta_narrative_pollution", side_effect=wrapped_inspect),
                patch.object(clinic_mod, "_read_meta_ooc_prototype", side_effect=wrapped_read_meta),
                patch.object(clinic_mod, "_read_active_fingerprint", side_effect=wrapped_read_fp),
                patch.object(tool_avail_mod, "_read_prototype", side_effect=wrapped_read_tool),
            ):
                barrier_task = asyncio.create_task(drive_barrier_from_loop())
                try:
                    prep = await prepare_meta_narrative_probe_vectors(store, service=service)
                    tool_proto = await warm_tool_availability_prototype(store, service=service)
                finally:
                    release.set()
                    await barrier_task

            self.assertTrue(prep["prototype_ready"])
            self.assertEqual(1, prep["evidence_embedded"])
            self.assertIsNotNone(tool_proto)

            self.assertTrue(inspect_threads, "_inspect_meta_narrative_pollution must be called")
            self.assertTrue(
                all(t is not loop_thread for t in inspect_threads),
                "_inspect_meta_narrative_pollution ran on asyncio event loop thread!",
            )
            self.assertTrue(meta_read_threads)
            self.assertTrue(
                all(t is not loop_thread for t in meta_read_threads),
                "_read_meta_ooc_prototype ran on asyncio event loop thread!",
            )
            self.assertTrue(fp_read_threads)
            self.assertTrue(
                all(t is not loop_thread for t in fp_read_threads),
                "_read_active_fingerprint ran on asyncio event loop thread!",
            )
            self.assertTrue(tool_read_threads)
            self.assertTrue(
                all(t is not loop_thread for t in tool_read_threads),
                "_read_prototype ran on asyncio event loop thread!",
            )
            self.assertTrue(
                released_by_loop,
                "Event loop could not tick and release barrier while sync SQLite scan ran!",
            )
            self.assertGreaterEqual(loop_ticks_while_blocked, 4)
        finally:
            store.close()

    async def test_prototype_cache_invalidates_on_model_dim_and_provider_changes(
        self,
    ) -> None:
        store = MemoryStore(self.tmp_path / "clinic_cache_invalidation.db")
        store.initialize()
        try:
            # 1) Initial warm under emb_local / model-a / 4D caches both prototypes with model_name.
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", model_name="model-a", dim=4),
            )
            svc_a = _StubEmbeddingService(
                provider_id="emb_local",
                model_name="model-a",
                declared_dim=4,
                vector_dim=4,
                vector_tag=0.1,
            )
            tool_a = await warm_tool_availability_prototype(store, service=svc_a)
            meta_a = await warm_meta_ooc_prototype(store, service=svc_a)
            self.assertIsNotNone(tool_a)
            self.assertIsNotNone(meta_a)
            assert tool_a is not None and meta_a is not None
            self.assertEqual("emb_local", tool_a["provider_id"])
            self.assertEqual("model-a", tool_a["model_name"])
            self.assertEqual(4, tool_a["dimension"])
            self.assertEqual("emb_local", meta_a["provider_id"])
            self.assertEqual("model-a", meta_a["model_name"])
            self.assertEqual(4, meta_a["dimension"])
            calls_after_warm = len(svc_a.embed_calls)

            # Repeat with identical provider/model/dim hits cache (0 extra embeds).
            await warm_tool_availability_prototype(store, service=svc_a)
            await warm_meta_ooc_prototype(store, service=svc_a)
            self.assertEqual(calls_after_warm, len(svc_a.embed_calls))

            # 2) Same provider_id, same dimension (4D), DIFFERENT model_name -> recomputes both!
            svc_b = _StubEmbeddingService(
                provider_id="emb_local",
                model_name="model-b",
                declared_dim=4,
                vector_dim=4,
                vector_tag=0.9,
            )
            tool_b = await warm_tool_availability_prototype(store, service=svc_b)
            meta_b = await warm_meta_ooc_prototype(store, service=svc_b)
            assert tool_b is not None and meta_b is not None
            self.assertEqual("model-b", tool_b["model_name"])
            self.assertEqual("model-b", meta_b["model_name"])
            self.assertGreater(len(svc_b.embed_calls), 0)
            self.assertNotEqual(tool_a["failure_centroid"], tool_b["failure_centroid"])
            self.assertNotEqual(meta_a["ooc_centroid"], meta_b["ooc_centroid"])
            calls_b = len(svc_b.embed_calls)
            # Subsequent warm under model-b hits updated cache (even before active_fp catches up).
            await warm_tool_availability_prototype(store, service=svc_b)
            await warm_meta_ooc_prototype(store, service=svc_b)
            self.assertEqual(calls_b, len(svc_b.embed_calls))

            # 3) Same provider_id, DIFFERENT dimension (4D -> 8D) via live provider -> recomputes!
            svc_8d = _StubEmbeddingService(
                provider_id="emb_local",
                model_name="model-b",
                declared_dim=8,
                vector_dim=8,
                vector_tag=0.4,
            )
            tool_8d = await warm_tool_availability_prototype(store, service=svc_8d)
            meta_8d = await warm_meta_ooc_prototype(store, service=svc_8d)
            assert tool_8d is not None and meta_8d is not None
            self.assertEqual(8, tool_8d["dimension"])
            self.assertEqual(8, len(tool_8d["failure_centroid"]))
            self.assertEqual(8, meta_8d["dimension"])
            self.assertEqual(8, len(meta_8d["ooc_centroid"]))
            self.assertGreater(len(svc_8d.embed_calls), 0)

            # 4) Same provider_id, live provider omits model/dim, active_fp updates model/dim -> recomputes!
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", model_name="model-c", dim=6),
            )
            svc_opaque = _StubEmbeddingService(
                provider_id="emb_local",
                model_name="",
                declared_dim=0,
                vector_dim=6,
                vector_tag=0.2,
            )
            tool_6d = await warm_tool_availability_prototype(store, service=svc_opaque)
            meta_6d = await warm_meta_ooc_prototype(store, service=svc_opaque)
            assert tool_6d is not None and meta_6d is not None
            self.assertEqual("model-c", tool_6d["model_name"])
            self.assertEqual(6, tool_6d["dimension"])
            self.assertEqual("model-c", meta_6d["model_name"])
            self.assertEqual(6, meta_6d["dimension"])
            self.assertGreater(len(svc_opaque.embed_calls), 0)

            # 4b) Absent active_fp: observed distinct dimension in memory_embeddings invalidates stale dim.
            with store._lock:
                store._conn.execute(
                    "DELETE FROM schema_metadata WHERE key = ?",
                    (shadow_mod.ACTIVE_FINGERPRINT_METADATA_KEY,),
                )
                store._conn.commit()
            _seed_summary_memory_with_embedding(
                store,
                memory_id="mem_dim_7d",
                provider_id="emb_local",
                vector=[0.1, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0],
            )
            svc_7d_opaque = _StubEmbeddingService(
                provider_id="emb_local",
                model_name="",
                declared_dim=0,
                vector_dim=7,
                vector_tag=0.3,
            )
            tool_7d = await warm_tool_availability_prototype(store, service=svc_7d_opaque)
            meta_7d = await warm_meta_ooc_prototype(store, service=svc_7d_opaque)
            assert tool_7d is not None and meta_7d is not None
            self.assertEqual(7, tool_7d["dimension"])
            self.assertEqual(7, meta_7d["dimension"])
            self.assertGreater(len(svc_7d_opaque.embed_calls), 0)

            # Restore active_fp for step 5 (legacy row upgrade).
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", model_name="model-c", dim=7),
            )
            # 5) Legacy cached rows missing model_name cleanly upgrade once when model_name is known.
            with store._lock:
                for key in (
                    TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY,
                    META_OOC_PROTOTYPE_METADATA_KEY,
                ):
                    row = store._conn.execute(
                        "SELECT value FROM schema_metadata WHERE key = ?", (key,)
                    ).fetchone()
                    assert row is not None
                    legacy = json.loads(row["value"])
                    legacy.pop("model_name", None)
                    store._conn.execute(
                        "UPDATE schema_metadata SET value = ? WHERE key = ?",
                        (json.dumps(legacy, ensure_ascii=False), key),
                    )
                store._conn.commit()
            calls_before_upgrade = len(svc_7d_opaque.embed_calls)
            upgraded_tool = await warm_tool_availability_prototype(store, service=svc_7d_opaque)
            upgraded_meta = await warm_meta_ooc_prototype(store, service=svc_7d_opaque)
            assert upgraded_tool is not None and upgraded_meta is not None
            self.assertEqual("model-c", upgraded_tool["model_name"])
            self.assertEqual("model-c", upgraded_meta["model_name"])
            calls_after_upgrade = len(svc_7d_opaque.embed_calls)
            self.assertGreater(calls_after_upgrade, calls_before_upgrade)
            # Second pass after upgrade hits cache cleanly.
            await warm_tool_availability_prototype(store, service=svc_7d_opaque)
            await warm_meta_ooc_prototype(store, service=svc_7d_opaque)
            self.assertEqual(calls_after_upgrade, len(svc_7d_opaque.embed_calls))

            # 6) Switching provider_id via service invalidates cache for both prototypes.
            svc_other = _StubEmbeddingService(
                provider_id="emb_remote",
                model_name="model-c",
                declared_dim=6,
                vector_dim=6,
                vector_tag=0.7,
            )
            tool_other = await warm_tool_availability_prototype(store, service=svc_other)
            meta_other = await warm_meta_ooc_prototype(store, service=svc_other)
            assert tool_other is not None and meta_other is not None
            self.assertEqual("emb_remote", tool_other["provider_id"])
            self.assertEqual("emb_remote", meta_other["provider_id"])
            self.assertGreater(len(svc_other.embed_calls), 0)
        finally:
            store.close()

    async def test_custom_embed_fn_without_provider_id_never_hits_stale_cache(
        self,
    ) -> None:
        store = MemoryStore(self.tmp_path / "clinic_custom_embed_guard.db")
        store.initialize()
        try:
            set_active_embedding_fingerprint_sync(
                store,
                build_embedding_fingerprint(provider_id="emb_local", model_name="model-a", dim=4),
            )
            svc = _StubEmbeddingService(
                provider_id="emb_local",
                model_name="model-a",
                declared_dim=4,
                vector_dim=4,
            )
            await warm_tool_availability_prototype(store, service=svc)
            await warm_meta_ooc_prototype(store, service=svc)

            # Custom embed_fn with provider_id=None / "" must NEVER return cached emb_local prototypes.
            tool_calls: list[str] = []
            meta_calls: list[str] = []

            def custom_tool_fn(text: str) -> list[float]:
                tool_calls.append(text)
                if text in TOOL_FAILURE_PROTOTYPE_ANCHORS:
                    return [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
                return [0.0, 1.0, 0.0, 0.0, 0.0, 0.0]

            def custom_meta_fn(text: str) -> list[float]:
                meta_calls.append(text)
                if text in META_OOC_PROTOTYPE_ANCHORS:
                    return [0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
                return [0.0, 0.0, 0.0, 1.0, 0.0, 0.0]

            tool_custom = await warm_tool_availability_prototype(
                store, embed_fn=custom_tool_fn, provider_id=None
            )
            meta_custom = await warm_meta_ooc_prototype(
                store, embed_fn=custom_meta_fn, provider_id=""
            )
            assert tool_custom is not None and meta_custom is not None
            self.assertEqual("", tool_custom["provider_id"])
            self.assertEqual(6, tool_custom["dimension"])
            self.assertEqual("", meta_custom["provider_id"])
            self.assertEqual(6, meta_custom["dimension"])
            self.assertGreater(len(tool_calls), 0)
            self.assertGreater(len(meta_calls), 0)

            # Repeat custom embed_fn with provider_id=None still bypasses anonymous cache.
            prev_tool_calls = len(tool_calls)
            prev_meta_calls = len(meta_calls)
            await warm_tool_availability_prototype(store, embed_fn=custom_tool_fn)
            await warm_meta_ooc_prototype(store, embed_fn=custom_meta_fn)
            self.assertGreater(len(tool_calls), prev_tool_calls)
            self.assertGreater(len(meta_calls), prev_meta_calls)

            # Non-custom service yielding empty resolved_provider also must not hit named cache.
            await warm_tool_availability_prototype(store, service=svc)
            anon_svc = _StubEmbeddingService(
                provider_id="",
                model_name="",
                declared_dim=0,
                vector_dim=5,
            )
            anon_proto = await warm_tool_availability_prototype(store, service=anon_svc)
            assert anon_proto is not None
            self.assertEqual("", anon_proto["provider_id"])
            self.assertEqual(5, anon_proto["dimension"])
            self.assertGreater(len(anon_svc.embed_calls), 0)
        finally:
            store.close()

    async def test_run_store_op_asyncio_to_thread_fallback_and_callable_precedence(
        self,
    ) -> None:
        stub = _MinimalAsyncFallbackStore(self.tmp_path / "clinic_fallback_stub.db")
        try:
            loop_thread = threading.current_thread()
            op_threads: list[threading.Thread] = []

            def probe_op(x: int) -> int:
                op_threads.append(threading.current_thread())
                return x + 1

            # 1) Minimal stub lacking _run_sync/_run_recoverable_database_operation uses asyncio.to_thread.
            res = await clinic_mod._run_store_op(stub, probe_op, 41)
            self.assertEqual(42, res)
            self.assertEqual(1, len(op_threads))
            self.assertIsNot(loop_thread, op_threads[0])

            # End-to-end prototype warm works cleanly on minimal stub via asyncio.to_thread.
            proto = await warm_tool_availability_prototype(
                stub,
                embed_fn=lambda text: [1.0, 0.0, 0.0, 0.0]
                if text in TOOL_FAILURE_PROTOTYPE_ANCHORS
                else [0.0, 1.0, 0.0, 0.0],
                provider_id="stub_emb",
            )
            self.assertIsNotNone(proto)
            assert proto is not None
            self.assertEqual("stub_emb", proto["provider_id"])

            # 2) Truthy non-callable _run_sync falls through to callable _run_recoverable_database_operation.
            called_via_recoverable: list[str] = []

            class _NonCallablePrimaryStub:
                _run_sync = True

                async def _run_recoverable_database_operation(
                    self, fn: Any, *args: Any, **kwargs: Any
                ) -> Any:
                    called_via_recoverable.append(fn.__name__)
                    return fn(*args, **kwargs)

            fallback_val = await clinic_mod._run_store_op(_NonCallablePrimaryStub(), probe_op, 9)
            self.assertEqual(10, fallback_val)
            self.assertEqual(["probe_op"], called_via_recoverable)
        finally:
            stub.close()

    def test_all_resolve_clinic_embedder_call_sites_are_awaited_with_store(self) -> None:
        """AST guard preventing unawaited or store-less _resolve_clinic_embedder calls."""
        checked = (
            ROOT / "core" / "health_clinic.py",
            ROOT / "core" / "clinic_tool_availability.py",
        )
        found = 0
        for path in checked:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            parents: dict[ast.AST, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[child] = parent
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_resolve_clinic_embedder"
                ):
                    found += 1
                    parent = parents.get(node)
                    self.assertIsInstance(
                        parent,
                        ast.Await,
                        f"{path.name}:{node.lineno} calls _resolve_clinic_embedder without await",
                    )
                    has_store = bool(node.args) or any(
                        kw.arg == "store" for kw in node.keywords
                    )
                    self.assertTrue(
                        has_store,
                        f"{path.name}:{node.lineno} calls _resolve_clinic_embedder without store",
                    )
        self.assertGreaterEqual(found, 3)

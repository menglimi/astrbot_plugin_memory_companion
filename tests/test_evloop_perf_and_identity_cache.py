from __future__ import annotations

import builtins
import heapq
import json
import math
import os
import random
import sqlite3
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

import astrbot_plugin_memory_companion.core.identity as identity_module
import astrbot_plugin_memory_companion.core.service as service_module
import astrbot_plugin_memory_companion.core.vector_search as vector_search
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    _pack_embedding_vector,
    memory_embedding_text_hash,
)


def _brute_force_top_k(
    scores: list[float],
    refs: tuple[vector_search.VectorRef, ...],
    *,
    top_k: int,
    threshold: float = -1.0,
    excluded_types: frozenset[str] = frozenset(),
    ref_filter: Any = None,
) -> list[tuple[float, vector_search.VectorRef]]:
    if top_k <= 0 or not refs:
        return []
    return heapq.nsmallest(
        top_k,
        (
            (max(-1.0, min(1.0, float(score))), ref)
            for score, ref in zip(scores, refs)
            if math.isfinite(score)
            and score >= threshold
            and not (excluded_types and ref.memory_type in excluded_types)
            and (ref_filter is None or ref_filter(ref))
        ),
        key=lambda item: (-item[0], item[1].memory_id),
    )


class IdentityPathAndConfigTTLCacheTests(unittest.TestCase):
    """P0: TTL cache eliminates realpath/exists/stat storms while picking up live edits."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "astrbot_root"
        self.data_dir = self.root / "data"
        self.config_dir = self.data_dir / "config"
        self.alias_dir = self.data_dir / "plugin_data" / "astrbot_plugin_memory_companion"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.alias_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.config_dir / "astrbot_plugin_memory_companion_config.json"
        self.alias_file = self.alias_dir / "identity_alias.json"
        identity_module.clear_identity_cache()
        self.addCleanup(identity_module.clear_identity_cache)

    def _write_config(self, enabled: bool) -> None:
        self.config_file.write_text(
            json.dumps({"identity": {"merge_platform_accounts": enabled}}),
            encoding="utf-8",
        )

    def _write_aliases(self, mapping: dict[str, str]) -> None:
        self.alias_file.write_text(json.dumps(mapping), encoding="utf-8")

    def test_hot_canonical_user_id_zero_syscalls_when_merge_disabled(self) -> None:
        counts = {"realpath": 0, "exists": 0, "stat": 0, "open": 0}
        real_realpath = os.path.realpath
        real_exists = os.path.exists
        real_stat = os.stat
        real_open = builtins.open

        def count_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
            counts["realpath"] += 1
            return real_realpath(path, *args, **kwargs)

        def count_exists(path: Any) -> bool:
            counts["exists"] += 1
            return real_exists(path)

        def count_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            counts["stat"] += 1
            return real_stat(path, *args, **kwargs)

        def count_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            counts["open"] += 1
            return real_open(file, *args, **kwargs)

        with patch.dict(os.environ, {"ASTRBOT_ROOT": str(self.root)}):
            identity_module.clear_identity_cache()
            # Cold call primes the negative cache (config absent -> merge disabled).
            self.assertEqual("user_hot_1", identity_module.canonical_user_id("user_hot_1"))

            with (
                patch.object(os.path, "realpath", side_effect=count_realpath),
                patch.object(os.path, "exists", side_effect=count_exists),
                patch.object(os, "stat", side_effect=count_stat),
                patch.object(builtins, "open", side_effect=count_open),
            ):
                for idx in range(500):
                    uid = f"user_hot_{idx}"
                    self.assertEqual(uid, identity_module.canonical_user_id(uid))

        self.assertEqual(
            {"realpath": 0, "exists": 0, "stat": 0, "open": 0},
            counts,
            f"hot disabled canonical_user_id must do 0 syscalls, got {counts}",
        )

    def test_hot_canonical_user_id_zero_syscalls_when_merge_enabled(self) -> None:
        self._write_config(True)
        self._write_aliases({"alt_u1": "main_u1"})
        counts = {"realpath": 0, "exists": 0, "stat": 0, "open": 0}
        real_realpath = os.path.realpath
        real_exists = os.path.exists
        real_stat = os.stat
        real_open = builtins.open

        with patch.dict(os.environ, {"ASTRBOT_ROOT": str(self.root)}):
            identity_module.clear_identity_cache()
            self.assertEqual("main_u1", identity_module.canonical_user_id("alt_u1"))

            with (
                patch.object(
                    os.path,
                    "realpath",
                    side_effect=lambda p, *a, **k: (
                        counts.__setitem__("realpath", counts["realpath"] + 1)
                        or real_realpath(p, *a, **k)
                    ),
                ),
                patch.object(
                    os.path,
                    "exists",
                    side_effect=lambda p: (
                        counts.__setitem__("exists", counts["exists"] + 1)
                        or real_exists(p)
                    ),
                ),
                patch.object(
                    os,
                    "stat",
                    side_effect=lambda p, *a, **k: (
                        counts.__setitem__("stat", counts["stat"] + 1)
                        or real_stat(p, *a, **k)
                    ),
                ),
                patch.object(
                    builtins,
                    "open",
                    side_effect=lambda f, *a, **k: (
                        counts.__setitem__("open", counts["open"] + 1)
                        or real_open(f, *a, **k)
                    ),
                ),
            ):
                for _ in range(500):
                    self.assertEqual("main_u1", identity_module.canonical_user_id("alt_u1"))
                    self.assertEqual("other_u2", identity_module.canonical_user_id("other_u2"))

        self.assertEqual(
            {"realpath": 0, "exists": 0, "stat": 0, "open": 0},
            counts,
            f"hot enabled canonical_user_id must do 0 syscalls, got {counts}",
        )

    def test_ttl_expiry_refreshes_live_config_and_alias_edits_without_unneeded_reopen(self) -> None:
        clock = [100.0]
        open_calls = [0]
        real_open = builtins.open

        def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            open_calls[0] += 1
            return real_open(file, *args, **kwargs)

        self._write_config(False)
        self._write_aliases({"alt_1": "main_1"})

        with (
            patch.dict(os.environ, {"ASTRBOT_ROOT": str(self.root)}),
            patch.object(identity_module.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(identity_module, "_IDENTITY_CACHE_TTL_SECONDS", 5.0),
        ):
            identity_module.clear_identity_cache()
            self.assertEqual("alt_1", identity_module.canonical_user_id("alt_1"))

            # Enable merge on disk; within TTL it stays cached.
            self._write_config(True)
            clock[0] = 102.5
            self.assertEqual("alt_1", identity_module.canonical_user_id("alt_1"))

            # Advance past TTL -> refreshes and picks up live config + alias mapping.
            clock[0] = 105.5
            self.assertEqual("main_1", identity_module.canonical_user_id("alt_1"))

            # Expire TTL with NO file edits -> re-stats once, but must NOT reopen JSON files.
            open_calls[0] = 0
            clock[0] = 112.0
            with patch.object(builtins, "open", side_effect=counting_open):
                self.assertEqual("main_1", identity_module.canonical_user_id("alt_1"))
            self.assertEqual(0, open_calls[0], "unchanged files must not be re-opened after TTL")

            # Live alias edit reflected cleanly after TTL expiry.
            self._write_aliases({"alt_1": "main_2_updated"})
            clock[0] = 114.0
            self.assertEqual("main_1", identity_module.canonical_user_id("alt_1"))
            clock[0] = 118.0
            self.assertEqual("main_2_updated", identity_module.canonical_user_id("alt_1"))

    def test_explicit_clear_save_and_legacy_dict_reset_invalidate_immediately(self) -> None:
        clock = [200.0]
        self._write_config(False)
        self._write_aliases({"alt_x": "main_a"})

        with (
            patch.dict(os.environ, {"ASTRBOT_ROOT": str(self.root)}),
            patch.object(identity_module.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(identity_module, "_IDENTITY_CACHE_TTL_SECONDS", 10.0),
        ):
            identity_module.clear_identity_cache()
            self.assertEqual("alt_x", identity_module.canonical_user_id("alt_x"))

            # Explicit clear_identity_cache() refreshes immediately within TTL.
            self._write_config(True)
            identity_module.clear_identity_cache()
            self.assertEqual("main_a", identity_module.canonical_user_id("alt_x"))

            # save_identity_aliases() refreshes immediately without waiting for TTL.
            identity_module.save_identity_aliases({"alt_x": "main_b"})
            self.assertEqual("main_b", identity_module.canonical_user_id("alt_x"))

            # Legacy test helper reset via dict.update(...) invalidates TTL immediately.
            self._write_config(False)
            identity_module._CONFIG_CACHE.update({"mtime": None, "enabled": False})
            self.assertEqual("alt_x", identity_module.canonical_user_id("alt_x"))

    def test_astrbot_data_path_and_env_root_switch_cache_behavior(self) -> None:
        clock = [300.0]
        fake_calls = [0]
        fake_root_a = self.root / "env_a" / "data"
        fake_root_b = self.root / "env_b" / "data"
        fake_root_a.mkdir(parents=True, exist_ok=True)
        fake_root_b.mkdir(parents=True, exist_ok=True)

        fake_mod = types.ModuleType("astrbot.core.utils.astrbot_path")

        def get_data_path_a() -> str:
            fake_calls[0] += 1
            return str(fake_root_a)

        fake_mod.get_astrbot_data_path = get_data_path_a  # type: ignore[attr-defined]

        with (
            patch.dict(sys.modules, {"astrbot.core.utils.astrbot_path": fake_mod}),
            patch.object(identity_module.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(identity_module, "_IDENTITY_CACHE_TTL_SECONDS", 5.0),
        ):
            identity_module.clear_identity_cache()
            first = identity_module._resolve_astrbot_data_root()
            for _ in range(100):
                self.assertEqual(first, identity_module._resolve_astrbot_data_root())
            self.assertEqual(1, fake_calls[0], "get_astrbot_data_path must be cached within TTL")

            # Past TTL -> refreshes once.
            clock[0] = 306.0
            self.assertEqual(first, identity_module._resolve_astrbot_data_root())
            self.assertEqual(2, fake_calls[0])

            # Swapping callable invalidates immediately without waiting for TTL.
            fake_mod.get_astrbot_data_path = lambda: str(fake_root_b)  # type: ignore[attr-defined]
            second = identity_module._resolve_astrbot_data_root()
            self.assertEqual(os.path.realpath(str(fake_root_b)), second)


class VectorSearchArgpartitionTopKTests(unittest.TestCase):
    """P1: NumPy argpartition Top-K matches brute-force exact ranking across all edge cases."""

    @staticmethod
    def _make_block(
        vectors: list[list[float]],
        *,
        dtype: str = "<f4",
        ids: list[str] | None = None,
        types_list: list[str] | None = None,
    ) -> vector_search.VectorBlock:
        dim = len(vectors[0]) if vectors else 0
        code = {"<f2": "e", "<f4": "f", "<f8": "d"}[dtype]
        refs = tuple(
            vector_search.VectorRef(
                memory_id=ids[i] if ids is not None else f"mem_{i:05d}",
                text_hash="h",
                updated_at="t",
                memory_type=types_list[i] if types_list is not None else "fact",
            )
            for i in range(len(vectors))
        )
        raw = b"".join(struct.pack(f"<{dim}{code}", *vec) for vec in vectors)
        return vector_search.VectorBlock(refs, raw, dim, dtype=dtype)

    def test_edge_cases_k0_k1_k_ge_n_empty_ties_clamping_and_nonfinite(self) -> None:
        np = vector_search._numpy()
        self.assertIsNotNone(np, "numpy is required to test argpartition fast path")

        # Empty block & zero-dimension block
        empty_block = vector_search.VectorBlock((), b"", 4)
        self.assertEqual([], vector_search.block_top_k(empty_block, [1.0, 0.0, 0.0, 0.0], top_k=5))
        zero_dim = vector_search.VectorBlock((vector_search.VectorRef("m0", "h", "t"),), b"", 0)
        self.assertEqual([], vector_search.block_top_k(zero_dim, [1.0], top_k=5))

        # Construct scores with ties at cutoff, clamped >1.0 / <-1.0 ties, NaN, +inf, -inf
        refs = tuple(
            vector_search.VectorRef(f"id_{name}", "h", "t", "fact", ())
            for name in ("z9", "a1", "m5", "b2", "c3", "d4", "e5", "f6", "g7", "h8")
        )
        raw_arr = np.array(
            [
                1.0004,       # id_z9 -> clamps to 1.0
                1.0001,       # id_a1 -> clamps to 1.0 (must beat id_z9 on tie!)
                0.8,          # id_m5 -> tied at 0.8
                0.8,          # id_b2 -> tied at 0.8 (must beat id_m5 & id_c3!)
                0.8,          # id_c3 -> tied at 0.8
                float("nan"), # id_d4 -> excluded
                float("inf"), # id_e5 -> excluded
                -float("inf"),# id_f6 -> excluded
                -1.2,         # id_g7 -> clamps to -1.0
                0.5,          # id_h8
            ],
            dtype=np.float32,
        )
        raw_list = raw_arr.tolist()

        for top_k in (-1, 0, 1, 2, 3, 4, 5, 10, 50):
            for threshold in (
                -2.0,
                -1.0,
                0.5,
                0.50000001,  # NEP-50 float32 boundary test! float(f32(0.5)) < 0.50000001
                0.8,
                1.0,
                1.0002,
                float("nan"),
                float("inf"),
                -float("inf"),
            ):
                expected = _brute_force_top_k(raw_list, refs, top_k=top_k, threshold=threshold)
                actual = vector_search._select_top_k_numpy(
                    raw_arr, refs, top_k=top_k, threshold=threshold
                )
                self.assertEqual(
                    expected,
                    actual,
                    f"mismatch for top_k={top_k} threshold={threshold}: expected={expected} actual={actual}",
                )

        # All-tied scores: must return lexicographically smallest memory_ids
        all_tied = np.full(64, 0.75, dtype=np.float32)
        shuffled_ids = [f"m_{i:03d}" for i in range(64)]
        random.Random(42).shuffle(shuffled_ids)
        tied_refs = tuple(vector_search.VectorRef(mid, "h", "t", "fact", ()) for mid in shuffled_ids)
        self.assertEqual(
            _brute_force_top_k(all_tied.tolist(), tied_refs, top_k=7, threshold=0.5),
            vector_search._select_top_k_numpy(all_tied, tied_refs, top_k=7, threshold=0.5),
        )

    def test_dtypes_views_filters_and_pure_python_fallback_exact(self) -> None:
        rng = random.Random(20261211)
        dim = 64
        n_rows = 700
        vecs = []
        ids = []
        types_list = []
        for idx in range(n_rows):
            v = [rng.gauss(0.0, 1.0) for _ in range(dim)]
            norm = math.hypot(*v) or 1.0
            vecs.append([x / norm for x in v])
            ids.append(f"rec_{n_rows - idx:04d}")
            types_list.append("summary" if idx % 5 == 0 else "fact")
        query = [rng.gauss(0.0, 1.0) for _ in range(dim)]
        qnorm = math.hypot(*query) or 1.0
        query = [x / qnorm for x in query]

        for dtype in ("<f2", "<f4", "<f8"):
            block = self._make_block(vecs, dtype=dtype, ids=ids, types_list=types_list)
            slice_idx = list(range(50, 620))
            fancy_idx = [i for i in range(n_rows) if i % 7 != 2]
            slice_view = vector_search.VectorBlock.from_view(
                tuple(block.refs[i] for i in slice_idx), block, slice_idx
            )
            fancy_view = vector_search.VectorBlock.from_view(
                tuple(block.refs[i] for i in fancy_idx), block, fancy_idx
            )

            # Harsh filter that rejects 95% of candidates, exercising progressive window expansion.
            harsh_filter = lambda ref: int(ref.memory_id.split("_")[1]) % 20 == 0
            for candidate_block in (block, slice_view, fancy_view):
                full_scores = vector_search.block_scores(candidate_block, query)
                for top_k in (1, 8, 25, n_rows + 10):
                    for excluded, rfilt in (
                        (frozenset(), None),
                        (frozenset({"summary"}), None),
                        (frozenset({"summary"}), harsh_filter),
                    ):
                        expected = _brute_force_top_k(
                            full_scores,
                            candidate_block.refs,
                            top_k=top_k,
                            threshold=-0.1,
                            excluded_types=excluded,
                            ref_filter=rfilt,
                        )
                        actual = vector_search.block_top_k(
                            candidate_block,
                            query,
                            top_k=top_k,
                            threshold=-0.1,
                            excluded_types=excluded,
                            ref_filter=rfilt,
                        )
                        self.assertEqual(expected, actual)

        # Verify clean fallback when NumPy is unavailable
        f4_block = self._make_block(vecs[:80], dtype="<f4", ids=ids[:80], types_list=types_list[:80])
        with patch.object(vector_search, "_numpy", return_value=None):
            py_scores = vector_search.block_scores(f4_block, query)
            expected_py = _brute_force_top_k(py_scores, f4_block.refs, top_k=10, threshold=-0.2)
            actual_py = vector_search.block_top_k(f4_block, query, top_k=10, threshold=-0.2)
        self.assertEqual(expected_py, actual_py)

    def test_large_4096d_matrix_exact_and_search_skips_full_tolist(self) -> None:
        np = vector_search._numpy()
        self.assertIsNotNone(np)

        rng = np.random.default_rng(777)
        rows, dim = 2048, 4096
        mat = rng.standard_normal((rows, dim), dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        mat = (mat / np.maximum(norms, 1e-12)).astype(np.float16)
        query_arr = rng.standard_normal(dim, dtype=np.float32)
        query_arr = query_arr / np.linalg.norm(query_arr)
        query = query_arr.tolist()
        refs = tuple(
            vector_search.VectorRef(f"m4096_{i:05d}", "h", "t", "fact", ())
            for i in range(rows)
        )
        block = vector_search.VectorBlock(refs, b"", dim, dtype="<f2", matrix=mat)

        expected = _brute_force_top_k(
            vector_search.block_scores(block, query), refs, top_k=16, threshold=0.0
        )
        actual = vector_search.block_top_k(block, query, top_k=16, threshold=0.0)
        self.assertEqual(expected, actual)
        self.assertGreater(len(actual), 0)

        # End-to-end search_embeddings_sync: unpatched path uses block_top_k (not full block_scores).
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "vec_topk.db")
            store.initialize()
            try:
                now_ctx = SessionContext(
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                    session_id="qq:FriendMessage:u1",
                )
                with store._lock, store._conn:
                    for idx, vec in enumerate(
                        ([1.0, 0.0, 0.0, 0.0], [0.8, 0.6, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0])
                    ):
                        rec = MemoryRecord(
                            id=f"mem_e2e_{idx}",
                            scope="private",
                            session_id=now_ctx.session_id,
                            platform="qq",
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            content=f"memory content {idx}",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            owner_bot_id="b1",
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings"
                            "(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (
                                rec.id,
                                "prov_test",
                                memory_embedding_text_hash(rec),
                                len(vec),
                                _pack_embedding_vector(vec),
                                rec.created_at,
                                rec.created_at,
                            ),
                        )
                rev = store._memory_revision_sync()
                top_k_called = [0]
                orig_top_k = vector_search.block_top_k

                def spy_top_k(*args: Any, **kwargs: Any) -> Any:
                    top_k_called[0] += 1
                    return orig_top_k(*args, **kwargs)

                with patch.object(vector_search, "block_top_k", side_effect=spy_top_k):
                    memories, scores, _info = vector_search.search_embeddings_sync(
                        store=store,
                        provider_id="prov_test",
                        query=[1.0, 0.0, 0.0, 0.0],
                        expected_revision=rev,
                        authorization_key=("u1",),
                        eligible=lambda _m: True,
                        include_pending=False,
                        top_k=2,
                        threshold=0.1,
                        batch_size=64,
                        max_text_chars=800,
                        selection_time=1.0,
                        cancelled=SimpleNamespace(is_set=lambda: False),
                    )
                self.assertEqual(["mem_e2e_0", "mem_e2e_1"], [m.id for m in memories])
                self.assertGreaterEqual(top_k_called[0], 1)
                self.assertAlmostEqual(1.0, scores["mem_e2e_0"], places=5)
                self.assertAlmostEqual(0.8, scores["mem_e2e_1"], places=5)

                # Patched block_scores compatibility: custom test hooks still trigger cleanly.
                hook_called = [0]
                orig_scores = vector_search.block_scores

                def spy_scores(blk: vector_search.VectorBlock, q: list[float]) -> list[float]:
                    hook_called[0] += 1
                    return orig_scores(blk, q)

                with patch.object(vector_search, "block_scores", side_effect=spy_scores):
                    memories2, _scores2, _info2 = vector_search.search_embeddings_sync(
                        store=store,
                        provider_id="prov_test",
                        query=[1.0, 0.0, 0.0, 0.0],
                        expected_revision=rev,
                        authorization_key=("u1",),
                        eligible=lambda _m: True,
                        include_pending=False,
                        top_k=2,
                        threshold=0.1,
                        batch_size=64,
                        max_text_chars=800,
                        selection_time=1.0,
                        cancelled=SimpleNamespace(is_set=lambda: False),
                    )
                self.assertEqual(["mem_e2e_0", "mem_e2e_1"], [m.id for m in memories2])
                self.assertGreaterEqual(hook_called[0], 1)
            finally:
                store.close()


class MaintenanceBarrierLogHygieneTests(unittest.IsolatedAsyncioTestCase):
    """P2: maintenance barrier active emits 0 routine WARN; real errors still WARN."""

    def _make_service(self, tmp_dir: str) -> MemoryCompanionService:
        service = MemoryCompanionService(
            context=None,
            config={
                "memory_summary": {
                    "auto_drain_enabled": True,
                    "auto_drain_startup_delay_seconds": 10,
                    "auto_drain_interval_minutes": 10,
                    "recovery_enabled": True,
                    "recovery_startup_delay_seconds": 0,
                    "recovery_poll_interval_seconds": 5,
                },
                "maintenance": {
                    "wal_checkpoint_enabled": True,
                    "wal_checkpoint_interval_seconds": 60,
                    "auto_schedule_enabled": True,
                    "auto_startup_delay_seconds": 5,
                    "auto_interval_hours": 1,
                },
            },
            plugin_root=Path(ROOT),
            data_dir=Path(tmp_dir),
        )
        return service

    def test_is_maintenance_barrier_error_classification(self) -> None:
        self.assertTrue(
            MemoryCompanionService._is_maintenance_barrier_error(
                sqlite3.OperationalError("database is busy (maintenance barrier active)")
            )
        )
        self.assertTrue(
            MemoryCompanionService._is_maintenance_barrier_error(
                sqlite3.OperationalError("database maintenance barrier active")
            )
        )
        wrapped = RuntimeError("outer failure")
        wrapped.__cause__ = sqlite3.OperationalError("database is busy (maintenance barrier active)")
        self.assertTrue(MemoryCompanionService._is_maintenance_barrier_error(wrapped))

        # Genuine errors / timeouts must NOT be suppressed.
        self.assertFalse(
            MemoryCompanionService._is_maintenance_barrier_error(
                sqlite3.OperationalError("database is locked")
            )
        )
        self.assertFalse(
            MemoryCompanionService._is_maintenance_barrier_error(
                TimeoutError("maintenance barrier timeout")
            )
        )
        self.assertFalse(
            MemoryCompanionService._is_maintenance_barrier_error(RuntimeError("disk I/O error"))
        )

    async def test_acl_reconcile_loop_quiets_barrier_rate_limits_info_and_warns_on_real_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = self._make_service(tmp)
            try:
                clock = [1000.0]
                barrier_exc = sqlite3.OperationalError("database is busy (maintenance barrier active)")
                real_exc = TimeoutError("reconcile query timed out")
                steps = iter(
                    [
                        (1000.0, barrier_exc),  # routine -> DEBUG
                        (1015.0, barrier_exc),  # routine -> DEBUG
                        (1065.0, barrier_exc),  # prolonged (>=60s) -> INFO
                        (1080.0, barrier_exc),  # rate-limited -> DEBUG (not another INFO)
                        (1090.0, real_exc),     # actual timeout -> WARN
                    ]
                )

                async def fake_run_store_sync(_fn: Any) -> dict[str, Any]:
                    ts, exc = next(steps)
                    clock[0] = ts
                    raise exc

                sleeps = [0]

                async def fake_sleep(_seconds: float) -> None:
                    sleeps[0] += 1
                    if sleeps[0] >= 6:
                        service._closing = True

                debugs: list[str] = []
                infos: list[str] = []
                warns: list[str] = []

                with (
                    patch.object(service, "_run_store_sync", side_effect=fake_run_store_sync),
                    patch.object(service_module.asyncio, "sleep", side_effect=fake_sleep),
                    patch.object(service_module.time, "monotonic", side_effect=lambda: clock[0]),
                    patch.object(
                        service_module.logger,
                        "debug",
                        side_effect=lambda msg, *a, **k: debugs.append(msg % a if a else str(msg)),
                    ),
                    patch.object(
                        service_module.logger,
                        "info",
                        side_effect=lambda msg, *a, **k: infos.append(msg % a if a else str(msg)),
                    ),
                    patch.object(
                        service_module.logger,
                        "warning",
                        side_effect=lambda msg, *a, **k: warns.append(msg % a if a else str(msg)),
                    ),
                ):
                    await service._acl_projection_reconcile_loop()

                self.assertEqual(3, len([m for m in debugs if "维护屏障" in m]), f"debugs={debugs}")
                self.assertEqual(1, len([m for m in infos if "维护屏障" in m]), f"infos={infos}")
                self.assertEqual(1, len(warns), f"only real timeout may WARN, got warns={warns}")
                self.assertIn("reconcile query timed out", warns[0])
                self.assertFalse(any("maintenance barrier active" in w for w in warns))
            finally:
                service.close()

    async def test_summary_drain_wal_and_recovery_loops_emit_zero_warn_during_barrier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = self._make_service(tmp)
            try:
                barrier_exc = sqlite3.OperationalError("database is busy (maintenance barrier active)")
                debugs: list[str] = []
                warns: list[str] = []

                def rec_debug(msg: str, *a: Any, **k: Any) -> None:
                    debugs.append(msg % a if a else str(msg))

                def rec_warn(msg: str, *a: Any, **k: Any) -> None:
                    warns.append(msg % a if a else str(msg))

                # 1. WAL checkpoint loop under barrier
                wal_sleeps = [0]

                async def wal_sleep(_s: float) -> None:
                    wal_sleeps[0] += 1
                    if wal_sleeps[0] >= 2:
                        service._closing = True

                with (
                    patch.object(service.store, "wal_checkpoint_truncate", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service_module.asyncio, "sleep", side_effect=wal_sleep),
                    patch.object(service_module.logger, "debug", side_effect=rec_debug),
                    patch.object(service_module.logger, "warning", side_effect=rec_warn),
                ):
                    await service._wal_checkpoint_loop()
                self.assertEqual("scheduled", service._wal_checkpoint_status["state"])
                self.assertEqual("", service._wal_checkpoint_status["last_error"])

                # 2. Summary drain loop: barrier on orphan clean, distill, AND per-session summarize
                service._closing = False
                drain_sleeps = [0]

                async def drain_sleep(seconds: float) -> None:
                    drain_sleeps[0] += 1
                    if seconds >= 60 and drain_sleeps[0] >= 2:
                        service._closing = True

                dummy_ctx = SessionContext(
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    session_id="qq:FriendMessage:u1",
                )
                with (
                    patch.object(service.store, "close_orphan_retry_batches", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service, "auto_distill_core_memory", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(
                        service.store,
                        "list_summary_backlog_sessions",
                        new=AsyncMock(return_value=[{"session_id": "qq:FriendMessage:u1", "scope": "private", "bot_id": "b1"}]),
                    ),
                    patch.object(service, "_enrich_backlog_summary_context", new=AsyncMock(return_value=dummy_ctx)),
                    patch.object(service, "maybe_summarize_session", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service_module.asyncio, "sleep", side_effect=drain_sleep),
                    patch.object(service_module.logger, "debug", side_effect=rec_debug),
                    patch.object(service_module.logger, "warning", side_effect=rec_warn),
                ):
                    await service._summary_drain_dispatch_loop()
                self.assertEqual("scheduled", service._summary_drain_status["state"])
                self.assertEqual("", service._summary_drain_status["last_error"])

                # 3. Summary drain loop: barrier at outer list_summary_backlog_sessions
                service._closing = False
                drain_sleeps[0] = 0
                with (
                    patch.object(service.store, "close_orphan_retry_batches", new=AsyncMock(return_value=0)),
                    patch.object(service, "auto_distill_core_memory", new=AsyncMock(return_value={})),
                    patch.object(service.store, "list_summary_backlog_sessions", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service_module.asyncio, "sleep", side_effect=drain_sleep),
                    patch.object(service_module.logger, "debug", side_effect=rec_debug),
                    patch.object(service_module.logger, "warning", side_effect=rec_warn),
                ):
                    await service._summary_drain_dispatch_loop()
                self.assertEqual("scheduled", service._summary_drain_status["state"])

                # 4. Summary recovery loop under barrier
                service._closing = False
                rec_sleeps = [0]

                async def recovery_sleep(_s: float) -> None:
                    rec_sleeps[0] += 1
                    if rec_sleeps[0] >= 1:
                        service._closing = True

                with (
                    patch.object(service, "recover_transient_quarantined_batches", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service.store, "summary_recovery_sessions", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service_module.asyncio, "sleep", side_effect=recovery_sleep),
                    patch.object(service_module.logger, "debug", side_effect=rec_debug),
                    patch.object(service_module.logger, "warning", side_effect=rec_warn),
                ):
                    await service._summary_recovery_loop()

                # 5. Lifecycle maintenance dispatch loop under barrier
                service._closing = False
                life_sleeps = [0]

                async def life_sleep(_s: float) -> None:
                    life_sleeps[0] += 1
                    if life_sleeps[0] >= 2:
                        service._closing = True

                with (
                    patch.object(service, "sleep_maintenance", new=AsyncMock(side_effect=barrier_exc)),
                    patch.object(service_module.asyncio, "sleep", side_effect=life_sleep),
                    patch.object(service_module.logger, "debug", side_effect=rec_debug),
                    patch.object(service_module.logger, "warning", side_effect=rec_warn),
                ):
                    await service._lifecycle_maintenance_dispatch_loop()
                self.assertEqual("scheduled", service._maintenance_dispatch_status["state"])

                self.assertEqual([], warns, f"maintenance barrier active must emit 0 WARN, got {warns}")
                self.assertGreaterEqual(
                    len([m for m in debugs if "维护屏障" in m]),
                    6,
                    f"expected DEBUG backoff logs across background loops, got {debugs}",
                )
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()

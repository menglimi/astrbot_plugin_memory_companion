# -*- coding: utf-8 -*-
"""CI red-line guards: float16 / float32 / float64 / JSON vector precision & transcoding regressions.

Deep boundary verification for ``core/store.py`` and ``core/vector_search.py``:
- Scale-invariant overflow (>60000, 1e300, float32 1e50) and subnormal underflow (<1e-2, 1e-8, 1e-300, float32 1e-50).
- 1536D mixed-format (float16 + float32 + float64 + JSON) cosine recall ranking consistency (top-k error < 0.001).
- Strip-scoring (>512 rows) and zero-copy slice / non-contiguous index views in both NumPy & pure-Python backends.
- Corrupted, zero-dim, negative-dim, truncated, non-finite, boolean, and UTF-8 JSON-in-BLOB resilience.
- Exact ``database_health_snapshot`` row/byte accounting (including with corrupt rows) and transcode idempotency.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import vector_search
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
    utc_now,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    _pack_embedding_vector,
    _unpack_embedding_vector,
    detect_embedding_blob_precision,
    normalize_vector_precision,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _cosine(a: list[float], b: list[float]) -> float:
    na = math.hypot(*a)
    nb = math.hypot(*b)
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return math.fsum(x * y for x, y in zip(a, b)) / (na * nb)


def _make_record(mid: str, *, content: str = "", lifecycle: str = "stable_memory") -> MemoryRecord:
    return MemoryRecord(
        id=mid,
        memory_type="fact",
        scope="group",
        platform="qq",
        session_id="qq:GroupMessage:g1",
        group_id="g1",
        owner_bot_id="b1",
        subject=EntityRef(kind="user", id="u1", name="用户"),
        object=EntityRef(kind="group", id="g1", name="群"),
        content=content or f"向量精度边界测试 {mid}",
        visibility="group_public",
        lifecycle=lifecycle,
        metadata={"owner_bot_id": "b1", "persona_id": "p1"},
    ).ensure_defaults()


class Float16CodecAndScoringGuardTests(unittest.TestCase):
    """Pure codec, batch-normalization, and strip-scoring boundary guards (zero DB setup overhead)."""

    def test_pack_unpack_extreme_dynamic_range_and_subnormal_guards(self) -> None:
        base_dir = [(-1.0 if i % 2 else 1.0) * (i + 1) for i in range(64)]

        # float16: overflow (>60000, 65504, 65505, 1e5, 1e300), boundaries, and subnormal underflow (<1e-2, 1e-8, 1e-300)
        f16_scales = (
            1e300,
            1e5,
            65505.0 / 64.0,
            65504.0 / 64.0,
            60000.0 / 64.0,
            1.0 / 64.0,
            1e-2 / 64.0,
            9.9e-3 / 64.0,
            1e-5 / 64.0,
            1e-8 / 64.0,
            1e-300 / 64.0,
        )
        for scale in f16_scales:
            vec = [x * scale for x in base_dir]
            packed = _pack_embedding_vector(vec, precision="float16")
            self.assertEqual(len(vec) * 2, len(packed))
            self.assertEqual("float16", detect_embedding_blob_precision(len(packed), len(vec)))
            unpacked = _unpack_embedding_vector(packed, dimension=len(vec))
            self.assertEqual(len(vec), len(unpacked))
            self.assertTrue(all(math.isfinite(x) for x in unpacked), f"non-finite for scale={scale}")
            self.assertAlmostEqual(1.0, _cosine(vec, unpacked), delta=1e-3, msg=f"scale={scale}")

        # float32: extreme legacy float64 magnitudes (>1e35 overflow / <1e-35 underflow) must not crash or zero out
        for scale in (1e50, 1e-50):
            vec = [x * scale for x in base_dir]
            packed = _pack_embedding_vector(vec, precision="float32")
            self.assertEqual(len(vec) * 4, len(packed))
            unpacked = _unpack_embedding_vector(packed, dimension=len(vec))
            self.assertTrue(all(math.isfinite(x) for x in unpacked))
            self.assertAlmostEqual(1.0, _cosine(vec, unpacked), delta=1e-5, msg=f"f32 scale={scale}")

        # Non-finite mixed with huge finite value must pack without OverflowError in both float16 & float32
        for prec, elem_bytes in (("float16", 2), ("float32", 4)):
            packed = _pack_embedding_vector([1e100, float("nan"), float("-inf"), 1.0], precision=prec)
            self.assertEqual(4 * elem_bytes, len(packed))
            norm_bytes, err = vector_search._normalized_bytes(packed, 4, target_dtype="<f2")
            self.assertEqual(b"", norm_bytes)
            self.assertEqual("embedding_invalid", err)

        # Boolean inputs must be excluded rather than coerced into 1.0/0.0
        self.assertEqual(b"", _pack_embedding_vector([True, False], precision="float16"))
        self.assertEqual([], _unpack_embedding_vector("[true, false, 1.0]", dimension=3))

        # Precision alias normalization
        for alias in ("float16", "f16", "fp16", "HALF", "16"):
            self.assertEqual("float16", normalize_vector_precision(alias))
        for alias in ("float32", "f32", "fp32", "single", "32", "unknown", ""):
            self.assertEqual("float32", normalize_vector_precision(alias))

    def test_corrupted_zero_dim_truncated_and_json_in_blob_resilience(self) -> None:
        # Corrupted / truncated / zero-dim / negative-dim inputs never crash and return empty/invalid
        bad_cases = (
            (b"", 4, "embedding_invalid"),
            (b"\x01\x02\x03", 4, "embedding_invalid"),
            (b"\x00" * 7, 4, "embedding_invalid"),
            (b"\x00" * 10, 4, "embedding_invalid"),
            ("{not-a-list}", 4, "embedding_invalid"),
            ("[1.0, 'bad', 2.0, 3.0]", 4, "embedding_invalid"),
            ("[1.0, 2.0]", 4, "embedding_dim_mismatch"),
            (struct.pack("<4e", 0.0, 0.0, 0.0, 0.0), 4, "embedding_invalid"),
        )
        for raw, dim, expected_err in bad_cases:
            norm_bytes, err = vector_search._normalized_bytes(raw, dim, target_dtype="<f2")
            self.assertEqual(b"", norm_bytes)
            self.assertEqual(expected_err, err)

        # Zero / negative dimension guards
        self.assertEqual("", detect_embedding_blob_precision(8, 0))
        self.assertEqual("", detect_embedding_blob_precision(8, -4))
        self.assertEqual([], _unpack_embedding_vector(b"\x00" * 8, dimension=-4))

        # UTF-8 JSON stored inside BLOB column must unpack & normalize cleanly in both helpers
        json_blob = json.dumps([3.0, 4.0, 0.0]).encode("utf-8")
        unpacked = _unpack_embedding_vector(json_blob, dimension=3)
        self.assertEqual([3.0, 4.0, 0.0], unpacked)
        norm_bytes, err = vector_search._normalized_bytes(json_blob, 3, target_dtype="<f2")
        self.assertEqual("", err)
        self.assertEqual(6, len(norm_bytes))
        norm_vec = list(struct.unpack("<3e", norm_bytes))
        self.assertAlmostEqual(0.6, norm_vec[0], delta=2e-3)
        self.assertAlmostEqual(0.8, norm_vec[1], delta=2e-3)

        # Batch normalization with mixed valid + NaN + zero rows isolates invalid rows cleanly
        np = vector_search._numpy()
        if np is not None:
            blobs = [
                _pack_embedding_vector([3.0, 4.0, 0.0, 0.0], precision="float16"),
                struct.pack("<4e", float("nan"), 1.0, 0.0, 0.0),
                struct.pack("<4e", 0.0, 0.0, 0.0, 0.0),
                struct.pack("<4e", 6e-8, 6e-8, 0.0, 0.0),  # raw external float16 subnormal
            ]
            out_slices, errs = vector_search._normalize_blob_batch(
                blobs, 4, np, input_dtype="<f2", target_dtype="<f2"
            )
            self.assertEqual(["", "embedding_invalid", "embedding_invalid", ""], errs)
            self.assertIsNotNone(out_slices[0])
            self.assertIsNone(out_slices[1])
            self.assertIsNone(out_slices[2])
            self.assertIsNotNone(out_slices[3])
            subnormal_norm = list(struct.unpack("<4e", bytes(out_slices[3])))
            self.assertAlmostEqual(math.sqrt(0.5), subnormal_norm[0], delta=2e-3)

    def test_float16_strip_scoring_and_zero_copy_views_over_512_rows(self) -> None:
        """Exercise >_SCORE_STRIP_ROWS (512) float16 scoring on full blocks, slice views, and fancy-index views."""
        rng = random.Random(20261207)
        dim = 64
        row_count = 600  # strictly > vector_search._SCORE_STRIP_ROWS (512)
        query = [rng.gauss(0.0, 1.0) for _ in range(dim)]
        q_norm = math.hypot(*query)
        query = [x / q_norm for x in query]

        refs = []
        raw_norm_vecs: list[list[float]] = []
        chunks: list[bytes] = []
        for idx in range(row_count):
            v = [rng.gauss(0.0, 1.0) for _ in range(dim)]
            vn = math.hypot(*v)
            u = [x / vn for x in v]
            raw_norm_vecs.append(u)
            chunks.append(struct.pack(f"<{dim}e", *u))
            refs.append(vector_search.VectorRef(f"r-{idx:04d}", "th", "t", "fact", ()))

        root = vector_search.VectorBlock(tuple(refs), b"".join(chunks), dim, dtype="<f2")
        expected_all = [_cosine(query, u) for u in raw_norm_vecs]

        # Contiguous slice view (>512 rows) and non-contiguous fancy-index view (>512 rows)
        slice_indices = list(range(20, 580))  # 560 contiguous rows -> becomes slice(20, 580)
        fancy_indices = [i for i in range(row_count) if i % 10 != 3]  # 540 non-contiguous rows -> int32 ndarray
        slice_view = vector_search.VectorBlock.from_view(tuple(refs[i] for i in slice_indices), root, slice_indices)
        fancy_view = vector_search.VectorBlock.from_view(tuple(refs[i] for i in fancy_indices), root, fancy_indices)

        self.assertIsInstance(slice_view.row_indices, slice)
        self.assertFalse(isinstance(fancy_view.row_indices, slice))
        self.assertLess(slice_view.owned_bytes, root.owned_bytes)
        self.assertLess(fancy_view.owned_bytes, root.owned_bytes)

        for python_only in (False, True):
            ctx = patch.object(vector_search, "_numpy", return_value=None) if python_only else nullcontext()
            with ctx:
                full_scores = vector_search.block_scores(root, query)
                slice_scores = vector_search.block_scores(slice_view, query)
                fancy_scores = vector_search.block_scores(fancy_view, query)

            self.assertEqual(row_count, len(full_scores))
            self.assertLess(max(abs(a - b) for a, b in zip(expected_all, full_scores)), 5e-3)
            self.assertLess(
                max(abs(expected_all[i] - sc) for i, sc in zip(slice_indices, slice_scores)),
                5e-3,
            )
            self.assertLess(
                max(abs(expected_all[i] - sc) for i, sc in zip(fancy_indices, fancy_scores)),
                5e-3,
            )


class Float16StoreIntegrationGuardTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end mixed-precision recall, diagnostics accounting, and transcode idempotency guards."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(Path(self._tmp.name) / "vec_f16_guards.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.ctx = SessionContext(
            scope="group",
            platform="qq",
            user_id="u1",
            group_id="g1",
            bot_id="b1",
            persona_id="p1",
            session_id="qq:GroupMessage:g1",
        )

    async def test_mixed_1536d_pool_recall_consistency_and_runtime_precision_switch(self) -> None:
        rng = random.Random(20261206)
        dim = 1536
        query = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
        q_norm = math.hypot(*query)
        query = [x / q_norm for x in query]

        # 36 vectors across all 4 formats (9 per format -> exercises >=8 SIMD batch path per dtype)
        # Top-10 are explicitly spaced in cosine similarity so ranking is deterministic.
        raw_vecs: list[list[float]] = []
        for idx in range(36):
            v = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
            vn = math.hypot(*v)
            v = [x / vn for x in v]
            if idx < 10:
                alpha = 0.96 - idx * 0.04
                v = [alpha * qi + (1.0 - alpha) * vi for qi, vi in zip(query, v)]
            raw_vecs.append(v)

        formats = ("float16", "float32", "float64", "json")
        now = datetime.now(timezone.utc).isoformat()
        with self.store._lock, self.store._conn:
            for idx, vec in enumerate(raw_vecs):
                rec = _make_record(f"d1536-{idx:03d}")
                self.store._insert_memory_sync(rec, _commit=False)
                fmt = formats[idx % len(formats)]
                if fmt == "float64":
                    payload: bytes | str = struct.pack(f"<{dim}d", *vec)
                elif fmt == "float32":
                    payload = _pack_embedding_vector(vec, precision="float32")
                elif fmt == "float16":
                    payload = _pack_embedding_vector(vec, precision="float16")
                else:
                    payload = json.dumps(vec)
                self.store._conn.execute(
                    """INSERT INTO memory_embeddings(
                           memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                       ) VALUES (?, 'test', ?, ?, ?, ?, ?)""",
                    (rec.id, memory_embedding_text_hash(rec, max_chars=1200), dim, payload, now, now),
                )

        # Float64 ground truth top-10
        expected = sorted(
            ((_cosine(query, vec), f"d1536-{idx:03d}") for idx, vec in enumerate(raw_vecs)),
            key=lambda item: (-item[0], item[1]),
        )[:10]
        expected_ids = [mid for _, mid in expected]

        provider = SimpleNamespace(get_embedding=AsyncMock(return_value=query))
        engine = RetrievalEngine(
            self.store,
            VisibilityPolicy(),
            embedding_enabled=True,
            embedding_provider=provider,
            embedding_provider_id="test",
            embedding_candidate_limit=64,
            embedding_top_k=10,
            embedding_score_threshold=-1.0,
            knowledge_graph_enabled=False,
        )

        # 1. float32 runtime corpus
        self.store.vector_storage_precision = "float32"
        m32, s32, info32 = await engine._embedding_candidate_memories("1536维召回", self.ctx, include_pending=False)
        self.assertEqual("float32", info32["embedding_vector_precision"])
        self.assertEqual(expected_ids, [m.id for m in m32])
        for exp_score, mid in expected:
            self.assertLess(abs(exp_score - s32[mid]), 1e-3, f"f32 score drift on {mid}")
        c32 = self.store._vector_corpus_cache[("test", dim, False, 1200, "float32")]
        f32_bytes = sum(b.matrix.nbytes for b in c32.vector_blocks)

        # 2. Switch to float16 runtime corpus -> halves matrix memory & keeps top-10 error < 0.001
        self.store.vector_storage_precision = "float16"
        m16, s16, info16 = await engine._embedding_candidate_memories("1536维召回", self.ctx, include_pending=False)
        self.assertEqual("float16", info16["embedding_vector_precision"])
        self.assertFalse(info16["embedding_cache_hit"])
        self.assertEqual(expected_ids, [m.id for m in m16])
        for exp_score, mid in expected:
            self.assertLess(abs(exp_score - s16[mid]), 1e-3, f"f16 score drift on {mid}")
        c16 = self.store._vector_corpus_cache[("test", dim, False, 1200, "float16")]
        f16_bytes = sum(b.matrix.nbytes for b in c16.vector_blocks)
        self.assertEqual(f32_bytes // 2, f16_bytes)

        # 3. Pure-Python fallback on float16 snapshot matches exact ranking & < 0.001 error
        with patch.object(vector_search, "_numpy", return_value=None):
            m16_py, s16_py, info16_py = await engine._embedding_candidate_memories(
                "1536维召回", self.ctx, include_pending=False
            )
        self.assertEqual("python_exact", info16_py["embedding_backend"])
        self.assertEqual(expected_ids, [m.id for m in m16_py])
        for exp_score, mid in expected:
            self.assertLess(abs(exp_score - s16_py[mid]), 1e-3, f"f16 python drift on {mid}")

    async def test_storage_diagnostics_accuracy_with_corrupt_rows_and_transcode_idempotency(self) -> None:
        dim = 64
        now = utc_now()
        vec = [0.1 * (k + 1) for k in range(dim)]
        huge_f64_vec = [1e50 * (k + 1) for k in range(dim)]
        json_text = json.dumps(vec)
        json_bytes_len = len(json_text.encode("utf-8"))

        with self.store._lock, self.store._conn:
            for idx in range(11):
                lifecycle = "archived" if idx == 10 else "stable_memory"
                self.store._insert_memory_sync(_make_record(f"diag-{idx:02d}", lifecycle=lifecycle), _commit=False)

            seeded = [
                ("diag-00", dim, _pack_embedding_vector(vec, precision="float32")),
                ("diag-01", dim, _pack_embedding_vector(vec, precision="float32")),
                ("diag-02", dim, _pack_embedding_vector(vec, precision="float32")),
                ("diag-03", dim, _pack_embedding_vector(vec, precision="float16")),
                ("diag-04", dim, _pack_embedding_vector(vec, precision="float16")),
                ("diag-05", dim, struct.pack(f"<{dim}d", *huge_f64_vec)),  # extreme float64 row
                ("diag-06", dim, json_text),  # valid JSON
                ("diag-07", dim, b"bad"),  # corrupt truncated BLOB
                ("diag-08", 0, b"X" * 512),  # zero-dim BLOB
                ("diag-09", dim, "{corrupt-json"),  # corrupt JSON text
                ("diag-10", dim, _pack_embedding_vector(vec, precision="float32")),  # archived orphan
            ]
            for mid, d, payload in seeded:
                self.store._conn.execute(
                    """INSERT INTO memory_embeddings(
                           memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                       ) VALUES (?, 'test', 'th', ?, ?, ?, ?)""",
                    (mid, d, payload, now, now),
                )

        self.store.vector_storage_precision = "float16"
        snap_before = await self.store.database_health_snapshot()
        emb_before = snap_before["embeddings"]

        # Exact row breakdown
        self.assertEqual(11, emb_before["total_rows"])
        self.assertEqual(1, emb_before["float64_rows"])
        self.assertEqual(4, emb_before["float32_rows"])  # diag-00..02 + archived diag-10
        self.assertEqual(2, emb_before["float16_rows"])
        self.assertEqual(2, emb_before["json_rows"])  # valid + corrupt text
        self.assertEqual(1, emb_before["archived_orphan_rows"])

        # Estimated float16 savings must NOT be distorted by corrupt/zero-dim/invalid-JSON rows:
        # 4 float32 (4 * 128 saved) + 1 float64 (384 saved) + 1 valid JSON (json_bytes_len - 128 saved)
        expected_savings_incl_archived = 4 * (dim * 2) + (dim * 6) + (json_bytes_len - dim * 2)
        self.assertEqual(expected_savings_incl_archived, emb_before["estimated_float16_savings_bytes"])
        self.assertEqual(expected_savings_incl_archived, emb_before["estimated_transcode_savings_bytes"])

        # Step 1: bounded transcode (max_rows=2) purges archived orphan and converts exactly 2 rows
        step1 = await self.store.transcode_memory_embeddings(
            target_precision="float16",
            batch_size=16,
            max_rows=2,
            purge_archived_orphans=True,
        )
        self.assertEqual(1, step1["purged_orphans"])
        self.assertEqual(2, step1["transcoded"])
        self.assertEqual(2 * dim * 2, step1["bytes_saved"])

        # Step 2: finish remaining valid rows (including extreme float64 and valid JSON), skip corrupt rows
        step2 = await self.store.transcode_memory_embeddings(
            target_precision="float16",
            batch_size=16,
            max_rows=None,
            purge_archived_orphans=True,
        )
        self.assertEqual(0, step2["purged_orphans"])
        self.assertEqual(3, step2["transcoded"])  # 1 float32 + 1 extreme float64 + 1 valid JSON
        self.assertEqual(2, step2["skipped_invalid"])  # diag-07 truncated blob + diag-09 corrupt JSON
        total_saved = step1["bytes_saved"] + step2["bytes_saved"]
        expected_active_saved = 3 * (dim * 2) + (dim * 6) + (json_bytes_len - dim * 2)
        self.assertEqual(expected_active_saved, total_saved)

        # Verify extreme float64 row survived transcode to float16 with intact direction
        f16_extreme_raw = self.store._conn.execute(
            "SELECT vector FROM memory_embeddings WHERE memory_id='diag-05'"
        ).fetchone()[0]
        self.assertEqual(dim * 2, len(f16_extreme_raw))
        self.assertAlmostEqual(
            1.0,
            _cosine(huge_f64_vec, _unpack_embedding_vector(f16_extreme_raw, dimension=dim)),
            delta=1e-3,
        )

        # Step 3: strict idempotency — re-running produces 0 writes and 0 estimated remaining savings
        step3 = await self.store.transcode_memory_embeddings(target_precision="float16")
        self.assertEqual(0, step3["transcoded"])
        self.assertEqual(0, step3["purged_orphans"])
        self.assertEqual(0, step3["bytes_before"])
        self.assertEqual(0, step3["bytes_after"])
        self.assertEqual(0, step3["bytes_saved"])
        self.assertEqual(2, step3["skipped_invalid"])

        snap_after = await self.store.database_health_snapshot()
        emb_after = snap_after["embeddings"]
        self.assertEqual(7, emb_after["float16_rows"])
        self.assertEqual(0, emb_after["float32_rows"])
        self.assertEqual(0, emb_after["float64_rows"])
        self.assertEqual(0, emb_after["estimated_float16_savings_bytes"])
        self.assertEqual(0, emb_after["estimated_transcode_savings_bytes"])

        # Step 4: bidirectional transcode float16 -> float32 (and idempotency back)
        self.store.vector_storage_precision = "float32"
        to_f32 = await self.store.transcode_memory_embeddings(target_precision="float32")
        self.assertEqual(7, to_f32["transcoded"])
        self.assertEqual(0, to_f32["bytes_saved"])  # expanding 2B -> 4B never reports negative savings
        to_f32_again = await self.store.transcode_memory_embeddings(target_precision="float32")
        self.assertEqual(0, to_f32_again["transcoded"])


if __name__ == "__main__":
    unittest.main()

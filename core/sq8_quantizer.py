"""Pure-NumPy 2-stage 8-bit Scalar Quantization (SQ8) coarse filter + exact float32 rerank.

Compresses dense embedding matrices to 1 byte/dim (``uint8`` codes + per-dim
``float32`` ``min_vals`` / ``scale``), cutting vector RAM by ~4x vs ``float32``
while guaranteeing exact Stage-2 cosine precision:
  - Stage 1: chunked vectorized SQ8 asymmetric inner-product coarse filter ->
    Top-M (default ``coarse_top_k >= 64``, tier-scaled up to 256 / custom 2048),
    bounding temporary float32 scratch buffers to <= 2 MiB per query;
  - Stage 2: exact ``float32`` cosine rerank over the Stage-1 candidates.

Zero external dependencies beyond NumPy (no FAISS required).
"""

from __future__ import annotations

from dataclasses import dataclass
import heapq
import math
import threading
import time
from typing import Any, Callable, Sequence

try:
    import numpy as np
except Exception:  # pragma: no cover - optional bare fallback
    np = None  # type: ignore[assignment]

VALID_SQ8_MODES = ("off", "auto", "sq8_rerank")
DEFAULT_SQ8_AUTO_THRESHOLD = 2000
MIN_SQ8_COARSE_TOP_K = 32
MAX_SQ8_COARSE_TOP_K = 2048
_SCRATCH_BUDGET_BYTES = 2 * 1024 * 1024  # 2 MiB cap for chunked uint8->f32 scoring

# Generous per-tier SQ8 coarse candidate counts (before Stage-2 exact float32 rerank).
TIER_SQ8_COARSE_TOP_K: dict[str, int] = {
    "eco": 64,
    "compat": 96,
    "balanced": 128,
    "turbo": 256,
}


@dataclass(frozen=True)
class Sq8SearchStats:
    """Telemetry snapshot emitted by 2-stage SQ8 coarse->exact search."""

    active: bool
    mode: str
    total_vectors: int
    coarse_candidates: int
    exact_reranked: int
    stage1_ms: float
    stage2_ms: float
    memory_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": bool(self.active),
            "mode": self.mode,
            "total_vectors": int(self.total_vectors),
            "coarse_candidates": int(self.coarse_candidates),
            "exact_reranked": int(self.exact_reranked),
            "stage1_ms": round(float(self.stage1_ms), 3),
            "stage2_ms": round(float(self.stage2_ms), 3),
            "memory_bytes": int(self.memory_bytes),
        }


def normalize_sq8_mode(value: Any, *, default: str = "auto") -> str:
    text = str(value or "").strip().lower()
    if text in VALID_SQ8_MODES:
        return text
    return default


def should_activate_sq8(
    mode: Any,
    vector_count: int,
    *,
    auto_threshold: int = DEFAULT_SQ8_AUTO_THRESHOLD,
) -> bool:
    norm = normalize_sq8_mode(mode, default="auto")
    if np is None or vector_count <= 0:
        return False
    if norm == "off":
        return False
    if norm == "sq8_rerank":
        return vector_count >= 2
    return vector_count >= max(64, int(auto_threshold or DEFAULT_SQ8_AUTO_THRESHOLD))


def _chunk_rows_for_dim(dim: int) -> int:
    row_bytes = max(4, int(dim) * 4)
    return max(64, min(2048, _SCRATCH_BUDGET_BYTES // row_bytes))


def _normalize_unit_rows_f32(mat: Any) -> Any:
    """Return L2-normalized float32 rows, skipping copies for finite unit rows and scaling extreme magnitudes safely."""
    arr = mat if (hasattr(mat, "dtype") and mat.dtype == np.float32) else np.asarray(mat, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    if arr.shape[0] == 0:
        return arr
    if np.all(np.isfinite(arr)):
        row_max = np.max(np.abs(arr), axis=1)
        if np.all((row_max > 1e-6) & (row_max <= 1.01)):
            sq = np.einsum("ij,ij->i", arr, arr)
            if not np.any(np.abs(sq - 1.0) > 1e-4):
                return arr
    clean = np.where(np.isfinite(arr), arr, 0.0)
    scales = np.max(np.abs(clean), axis=1, keepdims=True)
    safe_scales = np.where(scales > 0.0, scales, 1.0)
    scaled = clean / safe_scales
    norms = np.sqrt(np.einsum("ij,ij->i", scaled, scaled))[:, None]
    return scaled / np.where(np.isfinite(norms) & (norms > 0.0), norms, 1.0)


class PureNumpySQ8Index:
    """Per-dimension 8-bit scalar quantized vector index with incremental append."""

    def __init__(self) -> None:
        self._ids: list[str] = []
        self._dim: int = 0
        self._min_vals: Any = None  # float32[D]
        self._scale: Any = None  # float32[D] (0.0 for constant/zero-span dims)
        self._codes: Any = None  # uint8[N, D]

    @property
    def size(self) -> int:
        return len(self._ids)

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def memory_bytes(self) -> int:
        total = 0
        for arr in (self._codes, self._min_vals, self._scale):
            if arr is not None:
                total += int(arr.nbytes)
        return total

    @classmethod
    def fit(cls, ids: Sequence[str], matrix: Any) -> "PureNumpySQ8Index":
        """Fit per-dimension uint8 quantization using bounded chunked passes (<= 2 MiB scratch)."""
        if np is None:
            raise RuntimeError("numpy is required for PureNumpySQ8Index")
        raw = matrix if (hasattr(matrix, "ndim") and hasattr(matrix, "shape")) else np.asarray(matrix, dtype=np.float32)
        if getattr(raw, "ndim", 0) != 2 or int(raw.shape[0]) != len(ids):
            raise ValueError("matrix must have shape (len(ids), dim)")
        n, d = int(raw.shape[0]), int(raw.shape[1])
        index = cls()
        index._ids = [str(i) for i in ids]
        index._dim = d
        if n == 0 or d == 0:
            index._min_vals = np.zeros((d,), dtype=np.float32)
            index._scale = np.zeros((d,), dtype=np.float32)
            index._codes = np.zeros((0, d), dtype=np.uint8)
            return index

        chunk_rows = _chunk_rows_for_dim(d)
        min_vals = np.full((d,), np.inf, dtype=np.float32)
        max_vals = np.full((d,), -np.inf, dtype=np.float32)
        all_unit = True

        # Pass 1: compute L2-normalized per-dimension min/max in bounded chunks.
        for start in range(0, n, chunk_rows):
            end = min(n, start + chunk_rows)
            tile = raw[start:end]
            if getattr(tile, "dtype", None) != np.float32:
                tile = np.asarray(tile, dtype=np.float32)
            sq = np.einsum("ij,ij->i", tile, tile)
            if np.any((~np.isfinite(sq)) | (np.abs(sq - 1.0) > 1e-4)):
                all_unit = False
                clean = np.where(np.isfinite(tile), tile, 0.0)
                norms = np.linalg.norm(clean, axis=1, keepdims=True)
                unit = clean / np.where(np.isfinite(norms) & (norms > 1e-12), norms, 1.0)
            else:
                unit = tile
            np.minimum(min_vals, unit.min(axis=0), out=min_vals)
            np.maximum(max_vals, unit.max(axis=0), out=max_vals)

        span = max_vals - min_vals
        # Store 0.0 for constant (zero-span) dimensions so fit() and append() share exact semantics.
        scale = np.where(span > 1e-8, span / 255.0, 0.0).astype(np.float32)
        safe_scale = np.where(scale > 1e-12, scale, 1.0).astype(np.float32)
        inv_scale = np.where(scale > 1e-12, 1.0 / safe_scale, 0.0).astype(np.float32)

        # Pass 2: quantize directly into preallocated uint8[N, D] reusing one <= 2 MiB scratch tile.
        codes = np.empty((n, d), dtype=np.uint8)
        buf = np.empty((min(chunk_rows, n), d), dtype=np.float32)
        for start in range(0, n, chunk_rows):
            end = min(n, start + chunk_rows)
            tile = raw[start:end]
            if not all_unit or getattr(tile, "dtype", None) != np.float32:
                tile_f32 = np.asarray(tile, dtype=np.float32)
                clean = np.where(np.isfinite(tile_f32), tile_f32, 0.0)
                norms = np.linalg.norm(clean, axis=1, keepdims=True)
                unit = clean / np.where(np.isfinite(norms) & (norms > 1e-12), norms, 1.0)
            else:
                unit = tile
            work = buf[: end - start]
            np.subtract(unit, min_vals, out=work)
            np.multiply(work, inv_scale, out=work)
            np.rint(work, out=work)
            np.clip(work, 0.0, 255.0, out=work)
            codes[start:end] = work

        index._min_vals = min_vals
        index._scale = scale
        index._codes = codes
        return index

    def append(self, ids: Sequence[str], matrix: Any) -> None:
        """Append new normalized vectors using current quantization bounds without full refit."""
        if np is None or not ids:
            return
        arr = np.asarray(matrix, dtype=np.float32)
        if arr.ndim == 1 and len(ids) == 1:
            arr = arr.reshape(1, -1)
        if arr.ndim != 2 or int(arr.shape[0]) != len(ids):
            raise ValueError("matrix must have shape (len(ids), dim)")
        if self.size == 0:
            built = self.fit(ids, arr)
            self._ids = built._ids
            self._dim = built._dim
            self._min_vals = built._min_vals
            self._scale = built._scale
            self._codes = built._codes
            return
        if arr.shape[1] != self._dim:
            raise ValueError(f"dimension mismatch: expected {self._dim}, got {arr.shape[1]}")
        arr = np.where(np.isfinite(arr), arr, 0.0)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        unit = arr / np.where(np.isfinite(norms) & (norms > 1e-12), norms, 1.0)
        # Matches fit(): zero-span dimensions have self._scale == 0.0 -> inv_scale == 0.0 -> code == 0.
        safe_scale = np.where(self._scale > 1e-12, self._scale, 1.0).astype(np.float32)
        inv_scale = np.where(self._scale > 1e-12, 1.0 / safe_scale, 0.0).astype(np.float32)
        new_codes = np.clip(np.rint((unit - self._min_vals) * inv_scale), 0.0, 255.0).astype(np.uint8)
        self._codes = np.vstack([self._codes, new_codes])
        self._ids.extend(str(i) for i in ids)

    def subset(self, keep_indices: Sequence[int] | Any) -> "PureNumpySQ8Index":
        """Slice quantized rows directly without dequantizing or re-quantizing."""
        if np is None:
            raise RuntimeError("numpy is required for PureNumpySQ8Index")
        idx_list = [int(i) for i in keep_indices]
        out = PureNumpySQ8Index()
        out._ids = [self._ids[i] for i in idx_list]
        out._dim = self._dim
        out._min_vals = self._min_vals.copy() if self._min_vals is not None else np.zeros((self._dim,), dtype=np.float32)
        out._scale = self._scale.copy() if self._scale is not None else np.zeros((self._dim,), dtype=np.float32)
        if not idx_list or self._codes is None:
            out._codes = np.zeros((0, self._dim), dtype=np.uint8)
        else:
            out._codes = np.ascontiguousarray(self._codes[idx_list], dtype=np.uint8)
        return out

    def dequantize_rows(self, indices: Sequence[int] | Any, *, dtype: Any = None) -> Any:
        """Reconstruct approximate vectors for selected row indices on demand."""
        if np is None or self._codes is None:
            return None
        target_dtype = dtype if dtype is not None else np.float32
        sub = self._codes[indices]
        recon = self._min_vals + sub.astype(np.float32) * self._scale
        return recon.astype(target_dtype, copy=False)

    def _chunked_dot_scores(
        self,
        weighted_q: Any,
        base_bias: float,
        idx_arr: Any = None,
        *,
        scratch_buf: Any = None,
    ) -> Any:
        """Compute ``base_bias + codes @ weighted_q`` using a bounded <= 2 MiB float32 scratch tile."""
        chunk_rows = _chunk_rows_for_dim(self._dim)
        use_shared = (
            scratch_buf is not None
            and getattr(scratch_buf, "ndim", 0) == 2
            and int(scratch_buf.shape[1]) == self._dim
            and scratch_buf.dtype == np.float32
            and int(scratch_buf.shape[0]) > 0
        )
        if idx_arr is not None:
            total = int(idx_arr.size)
            scores = np.empty((total,), dtype=np.float32)
            buf = scratch_buf if use_shared else np.empty((min(chunk_rows, total), self._dim), dtype=np.float32)
            step = int(buf.shape[0]) if use_shared else chunk_rows
            for start in range(0, total, step):
                end = min(total, start + step)
                tile = buf[: end - start]
                np.copyto(tile, self._codes[idx_arr[start:end]], casting="unsafe")
                scores[start:end] = tile @ weighted_q
            scores += base_bias
            return scores

        total = self.size
        scores = np.empty((total,), dtype=np.float32)
        buf = scratch_buf if use_shared else np.empty((min(chunk_rows, total), self._dim), dtype=np.float32)
        step = int(buf.shape[0]) if use_shared else chunk_rows
        for start in range(0, total, step):
            end = min(total, start + step)
            tile = buf[: end - start]
            np.copyto(tile, self._codes[start:end], casting="unsafe")
            scores[start:end] = tile @ weighted_q
        scores += base_bias
        return scores

    def coarse_scores_unit(
        self,
        q_unit: Any,
        *,
        allowed_indices: Any = None,
        scratch_buf: Any = None,
    ) -> Any:
        """Compute Stage-1 asymmetric SQ8 scores for a pre-normalized float32 query vector."""
        if np is None or self.size == 0:
            return np.empty((0,), dtype=np.float32) if np is not None else ()
        base_bias = float(np.dot(q_unit, self._min_vals))
        weighted_q = (q_unit * self._scale).astype(np.float32)
        if allowed_indices is not None:
            idx_arr = (
                allowed_indices
                if (isinstance(allowed_indices, np.ndarray) and allowed_indices.dtype in (np.int32, np.int64, np.intp))
                else np.asarray(allowed_indices, dtype=np.intp)
            )
            if idx_arr.size == 0:
                return np.empty((0,), dtype=np.float32)
            return self._chunked_dot_scores(weighted_q, base_bias, idx_arr=idx_arr, scratch_buf=scratch_buf)
        return self._chunked_dot_scores(weighted_q, base_bias, scratch_buf=scratch_buf)

    def coarse_top_k(
        self,
        query: Any,
        *,
        coarse_k: int = 64,
        allowed_indices: Any = None,
        scratch_buf: Any = None,
    ) -> tuple[list[int], list[str], float]:
        """Stage-1 chunked asymmetric SQ8 dot product: ``dot(q, min + code * scale)``."""
        started = time.perf_counter()
        if np is None or self.size == 0:
            return [], [], 0.0
        q = np.asarray(query, dtype=np.float32).reshape(-1)
        if q.shape[0] != self._dim:
            return [], [], 0.0
        q_norm = float(np.linalg.norm(q))
        if not np.all(np.isfinite(q)) or not np.isfinite(q_norm) or q_norm <= 1e-12:
            return [], [], 0.0
        q = q / q_norm

        if allowed_indices is not None:
            idx_arr = (
                allowed_indices
                if (isinstance(allowed_indices, np.ndarray) and allowed_indices.dtype in (np.int32, np.int64, np.intp))
                else np.asarray(allowed_indices, dtype=np.intp)
            )
            if idx_arr.size == 0:
                return [], [], (time.perf_counter() - started) * 1000.0
            scores = self.coarse_scores_unit(q, allowed_indices=idx_arr, scratch_buf=scratch_buf)
            take = min(max(1, int(coarse_k)), int(idx_arr.size))
            if take < scores.shape[0]:
                part = np.argpartition(scores, -take)[-take:]
                top_local = part[np.argsort(scores[part])[::-1]]
            else:
                top_local = np.argsort(scores)[::-1]
            chosen_idx = [int(idx_arr[i]) for i in top_local]
        else:
            scores = self.coarse_scores_unit(q, scratch_buf=scratch_buf)
            take = min(max(1, int(coarse_k)), self.size)
            if take < self.size:
                part = np.argpartition(scores, -take)[-take:]
                top_idx = part[np.argsort(scores[part])[::-1]]
            else:
                top_idx = np.argsort(scores)[::-1]
            chosen_idx = [int(i) for i in top_idx]

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return chosen_idx, [self._ids[i] for i in chosen_idx], elapsed_ms

    def search_two_stage(
        self,
        query: Any,
        *,
        exact_vectors: Any | None = None,
        exact_loader: Callable[[Sequence[int], Sequence[str]], Any] | None = None,
        top_k: int = 10,
        coarse_k: int = 64,
        allowed_indices: Any = None,
        mode: str = "sq8_rerank",
    ) -> tuple[list[tuple[str, float]], Sq8SearchStats]:
        """2-stage SQ8 coarse filter followed by Stage-2 EXACT float32 cosine rerank."""
        if np is None or self.size == 0:
            return [], Sq8SearchStats(False, mode, 0, 0, 0, 0.0, 0.0, self.memory_bytes)
        k = max(1, int(top_k or 10))
        eff_coarse = max(k, min(self.size, max(MIN_SQ8_COARSE_TOP_K, int(coarse_k or 64))))
        chosen_idx, chosen_ids, stage1_ms = self.coarse_top_k(
            query,
            coarse_k=eff_coarse,
            allowed_indices=allowed_indices,
        )
        if not chosen_idx:
            return [], Sq8SearchStats(True, mode, self.size, 0, 0, stage1_ms, 0.0, self.memory_bytes)

        s2_start = time.perf_counter()
        q = np.asarray(query, dtype=np.float32).reshape(-1)
        q_norm = float(np.linalg.norm(q))
        if not np.all(np.isfinite(q)) or not np.isfinite(q_norm) or q_norm <= 1e-12:
            return [], Sq8SearchStats(True, mode, self.size, len(chosen_idx), 0, stage1_ms, 0.0, self.memory_bytes)
        q_unit = q / q_norm

        cand_mat: Any = None
        if exact_loader is not None:
            loaded = exact_loader(chosen_idx, chosen_ids)
            if loaded is not None:
                cand_mat = np.asarray(loaded, dtype=np.float32)
        if cand_mat is None and exact_vectors is not None:
            exact_arr = np.asarray(exact_vectors, dtype=np.float32)
            cand_mat = exact_arr[chosen_idx]
        if cand_mat is None:
            # Dequantize fallback only if neither exact_loader nor exact_vectors was supplied.
            cand_mat = self.dequantize_rows(chosen_idx, dtype=np.float32)

        cand_unit = _normalize_unit_rows_f32(cand_mat)
        exact_scores = cand_unit @ q_unit

        order = np.argsort(exact_scores)[::-1][:k]
        results = [(chosen_ids[int(i)], float(exact_scores[int(i)])) for i in order]
        stage2_ms = (time.perf_counter() - s2_start) * 1000.0
        stats = Sq8SearchStats(
            active=True,
            mode=mode,
            total_vectors=self.size,
            coarse_candidates=len(chosen_idx),
            exact_reranked=len(chosen_idx),
            stage1_ms=stage1_ms,
            stage2_ms=stage2_ms,
            memory_bytes=self.memory_bytes,
        )
        return results, stats


_SQ8_SEARCH_CTX = threading.local()
_BLOCK_SQ8_LOCKS = tuple(threading.Lock() for _ in range(64))


def _block_sq8_lock(root: Any) -> threading.Lock:
    return _BLOCK_SQ8_LOCKS[(id(root) >> 4) & 63]


def is_sq8_compact_context() -> bool:
    ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    return isinstance(ctx, dict) and bool(ctx.get("compact_dense"))


def begin_sq8_search_context(
    mode: str,
    coarse_top_k: int,
    *,
    exact_loader: Callable[[Sequence[str], int], Any] | None = None,
    compact_dense: bool = False,
    total_vectors: int = 0,
) -> None:
    _SQ8_SEARCH_CTX.active = {
        "mode": normalize_sq8_mode(mode, default="auto"),
        "coarse_top_k": max(MIN_SQ8_COARSE_TOP_K, min(MAX_SQ8_COARSE_TOP_K, int(coarse_top_k or 128))),
        "exact_loader": exact_loader,
        "compact_dense": bool(compact_dense and exact_loader is not None),
        "total_snapshot_vectors": max(0, int(total_vectors or 0)),
        "seen_index_ids": set(),
        "stats": None,
    }


def set_sq8_search_total_vectors(total_vectors: int) -> None:
    """Record the total vector count across all blocks in the active partition/snapshot."""
    ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    if isinstance(ctx, dict):
        ctx["total_snapshot_vectors"] = max(0, int(total_vectors or 0))


def end_sq8_search_context() -> dict[str, Any] | None:
    ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    _SQ8_SEARCH_CTX.active = None
    if isinstance(ctx, dict) and isinstance(ctx.get("stats"), dict):
        return ctx["stats"]
    return None


def _read_block_matrix(block: Any) -> Any:
    """Safely read ``VectorBlock.matrix`` (property on real blocks, callable on legacy stubs)."""
    mat_attr = getattr(block, "matrix", None)
    if callable(mat_attr):
        return mat_attr()
    return mat_attr


def _extract_root_rows(
    root: Any,
    root_indices: Sequence[int],
    chosen_ids: Sequence[str],
    external_loader: Callable[[Sequence[str], int], Any] | None,
    sq8_index: PureNumpySQ8Index,
) -> Any:
    """Fetch exact float32 vectors ONLY for the ``coarse_k`` Stage-2 candidates."""
    # Prefer in-memory root dense matrix slice if still resident (zero SQLite roundtrip, tiny slice).
    root_mat = getattr(root, "_matrix", None)
    if root_mat is not None and getattr(root_mat, "ndim", 0) == 2:
        return np.asarray(root_mat[list(root_indices)], dtype=np.float32)

    # If root was compacted to SQ8-only (no resident float32 matrix), load exact rows from SQLite.
    if external_loader is not None:
        loaded = external_loader(chosen_ids, sq8_index.dim)
        if isinstance(loaded, dict):
            if loaded:
                base = np.asarray(
                    sq8_index.dequantize_rows(list(root_indices), dtype=np.float32),
                    dtype=np.float32,
                ).copy()
                for pos, mid in enumerate(chosen_ids):
                    exact_v = loaded.get(mid)
                    if exact_v is not None and len(exact_v) == sq8_index.dim:
                        base[pos] = np.asarray(exact_v, dtype=np.float32)
                return base
        elif loaded is not None and getattr(loaded, "shape", None) == (len(chosen_ids), sq8_index.dim):
            return loaded

    # Fallback: read raw bytes only for the chosen rows if `_values` exists without forcing full matrix.
    raw_vals = getattr(root, "_values", b"")
    if raw_vals and getattr(root, "dimension", 0) > 0:
        mat = _read_block_matrix(root)
        if mat is not None and getattr(mat, "ndim", 0) == 2:
            return np.asarray(mat[list(root_indices)], dtype=np.float32)

    # Last resort: dequantize from SQ8 codes.
    return sq8_index.dequantize_rows(list(root_indices), dtype=np.float32)


def _ensure_root_sq8_index(root: Any, root_refs: Sequence[Any], dim: int, *, compact_dense: bool) -> PureNumpySQ8Index | None:
    """Lazily fit or reuse ``root._sq8_index`` and compact dense backing when requested."""
    root_n = len(root_refs)
    if root_n <= 0 or dim <= 0:
        return None
    index = getattr(root, "_sq8_index", None)
    if (
        isinstance(index, PureNumpySQ8Index)
        and index.size == root_n
        and index.dim == dim
        and (
            not compact_dense
            or (getattr(root, "_matrix", None) is None and not getattr(root, "_values", b""))
        )
    ):
        return index
    with _block_sq8_lock(root):
        index = getattr(root, "_sq8_index", None)
        if not isinstance(index, PureNumpySQ8Index) or index.size != root_n or index.dim != dim:
            if (
                getattr(root, "_sq8_index", None) is not None
                and getattr(root, "_matrix", None) is None
                and not getattr(root, "_values", b"")
            ):
                return None
            root_mat = _read_block_matrix(root)
            if root_mat is None or getattr(root_mat, "ndim", 0) != 2 or int(root_mat.shape[0]) != root_n:
                return None
            index = PureNumpySQ8Index.fit([r.memory_id for r in root_refs], root_mat)
            setattr(root, "_sq8_index", index)
            if compact_dense and callable(getattr(root, "compact_to_sq8", None)):
                root.compact_to_sq8(index)
        elif (
            compact_dense
            and callable(getattr(root, "compact_to_sq8", None))
            and (getattr(root, "_matrix", None) is not None or bool(getattr(root, "_values", b"")))
        ):
            root.compact_to_sq8(index)
    return index


def _resolve_block_sq8_indices(
    block: Any,
    root_n: int,
    refs: Sequence[Any],
    *,
    is_view: bool,
    excluded_types: frozenset[str],
    ref_filter: Callable[[Any], bool] | None,
) -> tuple[Any, list[int] | None, int]:
    """Resolve ``(allowed_root_indices_or_None, local_ref_positions_or_None, valid_count)`` without list churn."""
    has_filter = bool(excluded_types) or ref_filter is not None
    if not is_view:
        if not has_filter:
            return None, None, len(refs)
        allowed = [
            i
            for i, ref in enumerate(refs)
            if (not excluded_types or ref.memory_type not in excluded_types)
            and (ref_filter is None or ref_filter(ref))
        ]
        if not allowed:
            return None, None, 0
        return np.asarray(allowed, dtype=np.intp), allowed, len(allowed)

    row_indices = block.row_indices
    if not has_filter:
        if isinstance(row_indices, slice):
            start, stop, step = row_indices.indices(root_n)
            if start == 0 and stop == root_n and step == 1 and len(refs) == root_n:
                return None, None, root_n
            arr = np.arange(start, stop, step, dtype=np.intp)
            return arr, None, int(arr.size)
        if isinstance(row_indices, np.ndarray) and row_indices.dtype in (np.int32, np.int64, np.intp):
            return row_indices, None, int(row_indices.size)
        arr = np.asarray(row_indices, dtype=np.intp)
        return arr, None, int(arr.size)

    if isinstance(row_indices, slice):
        start, stop, step = row_indices.indices(root_n)
        root_seq: Sequence[int] = range(start, stop, step)
    elif isinstance(row_indices, np.ndarray):
        root_seq = row_indices.tolist()
    else:
        root_seq = [int(i) for i in row_indices]
    allowed_root: list[int] = []
    allowed_local: list[int] = []
    for local_i, ref in enumerate(refs):
        if excluded_types and ref.memory_type in excluded_types:
            continue
        if ref_filter is not None and not ref_filter(ref):
            continue
        allowed_root.append(int(root_seq[local_i]))
        allowed_local.append(local_i)
    if not allowed_root:
        return None, None, 0
    return np.asarray(allowed_root, dtype=np.intp), allowed_local, len(allowed_root)


def _record_sq8_ctx_stats(ctx: dict[str, Any], stats_dict: dict[str, Any], added_memory_bytes: int) -> None:
    prev = ctx.get("stats")
    if isinstance(prev, dict):
        prev["total_vectors"] += int(stats_dict["total_vectors"])
        prev["coarse_candidates"] += int(stats_dict["coarse_candidates"])
        prev["exact_reranked"] += int(stats_dict["exact_reranked"])
        prev["stage1_ms"] = round(prev["stage1_ms"] + float(stats_dict["stage1_ms"]), 3)
        prev["stage2_ms"] = round(prev["stage2_ms"] + float(stats_dict["stage2_ms"]), 3)
        prev["memory_bytes"] += int(added_memory_bytes)
    else:
        entry = dict(stats_dict)
        entry["memory_bytes"] = int(added_memory_bytes)
        ctx["stats"] = entry


def _is_compacted_sq8_block(block: Any) -> bool:
    root = block.parent_block if getattr(block, "parent_block", None) is not None else block
    return (
        getattr(root, "_sq8_index", None) is not None
        and getattr(root, "_matrix", None) is None
        and not getattr(root, "_values", b"")
    )


def _score_compacted_exact_small_blocks(
    blocks: Sequence[Any],
    q_raw: Any,
    *,
    ctx: dict[str, Any],
    top_k: int,
    threshold: float,
    excluded_types: frozenset[str],
    ref_filter: Callable[[Any], bool] | None,
    check_cancelled: Callable[[], None] | None,
) -> list[tuple[float, Any]]:
    """Exact float32 scoring via ``exact_loader`` for tiny (<2) subsets over compacted SQ8 blocks."""
    dim = int(q_raw.shape[0])
    q_norm = float(np.linalg.norm(q_raw))
    if not np.all(np.isfinite(q_raw)) or not np.isfinite(q_norm) or q_norm <= 1e-12:
        return []
    q_unit = q_raw / q_norm

    items: list[tuple[Any, int, Any]] = []
    for block in blocks:
        if check_cancelled is not None:
            check_cancelled()
        refs = getattr(block, "refs", ())
        if not refs:
            continue
        is_view = bool(getattr(block, "is_view", False)) and getattr(block, "parent_block", None) is not None
        root = block.parent_block if is_view else block
        root_refs = getattr(root, "refs", ())
        allowed_root, local_positions, valid_count = _resolve_block_sq8_indices(
            block,
            len(root_refs),
            refs,
            is_view=is_view,
            excluded_types=excluded_types,
            ref_filter=ref_filter,
        )
        if valid_count <= 0:
            continue
        for pos in range(valid_count):
            r_idx = int(allowed_root[pos]) if allowed_root is not None else pos
            l_idx = local_positions[pos] if local_positions is not None else pos
            items.append((root, r_idx, refs[l_idx]))
    if not items:
        return []

    cand_mat = np.empty((len(items), dim), dtype=np.float32)
    external_loader = ctx.get("exact_loader")
    sqlite_positions: list[int] = []
    sqlite_ids: list[str] = []
    fallback_rows: list[tuple[int, Any, int]] = []
    for pos, (root, r_idx, ref) in enumerate(items):
        root_mat = getattr(root, "_matrix", None)
        if root_mat is not None and getattr(root_mat, "ndim", 0) == 2:
            cand_mat[pos] = np.asarray(root_mat[r_idx], dtype=np.float32)
        elif external_loader is not None:
            sqlite_positions.append(pos)
            sqlite_ids.append(ref.memory_id)
            fallback_rows.append((pos, root, r_idx))
        else:
            fallback_rows.append((pos, root, r_idx))

    loaded_exact_all = False
    loaded_map: dict[str, Any] | None = None
    if sqlite_positions and external_loader is not None:
        loaded = external_loader(sqlite_ids, dim)
        if isinstance(loaded, dict):
            loaded_map = loaded
        elif loaded is not None and getattr(loaded, "shape", None) == (len(sqlite_positions), dim):
            arr = loaded if getattr(loaded, "dtype", None) == np.float32 else np.asarray(loaded, dtype=np.float32)
            cand_mat[sqlite_positions] = arr
            loaded_exact_all = True

    if not loaded_exact_all:
        for pos, root, r_idx in fallback_rows:
            sq8_idx = getattr(root, "_sq8_index", None)
            if isinstance(sq8_idx, PureNumpySQ8Index):
                cand_mat[pos] = sq8_idx.dequantize_rows([r_idx], dtype=np.float32)[0]
            else:
                mat = _read_block_matrix(root)
                cand_mat[pos] = np.asarray(mat[r_idx], dtype=np.float32) if mat is not None else 0.0
        if loaded_map:
            for pos, mid in zip(sqlite_positions, sqlite_ids):
                exact_v = loaded_map.get(mid)
                if exact_v is not None and len(exact_v) == dim:
                    cand_mat[pos] = exact_v if getattr(exact_v, "dtype", None) == np.float32 else np.asarray(exact_v, dtype=np.float32)

    cand_unit = _normalize_unit_rows_f32(cand_mat)
    exact_scores = (cand_unit @ q_unit).tolist()
    thr = float(threshold)
    out: list[tuple[float, Any]] = []
    seen_mids: set[str] = set()
    for (_root, _r_idx, ref), exact_sc in zip(items, exact_scores):
        if ref.memory_id in seen_mids or not math.isfinite(exact_sc):
            continue
        clamped = max(-1.0, min(1.0, float(exact_sc)))
        if clamped < thr:
            continue
        seen_mids.add(ref.memory_id)
        out.append((clamped, ref))
    out.sort(key=lambda item: (-item[0], item[1].memory_id))
    return out[: max(1, int(top_k or 1))]


def search_blocks_top_k_sq8(
    blocks: Sequence[Any],
    query: Sequence[float],
    *,
    top_k: int,
    threshold: float = -1.0,
    excluded_types: frozenset[str] = frozenset(),
    ref_filter: Callable[[Any], bool] | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> list[tuple[float, Any]] | None:
    """Global 2-stage SQ8 coarse -> exact float32 rerank across all blocks in a snapshot.

    Selects only ONE global ``coarse_top_k`` candidate pool across every block
    instead of expanding ``coarse_top_k`` per 4 MiB block, cutting Stage-2 exact
    scoring & SQLite reloads from O(N) to O(coarse_top_k) while bounding
    temporary float32 scratch memory to <= 2 MiB.
    """
    ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    if not isinstance(ctx, dict) or np is None or not blocks:
        return None
    q_raw = np.asarray(query, dtype=np.float32).reshape(-1)
    dim = int(q_raw.shape[0])
    if dim <= 0:
        return []
    compat_blocks = [
        b for b in blocks
        if getattr(b, "refs", None) and int(getattr(b, "dimension", 0) or 0) == dim
    ]
    if not compat_blocks:
        return []
    total_vecs = sum(len(b.refs) for b in compat_blocks)
    mode = str(ctx.get("mode") or "auto")
    total_snapshot_vectors = int(ctx.get("total_snapshot_vectors") or 0)
    compact_dense = bool(ctx.get("compact_dense"))
    if total_vecs < 2 or not should_activate_sq8(mode, max(total_vecs, total_snapshot_vectors)):
        if compact_dense and any(_is_compacted_sq8_block(b) for b in compat_blocks):
            return _score_compacted_exact_small_blocks(
                compat_blocks,
                q_raw,
                ctx=ctx,
                top_k=top_k,
                threshold=threshold,
                excluded_types=excluded_types,
                ref_filter=ref_filter,
                check_cancelled=check_cancelled,
            )
        return None
    q_norm = float(np.linalg.norm(q_raw))
    if not np.all(np.isfinite(q_raw)) or not np.isfinite(q_norm) or q_norm <= 1e-12:
        return []
    q_unit = q_raw / q_norm

    k = max(1, int(top_k or 1))
    eff_coarse = max(k, min(total_vecs, max(MIN_SQ8_COARSE_TOP_K, int(ctx.get("coarse_top_k") or 128))))
    seen_index_ids = ctx.get("seen_index_ids")
    if not isinstance(seen_index_ids, set):
        seen_index_ids = set()
        ctx["seen_index_ids"] = seen_index_ids

    scratch_rows = min(max(len(b.refs) for b in compat_blocks), _chunk_rows_for_dim(dim))
    scratch_buf = np.empty((max(1, scratch_rows), dim), dtype=np.float32)

    s1_start = time.perf_counter()
    added_mem_bytes = 0
    # Global Stage-1 coarse candidates: (coarse_score, memory_id, root, index, root_row_idx, ref)
    coarse_pool: list[tuple[float, str, Any, PureNumpySQ8Index, int, Any]] = []
    for block in compat_blocks:
        if check_cancelled is not None:
            check_cancelled()
        refs = block.refs
        is_view = bool(getattr(block, "is_view", False)) and getattr(block, "parent_block", None) is not None
        root = block.parent_block if is_view else block
        root_refs = getattr(root, "refs", ())
        root_n = len(root_refs)
        index = _ensure_root_sq8_index(root, root_refs, dim, compact_dense=compact_dense)
        if index is None:
            return None
        idx_id = id(index)
        if idx_id not in seen_index_ids:
            seen_index_ids.add(idx_id)
            added_mem_bytes += int(index.memory_bytes)
        allowed_root, local_positions, valid_count = _resolve_block_sq8_indices(
            block,
            root_n,
            refs,
            is_view=is_view,
            excluded_types=excluded_types,
            ref_filter=ref_filter,
        )
        if valid_count <= 0:
            continue
        scores = index.coarse_scores_unit(q_unit, allowed_indices=allowed_root, scratch_buf=scratch_buf)
        take = min(eff_coarse, valid_count)
        if take < valid_count:
            top_pos = np.argpartition(scores, -take)[-take:]
        else:
            top_pos = np.arange(valid_count, dtype=np.intp)
        top_scores_list = scores[top_pos].tolist()
        top_pos_list = top_pos.tolist()
        for pos, sc in zip(top_pos_list, top_scores_list):
            if not math.isfinite(sc):
                continue
            r_idx = int(allowed_root[pos]) if allowed_root is not None else int(pos)
            l_idx = local_positions[pos] if local_positions is not None else int(pos)
            ref = refs[l_idx]
            coarse_pool.append((float(sc), ref.memory_id, root, index, r_idx, ref))
        if len(coarse_pool) > eff_coarse * 4:
            coarse_pool = heapq.nsmallest(eff_coarse, coarse_pool, key=lambda item: (-item[0], item[1]))

    if len(coarse_pool) > eff_coarse:
        coarse_pool = heapq.nsmallest(eff_coarse, coarse_pool, key=lambda item: (-item[0], item[1]))
    else:
        coarse_pool.sort(key=lambda item: (-item[0], item[1]))
    stage1_ms = (time.perf_counter() - s1_start) * 1000.0

    if not coarse_pool:
        _record_sq8_ctx_stats(
            ctx,
            Sq8SearchStats(True, mode, total_vecs, 0, 0, stage1_ms, 0.0, added_mem_bytes).to_dict(),
            added_mem_bytes,
        )
        return []

    s2_start = time.perf_counter()
    cand_n = len(coarse_pool)
    cand_mat = np.empty((cand_n, dim), dtype=np.float32)
    external_loader = ctx.get("exact_loader")
    inmem_by_root: dict[int, tuple[Any, list[int], list[int]]] = {}
    sqlite_positions: list[int] = []
    sqlite_ids: list[str] = []
    fallback_by_idx: dict[int, tuple[PureNumpySQ8Index, list[int], list[int]]] = {}

    for out_pos, (_sc, mid, root, index, r_idx, _ref) in enumerate(coarse_pool):
        # Capture root._matrix in a local variable so concurrent compaction cannot race.
        root_mat = getattr(root, "_matrix", None)
        if root_mat is not None and getattr(root_mat, "ndim", 0) == 2:
            bucket = inmem_by_root.get(id(root_mat))
            if bucket is None:
                inmem_by_root[id(root_mat)] = (root_mat, [out_pos], [r_idx])
            else:
                bucket[1].append(out_pos)
                bucket[2].append(r_idx)
        elif external_loader is not None:
            sqlite_positions.append(out_pos)
            sqlite_ids.append(mid)
            fb = fallback_by_idx.get(id(index))
            if fb is None:
                fallback_by_idx[id(index)] = (index, [out_pos], [r_idx])
            else:
                fb[1].append(out_pos)
                fb[2].append(r_idx)
        else:
            raw_vals = getattr(root, "_values", b"")
            if raw_vals and getattr(root, "dimension", 0) == dim:
                mat = _read_block_matrix(root)
                if mat is not None and getattr(mat, "ndim", 0) == 2:
                    bucket = inmem_by_root.get(id(mat))
                    if bucket is None:
                        inmem_by_root[id(mat)] = (mat, [out_pos], [r_idx])
                    else:
                        bucket[1].append(out_pos)
                        bucket[2].append(r_idx)
                    continue
            fb = fallback_by_idx.get(id(index))
            if fb is None:
                fallback_by_idx[id(index)] = (index, [out_pos], [r_idx])
            else:
                fb[1].append(out_pos)
                fb[2].append(r_idx)

    for mat_obj, out_positions, root_rows in inmem_by_root.values():
        gathered = mat_obj[root_rows]
        cand_mat[out_positions] = gathered if gathered.dtype == np.float32 else gathered.astype(np.float32, copy=False)

    loaded_exact_all = False
    loaded_map: dict[str, Any] | None = None
    if sqlite_positions and external_loader is not None:
        loaded = external_loader(sqlite_ids, dim)
        if isinstance(loaded, dict):
            loaded_map = loaded
        elif loaded is not None and getattr(loaded, "shape", None) == (len(sqlite_positions), dim):
            arr = loaded if getattr(loaded, "dtype", None) == np.float32 else np.asarray(loaded, dtype=np.float32)
            cand_mat[sqlite_positions] = arr
            loaded_exact_all = True

    if not loaded_exact_all:
        for index_obj, out_positions, root_rows in fallback_by_idx.values():
            cand_mat[out_positions] = index_obj.dequantize_rows(root_rows, dtype=np.float32)
        if loaded_map:
            for out_pos, mid in zip(sqlite_positions, sqlite_ids):
                exact_v = loaded_map.get(mid)
                if exact_v is not None and len(exact_v) == dim:
                    cand_mat[out_pos] = exact_v if getattr(exact_v, "dtype", None) == np.float32 else np.asarray(exact_v, dtype=np.float32)

    cand_unit = _normalize_unit_rows_f32(cand_mat)
    exact_scores = (cand_unit @ q_unit).tolist()
    stage2_ms = (time.perf_counter() - s2_start) * 1000.0

    _record_sq8_ctx_stats(
        ctx,
        Sq8SearchStats(True, mode, total_vecs, cand_n, cand_n, stage1_ms, stage2_ms, added_mem_bytes).to_dict(),
        added_mem_bytes,
    )

    thr = float(threshold)
    out: list[tuple[float, Any]] = []
    seen_mids: set[str] = set()
    for (_coarse_sc, mid, _root, _index, _r_idx, ref), exact_sc in zip(coarse_pool, exact_scores):
        if mid in seen_mids or not math.isfinite(exact_sc):
            continue
        clamped = max(-1.0, min(1.0, float(exact_sc)))
        if clamped < thr:
            continue
        seen_mids.add(mid)
        out.append((clamped, ref))
    out.sort(key=lambda item: (-item[0], item[1].memory_id))
    return out[:k]


def maybe_block_top_k_sq8(
    block: Any,
    query: Sequence[float],
    *,
    top_k: int,
    threshold: float = -1.0,
    excluded_types: frozenset[str] = frozenset(),
    ref_filter: Callable[[Any], bool] | None = None,
) -> list[tuple[float, Any]] | None:
    """Execute real 2-stage SQ8 coarse -> exact float32 rerank on a single ``VectorBlock`` when active."""
    ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    if not isinstance(ctx, dict) or np is None:
        return None
    refs = getattr(block, "refs", ())
    n_vecs = len(refs)
    mode = str(ctx.get("mode") or "auto")
    total_snapshot_vectors = int(ctx.get("total_snapshot_vectors") or 0)
    if n_vecs < 2 or not should_activate_sq8(mode, max(n_vecs, total_snapshot_vectors)):
        if n_vecs > 0 and bool(ctx.get("compact_dense")) and _is_compacted_sq8_block(block):
            q_raw = np.asarray(query, dtype=np.float32).reshape(-1)
            if int(q_raw.shape[0]) == int(getattr(block, "dimension", 0) or 0):
                return _score_compacted_exact_small_blocks(
                    (block,),
                    q_raw,
                    ctx=ctx,
                    top_k=top_k,
                    threshold=threshold,
                    excluded_types=excluded_types,
                    ref_filter=ref_filter,
                    check_cancelled=None,
                )
        return None

    is_view = bool(getattr(block, "is_view", False)) and getattr(block, "parent_block", None) is not None
    root = block.parent_block if is_view else block
    root_refs = getattr(root, "refs", ())
    dim = int(getattr(root, "dimension", 0) or getattr(block, "dimension", 0) or 0)
    index = _ensure_root_sq8_index(root, root_refs, dim, compact_dense=bool(ctx.get("compact_dense")))
    if index is None:
        return None

    allowed_root, _local_positions, valid_count = _resolve_block_sq8_indices(
        block,
        len(root_refs),
        refs,
        is_view=is_view,
        excluded_types=excluded_types,
        ref_filter=ref_filter,
    )
    if valid_count <= 0:
        return []

    external_loader = ctx.get("exact_loader")
    coarse_k = max(int(top_k or 1), int(ctx.get("coarse_top_k") or 128))
    pairs, stats = index.search_two_stage(
        query,
        exact_loader=lambda c_idx, c_ids: _extract_root_rows(
            root, c_idx, c_ids, external_loader, index
        ),
        top_k=max(1, int(top_k or 1)),
        coarse_k=coarse_k,
        allowed_indices=allowed_root,
        mode=mode,
    )
    seen_index_ids = ctx.get("seen_index_ids")
    if not isinstance(seen_index_ids, set):
        seen_index_ids = set()
        ctx["seen_index_ids"] = seen_index_ids
    idx_identity = id(index)
    added_mem = int(stats.memory_bytes) if idx_identity not in seen_index_ids else 0
    seen_index_ids.add(idx_identity)
    st_dict = stats.to_dict()
    st_dict["total_vectors"] = n_vecs
    _record_sq8_ctx_stats(ctx, st_dict, added_mem)

    ref_by_id = {r.memory_id: r for r in refs}
    out: list[tuple[float, Any]] = []
    for mid, score in pairs:
        clamped = max(-1.0, min(1.0, float(score)))
        if clamped < float(threshold):
            continue
        ref = ref_by_id.get(mid)
        if ref is not None:
            out.append((clamped, ref))
    out.sort(key=lambda item: (-item[0], item[1].memory_id))
    return out[: max(1, int(top_k or 1))]


def build_sq8_diagnostics_for_search(
    *,
    mode: str,
    total_vectors: int,
    coarse_top_k: int,
    actually_ran: bool = False,
    stage1_ms: float = 0.0,
    stage2_ms: float = 0.0,
    memory_bytes: int = 0,
) -> dict[str, Any]:
    """Return normalized SQ8 trace diagnostics dict matching the panel trace API contract.

    Never fabricates ``active=True`` when SQ8 did not genuinely execute during search.
    """
    active = bool(actually_ran) and should_activate_sq8(mode, total_vectors)
    coarse_n = min(total_vectors, max(MIN_SQ8_COARSE_TOP_K, int(coarse_top_k or 64))) if active else 0
    return Sq8SearchStats(
        active=active,
        mode=normalize_sq8_mode(mode, default="auto"),
        total_vectors=max(0, int(total_vectors or 0)),
        coarse_candidates=coarse_n,
        exact_reranked=coarse_n,
        stage1_ms=stage1_ms if active else 0.0,
        stage2_ms=stage2_ms if active else 0.0,
        memory_bytes=memory_bytes if active else 0,
    ).to_dict()

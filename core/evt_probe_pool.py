"""MIT clean-room scoped random background probe pool for Gumbel EVT gating.

Maintains a lightweight per-scope subset of 64–128 historical L2-normalized
embedding vectors lazily refreshed on ``vector_revision`` changes and strictly
bounded below 256 KB per scope. Because probes are sampled strictly from the
authorized snapshot blocks of the active scope, cross-scope leakage is
impossible and zero extra SQLite queries or disk artifacts are introduced.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
import hashlib
import math
import random
import struct
import threading
from typing import Any

EVT_MIN_CORPUS_SIZE = 32
EVT_MIN_PROBE_VECTORS = 8
EVT_TARGET_PROBE_COUNT = 128
EVT_MAX_PROBE_POOL_BYTES = 256 * 1024 - 1024  # Strictly < 256 KB per scope.
EVT_PROBE_CACHE_MAX_SCOPES = 16

_DTYPE_STRUCT_CODE: dict[str, str] = {
    "<f8": "d",
    "<f4": "f",
    "<f2": "e",
}
_FALLBACK_LOCK = threading.Lock()


def _try_numpy() -> Any:
    try:
        import numpy

        return numpy
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class EvtProbePool:
    """Immutable sampled background probe vectors for one authorized scope."""

    scope_key: tuple[Any, ...]
    vector_revision: str
    cache_epoch: int
    corpus_size: int
    dimension: int
    memory_ids: tuple[str, ...]
    vectors: Any  # 2D numpy.ndarray (float16/float32) or tuple[tuple[float, ...], ...]
    byte_size: int

    def __len__(self) -> int:
        return len(self.memory_ids)

    def select_excluding(self, exclude_ids: Collection[str]) -> Any:
        """Return background probe vectors excluding the current Top candidate IDs."""
        if not self.memory_ids:
            return ()
        if not exclude_ids:
            return self.vectors
        excluded = exclude_ids if isinstance(exclude_ids, (set, frozenset)) else set(exclude_ids)
        if not excluded:
            return self.vectors
        if hasattr(self.vectors, "ndim") and getattr(self.vectors, "ndim", 0) == 2:
            np = _try_numpy()
            if np is not None:
                mask = np.fromiter(
                    (mid not in excluded for mid in self.memory_ids),
                    dtype=bool,
                    count=len(self.memory_ids),
                )
                return self.vectors[mask]
        return tuple(
            vec
            for mid, vec in zip(self.memory_ids, self.vectors)
            if mid not in excluded
        )


def _get_store_probe_cache(store: Any) -> OrderedDict[tuple[Any, ...], EvtProbePool]:
    cache = getattr(store, "_evt_probe_pool_cache", None)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        store._evt_probe_pool_cache = cache
    return cache


def clear_evt_probe_pool_cache(store: Any) -> None:
    """Clear all cached background EVT probe pools attached to ``store``."""
    cache = getattr(store, "_evt_probe_pool_cache", None)
    if isinstance(cache, OrderedDict):
        cache.clear()


def get_cached_evt_probe_pool(
    store: Any,
    *,
    scope_key: tuple[Any, ...],
    vector_revision: str,
    cache_epoch: int | None = None,
) -> EvtProbePool | None:
    """Look up a previously built probe pool for ``(scope_key, vector_revision)``."""
    if store is None:
        return None
    lock = getattr(store, "_vector_search_lock", None) or _FALLBACK_LOCK
    rev = str(vector_revision or "")
    with lock:
        cache = getattr(store, "_evt_probe_pool_cache", None)
        if not isinstance(cache, OrderedDict):
            return None
        entry = cache.get(scope_key)
        if entry is None:
            return None
        if entry.vector_revision != rev:
            return None
        if cache_epoch is not None and entry.cache_epoch != int(cache_epoch):
            return None
        cache.move_to_end(scope_key)
        return entry


def _deterministic_sample_indices(
    *,
    avail_rows: int,
    sample_count: int,
    vector_revision: str,
    dimension: int,
) -> list[int]:
    if sample_count >= avail_rows:
        return list(range(avail_rows))
    digest = hashlib.blake2b(
        f"{vector_revision}:{avail_rows}:{dimension}".encode("utf-8", errors="ignore"),
        digest_size=8,
    ).digest()
    seed = int.from_bytes(digest, "little")
    rng = random.Random(seed)
    return sorted(rng.sample(range(avail_rows), sample_count))


def _locate_block_rows(
    blocks: Sequence[Any],
    indices: Sequence[int],
) -> list[tuple[Any, int, str]]:
    """Map global row indices across blocks to ``(block, local_row_idx, memory_id)``."""
    located: list[tuple[Any, int, str]] = []
    block_idx = 0
    block_offset = 0
    num_blocks = len(blocks)
    for global_idx in indices:
        while block_idx < num_blocks:
            refs = blocks[block_idx].refs
            block_len = len(refs)
            if global_idx < block_offset + block_len:
                local_idx = global_idx - block_offset
                located.append((blocks[block_idx], local_idx, refs[local_idx].memory_id))
                break
            block_offset += block_len
            block_idx += 1
    return located


def _extract_probe_matrix(
    blocks: Sequence[Any],
    indices: Sequence[int],
    dimension: int,
) -> tuple[tuple[str, ...], Any, int]:
    """Copy sampled unit vectors into a compact contiguous array (< 256 KB)."""
    located = _locate_block_rows(blocks, indices)
    if not located:
        return (), (), 0
    np = _try_numpy()
    if np is not None:
        # Use float32 when it fits comfortably inside the 256 KB cap; otherwise float16.
        use_f32 = (len(located) * dimension * 4) <= EVT_MAX_PROBE_POOL_BYTES
        out_dtype = np.float32 if use_f32 else np.float16
        mat = np.empty((len(located), dimension), dtype=out_dtype)
        mids: list[str] = []
        # Group accesses by block to minimize property overhead.
        row_out = 0
        cursor = 0
        total = len(located)
        while cursor < total:
            blk = located[cursor][0]
            local_rows: list[int] = []
            while cursor < total and located[cursor][0] is blk:
                local_rows.append(located[cursor][1])
                mids.append(located[cursor][2])
                cursor += 1
            blk_mat = blk.matrix
            if blk_mat is not None:
                sliced = blk_mat[local_rows]
                sliced_clean = np.nan_to_num(sliced, nan=0.0, posinf=0.0, neginf=0.0)
                mat[row_out : row_out + len(local_rows)] = sliced_clean.astype(out_dtype, copy=False)
            else:
                code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
                fmt = f"<{dimension}{code}"
                for lr in local_rows:
                    vals = [v if math.isfinite(v) else 0.0 for v in struct.unpack(fmt, blk.row_slice_bytes(lr))]
                    mat[row_out] = vals
                    row_out += 1
                continue
            row_out += len(local_rows)
        mat.flags.writeable = False
        return tuple(mids), mat, int(mat.nbytes)

    # Pure-Python fallback (no numpy installed).
    mids_py: list[str] = []
    vecs_py: list[tuple[float, ...]] = []
    for blk, local_idx, mid in located:
        code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
        fmt = f"<{dimension}{code}"
        raw = blk.row_slice_bytes(local_idx)
        if not raw:
            continue
        mids_py.append(mid)
        vecs_py.append(tuple(float(v) for v in struct.unpack(fmt, raw)))
    est_bytes = len(vecs_py) * dimension * 8
    return tuple(mids_py), tuple(vecs_py), est_bytes


def ensure_evt_probe_pool(
    store: Any,
    *,
    scope_key: tuple[Any, ...],
    vector_revision: str,
    cache_epoch: int,
    blocks: Sequence[Any],
    total_rows: int,
) -> EvtProbePool | None:
    """Lazily build or reuse the scoped random background probe pool (< 256 KB).

    Returns ``None`` when the authorized corpus is smaller than
    ``EVT_MIN_CORPUS_SIZE`` (32) or lacks enough retained vectors.
    """
    if store is None:
        return None
    rev = str(vector_revision or "")
    epoch = int(cache_epoch)
    corpus_size = max(0, int(total_rows or 0))
    lock = getattr(store, "_vector_search_lock", None) or _FALLBACK_LOCK

    with lock:
        cache = _get_store_probe_cache(store)
        cached = cache.get(scope_key)
        if (
            cached is not None
            and cached.vector_revision == rev
            and cached.cache_epoch == epoch
            and cached.corpus_size == corpus_size
        ):
            cache.move_to_end(scope_key)
            return cached

    if corpus_size < EVT_MIN_CORPUS_SIZE or not blocks:
        with lock:
            cache = _get_store_probe_cache(store)
            cache.pop(scope_key, None)
        return None

    raw_non_empty = [b for b in blocks if getattr(b, "refs", None) and int(getattr(b, "dimension", 0) or 0) > 0]
    if not raw_non_empty:
        with lock:
            cache = _get_store_probe_cache(store)
            cache.pop(scope_key, None)
        return None
    dim_counts: dict[int, int] = {}
    for blk in raw_non_empty:
        d = int(blk.dimension)
        dim_counts[d] = dim_counts.get(d, 0) + len(blk.refs)
    dimension = max(dim_counts.items(), key=lambda kv: kv[1])[0]
    non_empty_blocks = [b for b in raw_non_empty if int(b.dimension) == dimension]
    avail_rows = sum(len(b.refs) for b in non_empty_blocks)
    if avail_rows < EVT_MIN_PROBE_VECTORS:
        with lock:
            cache = _get_store_probe_cache(store)
            cache.pop(scope_key, None)
        return None
    np = _try_numpy()
    min_itemsize = 2 if np is not None else 8
    max_by_bytes = max(1, EVT_MAX_PROBE_POOL_BYTES // max(1, dimension * min_itemsize))
    sample_count = min(avail_rows, EVT_TARGET_PROBE_COUNT, max_by_bytes)
    if sample_count < EVT_MIN_PROBE_VECTORS:
        return None

    indices = _deterministic_sample_indices(
        avail_rows=avail_rows,
        sample_count=sample_count,
        vector_revision=rev,
        dimension=dimension,
    )
    memory_ids, vectors, byte_size = _extract_probe_matrix(non_empty_blocks, indices, dimension)
    if len(memory_ids) < EVT_MIN_PROBE_VECTORS:
        return None

    pool = EvtProbePool(
        scope_key=scope_key,
        vector_revision=rev,
        cache_epoch=epoch,
        corpus_size=corpus_size,
        dimension=dimension,
        memory_ids=memory_ids,
        vectors=vectors,
        byte_size=byte_size,
    )
    with lock:
        cache = _get_store_probe_cache(store)
        cache.pop(scope_key, None)
        cache[scope_key] = pool
        while len(cache) > EVT_PROBE_CACHE_MAX_SCOPES:
            cache.popitem(last=False)
    return pool


__all__ = [
    "EVT_MAX_PROBE_POOL_BYTES",
    "EVT_MIN_CORPUS_SIZE",
    "EVT_MIN_PROBE_VECTORS",
    "EVT_PROBE_CACHE_MAX_SCOPES",
    "EVT_TARGET_PROBE_COUNT",
    "EvtProbePool",
    "clear_evt_probe_pool_cache",
    "ensure_evt_probe_pool",
    "get_cached_evt_probe_pool",
]

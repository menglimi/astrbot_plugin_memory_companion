"""MIT clean-room Cross-Domain Similarity Local Scaling (CSLS) hubness debiasing.

Implements the standard public CSLS formula (Conneau et al., ICLR 2018):

    CSLS(q, x) = 2 * cos(q, x) - r_T(x)

where ``r_T(x)`` is the mean cosine similarity of target memory embedding ``x``
to its ``k = 10`` nearest neighbors in the authorized scoped vector corpus
(excluding self). Universal high-degree "hub" old memories sit near the corpus
centroid and accumulate inflated ``r_T(x)``; subtracting ``r_T(x)`` sharply
penalizes hub false positives while preserving niche relevant memories.

Local neighborhood densities are lazily computed per authorized scope and cached
against ``(scope_key, vector_revision, cache_epoch)`` with automatic invalidation
whenever the vector snapshot cache resets.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import heapq
import math
import random
from statistics import median
import struct
import threading
import time
from typing import Any

CSLS_DEFAULT_K = 10
CSLS_MIN_CORPUS_SIZE = 4
CSLS_CACHE_MAX_SCOPES = 16
CSLS_MAX_EXACT_ROWS = 2048
CSLS_REFERENCE_SAMPLE_SIZE = 1024
CSLS_TILE_ROWS = 256
CSLS_SYNC_BUILD_MAX_ROWS = 2048
CSLS_BACKGROUND_DEBOUNCE_SECONDS = 1.5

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


def csls_raw_score(cos_sim: float, local_density: float) -> float:
    """Compute exact standard CSLS score: ``2 * cos(q, x) - r_T(x)``."""
    return 2.0 * float(cos_sim) - float(local_density)


def csls_calibrated_score(
    cos_sim: float,
    local_density: float,
    *,
    corpus_median_density: float = 0.0,
) -> float:
    """Order-preserving bounded score in ``[0, 1]`` equivalent to ``2*cos(q,x) - r_T(x)``.

    Algebraically:
        ( (2 * cos(q, x) - r_T(x)) + median(r_T) ) / 2
        = cos(q, x) - 0.5 * (r_T(x) - median(r_T))

    Because ``median(r_T)`` is constant across all candidates in the corpus, the
    strict ranking order is 100% identical to ``2 * cos(q, x) - r_T(x)``, while
    keeping typical non-hub memories aligned with existing cosine similarity
    thresholds and penalizing high-density hub memories proportionally.
    """
    raw = csls_raw_score(cos_sim, local_density)
    calibrated = 0.5 * (raw + float(corpus_median_density))
    if not math.isfinite(calibrated):
        return 0.0
    return max(0.0, min(1.0, calibrated))


@dataclass(frozen=True, slots=True)
class CslsNeighborhoodIndex:
    """Immutable per-scope lazy cache of local k-NN mean similarities ``r_T(x)``."""

    scope_key: tuple[Any, ...]
    vector_revision: str
    cache_epoch: int
    k: int
    corpus_size: int
    densities: Mapping[str, float]
    median_density: float
    mean_density: float

    @property
    def ready(self) -> bool:
        return self.corpus_size >= CSLS_MIN_CORPUS_SIZE and len(self.densities) >= CSLS_MIN_CORPUS_SIZE

    def __len__(self) -> int:
        return len(self.densities)

    def density_for(self, memory_id: str) -> float:
        return float(self.densities.get(memory_id, self.median_density))

    def raw_csls(self, cos_sim: float, memory_id: str) -> float:
        return csls_raw_score(cos_sim, self.density_for(memory_id))

    def calibrated_score(self, cos_sim: float, memory_id: str) -> float:
        return csls_calibrated_score(
            cos_sim,
            self.density_for(memory_id),
            corpus_median_density=self.median_density,
        )

    def rescore_candidates(
        self,
        candidates: Sequence[tuple[float, Any]],
        *,
        top_k: int,
    ) -> tuple[list[tuple[float, Any]], dict[str, float], dict[str, float]]:
        """Re-rank ``(raw_cos, ref)`` pairs via CSLS and return ``(top_k_calibrated, raw_cos_map, raw_csls_map)``."""
        if not candidates:
            return [], {}, {}
        scored: list[tuple[float, float, float, str, Any]] = []
        for raw_cos, ref in candidates:
            mid = str(getattr(ref, "memory_id", "") or "")
            if not mid:
                continue
            r_raw_csls = self.raw_csls(raw_cos, mid)
            r_cal = self.calibrated_score(raw_cos, mid)
            scored.append((r_raw_csls, r_cal, float(raw_cos), mid, ref))
        scored.sort(key=lambda item: (-item[0], -item[1], item[3]))
        keep = scored[: max(1, int(top_k or 1))]
        out_pairs = [(round(cal, 6), ref) for _raw_csls, cal, _raw_cos, _mid, ref in keep]
        raw_cos_map = {mid: round(raw_cos, 6) for _raw_csls, _cal, raw_cos, mid, _ref in keep}
        raw_csls_map = {mid: round(raw_csls, 6) for raw_csls, _cal, _raw_cos, mid, _ref in keep}
        return out_pairs, raw_cos_map, raw_csls_map

    def select_top_k_across_blocks(
        self,
        blocks: Sequence[Any],
        query: Sequence[float],
        *,
        top_k: int,
        threshold: float,
        excluded_types: frozenset[str] = frozenset(),
        ref_filter: Callable[[Any], bool] | None = None,
    ) -> tuple[list[tuple[float, Any]], dict[str, float], dict[str, float]]:
        """Score every authorized block with full-corpus ``CSLS(q,x) = 2*cos(q,x) - r_T(x)``.

        Evaluating CSLS directly across all snapshot blocks prevents large clusters
        of universal hub vectors from crowding genuine niche matches out of Top-K.
        """
        cap = max(1, int(top_k or 1))
        if not blocks or not query:
            return [], {}, {}
        q_vals = [float(v) for v in query]
        if any(not math.isfinite(v) for v in q_vals):
            return [], {}, {}
        q_norm = math.sqrt(math.fsum(v * v for v in q_vals))
        if not math.isfinite(q_norm) or q_norm <= 1e-12:
            return [], {}, {}
        q_unit = [v / q_norm for v in q_vals]
        q_dim = len(q_unit)
        np = _try_numpy()
        q_arr = np.asarray(q_unit, dtype=np.float32) if np is not None else None
        med = float(self.median_density)
        densities = self.densities
        thr = float(threshold)

        # Heap of (raw_csls, calibrated, raw_cos, memory_id, ref)
        best: list[tuple[float, float, float, str, Any]] = []

        for blk in blocks:
            refs = getattr(blk, "refs", None)
            if not refs or int(getattr(blk, "dimension", 0) or 0) != q_dim:
                continue
            blk_mat = getattr(blk, "matrix", None)
            if np is not None and blk_mat is not None and q_arr is not None:
                # Tile large blocks so float16 -> float32 stays bounded in RAM and NaN/Inf safe.
                n_blk = len(refs)
                for start in range(0, n_blk, CSLS_TILE_ROWS):
                    end = min(n_blk, start + CSLS_TILE_ROWS)
                    sub_refs = refs[start:end]
                    tile_f32 = np.asarray(blk_mat[start:end], dtype=np.float32)
                    finite_rows = np.all(np.isfinite(tile_f32), axis=1)
                    if not np.any(finite_rows):
                        continue
                    safe_tile = np.where(finite_rows[:, None], tile_f32, 0.0)
                    raw_sims = safe_tile @ q_arr
                    r_t = np.fromiter(
                        (float(densities.get(ref.memory_id, med)) for ref in sub_refs),
                        dtype=np.float32,
                        count=len(sub_refs),
                    )
                    raw_csls_arr = 2.0 * raw_sims - r_t
                    cal_arr = np.clip(0.5 * (raw_csls_arr + med), 0.0, 1.0)
                    mask = finite_rows & np.isfinite(raw_sims) & (raw_sims >= thr)
                    if excluded_types or ref_filter is not None:
                        elig_mask = np.fromiter(
                            (
                                (not excluded_types or ref.memory_type not in excluded_types)
                                and (ref_filter is None or bool(ref_filter(ref)))
                                for ref in sub_refs
                            ),
                            dtype=bool,
                            count=len(sub_refs),
                        )
                        mask = mask & elig_mask
                    idx_hits = np.flatnonzero(mask)
                    if idx_hits.size == 0:
                        continue
                    if idx_hits.size > cap * 2:
                        sub_scores = raw_csls_arr[idx_hits]
                        part = np.argpartition(sub_scores, idx_hits.size - cap)[-cap:]
                        idx_hits = idx_hits[part]
                    for local_idx in idx_hits.tolist():
                        ref = sub_refs[local_idx]
                        best.append(
                            (
                                float(raw_csls_arr[local_idx]),
                                float(cal_arr[local_idx]),
                                float(raw_sims[local_idx]),
                                ref.memory_id,
                                ref,
                            )
                        )
            else:
                code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
                fmt = f"<{q_dim}{code}"
                for row_idx, ref in enumerate(refs):
                    if excluded_types and ref.memory_type in excluded_types:
                        continue
                    if ref_filter is not None and not ref_filter(ref):
                        continue
                    raw_bytes = blk.row_slice_bytes(row_idx)
                    if not raw_bytes:
                        continue
                    row_vals = struct.unpack(fmt, raw_bytes)
                    if any(not math.isfinite(v) for v in row_vals):
                        continue
                    raw_cos = math.fsum(a * b for a, b in zip(q_unit, row_vals))
                    if not math.isfinite(raw_cos) or raw_cos < thr:
                        continue
                    r_t_val = float(densities.get(ref.memory_id, med))
                    raw_csls_val = 2.0 * raw_cos - r_t_val
                    cal_val = max(0.0, min(1.0, 0.5 * (raw_csls_val + med)))
                    best.append((raw_csls_val, cal_val, raw_cos, ref.memory_id, ref))

            if len(best) > cap * 4:
                best = heapq.nsmallest(cap, best, key=lambda item: (-item[0], -item[1], item[3]))

        if not best:
            return [], {}, {}
        top_items = heapq.nsmallest(cap, best, key=lambda item: (-item[0], -item[1], item[3]))
        out_pairs = [(round(cal, 6), ref) for _rc, cal, _cos, _mid, ref in top_items]
        raw_cos_map = {mid: round(cos_v, 6) for _rc, _cal, cos_v, mid, _ref in top_items}
        raw_csls_map = {mid: round(rc, 6) for rc, _cal, _cos, mid, _ref in top_items}
        return out_pairs, raw_cos_map, raw_csls_map


def _normalize_tile_f32(np: Any, tile_raw: Any) -> tuple[Any, Any]:
    """Convert a small tile to L2-normalized float32, isolating NaN/Inf/zero rows."""
    tile_f32 = np.asarray(tile_raw, dtype=np.float32)
    finite_rows = np.all(np.isfinite(tile_f32), axis=1)
    safe = np.where(finite_rows[:, None], tile_f32, 0.0)
    norms = np.linalg.norm(safe, axis=1, keepdims=True)
    valid_rows = finite_rows & np.isfinite(norms[:, 0]) & (norms[:, 0] > 1e-12)
    denom = np.where(valid_rows[:, None], norms, 1.0)
    unit = np.where(valid_rows[:, None], safe / denom, 0.0)
    return unit, valid_rows


def _score_tile_against_refs(
    np: Any,
    tile_unit: Any,
    tile_valid: Any,
    ref_t: Any,
    ref_valid: Any,
    *,
    global_start: int,
    use_exact: bool,
    ref_indices: Mapping[int, int] | None,
    eff_k: int,
    memory_ids: Sequence[str],
    densities: dict[str, float],
) -> None:
    """Multiply one unit tile against reference transpose and write finite top-k densities."""
    sims = tile_unit @ ref_t  # (tile, M)
    # Replace any unexpected non-finite entry and mask invalid reference columns cleanly
    sims = np.where(np.isfinite(sims), sims, -2.0)
    if not np.all(ref_valid):
        sims[:, ~ref_valid] = -2.0
    rows_n = sims.shape[0]
    if use_exact:
        for local_r in range(rows_n):
            sims[local_r, global_start + local_r] = -2.0
    elif ref_indices is not None:
        for local_r in range(rows_n):
            r_pos = ref_indices.get(global_start + local_r)
            if r_pos is not None:
                sims[local_r, r_pos] = -2.0

    cols = sims.shape[1]
    if eff_k >= cols:
        top_vals = sims
    else:
        part_idx = np.argpartition(sims, cols - eff_k, axis=1)[:, -eff_k:]
        top_vals = np.take_along_axis(sims, part_idx, axis=1)
    valid_mask = top_vals > -1.5
    valid_vals = np.where(valid_mask, top_vals, 0.0)
    valid_cnt = np.sum(valid_mask, axis=1)
    means = np.where(valid_cnt > 0, np.sum(valid_vals, axis=1) / np.maximum(1, valid_cnt), 0.0)
    valid_list = tile_valid.tolist()
    for local_r, mean_val in enumerate(means.tolist()):
        mid = str(memory_ids[global_start + local_r])
        if not valid_list[local_r]:
            densities[mid] = 0.0
        else:
            val = float(mean_val)
            densities[mid] = round(val if math.isfinite(val) else 0.0, 6)


def compute_local_neighbor_densities(
    memory_ids: Sequence[str],
    vectors: Any,
    *,
    k: int = CSLS_DEFAULT_K,
    vector_revision: str = "",
) -> dict[str, float]:
    """Compute local k-NN mean cosine similarity ``r_T(x)`` for each vector.

    Excludes self-similarity and non-finite/corrupt vectors. Uses chunked float32
    tiles so full-corpus normalization never duplicates memory, and caps the
    reference pool for very large corpora to keep CPU & RAM tightly bounded.
    """
    n = len(memory_ids)
    if n < 2:
        return {str(mid): 0.0 for mid in memory_ids}
    eff_k = max(1, min(int(k or CSLS_DEFAULT_K), n - 1))

    np = _try_numpy()
    if np is not None:
        mat = vectors if (hasattr(vectors, "ndim") and getattr(vectors, "ndim", 0) == 2) else np.asarray(vectors, dtype=np.float32)
        if mat.shape[0] != n or mat.shape[1] == 0:
            return {str(mid): 0.0 for mid in memory_ids}

        use_exact = n <= CSLS_MAX_EXACT_ROWS
        if use_exact:
            ref_unit, ref_valid = _normalize_tile_f32(np, mat)
            ref_indices = None
        else:
            ref_count = min(n, CSLS_REFERENCE_SAMPLE_SIZE)
            digest = hashlib.blake2b(
                f"csls:{vector_revision}:{n}:{mat.shape[1]}".encode("utf-8", errors="ignore"),
                digest_size=8,
            ).digest()
            rng = random.Random(int.from_bytes(digest, "little"))
            ref_indices_list = sorted(rng.sample(range(n), ref_count))
            ref_indices = {orig_idx: ref_pos for ref_pos, orig_idx in enumerate(ref_indices_list)}
            ref_unit, ref_valid = _normalize_tile_f32(np, mat[ref_indices_list])
            eff_k = max(1, min(eff_k, ref_count - 1))

        ref_t = np.ascontiguousarray(ref_unit.T)
        densities: dict[str, float] = {}
        for start in range(0, n, CSLS_TILE_ROWS):
            end = min(n, start + CSLS_TILE_ROWS)
            if use_exact:
                tile_unit = ref_unit[start:end]
                tile_valid = ref_valid[start:end]
            else:
                tile_unit, tile_valid = _normalize_tile_f32(np, mat[start:end])
            _score_tile_against_refs(
                np,
                tile_unit,
                tile_valid,
                ref_t,
                ref_valid,
                global_start=start,
                use_exact=use_exact,
                ref_indices=ref_indices,
                eff_k=eff_k,
                memory_ids=memory_ids,
                densities=densities,
            )
        return densities

    # Pure-Python fallback (no numpy) with strict NaN/Inf isolation
    unit_rows: list[tuple[float, ...]] = []
    valid_rows: list[bool] = []
    for raw_vec in vectors:
        vals = [float(v) for v in raw_vec]
        if not vals or any(not math.isfinite(v) for v in vals):
            unit_rows.append(tuple(0.0 for _ in vals))
            valid_rows.append(False)
            continue
        norm_sq = math.fsum(v * v for v in vals)
        if math.isfinite(norm_sq) and norm_sq > 1e-12:
            inv = 1.0 / math.sqrt(norm_sq)
            unit_rows.append(tuple(v * inv for v in vals))
            valid_rows.append(True)
        else:
            unit_rows.append(tuple(0.0 for _ in vals))
            valid_rows.append(False)

    if n <= 512:
        ref_positions = list(range(n))
    else:
        digest = hashlib.blake2b(f"csls-py:{vector_revision}:{n}".encode("utf-8"), digest_size=8).digest()
        rng = random.Random(int.from_bytes(digest, "little"))
        ref_positions = sorted(rng.sample(range(n), 256))
        eff_k = max(1, min(eff_k, len(ref_positions) - 1))

    densities_py: dict[str, float] = {}
    for i in range(n):
        if not valid_rows[i]:
            densities_py[str(memory_ids[i])] = 0.0
            continue
        vi = unit_rows[i]
        sims_i: list[float] = []
        for j in ref_positions:
            if j == i or not valid_rows[j]:
                continue
            vj = unit_rows[j]
            dot = math.fsum(a * b for a, b in zip(vi, vj))
            if not math.isfinite(dot):
                continue
            sims_i.append(max(-1.0, min(1.0, dot)))
        if not sims_i:
            densities_py[str(memory_ids[i])] = 0.0
            continue
        sims_i.sort(reverse=True)
        top = sims_i[:eff_k]
        densities_py[str(memory_ids[i])] = round(math.fsum(top) / len(top), 6)
    return densities_py


def _count_compatible_block_rows(blocks: Sequence[Any]) -> tuple[list[Any], int, int]:
    """Filter snapshot blocks matching the primary vector dimension without copying data."""
    non_empty = [b for b in blocks if getattr(b, "refs", None) and int(getattr(b, "dimension", 0) or 0) > 0]
    if not non_empty:
        return [], 0, 0
    dim_counts: dict[int, int] = {}
    for blk in non_empty:
        d = int(blk.dimension)
        dim_counts[d] = dim_counts.get(d, 0) + len(blk.refs)
    dimension = max(dim_counts.items(), key=lambda kv: kv[1])[0]
    compat = [b for b in non_empty if int(b.dimension) == dimension]
    total = sum(len(b.refs) for b in compat)
    return compat, dimension, total


def _unpack_block_slice_f32(np: Any, blk: Any, start: int, end: int, dimension: int) -> Any:
    blk_mat = getattr(blk, "matrix", None)
    if blk_mat is not None:
        return np.asarray(blk_mat[start:end], dtype=np.float32)
    code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
    fmt = f"<{dimension}{code}"
    out = np.empty((end - start, dimension), dtype=np.float32)
    for local_i, row_idx in enumerate(range(start, end)):
        out[local_i] = struct.unpack(fmt, blk.row_slice_bytes(row_idx))
    return out


def compute_local_neighbor_densities_from_blocks(
    blocks: Sequence[Any],
    *,
    k: int = CSLS_DEFAULT_K,
    vector_revision: str = "",
) -> tuple[list[str], dict[str, float]]:
    """Streaming chunked CSLS density computation directly over snapshot blocks.

    Never allocates a full-corpus float32 copy: for 100k x 1024d float16 corpora,
    peak transient memory stays under ~15 MB instead of ~800 MB.
    """
    compat, dimension, n = _count_compatible_block_rows(blocks)
    if not compat or n < CSLS_MIN_CORPUS_SIZE:
        return [], {}
    mids: list[str] = []
    block_spans: list[tuple[int, int, Any]] = []
    cursor = 0
    for blk in compat:
        cnt = len(blk.refs)
        block_spans.append((cursor, cursor + cnt, blk))
        mids.extend(ref.memory_id for ref in blk.refs)
        cursor += cnt

    np = _try_numpy()
    if np is None:
        _mids_py, vecs_py = _extract_block_vectors(compat)
        return _mids_py, compute_local_neighbor_densities(
            _mids_py, vecs_py, k=k, vector_revision=vector_revision
        )

    eff_k = max(1, min(int(k or CSLS_DEFAULT_K), n - 1))
    use_exact = n <= CSLS_MAX_EXACT_ROWS
    if use_exact:
        ref_indices_list = list(range(n))
        ref_indices = None
    else:
        ref_count = min(n, CSLS_REFERENCE_SAMPLE_SIZE)
        digest = hashlib.blake2b(
            f"csls:{vector_revision}:{n}:{dimension}".encode("utf-8", errors="ignore"),
            digest_size=8,
        ).digest()
        rng = random.Random(int.from_bytes(digest, "little"))
        ref_indices_list = sorted(rng.sample(range(n), ref_count))
        ref_indices = {orig_idx: ref_pos for ref_pos, orig_idx in enumerate(ref_indices_list)}
        eff_k = max(1, min(eff_k, ref_count - 1))

    # Materialize ONLY the capped reference matrix (<= 1024 x D float32, ~4 MB at 1024d)
    ref_raw = np.empty((len(ref_indices_list), dimension), dtype=np.float32)
    span_idx = 0
    out_pos = 0
    total_refs = len(ref_indices_list)
    while out_pos < total_refs:
        g_idx = ref_indices_list[out_pos]
        while span_idx < len(block_spans) and g_idx >= block_spans[span_idx][1]:
            span_idx += 1
        b_start, b_end, blk = block_spans[span_idx]
        local_rows: list[int] = []
        while out_pos < total_refs and ref_indices_list[out_pos] < b_end:
            local_rows.append(ref_indices_list[out_pos] - b_start)
            out_pos += 1
        blk_mat = getattr(blk, "matrix", None)
        if blk_mat is not None:
            ref_raw[out_pos - len(local_rows) : out_pos] = np.asarray(blk_mat[local_rows], dtype=np.float32)
        else:
            code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
            fmt = f"<{dimension}{code}"
            for i_rel, lr in enumerate(local_rows):
                ref_raw[out_pos - len(local_rows) + i_rel] = struct.unpack(fmt, blk.row_slice_bytes(lr))

    ref_unit, ref_valid = _normalize_tile_f32(np, ref_raw)
    del ref_raw
    ref_t = np.ascontiguousarray(ref_unit.T)

    densities: dict[str, float] = {}
    for b_start, b_end, blk in block_spans:
        blk_len = b_end - b_start
        for local_start in range(0, blk_len, CSLS_TILE_ROWS):
            local_end = min(blk_len, local_start + CSLS_TILE_ROWS)
            global_start = b_start + local_start
            if use_exact:
                tile_unit = ref_unit[global_start : b_start + local_end]
                tile_valid = ref_valid[global_start : b_start + local_end]
            else:
                tile_raw = _unpack_block_slice_f32(np, blk, local_start, local_end, dimension)
                tile_unit, tile_valid = _normalize_tile_f32(np, tile_raw)
            _score_tile_against_refs(
                np,
                tile_unit,
                tile_valid,
                ref_t,
                ref_valid,
                global_start=global_start,
                use_exact=use_exact,
                ref_indices=ref_indices,
                eff_k=eff_k,
                memory_ids=mids,
                densities=densities,
            )
    return mids, densities


def _extract_block_vectors(blocks: Sequence[Any]) -> tuple[list[str], Any]:
    """Flatten snapshot blocks into ``(memory_ids, 2D float32 array or list)``."""
    non_empty = [b for b in blocks if getattr(b, "refs", None) and int(getattr(b, "dimension", 0) or 0) > 0]
    if not non_empty:
        return [], ()
    dimension = int(non_empty[0].dimension)
    mids: list[str] = []
    np = _try_numpy()
    if np is not None:
        arrays: list[Any] = []
        for blk in non_empty:
            if int(getattr(blk, "dimension", 0) or 0) != dimension:
                continue
            refs = blk.refs
            blk_mat = getattr(blk, "matrix", None)
            if blk_mat is not None:
                arrays.append(blk_mat.astype(np.float32, copy=False))
                mids.extend(ref.memory_id for ref in refs)
            else:
                code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
                fmt = f"<{dimension}{code}"
                rows_arr = np.empty((len(refs), dimension), dtype=np.float32)
                for idx, ref in enumerate(refs):
                    rows_arr[idx] = struct.unpack(fmt, blk.row_slice_bytes(idx))
                    mids.append(ref.memory_id)
                arrays.append(rows_arr)
        if not arrays:
            return [], ()
        full_mat = arrays[0] if len(arrays) == 1 else np.vstack(arrays)
        return mids, full_mat

    vecs_py: list[tuple[float, ...]] = []
    for blk in non_empty:
        if int(getattr(blk, "dimension", 0) or 0) != dimension:
            continue
        code = _DTYPE_STRUCT_CODE.get(getattr(blk, "dtype", "<f4"), "f")
        fmt = f"<{dimension}{code}"
        for idx, ref in enumerate(blk.refs):
            raw = blk.row_slice_bytes(idx)
            if not raw:
                continue
            mids.append(ref.memory_id)
            vecs_py.append(tuple(float(v) for v in struct.unpack(fmt, raw)))
    return mids, vecs_py


def _get_store_csls_cache(store: Any) -> OrderedDict[tuple[Any, ...], CslsNeighborhoodIndex]:
    cache = getattr(store, "_csls_index_cache", None)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        store._csls_index_cache = cache
    return cache


@dataclass(slots=True)
class _CslsInflightState:
    target_revision: str
    cache_epoch: int
    k: int
    event: threading.Event = field(default_factory=threading.Event)
    result: CslsNeighborhoodIndex | None = None
    thread: threading.Thread | None = None


def _get_store_csls_inflight(store: Any) -> dict[tuple[Any, ...], _CslsInflightState]:
    inflight = getattr(store, "_csls_inflight_builds", None)
    if not isinstance(inflight, dict):
        inflight = {}
        store._csls_inflight_builds = inflight
    return inflight


def _get_store_csls_last_build_ts(store: Any) -> dict[tuple[Any, ...], float]:
    ts_map = getattr(store, "_csls_last_build_mono", None)
    if not isinstance(ts_map, dict):
        ts_map = {}
        store._csls_last_build_mono = ts_map
    return ts_map


def clear_csls_index_cache(store: Any) -> None:
    """Clear all cached per-scope CSLS neighborhood indexes on ``store``."""
    cache = getattr(store, "_csls_index_cache", None)
    if isinstance(cache, OrderedDict):
        cache.clear()
    ts_map = getattr(store, "_csls_last_build_mono", None)
    if isinstance(ts_map, dict):
        ts_map.clear()


def get_cached_csls_index(
    store: Any,
    *,
    scope_key: tuple[Any, ...],
    vector_revision: str,
    cache_epoch: int | None = None,
) -> CslsNeighborhoodIndex | None:
    """Look up a previously built CSLS index for ``(scope_key, vector_revision)``."""
    if store is None:
        return None
    lock = getattr(store, "_vector_search_lock", None) or _FALLBACK_LOCK
    rev = str(vector_revision or "")
    with lock:
        cache = getattr(store, "_csls_index_cache", None)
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


def wait_for_csls_background_builds(store: Any, *, timeout: float = 10.0) -> None:
    """Wait for any active background CSLS rebuild threads on ``store`` (test/shutdown helper)."""
    if store is None:
        return
    lock = getattr(store, "_vector_search_lock", None) or _FALLBACK_LOCK
    with lock:
        states = list(_get_store_csls_inflight(store).values())
    deadline = time.monotonic() + max(0.05, float(timeout or 10.0))
    for st in states:
        remaining = max(0.0, deadline - time.monotonic())
        st.event.wait(timeout=remaining)


def _build_csls_index_from_blocks(
    *,
    scope_key: tuple[Any, ...],
    vector_revision: str,
    cache_epoch: int,
    blocks: Sequence[Any],
    eff_k: int,
) -> CslsNeighborhoodIndex | None:
    mids, densities = compute_local_neighbor_densities_from_blocks(
        blocks,
        k=eff_k,
        vector_revision=vector_revision,
    )
    if len(mids) < CSLS_MIN_CORPUS_SIZE or not densities:
        return None
    vals = list(densities.values())
    med_d = round(float(median(vals)), 6) if vals else 0.0
    mean_d = round(math.fsum(vals) / len(vals), 6) if vals else 0.0
    return CslsNeighborhoodIndex(
        scope_key=scope_key,
        vector_revision=vector_revision,
        cache_epoch=cache_epoch,
        k=eff_k,
        corpus_size=len(mids),
        densities=densities,
        median_density=med_d,
        mean_density=mean_d,
    )


def ensure_csls_index(
    store: Any,
    *,
    scope_key: tuple[Any, ...],
    vector_revision: str,
    cache_epoch: int,
    blocks: Sequence[Any],
    k: int = CSLS_DEFAULT_K,
    blocking: bool | None = None,
    debounce_seconds: float = CSLS_BACKGROUND_DEBOUNCE_SECONDS,
) -> CslsNeighborhoodIndex | None:
    """Lazily build or reuse the per-scope CSLS ``r_T(x)`` index with single-flight protection.

    - Small corpora (``<= CSLS_SYNC_BUILD_MAX_ROWS``) build synchronously under a
      per-scope single-flight event so concurrent requests never stampede.
    - Large corpora (``> CSLS_SYNC_BUILD_MAX_ROWS``, e.g. 100k vectors) return any
      previous-revision index immediately (new entries use ``median_density``) and
      schedule a single-flight debounced background rebuild so foreground retrieval
      never stalls on the hot path.
    """
    if store is None:
        return None
    rev = str(vector_revision or "")
    epoch = int(cache_epoch)
    eff_k = max(1, int(k or CSLS_DEFAULT_K))
    lock = getattr(store, "_vector_search_lock", None) or _FALLBACK_LOCK

    with lock:
        cache = _get_store_csls_cache(store)
        cached = cache.get(scope_key)
        if (
            cached is not None
            and cached.vector_revision == rev
            and cached.cache_epoch == epoch
            and cached.k == eff_k
        ):
            cache.move_to_end(scope_key)
            return cached

    if not blocks:
        with lock:
            _get_store_csls_cache(store).pop(scope_key, None)
        return None

    compat_blocks, _dim, total_rows = _count_compatible_block_rows(blocks)
    if total_rows < CSLS_MIN_CORPUS_SIZE:
        with lock:
            _get_store_csls_cache(store).pop(scope_key, None)
        return None

    run_sync = (total_rows <= CSLS_SYNC_BUILD_MAX_ROWS) if blocking is None else bool(blocking)
    now_mono = time.monotonic()

    with lock:
        cache = _get_store_csls_cache(store)
        cached = cache.get(scope_key)
        if (
            cached is not None
            and cached.vector_revision == rev
            and cached.cache_epoch == epoch
            and cached.k == eff_k
        ):
            cache.move_to_end(scope_key)
            return cached
        stale_reusable = (
            cached
            if (cached is not None and cached.cache_epoch == epoch and cached.k == eff_k)
            else None
        )
        inflight_map = _get_store_csls_inflight(store)
        existing_inflight = inflight_map.get(scope_key)
        if existing_inflight is not None:
            if not run_sync:
                # A background/concurrent single-flight build is already in progress.
                return stale_reusable
            wait_state = existing_inflight
            is_leader = False
        else:
            if not run_sync and stale_reusable is not None:
                last_ts = _get_store_csls_last_build_ts(store).get(scope_key, 0.0)
                if debounce_seconds > 0 and (now_mono - last_ts) < debounce_seconds:
                    # Debounce burst writes while serving the previous-revision densities.
                    return stale_reusable
            wait_state = _CslsInflightState(
                target_revision=rev,
                cache_epoch=epoch,
                k=eff_k,
            )
            inflight_map[scope_key] = wait_state
            is_leader = True

    def _publish_result(index: CslsNeighborhoodIndex | None) -> None:
        with lock:
            current_epoch = int(getattr(store, "_vector_cache_epoch", epoch))
            if index is not None and current_epoch == epoch:
                cache = _get_store_csls_cache(store)
                cache.pop(scope_key, None)
                cache[scope_key] = index
                while len(cache) > CSLS_CACHE_MAX_SCOPES:
                    cache.popitem(last=False)
                _get_store_csls_last_build_ts(store)[scope_key] = time.monotonic()
            wait_state.result = index
            if _get_store_csls_inflight(store).get(scope_key) is wait_state:
                _get_store_csls_inflight(store).pop(scope_key, None)
            wait_state.event.set()

    if not is_leader:
        wait_state.event.wait()
        with lock:
            fresh = _get_store_csls_cache(store).get(scope_key)
            if (
                fresh is not None
                and fresh.vector_revision == rev
                and fresh.cache_epoch == epoch
                and fresh.k == eff_k
            ):
                return fresh
        return wait_state.result

    if not run_sync:
        blocks_snapshot = tuple(compat_blocks)

        def _bg_worker() -> None:
            built: CslsNeighborhoodIndex | None = None
            try:
                built = _build_csls_index_from_blocks(
                    scope_key=scope_key,
                    vector_revision=rev,
                    cache_epoch=epoch,
                    blocks=blocks_snapshot,
                    eff_k=eff_k,
                )
            except Exception:
                built = None
            finally:
                _publish_result(built)

        worker = threading.Thread(
            target=_bg_worker,
            name=f"mc-csls-build-{epoch}",
            daemon=True,
        )
        wait_state.thread = worker
        worker.start()
        return stale_reusable

    built_sync: CslsNeighborhoodIndex | None = None
    try:
        built_sync = _build_csls_index_from_blocks(
            scope_key=scope_key,
            vector_revision=rev,
            cache_epoch=epoch,
            blocks=compat_blocks,
            eff_k=eff_k,
        )
    finally:
        _publish_result(built_sync)
    return built_sync


__all__ = [
    "CSLS_BACKGROUND_DEBOUNCE_SECONDS",
    "CSLS_CACHE_MAX_SCOPES",
    "CSLS_DEFAULT_K",
    "CSLS_MAX_EXACT_ROWS",
    "CSLS_MIN_CORPUS_SIZE",
    "CSLS_REFERENCE_SAMPLE_SIZE",
    "CSLS_SYNC_BUILD_MAX_ROWS",
    "CslsNeighborhoodIndex",
    "clear_csls_index_cache",
    "compute_local_neighbor_densities",
    "compute_local_neighbor_densities_from_blocks",
    "csls_calibrated_score",
    "csls_raw_score",
    "ensure_csls_index",
    "get_cached_csls_index",
    "wait_for_csls_background_builds",
]

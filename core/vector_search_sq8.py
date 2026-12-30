"""SQ8 storage isolation, compaction, and global two-stage search helpers for ``core/vector_search.py``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import heapq
from typing import Any


def compact_block_to_sq8(
    block: Any,
    index: Any | None = None,
    *,
    refs_overhead_fn: Callable[[Sequence[Any]], int],
) -> Any:
    """Replace resident dense matrix on a root VectorBlock with its SQ8 index (~4x RAM cut)."""
    if block.parent_block is not None:
        return block.parent_block.compact_to_sq8(index)
    sq8_idx = index if index is not None else block._sq8_index
    if sq8_idx is None:
        from .sq8_quantizer import PureNumpySQ8Index

        mat = block.matrix
        if mat is None or getattr(mat, "ndim", 0) != 2 or int(mat.shape[0]) != len(block.refs):
            return None
        sq8_idx = PureNumpySQ8Index.fit([r.memory_id for r in block.refs], mat)
    # Publish SQ8 index BEFORE releasing dense backing so concurrent readers never see both empty.
    block._sq8_index = sq8_idx
    block._matrix = None
    block._values = b""
    block._owned_bytes = int(sq8_idx.memory_bytes) + refs_overhead_fn(block.refs)
    return sq8_idx


def is_block_compacted_sq8(block: Any) -> bool:
    """Return True if ``block`` (or its root) stores SQ8-only without dense matrix/bytes."""
    root = block.parent_block if getattr(block, "parent_block", None) is not None else block
    return (
        getattr(root, "_sq8_index", None) is not None
        and getattr(root, "_matrix", None) is None
        and not getattr(root, "_values", b"")
    )


def has_compacted_sq8_blocks(blocks: Sequence[Any]) -> bool:
    """Return True if any block (or its root) has dropped dense storage in favor of SQ8-only."""
    return any(is_block_compacted_sq8(blk) for blk in (blocks or ()))


def slice_compacted_sq8_block(
    block: Any,
    keep_indices: Sequence[int],
    kept_refs: tuple[Any, ...],
    *,
    block_cls: type[Any],
    refs_overhead_fn: Callable[[Sequence[Any]], int],
) -> Any:
    """Slice a compacted SQ8 root block directly without dequantization or re-quantization."""
    new_sq8 = block._sq8_index.subset(keep_indices)
    new_block = block_cls(kept_refs, b"", block.dimension, dtype=block.dtype)
    compact_block_to_sq8(new_block, new_sq8, refs_overhead_fn=refs_overhead_fn)
    return new_block


def sq8_storage_mode_for_context(store: Any = None, *, for_prewarm: bool = False) -> str:
    """Return ``'sq8'`` when compacted SQ8 storage is active, otherwise ``'dense'``."""
    from .sq8_quantizer import is_sq8_compact_context, normalize_sq8_mode, np as sq8_np

    if sq8_np is None:
        return "dense"
    if for_prewarm:
        plan = getattr(store, "_performance_plan", None)
        if plan is None:
            return "dense"
        return "sq8" if normalize_sq8_mode(getattr(plan, "sq8_quantization_mode", "auto")) == "sq8_rerank" else "dense"
    return "sq8" if is_sq8_compact_context() else "dense"


def make_corpus_key(
    provider_id: str,
    dimension: int,
    include_pending: bool,
    max_text_chars: int,
    target_precision: str,
    *,
    storage_mode: str = "dense",
) -> tuple[Any, ...]:
    base: tuple[Any, ...] = (provider_id, dimension, bool(include_pending), max_text_chars, target_precision)
    return (*base, "sq8") if storage_mode == "sq8" else base


def make_snapshot_key(base_key: tuple[Any, ...], *, storage_mode: str = "dense") -> tuple[Any, ...]:
    return (*base_key, "sq8") if storage_mode == "sq8" else base_key


def lookup_snapshot_for_mode(
    search_cache: Mapping[tuple[Any, ...], Any],
    corpus_cache: Mapping[tuple[Any, ...], Any],
    base_key: tuple[Any, ...],
    *,
    storage_mode: str,
    expected_revision: str = "",
    selection_time: float = 0.0,
    target_precision: str = "",
) -> tuple[tuple[Any, ...], Any]:
    """Resolve isolated cache key + compatible snapshot without sharing mutable blocks across modes."""
    target_key = make_snapshot_key(base_key, storage_mode=storage_mode)
    if storage_mode != "sq8":
        snap = search_cache.get(base_key)
        if snap is not None and (
            getattr(snap, "storage_mode", "") == "sq8"
            or has_compacted_sq8_blocks(snap.blocks)
        ):
            return base_key, None
        return base_key, snap

    snap = search_cache.get(target_key)
    if snap is not None:
        return target_key, snap

    # Compatibility ONLY for externally injected standalone 5-tuple snapshots
    # (storage_mode == "") without dense corpora when genuinely usable on this lookup.
    legacy_snap = search_cache.get(base_key)
    if legacy_snap is None or getattr(legacy_snap, "storage_mode", "") != "":
        return target_key, None
    has_dense_corpus = any(
        not (isinstance(c_key, tuple) and len(c_key) >= 6 and c_key[-1] == "sq8")
        for c_key in corpus_cache
    )
    if has_dense_corpus:
        return target_key, None
    if expected_revision and not snapshot_cache_usable(
        legacy_snap,
        expected_revision=expected_revision,
        selection_time=selection_time,
        target_precision=target_precision or getattr(legacy_snap, "precision", "float32"),
        storage_mode=storage_mode,
    ):
        return target_key, None
    return base_key, legacy_snap


def snapshot_cache_usable(
    cached: Any,
    *,
    expected_revision: str,
    selection_time: float,
    target_precision: str,
    storage_mode: str,
    budget: int | None = None,
    require_complete: bool = False,
) -> bool:
    """Return True if ``cached`` matches revision/clock/precision/mode without cross-mode leakage."""
    if cached is None:
        return False
    if cached.revision != expected_revision or cached.valid_until <= selection_time:
        return False
    if getattr(cached, "precision", target_precision) != target_precision:
        return False
    if require_complete and not cached.complete:
        return False
    if budget is not None and cached.owned_bytes > budget:
        return False
    snap_mode = getattr(cached, "storage_mode", "")
    if storage_mode != "sq8" and (snap_mode == "sq8" or has_compacted_sq8_blocks(cached.blocks)):
        return False
    if storage_mode == "sq8" and snap_mode == "dense":
        return False
    return True


def score_blocks_into_selected_sq8(
    blocks: Sequence[Any],
    query: Sequence[float],
    selected: list[tuple[float, Any]],
    *,
    top_k: int,
    threshold: float,
    excluded_types: frozenset[str],
    ref_filter: Callable[[Any], bool] | None,
    check_cancelled: Callable[[], None] | None = None,
) -> bool:
    """Score ``blocks`` in one global 2-stage SQ8 pass (or exact 1-row loader) and merge into ``selected``."""
    from .sq8_quantizer import search_blocks_top_k_sq8

    best = search_blocks_top_k_sq8(
        blocks,
        query,
        top_k=top_k,
        threshold=threshold,
        excluded_types=excluded_types,
        ref_filter=ref_filter,
        check_cancelled=check_cancelled,
    )
    if best is None:
        return False
    if best:
        selected[:] = heapq.nsmallest(
            top_k,
            selected + best,
            key=lambda item: (-item[0], item[1].memory_id),
        )
    return True


def make_sq8_view_collector(
    accept: Callable[[Any], None],
    budget: int,
    total_rows: int,
    *,
    score_blocks_fn: Callable[[Sequence[Any]], bool] | None = None,
) -> tuple[Callable[[Any, int, Sequence[Any]], None], Callable[[Sequence[Any]], None]]:
    """Defer view-block scoring for global 2-stage SQ8 while flushing losslessly before any eviction."""
    from .sq8_quantizer import (
        _SQ8_SEARCH_CTX,
        is_sq8_compact_context,
        set_sq8_search_total_vectors,
        should_activate_sq8,
    )

    set_sq8_search_total_vectors(total_rows)
    sq8_ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    defer = score_blocks_fn is not None and (
        is_sq8_compact_context()
        or (isinstance(sq8_ctx, dict) and should_activate_sq8(sq8_ctx.get("mode"), total_rows))
    )
    streamed = not defer

    def on_before_retain(block: Any, current_retained: int, current_blocks: Sequence[Any]) -> None:
        nonlocal streamed
        if streamed:
            accept(block)
            return
        if current_blocks and current_retained + block.owned_bytes > budget:
            streamed = True
            for existing in current_blocks:
                accept(existing)
            accept(block)

    def finish(retained_blocks: Sequence[Any]) -> None:
        if streamed or not retained_blocks:
            return
        if not (score_blocks_fn is not None and score_blocks_fn(retained_blocks)):
            for blk in retained_blocks:
                accept(blk)

    return on_before_retain, finish


def make_sq8_cold_accept(
    accept: Callable[[Any], None],
    budget: int,
    *,
    score_blocks_fn: Callable[[Sequence[Any]], bool] | None = None,
) -> tuple[Callable[[Any], None], Callable[[], None]]:
    """Defer block scoring during cold scan so global 2-stage SQ8 runs across all retained blocks."""
    from .sq8_quantizer import _SQ8_SEARCH_CTX, set_sq8_search_total_vectors

    sq8_ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    defer_accept = isinstance(sq8_ctx, dict) and sq8_ctx.get("mode") in {"auto", "sq8_rerank"}
    if not defer_accept:
        return accept, (lambda: None)

    deferred_blocks: list[Any] = []
    deferred_bytes = 0
    deferred_flushed = False
    deferred_seen_rows = 0

    def _cold_accept(block: Any) -> None:
        nonlocal deferred_bytes, deferred_flushed, deferred_seen_rows
        deferred_seen_rows += len(block.refs)
        if not deferred_flushed and deferred_bytes + block.byte_size <= budget:
            deferred_blocks.append(block)
            deferred_bytes += block.byte_size
            return
        set_sq8_search_total_vectors(deferred_seen_rows)
        if deferred_blocks:
            for pending_block in deferred_blocks:
                accept(pending_block)
            deferred_blocks.clear()
        deferred_flushed = True
        accept(block)

    def _flush() -> None:
        if deferred_blocks:
            set_sq8_search_total_vectors(deferred_seen_rows)
            if score_blocks_fn is not None and score_blocks_fn(deferred_blocks):
                deferred_blocks.clear()
                return
            for pending_block in deferred_blocks:
                accept(pending_block)
            deferred_blocks.clear()

    return _cold_accept, _flush


def compact_corpus_sq8_blocks(
    corpus: Any,
    *,
    check_cancelled: Callable[[], None] | None = None,
    force_compact: bool = False,
) -> None:
    """Compact unpublished corpus root blocks to SQ8-only and refresh ``corpus.vector_bytes``."""
    from .sq8_quantizer import PureNumpySQ8Index, is_sq8_compact_context, np as sq8_np

    if sq8_np is None or not getattr(corpus, "vector_blocks", None):
        return
    if not (force_compact or is_sq8_compact_context()):
        return
    total_rows = sum(len(b.refs) for b in corpus.vector_blocks)
    if total_rows < 2:
        corpus.vector_bytes = sum(b.owned_bytes for b in corpus.vector_blocks)
        return
    for block in corpus.vector_blocks:
        if check_cancelled is not None:
            check_cancelled()
        refs = getattr(block, "refs", ())
        n_rows = len(refs)
        dim = int(getattr(block, "dimension", 0) or 0)
        if n_rows <= 0 or dim <= 0:
            continue
        existing = getattr(block, "_sq8_index", None)
        if not isinstance(existing, PureNumpySQ8Index) or existing.size != n_rows or existing.dim != dim:
            if getattr(block, "_matrix", None) is None and not getattr(block, "_values", b""):
                continue
            mat = block.matrix
            if mat is None or getattr(mat, "ndim", 0) != 2 or int(mat.shape[0]) != n_rows:
                continue
            existing = PureNumpySQ8Index.fit([r.memory_id for r in refs], mat)
            block._sq8_index = existing
        if getattr(block, "_matrix", None) is not None or bool(getattr(block, "_values", b"")):
            block.compact_to_sq8(existing)
    corpus.vector_bytes = sum(b.owned_bytes for b in corpus.vector_blocks)


def prewarm_corpus_sq8_blocks(
    store: Any,
    corpus: Any,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> None:
    """Pre-fit (and compact in ``sq8_rerank`` mode) unpublished root SQ8 indexes off-loop."""
    plan = getattr(store, "_performance_plan", None)
    if plan is None or not getattr(corpus, "vector_blocks", None):
        return
    from .sq8_quantizer import PureNumpySQ8Index, normalize_sq8_mode, should_activate_sq8

    sq8_mode = normalize_sq8_mode(getattr(plan, "sq8_quantization_mode", "auto"), default="auto")
    total_rows = sum(len(b.refs) for b in corpus.vector_blocks)
    if not should_activate_sq8(sq8_mode, total_rows):
        return
    if sq8_mode == "sq8_rerank":
        compact_corpus_sq8_blocks(corpus, check_cancelled=check_cancelled, force_compact=True)
        return
    for block in corpus.vector_blocks:
        if check_cancelled is not None:
            check_cancelled()
        refs = getattr(block, "refs", ())
        n_rows = len(refs)
        dim = int(getattr(block, "dimension", 0) or 0)
        if n_rows <= 0 or dim <= 0:
            continue
        existing = getattr(block, "_sq8_index", None)
        if not isinstance(existing, PureNumpySQ8Index) or existing.size != n_rows or existing.dim != dim:
            mat = block.matrix
            if mat is None or getattr(mat, "ndim", 0) != 2 or int(mat.shape[0]) != n_rows:
                continue
            block._sq8_index = PureNumpySQ8Index.fit([r.memory_id for r in refs], mat)


def is_sq8_active_for_blocks(blocks: Sequence[Any], *, set_total: bool = False) -> bool:
    """Return True if SQ8 coarse-to-fine or compacted exact search applies to ``blocks``."""
    from .sq8_quantizer import (
        _SQ8_SEARCH_CTX,
        is_sq8_compact_context,
        set_sq8_search_total_vectors,
        should_activate_sq8,
    )

    total_vectors = sum(len(b.refs) for b in blocks)
    if set_total:
        set_sq8_search_total_vectors(total_vectors)
    sq8_ctx = getattr(_SQ8_SEARCH_CTX, "active", None)
    if isinstance(sq8_ctx, dict) and should_activate_sq8(sq8_ctx.get("mode"), total_vectors):
        return True
    return is_sq8_compact_context() and has_compacted_sq8_blocks(blocks)

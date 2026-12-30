"""Exact, authorized vector search with shared incremental corpus and bounded snapshots.

Only IDs, text versions and normalized numeric blocks survive snapshot building.
The caller supplies the existing visibility/lifecycle decision, not a second ACL.

Two invariants keep this module honest:

* A snapshot always covers every row that was eligible at ``revision``. A
  snapshot that lost blocks is flagged ``complete=False`` and the missing rows
  are re-read from SQLite before scoring, so a cache hit can never answer from a
  subset of the authorized corpus. ``embedding_snapshot_partial`` in the
  diagnostics says when that happened.
* The byte budget is a retention policy, not a correctness knob: raising or
  lowering it only changes how much work a later turn reuses.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
import heapq
import inspect
import math
import operator
import sqlite3
import struct
import threading
import time
import weakref
from typing import Any, Callable, Iterable

from .csls_index import clear_csls_index_cache, ensure_csls_index
from .entity_vector_pool import clear_entity_vector_pool_cache
from .evt_probe_pool import clear_evt_probe_pool_cache, ensure_evt_probe_pool
from .memory_atom import row_value
from .models import (
    MemoryRecord,
    clean_text,
    is_matching_embedding_hash,
    is_memory_placeholder,
    memory_embedding_text_hash,
)
from .profile_quality import PROFILE_MEMORY_TYPES
from .scope_envelope import ScopeEnvelope


# Retention budget for published snapshots. 64MB used to be hard-coded here,
# which made the cache dead on any real deployment: one 4096-dim provider with
# 11k rows needs ~350MB (a single authorized group subset is already ~73MB), so
# every build tripped the ceiling, threw the snapshot away and re-scanned the
# whole corpus each turn (~1.2s). The default is now sized for that reality and
# configurable via ``retrieval_advanced.vector_snapshot_cache_mb``.
CACHE_BYTES = 512 * 1024 * 1024
MIN_CACHE_BYTES = 64 * 1024 * 1024
MAX_CACHE_BYTES = 8 * 1024 * 1024 * 1024
MB = 1024 * 1024
BLOCK_BYTES = 4 * 1024 * 1024
CACHE_ENTRIES = 4
_SNAPSHOT_CACHE_ENTRIES = 16
_MAX_DELTA_SYNC_ROWS = 2000
_SELECTION_CACHE_MAX_ENTRIES = 32
_SCORE_STRIP_ROWS = 512

_PRECISION_TO_DTYPE: dict[str, str] = {
    "float64": "<f8",
    "float32": "<f4",
    "float16": "<f2",
}
_DTYPE_ITEMSIZE: dict[str, int] = {
    "<f8": 8,
    "<f4": 4,
    "<f2": 2,
}
_DTYPE_STRUCT_CODE: dict[str, str] = {
    "<f8": "d",
    "<f4": "f",
    "<f2": "e",
}
_ITEMSIZE_TO_DTYPE: dict[int, str] = {
    8: "<f8",
    4: "<f4",
    2: "<f2",
}

# Only keep lightweight scalar metadata fields needed for visibility, ACL,
# profile-quality, and lifecycle checks inside long-lived VectorCorpus entries.
_CORPUS_KEEP_METADATA_KEYS: frozenset[str] = frozenset({
    "bot_id",
    "owner_bot_id",
    "participant_user_id",
    "participant_user_ids",
    "user_id",
    "target_id",
    "group_id",
    "session_id",
    "scope",
    "visibility",
    "visibility_ceiling",
    "strict_session_only",
    "platform",
    "platform_family",
    "persona_id",
    "private_companion_persona_id",
    "subject_person_id",
    "identity_assurance",
    "source_plugin",
    "allowed_readers",
    "acl_scope",
    "core_memory",
    "valid_from",
    "valid_to",
    "expires_at",
    "decay_mode",
    "validity_status",
    "sensitivity",
    "llm_sensitivity",
    "durability",
    "salience",
    "reinforcement_score",
    "open_loop_weight",
    "promise_weight",
    "emotional_debt_weight",
    "start_at",
    "end_at",
    "source_start_at",
    "source_end_at",
    "time_range_start",
    "time_range_end",
    "summarizer",
    "summary_schema_version",
    "archive_ref",
    "placeholder",
    "profile_state",
    "status",
    "resolved_at",
    "open_loop_status",
    "open_loops",
    "superseded_by",
    "assertion_superseded_by",
    "conflict_reason",
    "conflicts_with",
    "profile_conflict",
    "profile_dimension",
    "dimension",
    "profile_value",
    "value",
    "normalized_value",
    "kind",
    "profile_cardinality",
    "extraction_quality",
    "extraction_quality_score",
    "evidence_strength",
    "evidence_count",
    "independent_evidence_count",
    "extractor",
    "producer_kind",
})

_SHARED_QUERY_VECTOR_CACHE_LOCK = threading.Lock()
_SHARED_QUERY_VECTOR_CACHE: OrderedDict[tuple[int, str, str, str], tuple[Any, float, tuple[float, ...]]] = OrderedDict()
_SHARED_QUERY_VECTOR_CACHE_MAX_ENTRIES = 256

# Local L1 LRU/TTL cache for short messages & frequent phrases across ALL
# embedding tasks (recall queries, indexing short facts, turn probes) to avoid
# redundant embedding RPC round-trips.
_SHORT_MSG_EMBED_CACHE_LOCK = threading.Lock()
_SHORT_MSG_EMBED_CACHE: OrderedDict[tuple[int, str, str, str, str], tuple[Any, float, tuple[float, ...]]] = OrderedDict()
SHORT_MESSAGE_EMBEDDING_CACHE_MAX_ENTRIES = 1024
SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS = 256
SHORT_MESSAGE_EMBEDDING_CACHE_DEFAULT_TTL_SECONDS = 600.0
_SHORT_MSG_EMBED_STATS = {"hits": 0, "misses": 0, "puts": 0}


def _target_corpus_precision(store: Any) -> str:
    from .store import DEFAULT_VECTOR_PRECISION, normalize_vector_precision

    return normalize_vector_precision(
        getattr(store, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
    )


def _precision_to_dtype(precision: str) -> str:
    return _PRECISION_TO_DTYPE.get(str(precision or "").strip().lower(), "<f4")


def _dtype_itemsize(dtype: str) -> int:
    return _DTYPE_ITEMSIZE.get(dtype, 4)


def _detect_blob_dtype(byte_length: int, dimension: int) -> str:
    if dimension <= 0 or byte_length <= 0 or byte_length % dimension != 0:
        return ""
    return _ITEMSIZE_TO_DTYPE.get(byte_length // dimension, "")


def _slim_corpus_memory(memory: MemoryRecord) -> MemoryRecord:
    """Drop bulky content/evidence/metadata from cached corpus eligibility stubs."""
    raw_meta = memory.metadata if type(memory.metadata) is dict else (memory.metadata if isinstance(memory.metadata, dict) else {})
    slim_meta = (
        {k: v for k, v in raw_meta.items() if k in _CORPUS_KEEP_METADATA_KEYS}
        if raw_meta
        else {}
    )
    mem_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
    keep_content = (
        mem_type in PROFILE_MEMORY_TYPES
        or bool(slim_meta.get("profile_state"))
        or is_memory_placeholder(memory)
    )
    clone_slim = getattr(memory, "clone_slim", None)
    if callable(clone_slim):
        return clone_slim(keep_content=keep_content, slim_meta=slim_meta)
    slim = copy.copy(memory)
    if not keep_content:
        slim.content = ""
    slim.evidence = []
    slim.metadata = slim_meta
    return slim


def normalize_query_embedding_text(text: str) -> str:
    """Canonicalize query text for short-TTL embedding deduplication."""
    cleaned = clean_text(text, 2000)
    if not cleaned:
        return ""
    return " ".join(cleaned.split()).casefold()


def get_shared_query_embedding(
    provider: Any,
    provider_id: str,
    text: str,
    ttl_seconds: float,
) -> list[float]:
    """Look up a recently computed query embedding shared across engines/services."""
    norm_text = normalize_query_embedding_text(text)
    if provider is None or ttl_seconds <= 0 or not norm_text:
        return []
    cache_key = (id(provider), type(provider).__qualname__, str(provider_id or ""), norm_text)
    now = time.monotonic()
    with _SHARED_QUERY_VECTOR_CACHE_LOCK:
        entry = _SHARED_QUERY_VECTOR_CACHE.get(cache_key)
        if entry is None:
            return []
        provider_ref, stored_at, vector = entry
        if provider_ref is not None and provider_ref() is not provider:
            _SHARED_QUERY_VECTOR_CACHE.pop(cache_key, None)
            return []
        if now - stored_at > ttl_seconds:
            _SHARED_QUERY_VECTOR_CACHE.pop(cache_key, None)
            return []
        _SHARED_QUERY_VECTOR_CACHE.move_to_end(cache_key)
        return list(vector)


def put_shared_query_embedding(
    provider: Any,
    provider_id: str,
    text: str,
    vector: Iterable[float],
) -> None:
    """Store a normalized query embedding in the bounded process-wide LRU cache."""
    norm_text = normalize_query_embedding_text(text)
    if provider is None or not norm_text:
        return
    try:
        provider_ref: Any = weakref.ref(provider)
    except TypeError:
        provider_ref = None
    try:
        items = iter(vector)
    except TypeError:
        return
    values_list: list[float] = []
    for v in items:
        if isinstance(v, bool):
            return
        try:
            fv = float(v)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(fv):
            return
        values_list.append(fv)
    if not values_list:
        return
    norm = math.hypot(*values_list)
    if not math.isfinite(norm) or norm <= 0.0:
        return
    values = tuple(values_list)
    cache_key = (id(provider), type(provider).__qualname__, str(provider_id or ""), norm_text)
    now = time.monotonic()
    with _SHARED_QUERY_VECTOR_CACHE_LOCK:
        _SHARED_QUERY_VECTOR_CACHE[cache_key] = (provider_ref, now, values)
        _SHARED_QUERY_VECTOR_CACHE.move_to_end(cache_key)
        while len(_SHARED_QUERY_VECTOR_CACHE) > _SHARED_QUERY_VECTOR_CACHE_MAX_ENTRIES:
            _SHARED_QUERY_VECTOR_CACHE.popitem(last=False)


def _embedding_provider_model_key(provider: Any) -> str:
    """Extract a stable model identifier string for L1 embedding cache isolation."""
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, dict):
        model = str(cfg.get("model") or "").strip()
        if model:
            return model
    getter = getattr(provider, "get_model", None)
    if callable(getter):
        try:
            model = str(getter() or "").strip()
            if model:
                return model
        except Exception:
            pass
    return str(getattr(provider, "model_name", "") or getattr(provider, "model", "") or "").strip()


def get_short_message_embedding(
    provider: Any,
    provider_id: str,
    text: str,
    *,
    ttl_seconds: float = SHORT_MESSAGE_EMBEDDING_CACHE_DEFAULT_TTL_SECONDS,
    max_chars: int = SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS,
) -> list[float]:
    """Look up a cached normalized embedding for a short message (L1 LRU+TTL)."""
    norm_text = normalize_query_embedding_text(text)
    if provider is None or ttl_seconds <= 0 or not norm_text or len(norm_text) > max(1, int(max_chars)):
        return []
    model_key = _embedding_provider_model_key(provider)
    cache_key = (id(provider), type(provider).__qualname__, str(provider_id or ""), model_key, norm_text)
    now = time.monotonic()
    with _SHORT_MSG_EMBED_CACHE_LOCK:
        entry = _SHORT_MSG_EMBED_CACHE.get(cache_key)
        if entry is None:
            _SHORT_MSG_EMBED_STATS["misses"] += 1
            return []
        provider_ref, stored_at, vector = entry
        if provider_ref is not None and provider_ref() is not provider:
            _SHORT_MSG_EMBED_CACHE.pop(cache_key, None)
            _SHORT_MSG_EMBED_STATS["misses"] += 1
            return []
        if now - stored_at > ttl_seconds:
            _SHORT_MSG_EMBED_CACHE.pop(cache_key, None)
            _SHORT_MSG_EMBED_STATS["misses"] += 1
            return []
        _SHORT_MSG_EMBED_CACHE.move_to_end(cache_key)
        _SHORT_MSG_EMBED_STATS["hits"] += 1
        return list(vector)


def put_short_message_embedding(
    provider: Any,
    provider_id: str,
    text: str,
    vector: Iterable[float],
    *,
    max_chars: int = SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS,
) -> None:
    """Store a normalized short-message embedding in the bounded L1 LRU cache."""
    norm_text = normalize_query_embedding_text(text)
    if provider is None or not norm_text or len(norm_text) > max(1, int(max_chars)):
        return
    try:
        provider_ref: Any = weakref.ref(provider)
    except TypeError:
        provider_ref = None
    try:
        items = iter(vector)
    except TypeError:
        return
    values_list: list[float] = []
    for v in items:
        if isinstance(v, bool):
            return
        try:
            fv = float(v)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(fv):
            return
        values_list.append(fv)
    if not values_list:
        return
    norm = math.hypot(*values_list)
    if not math.isfinite(norm) or norm <= 0.0:
        return
    values = tuple(values_list)
    model_key = _embedding_provider_model_key(provider)
    cache_key = (id(provider), type(provider).__qualname__, str(provider_id or ""), model_key, norm_text)
    now = time.monotonic()
    with _SHORT_MSG_EMBED_CACHE_LOCK:
        _SHORT_MSG_EMBED_CACHE[cache_key] = (provider_ref, now, values)
        _SHORT_MSG_EMBED_CACHE.move_to_end(cache_key)
        _SHORT_MSG_EMBED_STATS["puts"] += 1
        while len(_SHORT_MSG_EMBED_CACHE) > SHORT_MESSAGE_EMBEDDING_CACHE_MAX_ENTRIES:
            _SHORT_MSG_EMBED_CACHE.popitem(last=False)


def short_message_embedding_cache_stats() -> dict[str, int]:
    """Return a snapshot of L1 short-message embedding cache counters."""
    with _SHORT_MSG_EMBED_CACHE_LOCK:
        return {
            "size": len(_SHORT_MSG_EMBED_CACHE),
            "max_entries": SHORT_MESSAGE_EMBEDDING_CACHE_MAX_ENTRIES,
            "hits": int(_SHORT_MSG_EMBED_STATS["hits"]),
            "misses": int(_SHORT_MSG_EMBED_STATS["misses"]),
            "puts": int(_SHORT_MSG_EMBED_STATS["puts"]),
        }


def clear_short_message_embedding_cache() -> None:
    """Clear the L1 short-message embedding cache and reset counters."""
    with _SHORT_MSG_EMBED_CACHE_LOCK:
        _SHORT_MSG_EMBED_CACHE.clear()
        _SHORT_MSG_EMBED_STATS["hits"] = 0
        _SHORT_MSG_EMBED_STATS["misses"] = 0
        _SHORT_MSG_EMBED_STATS["puts"] = 0


def clear_shared_query_embedding_cache() -> None:
    """Clear the process-wide shared query and short-message embedding caches."""
    with _SHARED_QUERY_VECTOR_CACHE_LOCK:
        _SHARED_QUERY_VECTOR_CACHE.clear()
    clear_short_message_embedding_cache()


def bounded_cache_bytes(megabytes: Any) -> int:
    """Clamp a configured snapshot budget (in MB) to a usable byte range.

    Missing/zero/negative/garbage values fall back to ``CACHE_BYTES`` instead of
    silently disabling retention, mirroring ``bounded_model_call_timeout_ms``:
    a broken setting must degrade to the safe default, never to "cache nothing"
    or "cache everything".
    """
    if isinstance(megabytes, bool):
        return CACHE_BYTES
    try:
        configured = float(megabytes)
    except (TypeError, ValueError, OverflowError):
        return CACHE_BYTES
    if not math.isfinite(configured) or configured <= 0:
        return CACHE_BYTES
    return max(MIN_CACHE_BYTES, min(int(configured * MB), MAX_CACHE_BYTES))


class VectorSnapshotChanged(RuntimeError):
    """The caller must resolve current authorization again before retrying."""


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_iso_timestamp(value: Any) -> float | None:
    """Parse an ISO-8601 timestamp to UTC epoch seconds without OS range errors."""
    if not value:
        return None
    text = value if isinstance(value, str) else str(value)
    text = clean_text(text, 80) if ("\u3000" in text or "  " in text) else text.strip()[:80]
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - _EPOCH).total_seconds()


def memory_time_ranges(memory: MemoryRecord) -> tuple[tuple[float, float], ...]:
    """Extract time overlap intervals identical to ``_memory_overlaps_time_window``."""
    metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
    ranges: list[tuple[float, float]] = []
    for start_key, end_key in (
        ("start_at", "end_at"),
        ("source_start_at", "source_end_at"),
        ("time_range_start", "time_range_end"),
    ):
        start_at = parse_iso_timestamp(metadata.get(start_key))
        end_at = parse_iso_timestamp(metadata.get(end_key))
        if start_at is not None or end_at is not None:
            start = start_at if start_at is not None else end_at
            end = end_at if end_at is not None else start_at
            if start is not None and end is not None:
                if end <= start:
                    end = start + 86400.0
                ranges.append((start, end))
    valid_from_ts = parse_iso_timestamp(getattr(memory, "valid_from", ""))
    valid_to_ts = parse_iso_timestamp(getattr(memory, "valid_to", ""))
    if valid_from_ts is not None and valid_to_ts is not None:
        end_v = valid_to_ts if valid_to_ts > valid_from_ts else valid_from_ts + 1.0
        ranges.append((valid_from_ts, end_v))
    occurred_ts = parse_iso_timestamp(memory.occurred_at)
    if occurred_ts is None:
        occurred_ts = parse_iso_timestamp(memory.created_at)
    if occurred_ts is not None:
        ranges.append((occurred_ts, occurred_ts + 1.0))
    return tuple(ranges)


@dataclass(frozen=True, slots=True)
class VectorRef:
    memory_id: str
    text_hash: str
    updated_at: str
    memory_type: str = ""
    time_ranges: tuple[tuple[float, float], ...] = ()
    embedding_updated_at: str = ""


def _refs_overhead_bytes(refs: tuple[VectorRef, ...]) -> int:
    return sum(
        256
        + len(r.memory_id.encode("utf-8"))
        + len(r.text_hash)
        + len(r.updated_at)
        + len(r.memory_type)
        + len(r.time_ranges) * 32
        + len(r.embedding_updated_at)
        for r in refs
    )


class VectorBlock:
    """Compact read-only vector block supporting owned numpy arrays and zero-copy views."""

    __slots__ = (
        "refs",
        "_values",
        "dimension",
        "dtype",
        "_matrix",
        "_sq8_index",
        "parent_block",
        "row_indices",
        "_byte_size",
        "_owned_bytes",
    )

    def __init__(
        self,
        refs: tuple[VectorRef, ...],
        values: bytes = b"",
        dimension: int = 0,
        *,
        dtype: str = "",
        matrix: Any = None,
        parent_block: "VectorBlock | None" = None,
        row_indices: Any = None,
    ) -> None:
        self.refs: tuple[VectorRef, ...] = tuple(refs)
        self.dimension: int = int(dimension)
        self.parent_block: VectorBlock | None = parent_block
        self.row_indices: Any = row_indices
        self._matrix: Any = matrix
        self._sq8_index: Any = None
        self._values: bytes = b""

        if parent_block is not None:
            resolved_dtype = dtype or parent_block.dtype or "<f4"
            if self.dimension <= 0:
                self.dimension = parent_block.dimension
        elif matrix is not None:
            resolved_dtype = dtype or getattr(matrix.dtype, "str", "<f4")
            if resolved_dtype not in _DTYPE_ITEMSIZE:
                resolved_dtype = "<f4"
            if self.dimension <= 0 and getattr(matrix, "ndim", 0) == 2:
                self.dimension = int(matrix.shape[1])
            try:
                matrix.flags.writeable = False
            except Exception:
                pass
        else:
            raw_bytes = bytes(values) if not isinstance(values, bytes) else values
            self._values = raw_bytes
            if dtype and dtype in _DTYPE_ITEMSIZE:
                resolved_dtype = dtype
            else:
                detected = ""
                if self.refs and self.dimension > 0:
                    total_elems = len(self.refs) * self.dimension
                    if total_elems > 0 and len(raw_bytes) % total_elems == 0:
                        detected = _ITEMSIZE_TO_DTYPE.get(len(raw_bytes) // total_elems, "")
                resolved_dtype = detected or "<f4"

        self.dtype: str = resolved_dtype
        itemsize = _dtype_itemsize(resolved_dtype)
        ref_overhead = _refs_overhead_bytes(self.refs)

        if parent_block is not None:
            logical_vec_bytes = len(self.refs) * max(0, self.dimension) * itemsize
            if isinstance(row_indices, slice):
                idx_bytes = 64
            elif hasattr(row_indices, "nbytes"):
                idx_bytes = int(row_indices.nbytes)
            else:
                idx_bytes = len(self.refs) * 8
            self._byte_size = logical_vec_bytes + ref_overhead
            self._owned_bytes = idx_bytes + ref_overhead
        elif matrix is not None:
            vec_bytes = int(matrix.nbytes)
            self._byte_size = vec_bytes + ref_overhead
            self._owned_bytes = self._byte_size
        else:
            self._byte_size = len(self._values) + ref_overhead
            self._owned_bytes = self._byte_size

    @classmethod
    def from_array(
        cls,
        refs: tuple[VectorRef, ...],
        array: Any,
        *,
        dtype: str = "",
    ) -> "VectorBlock":
        np = _numpy()
        arr = array
        if np is not None:
            target = dtype or getattr(arr.dtype, "str", "<f4")
            if target not in _DTYPE_ITEMSIZE:
                target = "<f4"
            if arr.dtype.str != target or not arr.flags.c_contiguous:
                arr = np.ascontiguousarray(arr, dtype=target)
            arr.flags.writeable = False
            dim = int(arr.shape[1]) if arr.ndim == 2 else 0
            return cls(tuple(refs), b"", dim, dtype=target, matrix=arr)
        return cls(tuple(refs), bytes(array), 0, dtype=dtype or "<f4")

    @classmethod
    def from_view(
        cls,
        refs: tuple[VectorRef, ...],
        parent_block: "VectorBlock",
        row_indices: list[int] | tuple[int, ...],
    ) -> "VectorBlock":
        # Flatten nested view references so every view points directly at its root corpus block.
        root = parent_block
        resolved_indices: list[int] = [int(i) for i in row_indices]
        while root.parent_block is not None:
            parent_idx = root.row_indices
            if isinstance(parent_idx, slice):
                start = parent_idx.start or 0
                step = parent_idx.step or 1
                resolved_indices = [start + i * step for i in resolved_indices]
            else:
                resolved_indices = [int(parent_idx[i]) for i in resolved_indices]
            root = root.parent_block

        indices_obj: Any
        if resolved_indices and (
            resolved_indices[-1] - resolved_indices[0] + 1 == len(resolved_indices)
            and all(
                resolved_indices[pos] == resolved_indices[0] + pos
                for pos in range(1, len(resolved_indices))
            )
        ):
            indices_obj = slice(resolved_indices[0], resolved_indices[-1] + 1)
        else:
            np = _numpy()
            if np is not None:
                arr = np.asarray(resolved_indices, dtype=np.int32)
                arr.flags.writeable = False
                indices_obj = arr
            else:
                indices_obj = tuple(resolved_indices)

        return cls(
            tuple(refs),
            b"",
            root.dimension,
            dtype=root.dtype,
            parent_block=root,
            row_indices=indices_obj,
        )

    @property
    def is_view(self) -> bool:
        return self.parent_block is not None

    @property
    def byte_size(self) -> int:
        return self._byte_size

    @property
    def owned_bytes(self) -> int:
        return self._owned_bytes

    def compact_to_sq8(self, index: Any | None = None) -> Any:
        """Replace resident float32/float16 dense matrix on a root block with its SQ8 index (~4x RAM cut)."""
        from .vector_search_sq8 import compact_block_to_sq8

        return compact_block_to_sq8(self, index, refs_overhead_fn=_refs_overhead_bytes)

    @property
    def matrix(self) -> Any:
        mat = self._matrix
        if mat is not None:
            return mat
        np = _numpy()
        if np is None:
            return None
        if self.parent_block is not None:
            parent_mat = self.parent_block.matrix
            if parent_mat is None:
                return None
            return parent_mat[self.row_indices]
        if not self.refs or self.dimension <= 0:
            mat = np.empty((0, max(0, self.dimension)), dtype=self.dtype)
            mat.flags.writeable = False
            self._matrix = mat
            return mat
        raw_vals = self._values
        if raw_vals:
            mat = np.frombuffer(raw_vals, dtype=self.dtype).reshape(len(self.refs), self.dimension)
            if self._sq8_index is None:
                self._matrix = mat
            return mat
        sq8_idx = self._sq8_index
        if sq8_idx is not None:
            # Reconstruct on demand without re-pinning a redundant full dense matrix onto self._matrix.
            return sq8_idx.dequantize_rows(slice(None), dtype=self.dtype)
        return None

    @property
    def values(self) -> bytes:
        raw_vals = self._values
        if raw_vals:
            return raw_vals
        if not self.refs or self.dimension <= 0:
            return b""
        mat = self._matrix
        if mat is not None:
            return mat.tobytes()
        if self.parent_block is not None:
            np = _numpy()
            if np is not None:
                parent_mat = self.parent_block.matrix
                if parent_mat is not None:
                    return np.ascontiguousarray(parent_mat[self.row_indices]).tobytes()
            parent_raw = memoryview(self.parent_block.values)
            row_bytes = self.dimension * _dtype_itemsize(self.dtype)
            if isinstance(self.row_indices, slice):
                start, stop, step = self.row_indices.indices(len(self.parent_block.refs))
                if step == 1:
                    return bytes(parent_raw[start * row_bytes : stop * row_bytes])
                idxs = range(start, stop, step)
            else:
                idxs = self.row_indices
            return b"".join(parent_raw[int(idx) * row_bytes : (int(idx) + 1) * row_bytes] for idx in idxs)
        sq8_idx = self._sq8_index
        if sq8_idx is not None:
            recon = sq8_idx.dequantize_rows(slice(None), dtype=self.dtype)
            return recon.tobytes() if recon is not None else b""
        return b""

    def row_slice_bytes(self, row_index: int) -> memoryview | bytes:
        """Return a single row's raw bytes without copying the entire parent block."""
        if self.parent_block is not None:
            if isinstance(self.row_indices, slice):
                parent_idx = (self.row_indices.start or 0) + row_index * (self.row_indices.step or 1)
            else:
                parent_idx = int(self.row_indices[row_index])
            return self.parent_block.row_slice_bytes(parent_idx)
        row_bytes = self.dimension * _dtype_itemsize(self.dtype)
        raw_vals = self._values
        if raw_vals:
            start = row_index * row_bytes
            return memoryview(raw_vals)[start : start + row_bytes]
        mat = self._matrix
        if mat is not None:
            return memoryview(mat[row_index]).cast("B")
        sq8_idx = self._sq8_index
        if sq8_idx is not None:
            row_arr = sq8_idx.dequantize_rows([row_index], dtype=self.dtype)
            return row_arr.tobytes() if row_arr is not None else b""
        return b""


@dataclass(frozen=True, slots=True)
class VectorSnapshot:
    revision: str
    valid_until: float
    blocks: tuple[VectorBlock, ...]
    counts: tuple[tuple[str, int], ...]
    byte_size: int
    # False when the budget forced the oldest blocks out. Callers must then
    # re-read the rows that no longer have a block instead of trusting
    # ``blocks`` alone; ``candidate_ids`` is what makes that subset computable.
    complete: bool = True
    candidate_ids: frozenset[str] | None = None
    precision: str = "float32"
    storage_mode: str = ""

    @property
    def retained_ids(self) -> frozenset[str]:
        return frozenset(ref.memory_id for block in self.blocks for ref in block.refs)

    @property
    def owned_bytes(self) -> int:
        return sum(block.owned_bytes for block in self.blocks)


@dataclass(slots=True)
class CorpusEntry:
    """Cached metadata and validity window for one valid corpus record."""

    ref: VectorRef
    memory: MemoryRecord
    valid_from_ts: float | None
    valid_to_ts: float | None
    record_env: ScopeEnvelope | None = None
    specific_bot_ids: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class SelectionCacheEntry:
    """Cached per-authorization eligibility selection for a fixed corpus & ACL revision."""

    built_at: float
    valid_until: float
    selected_ids: tuple[str, ...]
    candidates_count: int
    unauthorized_count: int


@dataclass(slots=True)
class VectorCorpus:
    """Process-local shared vector corpus invariant across authorization keys."""

    corpus_key: tuple[Any, ...]
    corpus_revision: int | None
    retrieval_revision: str
    last_change_seq: int
    batch_size: int
    precision: str = "float32"
    entries: dict[str, CorpusEntry] = field(default_factory=dict)
    bad_status: dict[str, str] = field(default_factory=dict)
    vector_blocks: list[VectorBlock] = field(default_factory=list)
    vector_index: dict[str, tuple[int, int]] = field(default_factory=dict)
    vector_bytes: int = 0
    partial_evicted: bool = False
    eager_vectors: bool = False
    selection_cache: OrderedDict[tuple, SelectionCacheEntry] = field(default_factory=OrderedDict)

    def clone_for_update(self) -> "VectorCorpus":
        """Create a shallow working copy so aborted/cancelled updates stay atomic."""
        return VectorCorpus(
            corpus_key=self.corpus_key,
            corpus_revision=self.corpus_revision,
            retrieval_revision=self.retrieval_revision,
            last_change_seq=self.last_change_seq,
            batch_size=self.batch_size,
            precision=self.precision,
            entries=dict(self.entries),
            bad_status=dict(self.bad_status),
            vector_blocks=list(self.vector_blocks),
            vector_index=dict(self.vector_index),
            vector_bytes=self.vector_bytes,
            partial_evicted=self.partial_evicted,
            eager_vectors=self.eager_vectors,
            selection_cache=OrderedDict(self.selection_cache),
        )


@lru_cache(maxsize=1)
def _numpy() -> Any:
    # No native index dependency or matrix allocation during plugin startup.
    try:
        import numpy
        return numpy
    except ImportError:
        return None


def _block_scores_array(block: VectorBlock, query: list[float]) -> Any:
    """Compute 1D NumPy similarity scores for a block without Python list conversion."""
    if not block.refs or block.dimension <= 0:
        return None
    np = _numpy()
    if np is None:
        return None
    if block.is_view:
        parent = block.parent_block
        assert parent is not None
        parent_mat = parent.matrix
        indices = block.row_indices
        count = len(block.refs)
        parent_rows = int(parent_mat.shape[0])
        # For dense non-slice views (>=35% of parent block), multiplying the
        # contiguous parent matrix directly and indexing the tiny 1D result
        # vector avoids copying O(count * dim) matrix rows on every query while
        # producing mathematically identical dot products.
        dense_view = (not isinstance(indices, slice)) and parent_rows > 0 and (count * 100 >= parent_rows * 35)
        if parent.dtype == "<f8":
            q64 = np.asarray(query, dtype=np.float64)
            if dense_view:
                return (parent_mat @ q64)[indices]
            if isinstance(indices, slice) or count <= _SCORE_STRIP_ROWS:
                return parent_mat[indices] @ q64
            out64 = np.empty(count, dtype=np.float64)
            for start in range(0, count, _SCORE_STRIP_ROWS):
                end = min(count, start + _SCORE_STRIP_ROWS)
                out64[start:end] = parent_mat[indices[start:end]] @ q64
            return out64

        q32 = np.asarray(query, dtype=np.float32)
        if isinstance(indices, slice):
            sub = parent_mat[indices]
            if sub.dtype == np.float32:
                return sub @ q32
            if count <= _SCORE_STRIP_ROWS:
                return sub.astype(np.float32, copy=False) @ q32
            out32 = np.empty(count, dtype=np.float32)
            for start in range(0, count, _SCORE_STRIP_ROWS):
                end = min(count, start + _SCORE_STRIP_ROWS)
                out32[start:end] = sub[start:end].astype(np.float32, copy=False) @ q32
            return out32

        if dense_view and parent_mat.dtype == np.float32:
            return (parent_mat @ q32)[indices]
        if count <= _SCORE_STRIP_ROWS:
            strip = parent_mat[indices]
            if strip.dtype != np.float32:
                strip = strip.astype(np.float32, copy=False)
            return strip @ q32
        out32 = np.empty(count, dtype=np.float32)
        for start in range(0, count, _SCORE_STRIP_ROWS):
            end = min(count, start + _SCORE_STRIP_ROWS)
            strip = parent_mat[indices[start:end]]
            if strip.dtype != np.float32:
                strip = strip.astype(np.float32, copy=False)
            out32[start:end] = strip @ q32
        return out32

    mat = block.matrix
    if mat.dtype == np.float32:
        q32 = np.asarray(query, dtype=np.float32)
        return mat @ q32
    if mat.dtype == np.float16:
        q32 = np.asarray(query, dtype=np.float32)
        count = int(mat.shape[0])
        if count <= _SCORE_STRIP_ROWS:
            return mat.astype(np.float32, copy=False) @ q32
        out32 = np.empty(count, dtype=np.float32)
        for start in range(0, count, _SCORE_STRIP_ROWS):
            end = min(count, start + _SCORE_STRIP_ROWS)
            out32[start:end] = mat[start:end].astype(np.float32, copy=False) @ q32
        return out32
    q64 = np.asarray(query, dtype=np.float64)
    return mat @ q64


def block_scores(block: VectorBlock, query: list[float]) -> list[float]:
    if not block.refs or block.dimension <= 0:
        return []
    arr = _block_scores_array(block, query)
    if arr is not None:
        return arr.tolist()

    code = _DTYPE_STRUCT_CODE.get(block.dtype, "f")
    fmt = f"<{block.dimension}{code}"
    mul = operator.mul
    fsum = math.fsum
    if block.is_view:
        unpack = struct.Struct(fmt).unpack
        return [fsum(map(mul, unpack(block.row_slice_bytes(i)), query)) for i in range(len(block.refs))]
    rows = struct.iter_unpack(fmt, block.values)
    return [fsum(map(mul, row, query)) for row in rows]


_DEFAULT_BLOCK_SCORES = block_scores


def _threshold_for_dtype(np: Any, dtype: Any, threshold: float) -> tuple[bool, Any]:
    """Return ``(possible, typed_threshold)`` matching ``float(x) >= threshold`` exactly."""
    try:
        thresh = float(threshold)
    except (TypeError, ValueError):
        return False, None
    if math.isnan(thresh):
        return False, None
    if dtype == np.float32:
        finfo = np.finfo(np.float32)
        if thresh > float(finfo.max):
            return False, None
        if thresh <= float(finfo.min):
            return True, None
        t32 = np.float32(thresh)
        if float(t32) < thresh:
            t32 = np.nextafter(t32, np.float32(np.inf))
        return True, t32
    if math.isinf(thresh):
        if thresh > 0.0:
            return False, None
        return True, None
    return True, np.float64(thresh)


def _select_top_k_from_scores(
    scores: Any,
    refs: tuple[VectorRef, ...],
    *,
    top_k: int,
    threshold: float = -1.0,
    excluded_types: frozenset[str] = frozenset(),
    ref_filter: Callable[[VectorRef], bool] | None = None,
) -> list[tuple[float, VectorRef]]:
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


def _select_top_k_numpy(
    raw_scores: Any,
    refs: tuple[VectorRef, ...],
    *,
    top_k: int,
    threshold: float = -1.0,
    excluded_types: frozenset[str] = frozenset(),
    ref_filter: Callable[[VectorRef], bool] | None = None,
) -> list[tuple[float, VectorRef]]:
    np = _numpy()
    if np is None:
        return _select_top_k_from_scores(
            raw_scores,
            refs,
            top_k=top_k,
            threshold=threshold,
            excluded_types=excluded_types,
            ref_filter=ref_filter,
        )
    if top_k <= 0 or not refs:
        return []
    count = min(len(refs), int(raw_scores.shape[0]))
    if count <= 0:
        return []
    scores_view = raw_scores[:count]
    possible, typed_threshold = _threshold_for_dtype(np, scores_view.dtype, threshold)
    if not possible:
        return []

    mask = np.isfinite(scores_view)
    if typed_threshold is not None:
        mask &= scores_view >= typed_threshold
    valid_indices = np.flatnonzero(mask)
    valid_count = int(valid_indices.size)
    if valid_count <= 0:
        return []

    lo = scores_view.dtype.type(-1.0)
    hi = scores_view.dtype.type(1.0)
    valid_scores = np.clip(scores_view[valid_indices], lo, hi)
    has_filter = bool(excluded_types) or ref_filter is not None

    if valid_count <= top_k:
        raw_vals = valid_scores.tolist()
        raw_idxs = valid_indices.tolist()
        out: list[tuple[float, VectorRef]] = []
        for score_val, idx in zip(raw_vals, raw_idxs):
            ref = refs[idx]
            if excluded_types and ref.memory_type in excluded_types:
                continue
            if ref_filter is not None and not ref_filter(ref):
                continue
            out.append((score_val, ref))
        out.sort(key=lambda item: (-item[0], item[1].memory_id))
        return out

    collected: list[tuple[float, VectorRef]] = []
    rem_scores = valid_scores
    rem_orig_idx = valid_indices
    window = min(valid_count, max(top_k * 4, 64)) if has_filter else top_k

    while len(collected) < top_k and rem_scores.size > 0:
        rem_n = int(rem_scores.size)
        if rem_n <= window:
            batch_vals = rem_scores.tolist()
            batch_idxs = rem_orig_idx.tolist()
            for score_val, idx in zip(batch_vals, batch_idxs):
                ref = refs[idx]
                if excluded_types and ref.memory_type in excluded_types:
                    continue
                if ref_filter is not None and not ref_filter(ref):
                    continue
                collected.append((score_val, ref))
            break

        kth = rem_n - window
        part = np.argpartition(rem_scores, kth)
        cutoff = rem_scores[part[kth]]
        right = part[kth:]
        left = part[:kth]
        left_scores = rem_scores[left]
        tied_mask = left_scores == cutoff
        if bool(np.any(tied_mask)):
            batch_pos = np.concatenate((right, left[tied_mask]))
            next_pos = left[~tied_mask]
        else:
            batch_pos = right
            next_pos = left

        batch_vals = rem_scores[batch_pos].tolist()
        batch_idxs = rem_orig_idx[batch_pos].tolist()
        for score_val, idx in zip(batch_vals, batch_idxs):
            ref = refs[idx]
            if excluded_types and ref.memory_type in excluded_types:
                continue
            if ref_filter is not None and not ref_filter(ref):
                continue
            collected.append((score_val, ref))

        if len(collected) >= top_k:
            break
        rem_scores = rem_scores[next_pos]
        rem_orig_idx = rem_orig_idx[next_pos]
        window = min(int(rem_scores.size), max(window * 4, top_k * 4))

    if len(collected) > top_k:
        return heapq.nsmallest(
            top_k,
            collected,
            key=lambda item: (-item[0], item[1].memory_id),
        )
    collected.sort(key=lambda item: (-item[0], item[1].memory_id))
    return collected


def block_top_k(
    block: VectorBlock,
    query: list[float],
    *,
    top_k: int,
    threshold: float = -1.0,
    excluded_types: frozenset[str] = frozenset(),
    ref_filter: Callable[[VectorRef], bool] | None = None,
) -> list[tuple[float, VectorRef]]:
    """Return exact top-k ``(clamped_score, VectorRef)`` pairs for a block.

    Selects top-k indices inside NumPy via ``np.argpartition`` before
    materializing Python objects, cutting GIL hold time and list churn while
    preserving exact tie-breaking on ``(-score, memory_id)``.
    """
    if top_k <= 0 or not block.refs or block.dimension <= 0:
        return []
    if _numpy() is not None:
        raw_scores = _block_scores_array(block, query)
        if raw_scores is None:
            return []
        return _select_top_k_numpy(
            raw_scores,
            block.refs,
            top_k=top_k,
            threshold=threshold,
            excluded_types=excluded_types,
            ref_filter=ref_filter,
        )
    return _select_top_k_from_scores(
        block_scores(block, query),
        block.refs,
        top_k=top_k,
        threshold=threshold,
        excluded_types=excluded_types,
        ref_filter=ref_filter,
    )


def _normalized_bytes(
    raw: Any,
    dimension: int,
    *,
    target_dtype: str = "<f4",
) -> tuple[bytes, str]:
    from .store import _normalize_embedding_vector_values, _unpack_embedding_vector

    out_dtype = target_dtype if target_dtype in _DTYPE_ITEMSIZE else "<f4"
    out_code = _DTYPE_STRUCT_CODE[out_dtype]

    if isinstance(raw, (bytes, bytearray, memoryview)):
        in_dtype = _detect_blob_dtype(len(raw), dimension)
        if not in_dtype:
            if len(raw) >= 2 and bytes(raw[:1]) == b"[":
                pass
            else:
                return b"", "embedding_invalid"
        else:
            np = _numpy()
            if np is not None:
                vector = np.frombuffer(raw, dtype=in_dtype)
                if in_dtype == "<f2":
                    vector = vector.astype(np.float32)
                if not np.isfinite(vector).all():
                    return b"", "embedding_invalid"
                scale = float(np.max(np.abs(vector)))
                if not scale:
                    return b"", "embedding_invalid"
                # Scaling prevents overflow without Python per-component conversion.
                scaled = vector / scale
                norm = float(np.sqrt(np.dot(scaled, scaled)))
                if not math.isfinite(norm) or norm <= 0.0:
                    return b"", "embedding_invalid"
                return (scaled / norm).astype(out_dtype, copy=False).tobytes(), ""
            in_code = _DTYPE_STRUCT_CODE[in_dtype]
            unpacked = list(struct.unpack(f"<{dimension}{in_code}", raw))
            vector = _normalize_embedding_vector_values(unpacked)
            if not vector:
                return b"", "embedding_invalid"
            return struct.pack(f"<{dimension}{out_code}", *vector), ""

    vector = _normalize_embedding_vector_values(_unpack_embedding_vector(raw, dimension=dimension))
    if not vector:
        return b"", "embedding_invalid"
    if len(vector) != dimension:
        return b"", "embedding_dim_mismatch"
    return struct.pack(f"<{dimension}{out_code}", *vector), ""


def _normalize_blob_batch(
    blobs: list[bytes | bytearray | memoryview],
    dimension: int,
    np: Any,
    *,
    input_dtype: str = "",
    target_dtype: str = "<f4",
) -> tuple[list[memoryview | None], list[str]]:
    """Batch-normalize fixed-length float64/float32/float16 BLOBs into target precision."""
    count = len(blobs)
    if count == 0 or dimension <= 0:
        return [None] * count, ["embedding_invalid"] * count

    in_dtype = input_dtype if input_dtype in _DTYPE_ITEMSIZE else _detect_blob_dtype(len(blobs[0]), dimension)
    if not in_dtype:
        return [None] * count, ["embedding_invalid"] * count
    out_dtype = target_dtype if target_dtype in _DTYPE_ITEMSIZE else "<f4"

    in_row_bytes = dimension * _dtype_itemsize(in_dtype)
    out_row_bytes = dimension * _dtype_itemsize(out_dtype)

    for blob in blobs:
        if len(blob) != in_row_bytes:
            return [None] * count, ["embedding_invalid"] * count

    raw_mat = np.frombuffer(b"".join(blobs), dtype=in_dtype).reshape(count, dimension)

    # Normalize float16 inputs in float32 to prevent squaring overflow/underflow;
    # downcast normal finite non-underflowing float64 inputs to float32 before
    # normalization to halve SIMD/memory bandwidth when targeting float32/float16.
    # Tiny non-zero float64 vectors (e.g. ~1e-50) that underflow to 0.0 in float32
    # or overflow/non-finite inputs fall back to exact float64 scaling.
    if in_dtype == "<f8" and out_dtype in ("<f4", "<f2"):
        work_mat = raw_mat.astype(np.float32)
        if (
            not np.isfinite(work_mat).all()
            or not (np.max(np.abs(work_mat), axis=1) > 0.0).all()
        ):
            work_mat = raw_mat.copy()
    elif in_dtype == "<f2":
        work_mat = raw_mat.astype(np.float32)
    else:
        work_mat = raw_mat.copy()
    finite_mask = np.isfinite(work_mat).all(axis=1)
    scales = np.max(np.abs(work_mat), axis=1)
    valid_mask = finite_mask & (scales > 0.0)
    results: list[memoryview | None] = [None] * count
    errors: list[str] = ["embedding_invalid"] * count

    if valid_mask.all():
        work_mat /= scales[:, None]
        norms = np.sqrt(np.einsum("ij,ij->i", work_mat, work_mat))
        norm_valid = np.isfinite(norms) & (norms > 0.0)
        if norm_valid.all():
            work_mat /= norms[:, None]
            out_mat = np.ascontiguousarray(work_mat.astype(out_dtype, copy=False))
            mv = memoryview(out_mat).cast("B")
            for idx in range(count):
                start = idx * out_row_bytes
                results[idx] = mv[start : start + out_row_bytes]
                errors[idx] = ""
            return results, errors
        keep = np.flatnonzero(norm_valid)
        if len(keep) == 0:
            return results, errors
        kept_mat = work_mat[keep]
        kept_mat /= norms[keep, None]
        out_mat = np.ascontiguousarray(kept_mat.astype(out_dtype, copy=False))
        mv = memoryview(out_mat).cast("B")
        for out_idx, src_idx in enumerate(keep.tolist()):
            start = out_idx * out_row_bytes
            results[src_idx] = mv[start : start + out_row_bytes]
            errors[src_idx] = ""
        return results, errors

    valid_indices = np.flatnonzero(valid_mask)
    if len(valid_indices) == 0:
        return results, errors
    valid_mat = work_mat[valid_indices]
    valid_mat /= scales[valid_indices, None]
    norms = np.sqrt(np.einsum("ij,ij->i", valid_mat, valid_mat))
    norm_valid = np.isfinite(norms) & (norms > 0.0)
    if not norm_valid.all():
        keep = np.flatnonzero(norm_valid)
        if len(keep) == 0:
            return results, errors
        valid_indices = valid_indices[keep]
        valid_mat = valid_mat[keep]
        norms = norms[keep]
    valid_mat /= norms[:, None]
    out_mat = np.ascontiguousarray(valid_mat.astype(out_dtype, copy=False))
    mv = memoryview(out_mat).cast("B")
    for out_idx, src_idx in enumerate(valid_indices.tolist()):
        start = out_idx * out_row_bytes
        results[src_idx] = mv[start : start + out_row_bytes]
        errors[src_idx] = ""
    return results, errors


def _next_boundary(memory: MemoryRecord, now: float) -> float:
    boundary = math.inf
    metadata = memory.metadata
    for name in ("valid_from", "valid_to"):
        value = getattr(memory, name, "") or (metadata.get(name, "") if isinstance(metadata, dict) else "")
        stamp = parse_iso_timestamp(value)
        if stamp is not None and stamp > now:
            boundary = min(boundary, stamp)
    return boundary


def _entry_timestamps(memory: MemoryRecord) -> tuple[float | None, float | None]:
    metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
    raw_from = getattr(memory, "valid_from", "") or metadata.get("valid_from", "")
    raw_to = getattr(memory, "valid_to", "") or metadata.get("valid_to", "")
    return parse_iso_timestamp(raw_from), parse_iso_timestamp(raw_to)


def _boundary_from_timestamps(
    valid_from_ts: float | None,
    valid_to_ts: float | None,
    now: float,
) -> float:
    boundary = math.inf
    if valid_from_ts is not None and valid_from_ts > now:
        boundary = min(boundary, valid_from_ts)
    if valid_to_ts is not None and valid_to_ts > now:
        boundary = min(boundary, valid_to_ts)
    return boundary


def _entry_next_boundary(entry: CorpusEntry, now: float) -> float:
    return _boundary_from_timestamps(entry.valid_from_ts, entry.valid_to_ts, now)


def cache_budget_bytes(store: Any) -> int:
    """Resolved retention budget: per-store override, else the module default."""
    configured = getattr(store, "vector_snapshot_cache_bytes", None)
    if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
        return configured
    return int(CACHE_BYTES)


def _retain_blocks(
    blocks: Iterable[VectorBlock],
    budget: int,
    *,
    block: VectorBlock | None = None,
    retained: int | None = None,
    use_owned_bytes: bool = False,
) -> tuple[list[VectorBlock], int, int]:
    """Retain the newest blocks that fit within ``budget``, optionally appending ``block``.

    Replacing "clear everything the moment we go over" with "forget the oldest
    blocks" is what makes a too-large corpus partially cacheable instead of
    never cacheable: the newest rows survive and the caller re-reads only what
    was evicted. Passing ``block=None`` trims an already-built block sequence
    to a smaller budget without rescanning the corpus. At least one block is
    always kept, because a block is bounded by ``BLOCK_BYTES`` and the budget
    floor is far above it.

    Returns ``(retained_blocks, retained_bytes, evicted_blocks)``. The running
    total is threaded through ``_build_blocks`` instead of being recomputed,
    because ``byte_size`` walks every ref and that path runs once per block.
    """
    retained_blocks = blocks if isinstance(blocks, list) else list(blocks)
    if retained is None:
        retained = sum(item.owned_bytes if use_owned_bytes else item.byte_size for item in retained_blocks)
    if block is not None:
        retained_blocks.append(block)
        retained += block.owned_bytes if use_owned_bytes else block.byte_size
    evicted = 0
    while retained > budget and len(retained_blocks) > 1:
        dropped = retained_blocks.pop(0)
        retained -= dropped.owned_bytes if use_owned_bytes else dropped.byte_size
        evicted += 1
    return retained_blocks, retained, evicted


def _candidate_where(store: Any, include_pending: bool) -> str:
    where = f"e.provider_id=? AND m.lifecycle!='archived' AND {store._recallable_memory_sql('m')}"
    if not include_pending:
        where += " AND m.review_status!='pending'"
    return where


def _memory_select_columns(conn: Any) -> str:
    """Project stored ``memories`` columns so SQLite skips VIRTUAL columns."""
    try:
        info = conn.execute("PRAGMA table_info(memories)").fetchall()
    except Exception:
        info = ()
    if not info:
        return "m.*"
    names = [str(row[1]) for row in info if len(row) > 1 and row[1]]
    return ", ".join(f"m.{name}" for name in names) if names else "m.*"


def _row_batches(conn: Any, provider_id: str, where: str, batch_size: int,
                 restrict_ids: tuple[str, ...] = (), *, include_vector: bool = False) -> Any:
    """Yield row batches from the candidate join, optionally restricted to ids.

    The full scan is one cursor; the restricted re-read splits the id list into
    900-wide bind groups to stay portable to SQLite builds with a 999-variable
    cap (the same limit the payload reads already honour).
    """
    m_cols = _memory_select_columns(conn)
    vec_col = ", e.vector AS embedding_vector" if include_vector else ""
    columns = (f"SELECT {m_cols}, e.dimension AS embedding_dimension, "
               f"e.text_hash AS embedding_text_hash, "
               f"e.updated_at AS embedding_updated_at{vec_col} FROM memory_embeddings e "
               "JOIN memories m ON m.id=e.memory_id")
    if not restrict_ids:
        cursor = conn.execute(f"{columns} WHERE {where}", (provider_id,))
        while rows := cursor.fetchmany(batch_size):
            yield rows
        return
    for offset in range(0, len(restrict_ids), 900):
        part = restrict_ids[offset:offset + 900]
        placeholders = ",".join("?" for _ in part)
        cursor = conn.execute(
            f"{columns} WHERE {where} AND m.id IN ({placeholders})",
            (provider_id, *part),
        )
        while rows := cursor.fetchmany(batch_size):
            yield rows


ReusableRow = tuple[str, str, str, VectorBlock, int]


def _resolve_root_row(block: VectorBlock, index: int) -> tuple[VectorBlock, int]:
    root = block
    idx = index
    while root.parent_block is not None:
        p_idx = root.row_indices
        if isinstance(p_idx, slice):
            idx = (p_idx.start or 0) + idx * (p_idx.step or 1)
        else:
            idx = int(p_idx[idx])
        root = root.parent_block
    return root, idx


def _collect_reusable_rows(
    cache: dict[tuple, VectorSnapshot],
    *,
    revision: str | None,
    provider_id: str,
    dimension: int,
    max_text_chars: int,
    exclude_key: tuple | None = None,
    target_dtype: str = "<f4",
) -> dict[str, ReusableRow]:
    """Index normalized vector rows from cached snapshots without copying bytes."""
    reusable: dict[str, ReusableRow] = {}
    for cached_key, snapshot in cache.items():
        if cached_key == exclude_key:
            continue
        if revision is not None and snapshot.revision != revision:
            continue
        if not isinstance(cached_key, tuple) or len(cached_key) < 4:
            continue
        if cached_key[0] != provider_id or cached_key[1] != dimension or cached_key[3] != max_text_chars:
            continue
        for block in snapshot.blocks:
            if block.dimension != dimension or block.dtype != target_dtype:
                continue
            root_check = block.parent_block if block.parent_block is not None else block
            if root_check._matrix is None and not root_check._values:
                continue
            for index, ref in enumerate(block.refs):
                root_block, root_idx = _resolve_root_row(block, index)
                reusable[ref.memory_id] = (
                    ref.text_hash,
                    ref.updated_at,
                    ref.embedding_updated_at,
                    root_block,
                    root_idx,
                )
    return reusable


def _collect_corpus_reusable_rows(
    corpus: VectorCorpus | None,
    dimension: int,
    *,
    target_dtype: str = "<f4",
) -> dict[str, ReusableRow]:
    """Index retained normalized rows from an existing ``VectorCorpus``."""
    if corpus is None or not corpus.vector_blocks:
        return {}
    reusable: dict[str, ReusableRow] = {}
    for block in corpus.vector_blocks:
        if block.dimension != dimension or block.dtype != target_dtype:
            continue
        root_check = block.parent_block if block.parent_block is not None else block
        if root_check._matrix is None and not root_check._values:
            continue
        for index, ref in enumerate(block.refs):
            root_block, root_idx = _resolve_root_row(block, index)
            reusable[ref.memory_id] = (
                ref.text_hash,
                ref.updated_at,
                ref.embedding_updated_at,
                root_block,
                root_idx,
            )
    return reusable


def _make_row_parser(store: Any) -> tuple[Callable[[Any], MemoryRecord], Callable[..., str]]:
    cached_parser = getattr(store, "_cached_from_row_light", None)
    use_cached_parser = callable(cached_parser)
    supports_copy = False
    if use_cached_parser:
        try:
            supports_copy = "copy" in inspect.signature(cached_parser).parameters
        except (TypeError, ValueError):
            supports_copy = False
    cached_hasher = getattr(store, "_cached_embedding_text_hash", None)
    use_cached_hasher = callable(cached_hasher)

    def parse_row(row: Any, expected_revision: str) -> MemoryRecord:
        if use_cached_parser:
            if supports_copy:
                return cached_parser(row, revision=expected_revision, copy=False)
            return cached_parser(row, revision=expected_revision)
        return MemoryRecord.from_row_light(row)

    def hash_memory(memory: MemoryRecord, max_chars: int, expected_revision: str) -> str:
        if use_cached_hasher:
            return cached_hasher(memory, max_chars=max_chars, revision=expected_revision)
        return memory_embedding_text_hash(memory, max_chars=max_chars)

    return parse_row, hash_memory


def _normalize_ref_payloads(
    conn: Any,
    provider_id: str,
    dimension: int,
    allowed: list[VectorRef],
    reusable_rows: dict[str, ReusableRow] | None,
    np: Any,
    check_cancelled: Callable[[], None],
    counts: dict[str, int],
    *,
    target_dtype: str = "<f4",
    inline_payloads: dict[str, Any] | None = None,
) -> tuple[list[VectorRef], list[bytes | memoryview]]:
    """Fetch uncached vector BLOBs in batches and return normalized row buffers."""
    reused_slices: list[bytes | memoryview | None] = []
    missing_refs: list[VectorRef] = []
    if reusable_rows:
        for ref in allowed:
            cached_row = reusable_rows.get(ref.memory_id)
            if (
                cached_row is not None
                and cached_row[0] == ref.text_hash
                and cached_row[1] == ref.updated_at
                and cached_row[2] == ref.embedding_updated_at
            ):
                reused_slices.append(cached_row[3].row_slice_bytes(cached_row[4]))
            else:
                reused_slices.append(None)
                missing_refs.append(ref)
    else:
        missing_refs = allowed

    payloads: dict[str, Any] = {}
    if inline_payloads:
        fetch_refs: list[VectorRef] = []
        for ref in missing_refs:
            if ref.memory_id in inline_payloads:
                payloads[ref.memory_id] = inline_payloads[ref.memory_id]
            else:
                fetch_refs.append(ref)
    else:
        fetch_refs = missing_refs
    for offset in range(0, len(fetch_refs), 900):
        check_cancelled()
        part = fetch_refs[offset : offset + 900]
        placeholders = ",".join("?" for _ in part)
        payloads.update(
            dict(
                conn.execute(
                    f"SELECT memory_id, vector FROM memory_embeddings WHERE provider_id=? "
                    f"AND memory_id IN ({placeholders})",
                    [provider_id] + [r.memory_id for r in part],
                )
            )
        )

    batch_packed: dict[int, memoryview] = {}
    batch_errors: dict[int, str] = {}
    if np is not None and missing_refs:
        grouped_positions: dict[str, list[int]] = {}
        grouped_values: dict[str, list[bytes | bytearray | memoryview]] = {}
        for idx, ref in enumerate(allowed):
            if reused_slices and reused_slices[idx] is not None:
                continue
            raw = payloads.get(ref.memory_id)
            if isinstance(raw, (bytes, bytearray, memoryview)):
                in_dtype = _detect_blob_dtype(len(raw), dimension)
                if in_dtype:
                    grouped_positions.setdefault(in_dtype, []).append(idx)
                    grouped_values.setdefault(in_dtype, []).append(raw)
        for in_dtype, blob_values in grouped_values.items():
            if len(blob_values) >= 8:
                blob_positions = grouped_positions[in_dtype]
                normed_slices, norm_errors = _normalize_blob_batch(
                    blob_values,
                    dimension,
                    np,
                    input_dtype=in_dtype,
                    target_dtype=target_dtype,
                )
                for pos, slice_val, err in zip(blob_positions, normed_slices, norm_errors):
                    if err:
                        batch_errors[pos] = err
                    elif slice_val is not None:
                        batch_packed[pos] = slice_val

    refs: list[VectorRef] = []
    chunks: list[bytes | memoryview] = []
    for idx, ref in enumerate(allowed):
        cached_slice = reused_slices[idx] if reused_slices else None
        if cached_slice is not None:
            packed: bytes | memoryview = cached_slice
            counts["embedding_reused_rows"] = counts.get("embedding_reused_rows", 0) + 1
        elif idx in batch_errors:
            counts[batch_errors[idx]] += 1
            continue
        elif idx in batch_packed:
            packed = batch_packed[idx]
        else:
            packed, error = _normalized_bytes(
                payloads.get(ref.memory_id),
                dimension,
                target_dtype=target_dtype,
            )
            if error:
                counts[error] += 1
                continue
        refs.append(ref)
        chunks.append(packed)
    return refs, chunks


def _build_blocks(
    store: Any,
    conn: Any,
    provider_id: str,
    dimension: int,
    batch_size: int,
    max_text_chars: int,
    eligible: Callable[[MemoryRecord], bool],
    selection_time: float,
    counts: dict[str, int],
    check_cancelled: Callable[[], None],
    accept: Callable[[VectorBlock], None],
    budget: int,
    where: str,
    restrict_ids: tuple[str, ...] = (),
    reusable_rows: dict[str, ReusableRow] | None = None,
    expected_revision: str = "",
    target_dtype: str = "<f4",
) -> tuple[list[VectorBlock], float, bool, frozenset[str], int]:
    """Scan candidate rows, score every block, and retain as many as fit.

    Scoring always covers *every* authorized row (``accept``); the budget only
    decides which blocks survive for the next turn. Returns the retained
    blocks, the clock boundary that can change eligibility, whether eviction
    happened, the ids of all admitted candidates, and the retained byte total.
    """
    parse_row, hash_memory = _make_row_parser(store)
    np = _numpy()
    blocks: list[VectorBlock] = []
    admitted: set[str] = set()
    truncated = False
    retained = 0
    valid_until = math.inf
    fetch_batch = max(batch_size, 900) if (batch_size >= 8 and not restrict_ids) else batch_size
    for rows in _row_batches(conn, provider_id, where, fetch_batch, restrict_ids):
        check_cancelled()
        allowed: list[VectorRef] = []
        for row in rows:
            counts["embedding_scanned_rows"] += 1
            memory = parse_row(row, expected_revision)
            # Include not-yet-active entries so a clock boundary can
            # admit them without requiring a database write.
            valid_until = min(valid_until, _next_boundary(memory, selection_time))
            if not eligible(memory):
                counts["embedding_unauthorized_or_inactive"] += 1
                continue
            counts["embedding_candidates"] += 1
            text_hash = hash_memory(memory, max_text_chars, expected_revision)
            stored_hash = clean_text(row["embedding_text_hash"], 80)
            if not stored_hash or not is_matching_embedding_hash(
                memory,
                stored_hash,
                max_chars=max_text_chars,
                v2_hash=text_hash,
            ):
                counts["embedding_stale"] += 1
                continue
            if row["embedding_dimension"] != dimension:
                counts["embedding_dim_mismatch"] += 1
                continue
            allowed.append(
                VectorRef(
                    memory.id,
                    stored_hash,
                    memory.updated_at,
                    memory.memory_type,
                    memory_time_ranges(memory),
                    str(row_value(row, "embedding_updated_at", "") or ""),
                )
            )
        refs, chunks = _normalize_ref_payloads(
            conn,
            provider_id,
            dimension,
            allowed,
            reusable_rows,
            np,
            check_cancelled,
            counts,
            target_dtype=target_dtype,
        )
        if not refs:
            continue
        for start in range(0, len(refs), batch_size):
            end = start + batch_size
            part_refs = refs[start:end]
            part_chunks = chunks[start:end]
            for ref in part_refs:
                admitted.add(ref.memory_id)
            block = VectorBlock(tuple(part_refs), b"".join(part_chunks), dimension, dtype=target_dtype)
            accept(block)
            blocks, retained, evicted = _retain_blocks(blocks, budget, block=block, retained=retained)
            if evicted:
                truncated = True
    return blocks, valid_until, truncated, frozenset(admitted), retained


def _cache_sync_signature(store: Any) -> tuple[int, dict[tuple, int], int]:
    search_cache = getattr(store, "_vector_search_cache", None)
    if not isinstance(search_cache, dict):
        return (0, {}, 0)
    custom_parser = store.__dict__.get("_cached_from_row_light") if hasattr(store, "__dict__") else None
    return (
        id(search_cache),
        {k: id(v) for k, v in search_cache.items()},
        id(custom_parser) if custom_parser is not None else 0,
    )


def _ensure_store_vector_caches(store: Any) -> tuple[dict[tuple, VectorSnapshot], dict[tuple, VectorCorpus]]:
    search_cache = getattr(store, "_vector_search_cache", None)
    if not isinstance(search_cache, dict):
        search_cache = {}
        store._vector_search_cache = search_cache
    corpus_cache = getattr(store, "_vector_corpus_cache", None)
    if not isinstance(corpus_cache, dict):
        corpus_cache = {}
        store._vector_corpus_cache = corpus_cache
    sig = _cache_sync_signature(store)
    prev_sig = getattr(store, "_vector_cache_sync_sig", None)
    if prev_sig is not None and sig != prev_sig:
        # Detect external .clear(), dict replacement, snapshot mutation, or parser override.
        if (
            sig[0] != prev_sig[0]
            or sig[2] != prev_sig[2]
            or (not search_cache and prev_sig[1])
            or any(prev_sig[1].get(k) != v for k, v in sig[1].items() if k in prev_sig[1])
        ):
            corpus_cache.clear()
            clear_evt_probe_pool_cache(store)
            clear_csls_index_cache(store)
            clear_entity_vector_pool_cache(store)
    return search_cache, corpus_cache


def _record_cache_sync_signature(store: Any) -> None:
    store._vector_cache_sync_sig = _cache_sync_signature(store)


def _read_corpus_revisions(conn: Any) -> tuple[str, int | None, int | None, int, int, int]:
    """Read retrieval, corpus, acl revisions and delta bounds inside a read transaction."""
    row = conn.execute("SELECT revision FROM retrieval_revision WHERE singleton=1").fetchone()
    retrieval_rev = str(row[0]) if row else "0"
    corpus_rev: int | None = None
    acl_rev: int | None = None
    min_seq = 0
    max_seq = 0
    change_count = 0
    try:
        c_row = conn.execute("SELECT revision FROM vector_corpus_revision WHERE singleton=1").fetchone()
        if c_row is not None:
            corpus_rev = int(c_row[0] or 0)
        a_row = conn.execute("SELECT revision FROM acl_revision WHERE singleton=1").fetchone()
        if a_row is not None:
            acl_rev = int(a_row[0] or 0)
        bounds = conn.execute(
            "SELECT COALESCE(MIN(seq), 0), COALESCE(MAX(seq), 0), COUNT(*) FROM vector_corpus_changes"
        ).fetchone()
        if bounds is not None:
            min_seq = int(bounds[0] or 0)
            max_seq = int(bounds[1] or 0)
            change_count = int(bounds[2] or 0)
    except sqlite3.OperationalError:
        # Legacy read_only=True databases without Perf4 triggers safely fall back.
        corpus_rev = None
        acl_rev = None
    return retrieval_rev, corpus_rev, acl_rev, min_seq, max_seq, change_count


def _delta_changed_ids(
    conn: Any,
    corpus: VectorCorpus,
    current_corpus_rev: int | None,
    min_seq: int,
    max_seq: int,
    change_count: int,
) -> tuple[tuple[str, ...], int] | None:
    """Return ``(changed_ids, new_last_seq)``, or ``None`` if full rebuild is required."""
    if corpus.corpus_revision is None or current_corpus_rev is None:
        return None
    if current_corpus_rev < corpus.corpus_revision:
        return None
    if current_corpus_rev == corpus.corpus_revision:
        return (), corpus.last_change_seq
    if change_count == 0 or max_seq <= corpus.last_change_seq:
        return None
    if min_seq > corpus.last_change_seq + 1:
        return None
    rows = conn.execute(
        "SELECT seq, memory_id FROM vector_corpus_changes WHERE seq > ? ORDER BY seq LIMIT ?",
        (corpus.last_change_seq, _MAX_DELTA_SYNC_ROWS + 1),
    ).fetchall()
    if not rows or len(rows) > _MAX_DELTA_SYNC_ROWS:
        return None
    ids = tuple(dict.fromkeys(str(row[1]) for row in rows if row[1]))
    new_last_seq = int(rows[-1][0])
    return ids, new_last_seq


def _rebuild_vector_index(corpus: VectorCorpus) -> None:
    index: dict[str, tuple[int, int]] = {}
    total_bytes = 0
    for blk_idx, block in enumerate(corpus.vector_blocks):
        total_bytes += block.owned_bytes
        for row_idx, ref in enumerate(block.refs):
            index[ref.memory_id] = (blk_idx, row_idx)
    corpus.vector_index = index
    corpus.vector_bytes = total_bytes


def _append_corpus_blocks(
    corpus: VectorCorpus,
    refs: list[VectorRef],
    chunks: list[bytes | memoryview],
    dimension: int,
    budget: int,
    on_block: Callable[[VectorBlock], None] | None = None,
) -> None:
    """Append newly normalized vector blocks into ``corpus`` respecting ``budget``."""
    if not refs:
        return
    step = max(1, corpus.batch_size)
    target_dtype = _precision_to_dtype(corpus.precision)
    for start in range(0, len(refs), step):
        part_refs = tuple(refs[start : start + step])
        part_chunks = chunks[start : start + step]
        block = VectorBlock(part_refs, b"".join(part_chunks), dimension, dtype=target_dtype)
        if on_block is not None:
            on_block(block)
        corpus.vector_blocks, corpus.vector_bytes, evicted = _retain_blocks(
            corpus.vector_blocks, budget, block=block, retained=corpus.vector_bytes, use_owned_bytes=True
        )
        if evicted:
            corpus.partial_evicted = True
    _rebuild_vector_index(corpus)


def _trim_corpus_to_budget(corpus: VectorCorpus, budget: int) -> bool:
    if not corpus.vector_blocks or corpus.vector_bytes <= budget:
        return False
    corpus.vector_blocks, corpus.vector_bytes, evicted = _retain_blocks(
        corpus.vector_blocks, budget, retained=corpus.vector_bytes, use_owned_bytes=True
    )
    if evicted:
        corpus.partial_evicted = True
        _rebuild_vector_index(corpus)
        return True
    return False


def _remove_ids_from_corpus(corpus: VectorCorpus, remove_ids: set[str], dimension: int) -> None:
    """Remove deleted or changed IDs from ``corpus`` metadata and vector blocks."""
    for mid in remove_ids:
        corpus.entries.pop(mid, None)
        corpus.bad_status.pop(mid, None)
    if not any(mid in corpus.vector_index for mid in remove_ids):
        return
    updated_blocks: list[VectorBlock] = []
    np = _numpy()
    for block in corpus.vector_blocks:
        keep_indices = [idx for idx, ref in enumerate(block.refs) if ref.memory_id not in remove_ids]
        if not keep_indices:
            continue
        if len(keep_indices) == len(block.refs):
            updated_blocks.append(block)
            continue
        kept_refs = tuple(block.refs[idx] for idx in keep_indices)
        if block._sq8_index is not None and block._matrix is None and not block._values:
            from .vector_search_sq8 import slice_compacted_sq8_block
            updated_blocks.append(
                slice_compacted_sq8_block(
                    block,
                    keep_indices,
                    kept_refs,
                    block_cls=VectorBlock,
                    refs_overhead_fn=_refs_overhead_bytes,
                )
            )
            continue
        if np is not None:
            mat = block.matrix
            kept_arr = np.ascontiguousarray(mat[keep_indices])
            updated_blocks.append(VectorBlock.from_array(kept_refs, kept_arr, dtype=block.dtype))
        else:
            row_bytes = dimension * _dtype_itemsize(block.dtype)
            mv = memoryview(block.values)
            kept_bytes = b"".join(mv[idx * row_bytes : (idx + 1) * row_bytes] for idx in keep_indices)
            updated_blocks.append(VectorBlock(kept_refs, kept_bytes, dimension, dtype=block.dtype))
    corpus.vector_blocks = updated_blocks
    _rebuild_vector_index(corpus)


def _publish_corpus(
    corpus_cache: dict[tuple, VectorCorpus],
    corpus: VectorCorpus,
    budget: int,
) -> None:
    corpus_cache.pop(corpus.corpus_key, None)
    while corpus_cache and (
        len(corpus_cache) >= CACHE_ENTRIES
        or sum(c.vector_bytes for c in corpus_cache.values()) + corpus.vector_bytes > budget
    ):
        corpus_cache.pop(next(iter(corpus_cache)))
    corpus_cache[corpus.corpus_key] = corpus


def _populate_corpus_from_rows(
    store: Any,
    conn: Any,
    corpus: VectorCorpus,
    provider_id: str,
    dimension: int,
    max_text_chars: int,
    where: str,
    restrict_ids: tuple[str, ...],
    eligible: Callable[[MemoryRecord], bool] | None,
    reusable_rows: dict[str, ReusableRow] | None,
    budget: int,
    expected_revision: str,
    check_cancelled: Callable[[], None],
    *,
    materialize_all: bool,
    selection_time: float = 0.0,
    on_block: Callable[[VectorBlock], None] | None = None,
) -> tuple[set[str], set[str], dict[str, int], float]:
    """Scan ``memories JOIN memory_embeddings`` and populate ``corpus`` entries & vectors."""
    parse_row, hash_memory = _make_row_parser(store)
    np = _numpy()
    target_dtype = _precision_to_dtype(corpus.precision)
    fetch_batch = max(corpus.batch_size, 900) if (corpus.batch_size >= 8 and not restrict_ids) else corpus.batch_size
    eligible_ids: set[str] = set()
    freshly_normalized_ids: set[str] = set()
    valid_until = math.inf
    counts = {
        "embedding_candidates": 0,
        "embedding_scanned_rows": 0,
        "embedding_stale": 0,
        "embedding_dim_mismatch": 0,
        "embedding_invalid": 0,
        "embedding_unauthorized_or_inactive": 0,
        "embedding_reused_rows": 0,
    }
    fetch_inline_vectors = not reusable_rows
    accepts_envelope = bool(eligible is not None and getattr(eligible, "_accepts_precomputed_envelope", False))
    for rows in _row_batches(
        conn,
        provider_id,
        where,
        fetch_batch,
        restrict_ids,
        include_vector=fetch_inline_vectors,
    ):
        check_cancelled()
        to_normalize: list[VectorRef] = []
        batch_inline_payloads: dict[str, Any] | None = {} if fetch_inline_vectors else None
        for row in rows:
            counts["embedding_scanned_rows"] += 1
            memory = parse_row(row, expected_revision)
            mid = memory.id
            vf_ts, vt_ts = _entry_timestamps(memory)
            valid_until = min(valid_until, _boundary_from_timestamps(vf_ts, vt_ts, selection_time))
            text_hash = hash_memory(memory, max_text_chars, expected_revision)
            stored_hash = clean_text(row["embedding_text_hash"], 80)
            if not stored_hash or not is_matching_embedding_hash(
                memory,
                stored_hash,
                max_chars=max_text_chars,
                v2_hash=text_hash,
            ):
                corpus.bad_status[mid] = "stale"
                if eligible is None or eligible(memory):
                    counts["embedding_candidates"] += 1
                    counts["embedding_stale"] += 1
                else:
                    counts["embedding_unauthorized_or_inactive"] += 1
                continue
            if row["embedding_dimension"] != dimension:
                corpus.bad_status[mid] = "dim_mismatch"
                if eligible is None or eligible(memory):
                    counts["embedding_candidates"] += 1
                    counts["embedding_dim_mismatch"] += 1
                else:
                    counts["embedding_unauthorized_or_inactive"] += 1
                continue
            ref = VectorRef(
                mid,
                stored_hash,
                memory.updated_at,
                memory.memory_type,
                memory_time_ranges(memory),
                str(row_value(row, "embedding_updated_at", "") or ""),
            )
            slim_memory = _slim_corpus_memory(memory)
            entry = CorpusEntry(ref=ref, memory=slim_memory, valid_from_ts=vf_ts, valid_to_ts=vt_ts)
            corpus.entries[mid] = entry
            if materialize_all:
                is_eligible = True
            elif eligible is None:
                is_eligible = False
            elif accepts_envelope:
                rec_env, bot_ids = ScopeEnvelope.from_record_with_bot_ids(slim_memory)
                entry.record_env = rec_env
                entry.specific_bot_ids = bot_ids
                is_eligible = bool(eligible(slim_memory, record_env=rec_env, specific_bot_ids=bot_ids))
            else:
                is_eligible = bool(eligible(slim_memory))
            if is_eligible:
                counts["embedding_candidates"] += 1
                to_normalize.append(ref)
                if batch_inline_payloads is not None:
                    batch_inline_payloads[mid] = row["embedding_vector"]
            else:
                counts["embedding_unauthorized_or_inactive"] += 1
        if to_normalize:
            norm_counts = {"embedding_invalid": 0, "embedding_dim_mismatch": 0, "embedding_reused_rows": 0}
            refs, chunks = _normalize_ref_payloads(
                conn,
                provider_id,
                dimension,
                to_normalize,
                reusable_rows,
                np,
                check_cancelled,
                norm_counts,
                target_dtype=target_dtype,
                inline_payloads=batch_inline_payloads,
            )
            counts["embedding_reused_rows"] += norm_counts["embedding_reused_rows"]
            counts["embedding_invalid"] += norm_counts["embedding_invalid"]
            counts["embedding_dim_mismatch"] += norm_counts["embedding_dim_mismatch"]
            valid_set = {r.memory_id for r in refs}
            eligible_ids.update(valid_set)
            for ref in to_normalize:
                if ref.memory_id not in valid_set:
                    corpus.entries.pop(ref.memory_id, None)
                    corpus.bad_status[ref.memory_id] = "invalid"
                elif not reusable_rows or ref.memory_id not in reusable_rows:
                    freshly_normalized_ids.add(ref.memory_id)
                else:
                    cached_row = reusable_rows[ref.memory_id]
                    if (
                        cached_row[0] != ref.text_hash
                        or cached_row[1] != ref.updated_at
                        or cached_row[2] != ref.embedding_updated_at
                    ):
                        freshly_normalized_ids.add(ref.memory_id)
            _append_corpus_blocks(corpus, refs, chunks, dimension, budget, on_block=on_block)
    return eligible_ids, freshly_normalized_ids, counts, valid_until


def _corpus_base_counts(corpus: VectorCorpus) -> dict[str, int]:
    stale = sum(1 for v in corpus.bad_status.values() if v == "stale")
    dim_mismatch = sum(1 for v in corpus.bad_status.values() if v == "dim_mismatch")
    invalid = sum(1 for v in corpus.bad_status.values() if v == "invalid")
    return {
        "embedding_scanned_rows": len(corpus.entries) + len(corpus.bad_status),
        "embedding_stale": stale,
        "embedding_dim_mismatch": dim_mismatch,
        "embedding_invalid": invalid,
    }


_MAX_INCREMENTAL_SELECTION_PATCH_ROWS = 256


def _patch_selection_cache_entry(
    corpus: VectorCorpus,
    prev_entry: SelectionCacheEntry,
    changed_ids: Sequence[str],
    eligible: Callable[[MemoryRecord], bool],
    selection_time: float,
) -> SelectionCacheEntry:
    """Incrementally update a cached scope selection for a small corpus delta.

    Soundness contract: caller MUST verify ``acl_rev`` is unchanged and
    ``prev_entry.built_at <= selection_time < prev_entry.valid_until`` so every
    unchanged entry's eligibility and bitemporal validity remain mathematically
    invariant.
    """
    changed_set = set(changed_ids)
    kept: list[str] = [
        mid
        for mid in prev_entry.selected_ids
        if mid not in changed_set and mid in corpus.entries
    ]
    valid_until = prev_entry.valid_until
    seen_changed: set[str] = set()
    for mid in changed_ids:
        if not mid or mid in seen_changed:
            continue
        seen_changed.add(mid)
        entry = corpus.entries.get(mid)
        if entry is None:
            continue
        valid_until = min(valid_until, _entry_next_boundary(entry, selection_time))
        if eligible(entry.memory):
            kept.append(mid)
    total_entries = len(corpus.entries)
    unauthorized = max(0, total_entries - len(kept))
    return SelectionCacheEntry(
        built_at=selection_time,
        valid_until=valid_until,
        selected_ids=tuple(kept),
        candidates_count=len(kept),
        unauthorized_count=unauthorized,
    )


def _select_corpus_entries(
    corpus: VectorCorpus,
    authorization_key: tuple,
    acl_rev: int | None,
    retrieval_rev: str,
    eligible: Callable[[MemoryRecord], bool],
    selection_time: float,
) -> SelectionCacheEntry:
    corpus_rev_token = (
        corpus.corpus_revision
        if corpus.corpus_revision is not None
        else corpus.retrieval_revision
    )
    acl_rev_token = acl_rev if acl_rev is not None else retrieval_rev
    sel_key = (authorization_key, corpus_rev_token, acl_rev_token)
    cached = corpus.selection_cache.get(sel_key)
    if cached is not None and cached.built_at <= selection_time < cached.valid_until:
        corpus.selection_cache.move_to_end(sel_key)
        return cached

    selected: list[str] = []
    valid_until = math.inf
    unauthorized = 0
    accepts_envelope = bool(getattr(eligible, "_accepts_precomputed_envelope", False))
    if accepts_envelope:
        for mid, entry in corpus.entries.items():
            valid_until = min(valid_until, _entry_next_boundary(entry, selection_time))
            rec_env = entry.record_env
            bot_ids = entry.specific_bot_ids
            if rec_env is None or bot_ids is None:
                rec_env, bot_ids = ScopeEnvelope.from_record_with_bot_ids(entry.memory)
                entry.record_env = rec_env
                entry.specific_bot_ids = bot_ids
            if eligible(entry.memory, record_env=rec_env, specific_bot_ids=bot_ids):
                selected.append(mid)
            else:
                unauthorized += 1
    else:
        for mid, entry in corpus.entries.items():
            valid_until = min(valid_until, _entry_next_boundary(entry, selection_time))
            if eligible(entry.memory):
                selected.append(mid)
            else:
                unauthorized += 1

    entry_obj = SelectionCacheEntry(
        built_at=selection_time,
        valid_until=valid_until,
        selected_ids=tuple(selected),
        candidates_count=len(selected),
        unauthorized_count=unauthorized,
    )
    corpus.selection_cache[sel_key] = entry_obj
    corpus.selection_cache.move_to_end(sel_key)
    while len(corpus.selection_cache) > _SELECTION_CACHE_MAX_ENTRIES:
        corpus.selection_cache.popitem(last=False)
    return entry_obj


def _build_snapshot_blocks_from_corpus(
    corpus: VectorCorpus,
    selected_ids: tuple[str, ...],
    dimension: int,
    budget: int,
    accept: Callable[[VectorBlock], None],
    *,
    step_size: int | None = None,
    score_blocks_fn: Callable[[list[VectorBlock]], bool] | None = None,
) -> tuple[list[VectorBlock], bool, frozenset[str], int]:
    """Build zero-copy snapshot ``VectorBlock`` views over ``corpus`` without copying vectors."""
    selected_set = set(selected_ids)
    blocks: list[VectorBlock] = []
    admitted: set[str] = set()
    truncated = False
    retained = 0
    step = max(1, step_size if step_size is not None else corpus.batch_size)

    by_block: dict[int, list[int]] = {}
    for mid in selected_ids:
        pos = corpus.vector_index.get(mid)
        if pos is None:
            continue
        blk_idx, row_idx = pos
        by_block.setdefault(blk_idx, []).append(row_idx)

    total_rows = sum(len(rows) for rows in by_block.values())
    from .vector_search_sq8 import make_sq8_view_collector

    on_before_retain, finish_views = make_sq8_view_collector(
        accept, budget, total_rows, score_blocks_fn=score_blocks_fn
    )

    def emit_block(block: VectorBlock) -> None:
        nonlocal blocks, retained, truncated
        for ref in block.refs:
            admitted.add(ref.memory_id)
        on_before_retain(block, retained, blocks)
        blocks, retained, evicted = _retain_blocks(
            blocks,
            budget,
            block=block,
            retained=retained,
            use_owned_bytes=True,
        )
        if evicted:
            truncated = True

    for blk_idx, cblock in enumerate(corpus.vector_blocks):
        local_rows = by_block.get(blk_idx)
        if not local_rows:
            continue
        if len(local_rows) == len(cblock.refs) and len(cblock.refs) <= step:
            if all(ref.memory_id in selected_set for ref in cblock.refs):
                # Wrap full corpus blocks as zero-copy slice views so search_cache
                # bills only view overhead (owned_bytes) without double-counting
                # corpus vector storage.
                emit_block(VectorBlock.from_view(cblock.refs, cblock, list(range(len(cblock.refs)))))
                continue
        for start in range(0, len(local_rows), step):
            part = local_rows[start : start + step]
            part_refs = tuple(cblock.refs[idx] for idx in part)
            emit_block(VectorBlock.from_view(part_refs, cblock, part))
    finish_views(blocks)
    logical_bytes = sum(block.byte_size for block in blocks)
    return blocks, truncated, frozenset(admitted), logical_bytes


def _get_vector_build_lock(store: Any, key: tuple) -> threading.Lock:
    """Return a per-key build lock so cold builds for different scopes never block each other."""
    with store._vector_search_lock:
        locks = getattr(store, "_vector_build_locks", None)
        if not isinstance(locks, dict):
            locks = {}
            store._vector_build_locks = locks
        lock = locks.get(key)
        if lock is None:
            if len(locks) >= 512:
                for old_key in list(locks.keys()):
                    candidate = locks.get(old_key)
                    if candidate is not None and not candidate.locked():
                        locks.pop(old_key, None)
                        if len(locks) < 384:
                            break
            lock = threading.Lock()
            locks[key] = lock
        return lock


def _open_background_read_conn(store: Any) -> tuple[Any, Callable[[], None]]:
    """Acquire an isolated read connection for Copy-on-Write prewarm without blocking foreground search."""
    acquire_pool = getattr(store, "_acquire_pooled_read_conn_sync", None)
    release_pool = getattr(store, "_release_pooled_read_conn_sync", None)
    if callable(acquire_pool) and callable(release_pool) and not getattr(store, "read_only", False):
        conn = acquire_pool()
        return conn, lambda: release_pool(conn)
    open_dedicated = getattr(store, "_open_dedicated_read_connection", None)
    if callable(open_dedicated):
        conn = open_dedicated()
        return conn, conn.close
    conn, lock = store._vector_read_connection()
    lock.acquire()
    return conn, lock.release


def prewarm_vector_corpus_sync(
    store: Any,
    *,
    provider_id: str = "",
    dimension: int = 0,
    include_pending: bool = False,
    batch_size: int = 1200,
    max_text_chars: int = 1200,
    cancelled: Any = None,
) -> dict[str, Any]:
    """Warm ``_record_light_cache`` and shared ``VectorCorpus`` using lock-free Copy-on-Write."""
    started = time.perf_counter()

    def check_cancelled() -> None:
        if (cancelled is not None and cancelled.is_set()) or store._closing or store._closed:
            raise RuntimeError("embedding_warmup_cancelled")

    # Phase 1 (microseconds): snapshot immutable references and cache epoch under lock.
    with store._vector_search_lock:
        check_cancelled()
        cache_epoch = int(getattr(store, "_vector_cache_epoch", 0))
        search_cache, corpus_cache = _ensure_store_vector_caches(store)
        snapshot_copy = dict(search_cache)
        corpus_copy = dict(corpus_cache)
    target_precision = _target_corpus_precision(store)
    target_dtype = _precision_to_dtype(target_precision)
    itemsize = _dtype_itemsize(target_dtype)
    budget = cache_budget_bytes(store)

    # Phase 2 (unlocked): load and normalize corpus on an isolated read connection so
    # foreground search_embeddings_sync never blocks on background prewarm.
    conn, release_conn = _open_background_read_conn(store)
    corpus: VectorCorpus | None = None
    reused_result: dict[str, Any] | None = None
    trimmed_existing: VectorCorpus | None = None
    try:
        conn.execute("BEGIN")
        try:
            resolved_provider = clean_text(provider_id, 160)
            resolved_dim = max(0, int(dimension or 0))
            if not resolved_provider:
                row = conn.execute(
                    "SELECT provider_id, dimension FROM memory_embeddings "
                    "GROUP BY provider_id, dimension ORDER BY COUNT(*) DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    return {"warmed": False, "reason": "no_embeddings"}
                resolved_provider = clean_text(row[0], 160)
                resolved_dim = max(0, int(row[1] or 0))
            elif resolved_dim <= 0:
                row = conn.execute(
                    "SELECT dimension FROM memory_embeddings WHERE provider_id=? "
                    "GROUP BY dimension ORDER BY COUNT(*) DESC LIMIT 1",
                    (resolved_provider,),
                ).fetchone()
                if row is None:
                    return {"warmed": False, "reason": "no_embeddings"}
                resolved_dim = max(0, int(row[0] or 0))
            if not resolved_provider or resolved_dim <= 0:
                return {"warmed": False, "reason": "invalid_embedding_shape"}

            from .vector_search_sq8 import make_corpus_key, prewarm_corpus_sq8_blocks, sq8_storage_mode_for_context

            safe_batch = min(max(1, batch_size), max(1, BLOCK_BYTES // (itemsize * resolved_dim)))
            prewarm_mode = sq8_storage_mode_for_context(store, for_prewarm=True)
            corpus_key = make_corpus_key(
                resolved_provider,
                resolved_dim,
                bool(include_pending),
                max_text_chars,
                target_precision,
                storage_mode=prewarm_mode,
            )
            rev, corpus_rev, _acl_rev, min_seq, max_seq, chg_count = _read_corpus_revisions(conn)
            existing = corpus_copy.get(corpus_key)
            if existing is not None and not existing.partial_evicted and existing.eager_vectors:
                up_to_date = (
                    (corpus_rev is not None and existing.corpus_revision == corpus_rev)
                    or (corpus_rev is None and existing.retrieval_revision == rev)
                )
                if up_to_date and len(existing.vector_index) == len(existing.entries):
                    if existing.vector_bytes > budget:
                        trimmed_existing = existing.clone_for_update()
                        _trim_corpus_to_budget(trimmed_existing, budget)
                    reused_corpus = trimmed_existing or existing
                    reused_result = {
                        "warmed": True,
                        "reused": True,
                        "provider_id": resolved_provider,
                        "dimension": resolved_dim,
                        "precision": target_precision,
                        "rows": len(reused_corpus.entries),
                        "partial": reused_corpus.partial_evicted,
                    }
            if reused_result is None:
                reusable = _collect_corpus_reusable_rows(existing, resolved_dim, target_dtype=target_dtype)
                if snapshot_copy:
                    snap_reusable = _collect_reusable_rows(
                        snapshot_copy,
                        revision=None,
                        provider_id=resolved_provider,
                        dimension=resolved_dim,
                        max_text_chars=max_text_chars,
                        target_dtype=target_dtype,
                    )
                    if snap_reusable:
                        snap_reusable.update(reusable)
                        reusable = snap_reusable

                corpus = VectorCorpus(
                    corpus_key=corpus_key,
                    corpus_revision=corpus_rev,
                    retrieval_revision=rev,
                    last_change_seq=max_seq,
                    batch_size=safe_batch,
                    precision=target_precision,
                    eager_vectors=True,
                )
                where = _candidate_where(store, include_pending)
                _populate_corpus_from_rows(
                    store,
                    conn,
                    corpus,
                    resolved_provider,
                    resolved_dim,
                    max_text_chars,
                    where,
                    (),
                    None,
                    reusable or None,
                    budget,
                    rev,
                    check_cancelled,
                    materialize_all=True,
                )
                prewarm_corpus_sq8_blocks(store, corpus, check_cancelled=check_cancelled)
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        try:
            release_conn()
        except Exception:
            pass

    if reused_result is not None:
        if trimmed_existing is not None:
            with store._vector_search_lock:
                check_cancelled()
                if int(getattr(store, "_vector_cache_epoch", 0)) == cache_epoch:
                    _search_cache, corpus_cache = _ensure_store_vector_caches(store)
                    _publish_corpus(corpus_cache, trimmed_existing, budget)
                    _record_cache_sync_signature(store)
        return reused_result

    assert corpus is not None
    # Phase 3 (microseconds): atomic Copy-on-Write pointer swap under lock.
    with store._vector_search_lock:
        check_cancelled()
        if int(getattr(store, "_vector_cache_epoch", 0)) == cache_epoch:
            _search_cache, corpus_cache = _ensure_store_vector_caches(store)
            _publish_corpus(corpus_cache, corpus, budget)
            _record_cache_sync_signature(store)
    return {
        "warmed": True,
        "reused": False,
        "provider_id": resolved_provider,
        "dimension": resolved_dim,
        "precision": target_precision,
        "rows": len(corpus.entries),
        "blocks": len(corpus.vector_blocks),
        "vector_bytes": corpus.vector_bytes,
        "partial": corpus.partial_evicted,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
    }


def _search_via_warm_corpus(
    store: Any,
    conn: Any,
    corpus: VectorCorpus,
    *,
    provider_id: str,
    dimension: int,
    batch_size: int,
    max_text_chars: int,
    include_pending: bool,
    authorization_key: tuple,
    revision: str,
    corpus_rev: int | None,
    acl_rev: int | None,
    min_seq: int,
    max_seq: int,
    chg_count: int,
    eligible: Callable[[MemoryRecord], bool],
    selection_time: float,
    budget: int,
    check_cancelled: Callable[[], None],
    accept: Callable[[VectorBlock], None],
    get_reusable: Callable[[], dict[str, ReusableRow] | None],
    counts: dict[str, int],
    score_blocks_fn: Callable[[list[VectorBlock]], bool] | None = None,
) -> tuple[VectorCorpus, VectorSnapshot, int, int, float] | None:
    """Incrementally sync ``corpus`` and build an authorized snapshot, or return ``None``."""
    if corpus.partial_evicted:
        return None
    delta = _delta_changed_ids(conn, corpus, corpus_rev, min_seq, max_seq, chg_count)
    if delta is None:
        return None
    changed_ids, new_last_seq = delta
    prev_corpus_rev = corpus.corpus_revision
    prev_sel = (
        corpus.selection_cache.get((authorization_key, prev_corpus_rev, acl_rev))
        if (prev_corpus_rev is not None and acl_rev is not None)
        else None
    )
    working = corpus.clone_for_update()
    target_dtype = _precision_to_dtype(working.precision)
    where = _candidate_where(store, include_pending)
    freshly_normalized_ids: set[str] = set()
    delta_rows = len(changed_ids)
    if changed_ids:
        _remove_ids_from_corpus(working, set(changed_ids), dimension)
        _elig, freshly_normalized_ids, _pop_counts, _vu = _populate_corpus_from_rows(
            store,
            conn,
            working,
            provider_id,
            dimension,
            max_text_chars,
            where,
            changed_ids,
            None if working.eager_vectors else eligible,
            None,
            budget,
            revision,
            check_cancelled,
            materialize_all=working.eager_vectors,
            selection_time=selection_time,
        )
        working.selection_cache.clear()
        if (
            prev_sel is not None
            and corpus_rev is not None
            and acl_rev is not None
            and len(changed_ids) <= _MAX_INCREMENTAL_SELECTION_PATCH_ROWS
            and prev_sel.built_at <= selection_time < prev_sel.valid_until
        ):
            patched_sel = _patch_selection_cache_entry(
                working,
                prev_sel,
                changed_ids,
                eligible,
                selection_time,
            )
            working.selection_cache[(authorization_key, corpus_rev, acl_rev)] = patched_sel
    working.corpus_revision = corpus_rev
    working.last_change_seq = new_last_seq
    working.retrieval_revision = revision
    if working.partial_evicted:
        return None

    sel = _select_corpus_entries(
        working,
        authorization_key,
        acl_rev,
        revision,
        eligible,
        selection_time,
    )
    valid_until = sel.valid_until
    counts.update(_corpus_base_counts(working))
    counts["embedding_candidates"] = sel.candidates_count
    counts["embedding_unauthorized_or_inactive"] = sel.unauthorized_count

    missing_vec_refs = [
        working.entries[mid].ref
        for mid in sel.selected_ids
        if mid not in working.vector_index
    ]
    if missing_vec_refs:
        norm_counts = {
            "embedding_invalid": 0,
            "embedding_dim_mismatch": 0,
            "embedding_reused_rows": 0,
        }
        new_refs, new_chunks = _normalize_ref_payloads(
            conn,
            provider_id,
            dimension,
            missing_vec_refs,
            get_reusable(),
            _numpy(),
            check_cancelled,
            norm_counts,
            target_dtype=target_dtype,
        )
        valid_new_ids = {r.memory_id for r in new_refs}
        newly_invalid = 0
        for ref in missing_vec_refs:
            if ref.memory_id not in valid_new_ids:
                working.entries.pop(ref.memory_id, None)
                working.bad_status[ref.memory_id] = "invalid"
                newly_invalid += 1
        counts["embedding_invalid"] += norm_counts["embedding_invalid"]
        counts["embedding_dim_mismatch"] += norm_counts["embedding_dim_mismatch"]
        if newly_invalid:
            working.selection_cache.clear()
            sel = _select_corpus_entries(
                working,
                authorization_key,
                acl_rev,
                revision,
                eligible,
                selection_time,
            )
            counts["embedding_candidates"] = sel.candidates_count
        _append_corpus_blocks(working, new_refs, new_chunks, dimension, budget)
        already_cached = sum(
            1
            for mid in sel.selected_ids
            if mid not in freshly_normalized_ids
            and mid in working.vector_index
            and mid not in valid_new_ids
        )
        reused_rows = already_cached + norm_counts["embedding_reused_rows"]
    else:
        reused_rows = sum(
            1
            for mid in sel.selected_ids
            if mid not in freshly_normalized_ids
        )

    if working.partial_evicted:
        return None
    from .vector_search_sq8 import compact_corpus_sq8_blocks

    compact_corpus_sq8_blocks(working, check_cancelled=check_cancelled)

    blocks, truncated, admitted, retained = _build_snapshot_blocks_from_corpus(
        working,
        sel.selected_ids,
        dimension,
        budget,
        accept,
        step_size=batch_size,
        score_blocks_fn=score_blocks_fn,
    )
    publish = VectorSnapshot(
        revision,
        valid_until,
        tuple(blocks),
        tuple(counts.items()),
        retained,
        complete=not truncated,
        candidate_ids=None if not truncated else admitted,
        precision=working.precision,
        storage_mode="sq8" if working.corpus_key[-1:] == ("sq8",) else "dense",
    )
    return working, publish, delta_rows, reused_rows, valid_until


def _build_corpus_cold_snapshot(
    store: Any,
    conn: Any,
    corpus: VectorCorpus | None,
    *,
    corpus_key: tuple[Any, ...],
    target_precision: str,
    provider_id: str,
    dimension: int,
    batch_size: int,
    max_text_chars: int,
    include_pending: bool,
    authorization_key: tuple,
    expected_revision: str,
    revision: str,
    corpus_rev: int | None,
    acl_rev: int | None,
    max_seq: int,
    eligible: Callable[[MemoryRecord], bool],
    selection_time: float,
    budget: int,
    check_cancelled: Callable[[], None],
    accept: Callable[[VectorBlock], None],
    reusable_rows: dict[str, ReusableRow] | None,
    counts: dict[str, int],
    score_blocks_fn: Callable[[list[VectorBlock]], bool] | None = None,
) -> tuple[VectorCorpus | None, VectorSnapshot, int, float]:
    """Perform a full corpus scan and build both ``VectorSnapshot`` and ``VectorCorpus``."""
    where = _candidate_where(store, include_pending)
    target_dtype = _precision_to_dtype(target_precision)
    from .vector_search_sq8 import compact_corpus_sq8_blocks, make_sq8_cold_accept

    _cold_accept, _flush_deferred = make_sq8_cold_accept(
        accept, budget, score_blocks_fn=score_blocks_fn
    )

    if corpus is None or not corpus.partial_evicted:
        working = VectorCorpus(
            corpus_key=corpus_key,
            corpus_revision=corpus_rev,
            retrieval_revision=revision,
            last_change_seq=max_seq,
            batch_size=batch_size,
            precision=target_precision,
            eager_vectors=bool(corpus.eager_vectors) if corpus is not None else False,
        )
        eligible_ids, _fresh, pop_counts, valid_until = _populate_corpus_from_rows(
            store,
            conn,
            working,
            provider_id,
            dimension,
            max_text_chars,
            where,
            (),
            eligible,
            reusable_rows,
            budget,
            revision,
            check_cancelled,
            materialize_all=False,
            selection_time=selection_time,
            on_block=_cold_accept,
        )
        _flush_deferred()
        compact_corpus_sq8_blocks(working, check_cancelled=check_cancelled)
        counts.update(
            {
                "embedding_candidates": pop_counts["embedding_candidates"],
                "embedding_scanned_rows": pop_counts["embedding_scanned_rows"],
                "embedding_stale": pop_counts["embedding_stale"],
                "embedding_dim_mismatch": pop_counts["embedding_dim_mismatch"],
                "embedding_invalid": pop_counts["embedding_invalid"],
                "embedding_unauthorized_or_inactive": pop_counts["embedding_unauthorized_or_inactive"],
            }
        )
        reused_rows = pop_counts["embedding_reused_rows"]
        ordered_selected = tuple(mid for mid in working.entries if mid in eligible_ids)
        blocks = tuple(working.vector_blocks)
        retained = working.vector_bytes
        truncated = working.partial_evicted
        admitted = frozenset(eligible_ids)
        publish = VectorSnapshot(
            revision,
            valid_until,
            blocks,
            tuple(counts.items()),
            retained,
            complete=not truncated,
            candidate_ids=None if not truncated else admitted,
            precision=target_precision,
            storage_mode="sq8" if corpus_key[-1:] == ("sq8",) else "dense",
        )
        if not working.partial_evicted:
            working.selection_cache[
                (
                    authorization_key,
                    working.corpus_revision if working.corpus_revision is not None else working.retrieval_revision,
                    acl_rev if acl_rev is not None else revision,
                )
            ] = SelectionCacheEntry(
                built_at=selection_time,
                valid_until=valid_until,
                selected_ids=ordered_selected,
                candidates_count=len(ordered_selected),
                unauthorized_count=counts["embedding_unauthorized_or_inactive"],
            )
        return working, publish, reused_rows, valid_until

    blocks, valid_until, truncated, admitted, retained = _build_blocks(
        store,
        conn,
        provider_id,
        dimension,
        batch_size,
        max_text_chars,
        eligible,
        selection_time,
        counts,
        check_cancelled,
        _cold_accept,
        budget,
        where,
        reusable_rows=reusable_rows,
        expected_revision=expected_revision,
        target_dtype=target_dtype,
    )
    _flush_deferred()
    reused_rows = counts.pop("embedding_reused_rows", 0)
    publish = VectorSnapshot(
        revision,
        valid_until,
        tuple(blocks),
        tuple(counts.items()),
        retained,
        complete=not truncated,
        candidate_ids=None if not truncated else admitted,
        precision=target_precision,
        storage_mode="sq8" if corpus_key[-1:] == ("sq8",) else "dense",
    )
    return None, publish, reused_rows, valid_until


def search_embeddings_sync(
    store: Any, provider_id: str, query: list[float], expected_revision: str,
    authorization_key: tuple, eligible: Callable[[MemoryRecord], bool],
    include_pending: bool, top_k: int, threshold: float, batch_size: int,
    max_text_chars: int, selection_time: float, cancelled: Any,
    excluded_memory_types: frozenset[str] = frozenset(),
    ref_filter: Callable[[VectorRef], bool] | None = None,
    post_filter: Callable[[MemoryRecord], bool] | None = None,
    csls_hubness_enabled: bool = False,
) -> tuple[list[MemoryRecord], dict[str, float], dict[str, Any]]:
    started = time.perf_counter()
    counts = {
        "embedding_candidates": 0,
        "embedding_scanned_rows": 0,
        "embedding_stale": 0,
        "embedding_dim_mismatch": 0,
        "embedding_invalid": 0,
        "embedding_unauthorized_or_inactive": 0,
    }
    query_values: list[float] = []
    query_valid = query is not None
    if query_valid:
        try:
            for item in query:
                if isinstance(item, bool):
                    query_valid = False
                    break
                num = float(item)
                if not math.isfinite(num):
                    query_valid = False
                    break
                query_values.append(num)
        except (TypeError, ValueError):
            query_valid = False
    dimension = len(query_values)
    if not query_valid or dimension <= 0:
        return [], {}, {
            "embedding_reason": "empty_or_invalid_query",
            "embedding_dimension": 0,
            "embedding_elapsed_ms": int((time.perf_counter() - started) * 1000),
            "embedding_cache_hit": False,
            **counts,
        }
    query = query_values
    target_precision = _target_corpus_precision(store)
    target_dtype = _precision_to_dtype(target_precision)
    itemsize = _dtype_itemsize(target_dtype)
    batch_size = min(max(1, batch_size), max(1, BLOCK_BYTES // (itemsize * dimension)))
    from .vector_search_sq8 import (
        is_sq8_active_for_blocks,
        lookup_snapshot_for_mode,
        make_corpus_key,
        make_snapshot_key,
        score_blocks_into_selected_sq8,
        snapshot_cache_usable,
        sq8_storage_mode_for_context,
    )

    storage_mode = sq8_storage_mode_for_context()
    base_key = (provider_id, dimension, bool(include_pending), max_text_chars, authorization_key)
    target_key = make_snapshot_key(base_key, storage_mode=storage_mode)
    corpus_key = make_corpus_key(
        provider_id,
        dimension,
        bool(include_pending),
        max_text_chars,
        target_precision,
        storage_mode=storage_mode,
    )
    budget = cache_budget_bytes(store)
    excluded_types = frozenset(excluded_memory_types) if excluded_memory_types else frozenset()
    csls_enabled = bool(csls_hubness_enabled)
    selected: list[tuple[float, VectorRef]] = []

    def check_cancelled() -> None:
        if cancelled.is_set() or store._closing or store._closed:
            raise RuntimeError("embedding_search_cancelled")

    def score_blocks_global_sq8(blocks_seq: Any) -> bool:
        if block_scores is not _DEFAULT_BLOCK_SCORES:
            return False
        return score_blocks_into_selected_sq8(
            blocks_seq,
            query,
            selected,
            top_k=top_k,
            threshold=threshold,
            excluded_types=excluded_types,
            ref_filter=ref_filter,
            check_cancelled=check_cancelled,
        )

    def accept(block: VectorBlock) -> None:
        check_cancelled()
        if block_scores is _DEFAULT_BLOCK_SCORES:
            from .sq8_quantizer import maybe_block_top_k_sq8

            best = maybe_block_top_k_sq8(
                block,
                query,
                top_k=top_k,
                threshold=threshold,
                excluded_types=excluded_types,
                ref_filter=ref_filter,
            )
            if best is None:
                best = block_top_k(
                    block,
                    query,
                    top_k=top_k,
                    threshold=threshold,
                    excluded_types=excluded_types,
                    ref_filter=ref_filter,
                )
        else:
            scores = block_scores(block, query)
            best = _select_top_k_from_scores(
                scores,
                block.refs,
                top_k=top_k,
                threshold=threshold,
                excluded_types=excluded_types,
                ref_filter=ref_filter,
            )
        if best:
            selected[:] = heapq.nsmallest(
                top_k,
                selected + best,
                key=lambda item: (-item[0], item[1].memory_id),
            )

    def _materialize_selected_rows(conn: Any) -> tuple[list[MemoryRecord], dict[str, float], int]:
        ids = [ref.memory_id for _, ref in selected]
        memories: dict[str, MemoryRecord] = {}
        if ids:
            placeholders = ",".join("?" for _ in ids)
            for row in conn.execute(f"SELECT * FROM memories WHERE id IN ({placeholders})", ids):
                memory = MemoryRecord.from_row(row)
                memories[memory.id] = memory
        results_out: list[MemoryRecord] = []
        scores_out: dict[str, float] = {}
        for score, ref in selected:
            memory = memories.get(ref.memory_id)
            if (
                memory is None
                or memory.updated_at != ref.updated_at
                or not is_matching_embedding_hash(memory, ref.text_hash, max_chars=max_text_chars)
                or not eligible(memory)
                or (excluded_types and memory.memory_type in excluded_types)
                or (post_filter is not None and not post_filter(memory))
            ):
                raise VectorSnapshotChanged("embedding_selected_record_changed")
            results_out.append(memory)
            scores_out[memory.id] = score
        return results_out, scores_out, len(memories)

    def _run_hot_snapshot_fast_path(
        hot_snapshot: VectorSnapshot, hot_epoch: int, hot_key: tuple[Any, ...]
    ) -> tuple[list[MemoryRecord], dict[str, float], dict[str, Any]]:
        selected.clear()
        hot_counts = dict(counts)
        hot_counts.update(dict(hot_snapshot.counts))
        hot_csls_applied = False
        hot_csls_corpus_size = 0
        hot_csls_median = 0.0
        hot_csls_raw_cos: dict[str, float] = {}
        hot_sq8_active = is_sq8_active_for_blocks(hot_snapshot.blocks, set_total=True)
        if csls_enabled and block_scores is _DEFAULT_BLOCK_SCORES and not hot_sq8_active:
            hot_csls_index = ensure_csls_index(
                store,
                scope_key=hot_key,
                vector_revision=str(expected_revision),
                cache_epoch=hot_epoch,
                blocks=hot_snapshot.blocks,
            )
            if hot_csls_index is not None and hot_csls_index.ready:
                selected[:], hot_csls_raw_cos, _ = hot_csls_index.select_top_k_across_blocks(
                    hot_snapshot.blocks,
                    query,
                    top_k=top_k,
                    threshold=threshold,
                    excluded_types=excluded_types,
                    ref_filter=ref_filter,
                )
                hot_csls_applied = True
                hot_csls_corpus_size = hot_csls_index.corpus_size
                hot_csls_median = hot_csls_index.median_density
        if not hot_csls_applied:
            if not (hot_sq8_active and score_blocks_global_sq8(hot_snapshot.blocks)):
                for block in hot_snapshot.blocks:
                    accept(block)
        # Materialize the tiny top_k result set without blocking on slow cold builds or prewarm.
        vconn, vlock = store._vector_read_connection()
        acquired_vlock = vlock.acquire(blocking=False)
        release_fast: Callable[[], None]
        if acquired_vlock:
            fast_conn = vconn
            release_fast = vlock.release
        else:
            fast_conn, release_fast = _open_background_read_conn(store)
        try:
            fast_conn.execute("BEGIN")
            try:
                rev_now, _crev, _arev, _min_s, _max_s, _chg_c = _read_corpus_revisions(fast_conn)
                if rev_now != expected_revision:
                    raise VectorSnapshotChanged("embedding_revision_changed")
                results_out, scores_out, materialized_count = _materialize_selected_rows(fast_conn)
            finally:
                try:
                    fast_conn.rollback()
                except Exception:
                    pass
        finally:
            try:
                release_fast()
            except Exception:
                pass
        check_cancelled()
        if store._memory_revision_sync() != expected_revision or time.time() >= hot_snapshot.valid_until:
            raise VectorSnapshotChanged("embedding_revision_or_clock_changed")
        with store._vector_search_lock:
            if int(getattr(store, "_vector_cache_epoch", 0)) == hot_epoch:
                sc, _cc = _ensure_store_vector_caches(store)
                if hot_key in sc and sc[hot_key] is hot_snapshot:
                    sc.pop(hot_key, None)
                    sc[hot_key] = hot_snapshot
                    _record_cache_sync_signature(store)
        hot_authorized_rows = (
            len(hot_snapshot.candidate_ids)
            if hot_snapshot.candidate_ids is not None
            else sum(len(b.refs) for b in hot_snapshot.blocks)
        )
        evt_pool = ensure_evt_probe_pool(
            store,
            scope_key=base_key,
            vector_revision=str(expected_revision),
            cache_epoch=hot_epoch,
            blocks=hot_snapshot.blocks,
            total_rows=hot_authorized_rows,
        )
        hot_counts.update({
            "embedding_reason": "applied",
            "embedding_hits": len(results_out),
            "embedding_search": "authorized_exact",
            "embedding_cache_hit": True,
            "embedding_corpus_hit": False,
            "embedding_corpus_delta_rows": 0,
            "embedding_corpus_full_scan": False,
            "embedding_cache_retained": True,
            "embedding_snapshot_partial": False,
            "embedding_reread_rows": 0,
            "embedding_reused_rows": 0,
            "embedding_snapshot_budget_bytes": budget,
            "embedding_snapshot_owned_bytes": hot_snapshot.owned_bytes,
            "embedding_vector_precision": target_precision,
            "embedding_rows_materialized": materialized_count,
            "embedding_batch_size": batch_size,
            "embedding_snapshot_rows": hot_counts["embedding_scanned_rows"],
            "embedding_scanned_rows": 0,
            "embedding_backend": "numpy_exact" if _numpy() is not None else "python_exact",
            "embedding_search_ms": round((time.perf_counter() - started) * 1000, 3),
            "embedding_revision": expected_revision,
            "embedding_threshold": threshold,
            "evt_probe_corpus_size": hot_authorized_rows,
            "evt_probe_count": len(evt_pool.memory_ids) if evt_pool is not None else 0,
            "evt_probe_bytes": evt_pool.byte_size if evt_pool is not None else 0,
            "csls_applied": hot_csls_applied,
            "csls_corpus_size": hot_csls_corpus_size,
            "csls_median_density": hot_csls_median,
            **({"csls_raw_vector_scores": hot_csls_raw_cos} if hot_csls_applied else {}),
        })
        return results_out, scores_out, hot_counts

    # Lock-free hot snapshot check: microseconds under _vector_search_lock, zero lock during scoring.
    with store._vector_search_lock:
        check_cancelled()
        fast_epoch = int(getattr(store, "_vector_cache_epoch", 0))
        fast_search_cache, fast_corpus_cache = _ensure_store_vector_caches(store)
        fast_key, fast_cached = lookup_snapshot_for_mode(
            fast_search_cache,
            fast_corpus_cache,
            base_key,
            storage_mode=storage_mode,
            expected_revision=expected_revision,
            selection_time=selection_time,
            target_precision=target_precision,
        )
        fast_hit = snapshot_cache_usable(
            fast_cached,
            expected_revision=expected_revision,
            selection_time=selection_time,
            target_precision=target_precision,
            storage_mode=storage_mode,
            budget=budget,
            require_complete=True,
        )
    if fast_hit and fast_cached is not None:
        return _run_hot_snapshot_fast_path(fast_cached, fast_epoch, fast_key)

    # Cold/partial/delta builds serialize per-key without holding the global _vector_search_lock.
    build_lock = _get_vector_build_lock(store, target_key)
    with build_lock:
        with store._vector_search_lock:
            check_cancelled()
            cache_epoch = int(getattr(store, "_vector_cache_epoch", 0))
            search_cache, corpus_cache = _ensure_store_vector_caches(store)
            hit_key, cached = lookup_snapshot_for_mode(
                search_cache,
                corpus_cache,
                base_key,
                storage_mode=storage_mode,
                expected_revision=expected_revision,
                selection_time=selection_time,
                target_precision=target_precision,
            )
            hot_after_wait = snapshot_cache_usable(
                cached,
                expected_revision=expected_revision,
                selection_time=selection_time,
                target_precision=target_precision,
                storage_mode=storage_mode,
                budget=budget,
                require_complete=True,
            )
            if not hot_after_wait:
                search_cache_snapshot = dict(search_cache)
                corpus = corpus_cache.get(corpus_key)
        if hot_after_wait and cached is not None:
            return _run_hot_snapshot_fast_path(cached, cache_epoch, hit_key)

        conn, lock = store._vector_read_connection()
        with lock:
            conn.execute("BEGIN")
            reusable: dict[str, ReusableRow] | None = None
            reusable_built = False
            evicted_snapshots: dict[tuple, VectorSnapshot] = {}
            corpus_to_publish: VectorCorpus | None = None
            corpus_hit = False
            corpus_delta_rows = 0
            corpus_full_scan = False
            try:
                revision, corpus_rev, acl_rev, min_seq, max_seq, chg_count = _read_corpus_revisions(conn)
                if revision != expected_revision:
                    raise VectorSnapshotChanged("embedding_revision_changed")
                cache_hit = snapshot_cache_usable(
                    cached,
                    expected_revision=revision,
                    selection_time=selection_time,
                    target_precision=target_precision,
                    storage_mode=storage_mode,
                )
                publish_key = hit_key if cache_hit else target_key
                if corpus is not None and corpus.vector_bytes > budget:
                    corpus = corpus.clone_for_update()
                    _trim_corpus_to_budget(corpus, budget)

                def get_reusable() -> dict[str, ReusableRow] | None:
                    nonlocal reusable, reusable_built
                    if reusable_built:
                        return reusable
                    reusable_built = True
                    combined_snapshots = (
                        {**evicted_snapshots, **search_cache_snapshot}
                        if evicted_snapshots
                        else search_cache_snapshot
                    )
                    collected = _collect_reusable_rows(
                        combined_snapshots,
                        revision=None,
                        provider_id=provider_id,
                        dimension=dimension,
                        max_text_chars=max_text_chars,
                        exclude_key=publish_key if cache_hit else None,
                        target_dtype=target_dtype,
                    )
                    if corpus is not None and corpus.vector_blocks:
                        corpus_reusable = _collect_corpus_reusable_rows(
                            corpus,
                            dimension,
                            target_dtype=target_dtype,
                        )
                        if collected:
                            corpus_reusable.update(collected)
                        collected = corpus_reusable
                    reusable = collected
                    return reusable

                for cached_key, value in list(search_cache_snapshot.items()):
                    if (
                        value.revision != revision
                        or value.valid_until <= selection_time
                        or getattr(value, "precision", target_precision) != target_precision
                    ):
                        evicted_snapshots[cached_key] = value
                        del search_cache_snapshot[cached_key]
                snapshot = cached if cache_hit else None
                publish = None
                reread_rows = 0
                reused_rows = 0

                if cache_hit and cached is not None:
                    if cached.owned_bytes > budget:
                        trimmed_blocks, _trimmed_owned, evicted = _retain_blocks(
                            cached.blocks,
                            budget,
                            use_owned_bytes=True,
                        )
                        if evicted:
                            trimmed_complete = (
                                len(trimmed_blocks) == len(cached.blocks) and cached.complete
                            )
                            all_candidates = (
                                cached.candidate_ids
                                if cached.candidate_ids is not None
                                else cached.retained_ids
                            )
                            trimmed_logical_bytes = sum(b.byte_size for b in trimmed_blocks)
                            snapshot = VectorSnapshot(
                                cached.revision,
                                cached.valid_until,
                                tuple(trimmed_blocks),
                                cached.counts,
                                trimmed_logical_bytes,
                                complete=trimmed_complete,
                                candidate_ids=None if trimmed_complete else all_candidates,
                                precision=getattr(cached, "precision", target_precision),
                                storage_mode=getattr(cached, "storage_mode", "") or storage_mode,
                            )
                            publish = snapshot
                    counts.update(dict(snapshot.counts))
                    valid_until = snapshot.valid_until
                    from .sq8_quantizer import set_sq8_search_total_vectors

                    cached_total_vectors = (
                        len(snapshot.candidate_ids)
                        if snapshot.candidate_ids is not None
                        else sum(len(b.refs) for b in snapshot.blocks)
                    )
                    set_sq8_search_total_vectors(cached_total_vectors)
                    if not score_blocks_global_sq8(snapshot.blocks):
                        for block in snapshot.blocks:
                            accept(block)
                    if not snapshot.complete:
                        missing = tuple(sorted(
                            (snapshot.candidate_ids or frozenset()) - snapshot.retained_ids
                        ))
                        if missing:
                            scratch = {name: 0 for name in counts}
                            _blocks, _until, _truncated, admitted, _retained = _build_blocks(
                                store, conn, provider_id, dimension, batch_size, max_text_chars,
                                eligible, selection_time, scratch, check_cancelled, accept, budget,
                                _candidate_where(store, include_pending), missing,
                                reusable_rows=get_reusable(),
                                expected_revision=expected_revision,
                                target_dtype=target_dtype,
                            )
                            reread_rows = len(admitted)
                            reused_rows = scratch.pop("embedding_reused_rows", 0)
                else:
                    warm_res = (
                        _search_via_warm_corpus(
                            store,
                            conn,
                            corpus,
                            provider_id=provider_id,
                            dimension=dimension,
                            batch_size=batch_size,
                            max_text_chars=max_text_chars,
                            include_pending=include_pending,
                            authorization_key=authorization_key,
                            revision=revision,
                            corpus_rev=corpus_rev,
                            acl_rev=acl_rev,
                            min_seq=min_seq,
                            max_seq=max_seq,
                            chg_count=chg_count,
                            eligible=eligible,
                            selection_time=selection_time,
                            budget=budget,
                            check_cancelled=check_cancelled,
                            accept=accept,
                            get_reusable=get_reusable,
                            counts=counts,
                            score_blocks_fn=score_blocks_global_sq8,
                        )
                        if corpus is not None
                        else None
                    )
                    if warm_res is not None:
                        corpus_to_publish, publish, corpus_delta_rows, reused_rows, valid_until = warm_res
                        corpus_hit = True
                    else:
                        corpus_full_scan = True
                        corpus_delta_rows = 0
                        selected.clear()
                        corpus_to_publish, publish, reused_rows, valid_until = _build_corpus_cold_snapshot(
                            store,
                            conn,
                            corpus,
                            corpus_key=corpus_key,
                            target_precision=target_precision,
                            provider_id=provider_id,
                            dimension=dimension,
                            batch_size=batch_size,
                            max_text_chars=max_text_chars,
                            include_pending=include_pending,
                            authorization_key=authorization_key,
                            expected_revision=expected_revision,
                            revision=revision,
                            corpus_rev=corpus_rev,
                            acl_rev=acl_rev,
                            max_seq=max_seq,
                            eligible=eligible,
                            selection_time=selection_time,
                            budget=budget,
                            check_cancelled=check_cancelled,
                            accept=accept,
                            reusable_rows=get_reusable(),
                            counts=counts,
                            score_blocks_fn=score_blocks_global_sq8,
                        )

                csls_applied = False
                csls_corpus_size = 0
                csls_median = 0.0
                csls_raw_cos: dict[str, float] = {}
                csls_target = publish if publish is not None else (snapshot if cache_hit else None)
                csls_blocks = csls_target.blocks if (csls_target is not None and getattr(csls_target, "complete", False)) else ()
                if csls_enabled and block_scores is _DEFAULT_BLOCK_SCORES and not is_sq8_active_for_blocks(csls_blocks):
                    csls_index = ensure_csls_index(
                        store,
                        scope_key=publish_key,
                        vector_revision=str(revision),
                        cache_epoch=cache_epoch,
                        blocks=csls_blocks,
                    ) if csls_blocks else None
                    if csls_index is not None and csls_index.ready and csls_blocks:
                        selected[:], csls_raw_cos, _ = csls_index.select_top_k_across_blocks(
                            csls_blocks,
                            query,
                            top_k=top_k,
                            threshold=threshold,
                            excluded_types=excluded_types,
                            ref_filter=ref_filter,
                        )
                        csls_applied = True
                        csls_corpus_size = csls_index.corpus_size
                        csls_median = csls_index.median_density

                results, scores, materialized_count = _materialize_selected_rows(conn)
            finally:
                if reusable is not None:
                    reusable.clear()
                evicted_snapshots.clear()
                conn.rollback()
        check_cancelled()
        if store._memory_revision_sync() != expected_revision or time.time() >= valid_until:
            raise VectorSnapshotChanged("embedding_revision_or_clock_changed")

        target = publish if publish is not None else (snapshot if cache_hit else None)
        with store._vector_search_lock:
            check_cancelled()
            if int(getattr(store, "_vector_cache_epoch", 0)) == cache_epoch:
                search_cache, corpus_cache = _ensure_store_vector_caches(store)
                for cached_key, value in list(search_cache.items()):
                    if (
                        value.revision != revision
                        or value.valid_until <= selection_time
                        or getattr(value, "precision", target_precision) != target_precision
                    ):
                        search_cache.pop(cached_key, None)
                if corpus_to_publish is not None:
                    _publish_corpus(corpus_cache, corpus_to_publish, budget)
                if target is not None:
                    # Pop ``publish_key`` before summing so shrinking or LRU promotion does not
                    # double-count the previous snapshot and evict unrelated entries.
                    # Bill eviction by owned_bytes so zero-copy corpus views coexist cleanly.
                    search_cache.pop(publish_key, None)
                    while search_cache and (
                        len(search_cache) >= _SNAPSHOT_CACHE_ENTRIES
                        or sum(s.owned_bytes for s in search_cache.values()) + target.owned_bytes > budget
                    ):
                        search_cache.pop(next(iter(search_cache)))
                    search_cache[publish_key] = target
                _record_cache_sync_signature(store)
        scanned_out = 0 if (cache_hit or (corpus_hit and corpus_delta_rows == 0)) else counts["embedding_scanned_rows"]
        snapshot_rows_out = len(corpus_to_publish.entries) if corpus_to_publish is not None and corpus_hit else counts["embedding_scanned_rows"]
        if corpus_hit and corpus_delta_rows > 0:
            scanned_out = corpus_delta_rows
        probe_blocks = target.blocks if target is not None else ()
        if target is not None and target.candidate_ids is not None:
            authorized_vector_rows = len(target.candidate_ids)
        elif probe_blocks:
            authorized_vector_rows = sum(len(b.refs) for b in probe_blocks)
        else:
            authorized_vector_rows = int(counts.get("embedding_candidates") or 0)
        evt_pool = ensure_evt_probe_pool(
            store,
            scope_key=base_key,
            vector_revision=str(revision),
            cache_epoch=cache_epoch,
            blocks=probe_blocks,
            total_rows=authorized_vector_rows,
        )
        counts.update({
            "embedding_reason": "applied",
            "embedding_hits": len(results),
            "embedding_search": "authorized_exact",
            "embedding_cache_hit": cache_hit,
            "embedding_corpus_hit": corpus_hit,
            "embedding_corpus_delta_rows": corpus_delta_rows,
            "embedding_corpus_full_scan": corpus_full_scan,
            "embedding_cache_retained": target is not None,
            "embedding_snapshot_partial": bool(target is not None and not target.complete),
            "embedding_reread_rows": reread_rows,
            "embedding_reused_rows": reused_rows,
            "embedding_snapshot_budget_bytes": budget,
            "embedding_snapshot_owned_bytes": target.owned_bytes if target is not None else 0,
            "embedding_vector_precision": target_precision,
            "embedding_rows_materialized": materialized_count,
            "embedding_batch_size": batch_size,
            "embedding_snapshot_rows": snapshot_rows_out,
            "embedding_scanned_rows": scanned_out,
            "embedding_backend": "numpy_exact" if _numpy() is not None else "python_exact",
            "embedding_search_ms": round((time.perf_counter() - started) * 1000, 3),
            "embedding_revision": expected_revision,
            "embedding_threshold": threshold,
            "evt_probe_corpus_size": authorized_vector_rows,
            "evt_probe_count": len(evt_pool.memory_ids) if evt_pool is not None else 0,
            "evt_probe_bytes": evt_pool.byte_size if evt_pool is not None else 0,
            "csls_applied": csls_applied,
            "csls_corpus_size": csls_corpus_size,
            "csls_median_density": csls_median,
            **({"csls_raw_vector_scores": csls_raw_cos} if csls_applied else {}),
        })
        return results, scores, counts

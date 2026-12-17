"""Embedding blob packing/unpacking, vector precision transcoding, corpus prewarming, and embedding search/backfill scans."""
from __future__ import annotations
import asyncio
import math
import struct
import threading
import time
from copy import deepcopy
from typing import Any, Callable
from ..astrbot_compat import logger
from ..models import MemoryRecord, clean_text, json_loads, memory_embedding_text_hash, utc_now
from .common import _memory_time_sql
DEFAULT_VECTOR_PRECISION = "float32"

SUPPORTED_VECTOR_PRECISIONS = ("float32", "float16")

_VECTOR_PRECISION_SPEC: dict[str, tuple[str, int]] = {
    "float16": ("e", 2),
    "float32": ("f", 4),
    "float64": ("d", 8),
}

_EMBEDDING_VECTOR_FMT = "<f"

def normalize_vector_precision(value: Any, *, allow_float64: bool = False) -> str:
    """Normalize configured vector storage precision into ``float32`` or ``float16``."""
    raw = str(value or "").strip().lower()
    if raw in {"float16", "f16", "fp16", "half", "16"}:
        return "float16"
    if raw in {"float32", "f32", "fp32", "single", "32"}:
        return "float32"
    if allow_float64 and raw in {"float64", "f64", "fp64", "double", "64"}:
        return "float64"
    return DEFAULT_VECTOR_PRECISION


def vector_precision_element_bytes(precision: Any) -> int:
    normalized = normalize_vector_precision(precision, allow_float64=True)
    return _VECTOR_PRECISION_SPEC[normalized][1]


def detect_embedding_blob_precision(byte_length: int, dimension: int) -> str:
    """Infer BLOB precision from ``byte_length`` and ``dimension``."""
    if dimension <= 0 or byte_length <= 0:
        return ""
    if byte_length == dimension * 4:
        return "float32"
    if byte_length == dimension * 2:
        return "float16"
    if byte_length == dimension * 8:
        return "float64"
    return ""


def _pack_embedding_vector(values: list[float], *, precision: str = DEFAULT_VECTOR_PRECISION) -> bytes:
    """把向量按指定精度（float32 / float16 / float64）序列化为二进制 bytes。"""
    floats = [
        float(item)
        for item in values
        if isinstance(item, (int, float)) and not isinstance(item, bool)
    ]
    if not floats:
        return b""
    norm_precision = normalize_vector_precision(precision, allow_float64=True)
    fmt_char, _ = _VECTOR_PRECISION_SPEC[norm_precision]
    if norm_precision == "float16":
        # Cosine similarity is scale-invariant: rescale finite non-zero vectors whose
        # dynamic range would overflow float16 (>60000) or underflow into low-precision
        # float16 subnormals (<1e-2) so float16 conversion preserves recall fidelity.
        if all(math.isfinite(v) for v in floats):
            max_abs = max((abs(v) for v in floats), default=0.0)
            if max_abs > 60000.0 or (0.0 < max_abs < 1e-2):
                floats = [v / max_abs for v in floats]
        try:
            return struct.pack(f"<{len(floats)}e", *floats)
        except OverflowError:
            clamped = [max(-65504.0, min(65504.0, v)) if math.isfinite(v) else v for v in floats]
            return struct.pack(f"<{len(clamped)}e", *clamped)
    if norm_precision == "float32":
        # Scale-invariant guard when packing extreme-magnitude float64 vectors into
        # float32 (>1e35 would raise OverflowError; <1e-35 underflows to 0.0).
        if all(math.isfinite(v) for v in floats):
            max_abs = max((abs(v) for v in floats), default=0.0)
            if max_abs > 1e35 or (0.0 < max_abs < 1e-35):
                floats = [v / max_abs for v in floats]
        try:
            return struct.pack(f"<{len(floats)}f", *floats)
        except OverflowError:
            clamped = [max(-3.4e38, min(3.4e38, v)) if math.isfinite(v) else v for v in floats]
            return struct.pack(f"<{len(clamped)}f", *clamped)
    return struct.pack(f"<{len(floats)}{fmt_char}", *floats)


def _parse_embedding_json_text(text: str) -> list[float]:
    payload = json_loads(text, None)
    if not isinstance(payload, list):
        return []
    vector: list[float] = []
    for item in payload:
        if isinstance(item, bool):
            return []
        try:
            vector.append(float(item))
        except Exception:
            return []
    return vector


def _unpack_embedding_vector(raw: Any, *, dimension: int = 0) -> list[float]:
    """自动识别 float64 / float32 / float16 二进制或历史 JSON 文本并反序列化为 float 列表。"""
    if dimension < 0:
        return []
    if isinstance(raw, (bytes, bytearray, memoryview)):
        payload = bytes(raw)
        if not payload:
            return []
        if dimension > 0:
            detected = detect_embedding_blob_precision(len(payload), dimension)
            if detected:
                fmt_char, _ = _VECTOR_PRECISION_SPEC[detected]
                return list(struct.unpack(f"<{dimension}{fmt_char}", payload))
            if payload.lstrip().startswith(b"["):
                try:
                    return _parse_embedding_json_text(payload.decode("utf-8"))
                except UnicodeDecodeError:
                    return []
            return []
        # Legacy dimension-less caller fallback: try JSON array bytes, then float32, else float16.
        if payload.lstrip().startswith(b"["):
            try:
                parsed = _parse_embedding_json_text(payload.decode("utf-8"))
                if parsed:
                    return parsed
            except UnicodeDecodeError:
                pass
        if len(payload) % 4 == 0:
            count = len(payload) // 4
            return list(struct.unpack(f"<{count}f", payload))
        if len(payload) % 2 == 0:
            count = len(payload) // 2
            return list(struct.unpack(f"<{count}e", payload))
        return []
    if isinstance(raw, str) and raw:
        return _parse_embedding_json_text(raw)
    return []


def _normalize_embedding_vector_values(values: list[float]) -> list[float]:
    """对向量做 L2 归一化，供候选缓存一次性归一化，避免每次召回重复计算。"""
    if not values or not all(math.isfinite(value) for value in values):
        return []
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm <= 0:
        return []
    return [value / norm for value in values]


class StoreVectorsMixin:
    """Embedding blob packing/unpacking, vector precision transcoding, corpus prewarming, and embedding search/backfill scans."""

    async def upsert_memory_embedding(
        self,
        *,
        memory_id: str,
        provider_id: str,
        text_hash: str,
        vector: list[float],
    ) -> None:
        await self._run_recoverable_database_operation(
            self._upsert_memory_embedding_sync,
            memory_id,
            provider_id,
            text_hash,
            vector,
        )

    def _upsert_memory_embedding_sync(
        self,
        memory_id: str,
        provider_id: str,
        text_hash: str,
        vector: list[float],
    ) -> None:
        memory_id = clean_text(memory_id, 120)
        provider_id = clean_text(provider_id, 160)
        text_hash = clean_text(text_hash, 80)
        values: list[float] = []
        for item in vector or ():
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                return
            fv = float(item)
            if not math.isfinite(fv):
                return
            values.append(fv)
        if not memory_id or not provider_id or not text_hash or not values:
            return
        norm_sq = math.fsum(v * v for v in values)
        if not math.isfinite(norm_sq) or norm_sq <= 1e-12:
            return
        now = utc_now()
        precision = normalize_vector_precision(getattr(self, "vector_storage_precision", DEFAULT_VECTOR_PRECISION))
        packed = _pack_embedding_vector(values, precision=precision)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO memory_embeddings(
                    memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                )
                SELECT ?,?,?,?,?,?,?
                WHERE EXISTS(SELECT 1 FROM memories WHERE id=?)
                ON CONFLICT(memory_id, provider_id) DO UPDATE SET
                    text_hash=excluded.text_hash,
                    dimension=excluded.dimension,
                    vector=excluded.vector,
                    updated_at=excluded.updated_at
                """,
                (
                    memory_id,
                    provider_id,
                    text_hash,
                    len(values),
                    packed,
                    now,
                    now,
                    memory_id,
                ),
            )
            self._conn.commit()

    async def search_memory_embeddings(self, **kwargs: Any) -> Any:
        from ..vector_search import search_embeddings_sync

        cancelled = threading.Event()
        try:
            return await self._run_recoverable_database_operation(
                lambda: search_embeddings_sync(self, **kwargs, cancelled=cancelled),
            )
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def _spawn_vector_warmup_task(
        self,
        warmup_key: tuple,
        coro_factory: Callable[[threading.Event], Any],
    ) -> bool:
        """Register and start one single-flight vector warmup task if not closing."""
        if self._closing or self._closed:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        cancel_event = threading.Event()

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            with self._vector_warmup_lock:
                current = self._vector_warmup_tasks.get(warmup_key)
                if current is not None and current[0] is done_task:
                    self._vector_warmup_tasks.pop(warmup_key, None)

        with self._vector_warmup_lock:
            if self._closing or self._closed:
                return False
            existing = self._vector_warmup_tasks.get(warmup_key)
            if existing is not None and not existing[0].done():
                return False
            task = loop.create_task(coro_factory(cancel_event))
            self._vector_warmup_tasks[warmup_key] = (task, cancel_event)
            task.add_done_callback(_cleanup)
        return True

    def schedule_vector_snapshot_warmup(
        self,
        *,
        warmup_key: tuple,
        provider_id: str,
        query: list[float],
        expected_revision: str,
        authorization_key: tuple,
        eligible: Callable[[MemoryRecord], bool],
        include_pending: bool,
        top_k: int,
        threshold: float,
        batch_size: int,
        max_text_chars: int,
        selection_time: float,
    ) -> bool:
        """Schedule a detached single-flight vector snapshot build after a cold-miss cancel."""
        if self._closing or self._closed or not query:
            return False

        cache_key = (
            provider_id,
            len(query),
            bool(include_pending),
            max_text_chars,
            authorization_key,
        )
        if self._vector_search_lock.acquire(blocking=False):
            try:
                cached = self._vector_search_cache.get(cache_key)
                if (
                    cached is not None
                    and cached.revision == expected_revision
                    and cached.valid_until > selection_time
                    and getattr(cached, "precision", self.vector_storage_precision)
                    == self.vector_storage_precision
                ):
                    return False
            finally:
                self._vector_search_lock.release()

        query_copy = list(query)
        safe_top_k = max(1, int(top_k or 1))

        async def _run_warmup(cancel_event: threading.Event) -> None:
            from ..vector_search import search_embeddings_sync

            try:
                await self._run_recoverable_database_operation(
                    lambda: search_embeddings_sync(
                        self,
                        provider_id=provider_id,
                        query=query_copy,
                        expected_revision=expected_revision,
                        authorization_key=authorization_key,
                        eligible=eligible,
                        include_pending=include_pending,
                        top_k=safe_top_k,
                        threshold=threshold,
                        batch_size=batch_size,
                        max_text_chars=max_text_chars,
                        selection_time=selection_time,
                        cancelled=cancel_event,
                    )
                )
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            except Exception as exc:
                logger.debug(
                    "[MemoryStore] vector snapshot warmup failed: %s",
                    exc,
                )

        return self._spawn_vector_warmup_task(warmup_key, _run_warmup)

    async def prewarm_vector_corpus(
        self,
        *,
        provider_id: str = "",
        dimension: int = 0,
        include_pending: bool = False,
        batch_size: int = 1200,
        max_text_chars: int = 1200,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Warm ``_record_light_cache`` and the shared ``VectorCorpus`` off-loop."""
        cancel_event = cancelled if cancelled is not None else threading.Event()
        try:
            return await self._run_recoverable_database_operation(
                self._prewarm_vector_corpus_sync,
                provider_id,
                dimension,
                include_pending,
                batch_size,
                max_text_chars,
                cancel_event,
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise

    def _prewarm_vector_corpus_sync(
        self,
        provider_id: str,
        dimension: int,
        include_pending: bool,
        batch_size: int,
        max_text_chars: int,
        cancelled: threading.Event,
    ) -> dict[str, Any]:
        from ..vector_search import prewarm_vector_corpus_sync

        return prewarm_vector_corpus_sync(
            self,
            provider_id=clean_text(provider_id, 160),
            dimension=max(0, int(dimension or 0)),
            include_pending=bool(include_pending),
            batch_size=max(1, int(batch_size or 1200)),
            max_text_chars=max(200, int(max_text_chars or 1200)),
            cancelled=cancelled,
        )

    def schedule_startup_vector_corpus_warmup(
        self,
        *,
        provider_id: str = "",
        dimension: int = 0,
        include_pending: bool = False,
        batch_size: int = 1200,
        max_text_chars: int = 1200,
        settle_seconds: float = 0.5,
    ) -> bool:
        """Schedule a non-blocking, cancellable background prewarm for the shared corpus."""
        norm_provider = clean_text(provider_id, 160)
        norm_max_chars = max(200, int(max_text_chars or 1200))
        norm_batch = max(1, int(batch_size or 1200))
        norm_dim = max(0, int(dimension or 0))
        delay = max(0.0, float(settle_seconds or 0.0))
        warmup_key = ("__startup_corpus__", norm_provider, bool(include_pending), norm_max_chars)

        async def _run_corpus_warmup(cancel_event: threading.Event) -> None:
            try:
                if delay > 0.0:
                    await asyncio.sleep(delay)
                if cancel_event.is_set() or self._closing or self._closed:
                    return
                await self.prewarm_vector_corpus(
                    provider_id=norm_provider,
                    dimension=norm_dim,
                    include_pending=bool(include_pending),
                    batch_size=norm_batch,
                    max_text_chars=norm_max_chars,
                    cancelled=cancel_event,
                )
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            except Exception as exc:
                logger.debug(
                    "[MemoryStore] startup vector corpus warmup skipped/failed: %s",
                    exc,
                )

        return self._spawn_vector_warmup_task(warmup_key, _run_corpus_warmup)

    async def list_embedding_candidate_rows(
        self,
        *,
        provider_id: str,
        limit: int = 3000,
        include_pending: bool = False,
    ) -> list[tuple[MemoryRecord, list[float], str]]:
        return await self._run_recoverable_database_operation(
            self._list_embedding_candidate_rows_sync,
            provider_id,
            limit,
            include_pending,
        )

    def _list_embedding_candidate_rows_sync(
        self,
        provider_id: str,
        limit: int,
        include_pending: bool,
    ) -> list[tuple[MemoryRecord, list[float], str]]:
        provider_id = clean_text(provider_id, 160)
        if not provider_id:
            return []
        safe_limit = max(1, int(limit or 1))
        with self._lock:
            revision = self._memory_revision_sync()
            if revision != self._embedding_candidate_cache_revision:
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = revision
            cache_key = (provider_id, bool(include_pending), safe_limit)
            cached = self._embedding_candidate_cache.get(cache_key)
            if cached is not None:
                return deepcopy(cached)
        where = f"m.lifecycle != 'archived' AND {self._recallable_memory_sql('m')} AND e.provider_id=?"
        params: list[Any] = [provider_id]
        if not include_pending:
            where += " AND m.review_status != 'pending'"
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    m.*,
                    e.vector AS embedding_vector,
                    e.dimension AS embedding_dimension,
                    e.text_hash AS embedding_text_hash
                FROM memory_embeddings e
                JOIN memories m ON m.id=e.memory_id
                WHERE {where}
                ORDER BY m.importance DESC, {_memory_time_sql('m')} DESC
                LIMIT ?
                """,
                params + [safe_limit],
            ).fetchall()
        result: list[tuple[MemoryRecord, list[float], str]] = []
        for row in rows:
            vector = _normalize_embedding_vector_values(
                _unpack_embedding_vector(
                    row["embedding_vector"],
                    dimension=int(row["embedding_dimension"] or 0),
                )
            )
            if not vector:
                continue
            result.append((MemoryRecord.from_row(row), vector, clean_text(row["embedding_text_hash"], 80)))
        with self._lock:
            self._embedding_candidate_cache[cache_key] = result
            while len(self._embedding_candidate_cache) > self.EMBEDDING_CANDIDATE_CACHE_MAX:
                self._embedding_candidate_cache.pop(next(iter(self._embedding_candidate_cache)), None)
        return deepcopy(result)

    async def list_memories_missing_embeddings(
        self,
        *,
        provider_id: str,
        limit: int = 80,
        include_pending: bool = False,
        embedding_max_text_chars: int = 1200,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_memories_missing_embeddings_sync,
            provider_id,
            limit,
            include_pending,
            embedding_max_text_chars,
        )

    async def scan_memories_missing_embeddings(
        self,
        *,
        provider_id: str,
        limit: int = 80,
        include_pending: bool = False,
        embedding_max_text_chars: int = 1200,
        offset: int = 0,
    ) -> tuple[list[MemoryRecord], int, bool]:
        """Scan one bounded window and return (stale records, next offset, exhausted)."""

        return await self._run_recoverable_database_operation(
            self._scan_memories_missing_embeddings_sync,
            provider_id,
            limit,
            include_pending,
            embedding_max_text_chars,
            offset,
        )

    def _list_memories_missing_embeddings_sync(
        self,
        provider_id: str,
        limit: int,
        include_pending: bool,
        embedding_max_text_chars: int,
    ) -> list[MemoryRecord]:
        result, _next_offset, _exhausted = self._scan_memories_missing_embeddings_sync(
            provider_id,
            limit,
            include_pending,
            embedding_max_text_chars,
            0,
        )
        return result

    def _scan_memories_missing_embeddings_sync(
        self,
        provider_id: str,
        limit: int,
        include_pending: bool,
        embedding_max_text_chars: int,
        offset: int,
    ) -> tuple[list[MemoryRecord], int, bool]:
        provider_id = clean_text(provider_id, 160)
        if not provider_id:
            return [], 0, True
        where = f"m.lifecycle != 'archived' AND {self._recallable_memory_sql('m')}"
        params: list[Any] = [provider_id]
        if not include_pending:
            where += " AND m.review_status != 'pending'"
        safe_limit = max(1, int(limit or 1))
        # Hash validation is intentionally done in Python because SQLite cannot
        # evaluate the canonical embedding document. Keep the scan bounded; the
        # existing importance/time ordering brings recently changed memories into
        # the next backfill pass first.
        scan_limit = max(safe_limit, min(2000, safe_limit * 8))
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                    ,e.text_hash AS embedding_text_hash
                FROM memories m
                LEFT JOIN memory_embeddings e
                  ON e.memory_id=m.id AND e.provider_id=?
                WHERE {where}
                  ORDER BY m.importance DESC, {_memory_time_sql('m')} DESC
                  LIMIT ?
                  OFFSET ?
                """,
                params + [scan_limit, max(0, int(offset or 0))],
            ).fetchall()
        result: list[MemoryRecord] = []
        processed = 0
        for processed, row in enumerate(rows, start=1):
            record = MemoryRecord.from_row(row)
            stored_hash = clean_text(row["embedding_text_hash"], 80)
            expected_hash = memory_embedding_text_hash(
                record,
                max_chars=embedding_max_text_chars,
            )
            if not stored_hash or stored_hash != expected_hash:
                result.append(record)
                if len(result) >= safe_limit:
                    break
        next_offset = max(0, int(offset or 0)) + processed
        exhausted = processed >= len(rows) and len(rows) < scan_limit
        return result, next_offset, exhausted

    async def transcode_memory_embeddings(
        self,
        *,
        target_precision: str = "",
        batch_size: int = 400,
        max_rows: int | None = None,
        purge_archived_orphans: bool = True,
    ) -> dict[str, Any]:
        """Smoothly transcode legacy float64/JSON embeddings to the configured precision.

        ``max_rows=None`` or ``max_rows < 0`` processes all mismatched rows;
        ``max_rows == 0`` skips transcoding (while still honoring ``purge_archived_orphans``);
        ``max_rows > 0`` caps the number of transcoded rows.
        """
        return await self._run_sync(
            self._transcode_memory_embeddings_sync,
            target_precision,
            batch_size,
            max_rows,
            purge_archived_orphans,
        )

    def _transcode_memory_embeddings_sync(
        self,
        target_precision: str = "",
        batch_size: int = 400,
        max_rows: int | None = None,
        purge_archived_orphans: bool = True,
    ) -> dict[str, Any]:
        precision = normalize_vector_precision(
            target_precision or getattr(self, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
        )
        target_elem_bytes = vector_precision_element_bytes(precision)
        safe_batch = max(16, min(2000, int(batch_size or 400)))
        if max_rows is None:
            unlimited = True
            limit_rows = 0
        else:
            parsed_limit = int(max_rows)
            unlimited = parsed_limit < 0
            limit_rows = max(0, parsed_limit)
        purged_orphans = 0
        if purge_archived_orphans:
            with self._lock, self._transaction_sync():
                cur = self._conn.execute(
                    """
                    DELETE FROM memory_embeddings
                    WHERE memory_id NOT IN (
                        SELECT id FROM memories WHERE lifecycle != 'archived'
                    )
                    """
                )
                purged_orphans = max(0, int(cur.rowcount or 0))
        transcoded = 0
        bytes_before = 0
        bytes_after = 0
        skipped_invalid = 0
        last_rowid = 0
        while unlimited or transcoded < limit_rows:
            take = safe_batch if unlimited else min(safe_batch, limit_rows - transcoded)
            if take <= 0:
                break
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rid, memory_id, provider_id, dimension, vector
                    FROM memory_embeddings
                    WHERE rowid > ?
                      AND dimension > 0
                      AND (
                          typeof(vector) != 'blob'
                          OR length(vector) != dimension * ?
                      )
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rowid, target_elem_bytes, take),
                ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["_rid"])
            updates: list[tuple[bytes, int, str, str]] = []
            for row in rows:
                dim = int(row["dimension"] or 0)
                raw = row["vector"]
                raw_len = len(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else len(str(raw or "").encode("utf-8"))
                values = _unpack_embedding_vector(raw, dimension=dim)
                if not values or len(values) != dim:
                    skipped_invalid += 1
                    continue
                packed = _pack_embedding_vector(values, precision=precision)
                if not packed:
                    skipped_invalid += 1
                    continue
                bytes_before += raw_len
                bytes_after += len(packed)
                updates.append((packed, dim, str(row["memory_id"]), str(row["provider_id"])))
            if updates:
                with self._lock, self._transaction_sync():
                    self._conn.executemany(
                        "UPDATE memory_embeddings SET vector=?, dimension=? WHERE memory_id=? AND provider_id=?",
                        updates,
                    )
                transcoded += len(updates)
            if len(rows) < take:
                break
            time.sleep(0)
        return {
            "target_precision": precision,
            "transcoded": transcoded,
            "purged_orphans": purged_orphans,
            "skipped_invalid": skipped_invalid,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "bytes_saved": max(0, bytes_before - bytes_after),
        }

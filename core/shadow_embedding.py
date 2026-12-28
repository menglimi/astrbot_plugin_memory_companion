"""Clean-room generational shadow embedding rebuild engine and model fingerprinting.

This module provides two complementary safeguards for vector recall indexes:

1. **Structured Embedding Fingerprint**: Persists ``provider_id``, ``model_name``,
   ``dim`` and a canonical ``normalized_key`` in ``schema_metadata`` so switching
   between two models with the exact same vector dimension (e.g. two 4096D
   models) immediately raises ``model_fingerprint_mismatch`` instead of silently
   blending incompatible embedding spaces into ``memory_embeddings``.

2. **Shadow Generational Index Rebuild**: Builds a brand-new embedding
   generation inside ``memory_vectors_shadow`` using rate-limited batches and
   durable SQLite checkpoints (``shadow_rebuild_state``), while live recall and
   live writes continue uninterrupted against active ``memory_embeddings``.
   Concurrent inserts, edits and deletions on ``memories`` are captured by
   conditional SQLite triggers into ``shadow_rebuild_dirty`` and replayed prior
   to cutover. Atomic replacement of ``memory_embeddings`` only runs inside a
   single SQLite transaction when ``failure_rate <= 0.02``; otherwise the rebuild
   aborts cleanly and preserves active vectors and fingerprints untouched.
"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
import json
import logging
import sqlite3
from typing import Any

from .models import MemoryRecord, SessionContext, clean_text, utc_now

logger = logging.getLogger(__name__)

ACTIVE_FINGERPRINT_METADATA_KEY = "active_embedding_fingerprint"
MAX_CUTOVER_FAILURE_RATE = 0.02

DEFAULT_BATCH_SIZE = 16
MIN_BATCH_SIZE = 1
MAX_BATCH_SIZE = 200

DEFAULT_BATCH_DELAY_MS = 250
MIN_BATCH_DELAY_MS = 0
MAX_BATCH_DELAY_MS = 30000

MAX_REPLAY_PASSES = 6
ACTIVE_BUILD_STATUSES = frozenset({"running", "paused", "replaying"})
ALLOWED_CONTROL_ACTIONS = frozenset({"status", "start", "pause", "resume", "cancel"})


@dataclass(frozen=True)
class EmbeddingFingerprint:
    """Canonical identity of an embedding vector space."""

    provider_id: str
    model_name: str
    dim: int
    normalized_key: str
    revision: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model_name": self.model_name,
            "dim": int(self.dim),
            "normalized_key": self.normalized_key,
            "revision": self.revision,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, raw: Any) -> EmbeddingFingerprint | None:
        if not isinstance(raw, dict):
            return None
        provider_id = clean_text(raw.get("provider_id"), 160)
        model_name = clean_text(raw.get("model_name"), 160)
        try:
            dim = max(0, int(raw.get("dim") or 0))
        except (TypeError, ValueError):
            dim = 0
        if not provider_id and not model_name and dim <= 0:
            return None
        return build_embedding_fingerprint(provider_id, model_name, dim, raw.get("revision", ""))

    @classmethod
    def from_json(cls, raw: str | None) -> EmbeddingFingerprint | None:
        text = clean_text(raw, 2000)
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return None
        return cls.from_dict(parsed)


def build_embedding_fingerprint(
    provider_id: str,
    model_name: str = "",
    dim: int = 0,
    revision: str = "",
) -> EmbeddingFingerprint:
    """Build a normalized ``EmbeddingFingerprint`` from provider metadata."""
    pid = clean_text(provider_id, 160)
    model = clean_text(model_name, 160)
    try:
        dim_int = max(0, int(dim or 0))
    except (TypeError, ValueError):
        dim_int = 0
    revision = clean_text(revision, 120)
    normalized_key = f"{pid.lower()}::{model.lower()}::{dim_int}" + (f"::{revision}" if revision else "")
    return EmbeddingFingerprint(
        provider_id=pid,
        model_name=model,
        dim=dim_int,
        normalized_key=normalized_key,
        revision=revision,
    )


def _extract_mapping_or_attr_str(obj: Any, keys: tuple[str, ...]) -> str:
    if obj is None:
        return ""
    if isinstance(obj, dict):
        for key in keys:
            val = clean_text(obj.get(key), 160)
            if val:
                return val
        nested = obj.get("model_config")
        if isinstance(nested, dict):
            for key in keys:
                val = clean_text(nested.get(key), 160)
                if val:
                    return val
        return ""
    for key in keys:
        val = clean_text(getattr(obj, key, ""), 160)
        if val:
            return val
    return ""


def _extract_mapping_or_attr_int(obj: Any, keys: tuple[str, ...]) -> int:
    if obj is None:
        return 0
    sources: list[Any] = [obj]
    if isinstance(obj, dict) and isinstance(obj.get("model_config"), dict):
        sources.append(obj["model_config"])
    for src in sources:
        for key in keys:
            raw = src.get(key) if isinstance(src, dict) else getattr(src, key, None)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = int(raw)
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
    return 0


def extract_provider_model_name(provider: Any, *, fallback: str = "") -> str:
    """Best-effort extraction of the configured embedding model name."""
    if provider is None:
        return clean_text(fallback, 160)
    for method_name in ("get_model", "get_model_name"):
        getter = getattr(provider, method_name, None)
        if callable(getter):
            try:
                val = clean_text(getter(), 160)
                if val:
                    return val
            except Exception:
                pass
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
        except Exception:
            meta = None
        val = _extract_mapping_or_attr_str(meta, ("model", "model_name", "embedding_model"))
        if val:
            return val
    provider_config = getattr(provider, "provider_config", None)
    val = _extract_mapping_or_attr_str(
        provider_config,
        ("model", "model_name", "embedding_model", "embedding_model_name"),
    )
    if val:
        return val
    val = _extract_mapping_or_attr_str(
        provider,
        ("model_name", "model", "embedding_model"),
    )
    if val:
        return val
    return clean_text(fallback, 160)


def extract_provider_dimension(provider: Any) -> int:
    """Best-effort extraction of an embedding provider's declared vector dim."""
    if provider is None:
        return 0
    for method_name in ("get_dim", "get_dimension", "get_embedding_dim"):
        getter = getattr(provider, method_name, None)
        if callable(getter):
            try:
                raw = getter()
                if raw is not None and not isinstance(raw, bool):
                    val = int(raw)
                    if val > 0:
                        return val
            except Exception:
                pass
    dim_keys = ("embedding_dimensions", "dimensions", "dimension", "dim", "embedding_dim")
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
        except Exception:
            meta = None
        val = _extract_mapping_or_attr_int(meta, dim_keys)
        if val > 0:
            return val
    val = _extract_mapping_or_attr_int(getattr(provider, "provider_config", None), dim_keys)
    if val > 0:
        return val
    return _extract_mapping_or_attr_int(provider, dim_keys)


def provider_fingerprint(provider: Any, provider_id: str, dim: int = 0, *, doc_prefix: str = "") -> EmbeddingFingerprint:
    """Use the same embedding space in query caches, live writes and shadow rebuilds."""
    from .embedding_preprocess import compose_fingerprint_revision

    config = getattr(provider, "provider_config", None)
    revision = ""
    for src in (config, getattr(provider, "model_config", None), provider):
        if src is None:
            continue
        for key in ("model_revision", "embedding_revision", "model_version", "revision"):
            value = src.get(key) if isinstance(src, dict) else getattr(src, key, "")
            if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
                revision = clean_text(str(value), 120)
                break
        if revision:
            break
    revision = compose_fingerprint_revision(revision, doc_prefix=doc_prefix)
    return build_embedding_fingerprint(
        provider_id, extract_provider_model_name(provider), dim or extract_provider_dimension(provider), revision
    )


def embedding_space_id(provider: Any, provider_id: str, *, doc_prefix: str = "") -> str:
    fp = provider_fingerprint(provider, provider_id, doc_prefix=doc_prefix)
    if not (fp.model_name or fp.revision or fp.dim):
        return provider_id or "<auto>"
    return hashlib.sha256(fp.normalized_key.encode()).hexdigest()


def compare_embedding_fingerprints(
    stored: EmbeddingFingerprint | None,
    live: EmbeddingFingerprint | None,
    *,
    active_vector_count: int = 0,
    observed_provider_ids: tuple[str, ...] = (),
    observed_dims: tuple[int, ...] = (),
) -> dict[str, Any]:
    """Compare persisted active fingerprint against the live resolved provider.

    Crucially, this catches model or provider changes even when ``dim`` stays
    identical (for example switching between two 4096-dimensional models).
    """
    distinct_dims = tuple(sorted({int(d) for d in observed_dims if int(d or 0) > 0}))
    distinct_providers = tuple(
        sorted({clean_text(p, 160) for p in observed_provider_ids if clean_text(p, 160)})
    )

    if live is None or not live.provider_id:
        return {
            "mismatch": False,
            "reason": "provider_unavailable",
            "detail": "当前未检测到可用的 Embedding Provider，暂无法比对模型指纹。",
        }

    if len(distinct_dims) > 1:
        return {
            "mismatch": True,
            "reason": "mixed_active_dimensions",
            "detail": f"活跃向量表存在多个维度混存（{', '.join(str(d) for d in distinct_dims)}），建议执行影子重建以统一向量空间。",
        }

    if stored is None:
        if active_vector_count <= 0:
            return {
                "mismatch": False,
                "reason": "empty_index",
                "detail": "当前活跃向量索引为空，写入或重建后将自动记录模型指纹。",
            }
        live_pid_lower = live.provider_id.lower()
        if distinct_providers and all(p.lower() != live_pid_lower for p in distinct_providers):
            return {
                "mismatch": True,
                "reason": "legacy_provider_changed",
                "detail": f"历史向量由其他 Provider（{distinct_providers[0]}）生成，与当前配置（{live.provider_id}）不一致，建议执行影子重建。",
            }
        if live.dim > 0 and distinct_dims and live.dim not in distinct_dims:
            return {
                "mismatch": True,
                "reason": "legacy_dimension_changed",
                "detail": f"历史向量维度（{distinct_dims[0]}D）与当前模型维度（{live.dim}D）不一致，建议执行影子重建。",
            }
        return {
            "mismatch": False,
            "reason": "uninitialized",
            "detail": "活跃向量索引尚未登记完整模型指纹，下次向量写入或影子重建后将自动补齐。",
        }

    if stored.revision != live.revision:
        return {"mismatch": True, "reason": "model_revision_changed",
                "detail": "模型版本发生变化，需校验并重建影子索引。"}
    same_provider = stored.provider_id.lower() == live.provider_id.lower()
    both_models_known = bool(stored.model_name and live.model_name)
    model_changed = both_models_known and (stored.model_name.lower() != live.model_name.lower())
    dim_changed = stored.dim > 0 and live.dim > 0 and stored.dim != live.dim
    same_known_dim = stored.dim > 0 and live.dim > 0 and stored.dim == live.dim

    if model_changed and same_known_dim:
        return {
            "mismatch": True,
            "reason": "model_changed_same_dim",
            "detail": (
                f"检测到同维度模型切换（{stored.dim}D：{stored.model_name} → {live.model_name}）；"
                "活跃向量已保持只读保护，请启动影子索引重建完成无损切换。"
            ),
        }

    if not same_provider and model_changed:
        return {
            "mismatch": True,
            "reason": "provider_and_model_changed",
            "detail": (
                f"检测到 Provider 与模型同时变更（{stored.provider_id}/{stored.model_name} → "
                f"{live.provider_id}/{live.model_name}），请启动影子索引重建。"
            ),
        }

    if not same_provider:
        reason = "provider_changed_same_dim" if same_known_dim else "provider_changed"
        dim_hint = f"（同为 {stored.dim}D）" if same_known_dim else ""
        return {
            "mismatch": True,
            "reason": reason,
            "detail": (
                f"检测到 Embedding Provider 变更{dim_hint}（{stored.provider_id} → {live.provider_id}），"
                "活跃向量已保持只读保护，请启动影子索引重建。"
            ),
        }

    if model_changed:
        reason = "model_and_dimension_changed" if dim_changed else "model_changed"
        return {
            "mismatch": True,
            "reason": reason,
            "detail": (
                f"检测到 Embedding 模型变更（{stored.model_name} → {live.model_name}），"
                "活跃向量已保持只读保护，请启动影子索引重建。"
            ),
        }

    if dim_changed:
        return {
            "mismatch": True,
            "reason": "dimension_changed",
            "detail": (
                f"检测到向量维度变更（{stored.dim}D → {live.dim}D），"
                "请启动影子索引重建以生成新维度向量。"
            ),
        }

    return {
        "mismatch": False,
        "reason": "matched",
        "detail": "活跃向量索引与当前 Embedding Provider 模型指纹一致。",
    }


def initialize_shadow_embedding_tables(conn: sqlite3.Connection) -> None:
    """Create generational shadow tables, checkpoint state, and dirty triggers."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memory_vectors_shadow (
            generation INTEGER NOT NULL,
            memory_id TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            model_name TEXT NOT NULL DEFAULT '',
            text_hash TEXT NOT NULL,
            dimension INTEGER NOT NULL,
            vector BLOB NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(generation, memory_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_vectors_shadow_gen
            ON memory_vectors_shadow(generation, memory_id);

        CREATE TABLE IF NOT EXISTS shadow_rebuild_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            generation INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'idle',
            target_fingerprint_json TEXT NOT NULL DEFAULT '',
            source_fingerprint_json TEXT NOT NULL DEFAULT '',
            cursor_memory_id TEXT NOT NULL DEFAULT '',
            total_candidates INTEGER NOT NULL DEFAULT 0,
            processed_count INTEGER NOT NULL DEFAULT 0,
            succeeded_count INTEGER NOT NULL DEFAULT 0,
            failed_count INTEGER NOT NULL DEFAULT 0,
            dirty_replayed_count INTEGER NOT NULL DEFAULT 0,
            batch_size INTEGER NOT NULL DEFAULT 16,
            batch_delay_ms INTEGER NOT NULL DEFAULT 250,
            last_error TEXT NOT NULL DEFAULT '',
            abort_reason TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            completed_at TEXT NOT NULL DEFAULT ''
        );
        INSERT OR IGNORE INTO shadow_rebuild_state(singleton) VALUES(1);

        CREATE TABLE IF NOT EXISTS shadow_rebuild_dirty (
            memory_id TEXT PRIMARY KEY,
            op TEXT NOT NULL DEFAULT 'upsert',
            rev INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );

        CREATE TRIGGER IF NOT EXISTS trg_shadow_dirty_mem_insert
        AFTER INSERT ON memories
        WHEN EXISTS (
            SELECT 1 FROM shadow_rebuild_state
            WHERE singleton = 1 AND status IN ('running', 'paused', 'replaying')
        )
        BEGIN
            INSERT OR REPLACE INTO shadow_rebuild_dirty(memory_id, op, rev, updated_at)
            VALUES(
                NEW.id,
                'upsert',
                COALESCE((SELECT rev FROM shadow_rebuild_dirty WHERE memory_id = NEW.id), 0) + 1,
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            );
        END;

        CREATE TRIGGER IF NOT EXISTS trg_shadow_dirty_mem_update
        AFTER UPDATE OF content, tags, memory_type, lifecycle, review_status, validity_status ON memories
        WHEN EXISTS (
            SELECT 1 FROM shadow_rebuild_state
            WHERE singleton = 1 AND status IN ('running', 'paused', 'replaying')
        )
        BEGIN
            INSERT OR REPLACE INTO shadow_rebuild_dirty(memory_id, op, rev, updated_at)
            VALUES(
                NEW.id,
                'upsert',
                COALESCE((SELECT rev FROM shadow_rebuild_dirty WHERE memory_id = NEW.id), 0) + 1,
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            );
        END;

        CREATE TRIGGER IF NOT EXISTS trg_shadow_dirty_mem_delete
        AFTER DELETE ON memories
        WHEN EXISTS (
            SELECT 1 FROM shadow_rebuild_state
            WHERE singleton = 1 AND status IN ('running', 'paused', 'replaying')
        )
        BEGIN
            INSERT OR REPLACE INTO shadow_rebuild_dirty(memory_id, op, rev, updated_at)
            VALUES(
                OLD.id,
                'delete',
                COALESCE((SELECT rev FROM shadow_rebuild_dirty WHERE memory_id = OLD.id), 0) + 1,
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            );
        END;
        """
    )


def get_active_embedding_fingerprint_sync(store: Any) -> EmbeddingFingerprint | None:
    """Read the persisted active embedding fingerprint from ``schema_metadata``."""
    with store._read_conn_sync() as conn:
        try:
            row = conn.execute(
                "SELECT value FROM schema_metadata WHERE key = ?",
                (ACTIVE_FINGERPRINT_METADATA_KEY,),
            ).fetchone()
        except sqlite3.Error:
            return None
    if row is None:
        return None
    return EmbeddingFingerprint.from_json(row["value"] if isinstance(row, sqlite3.Row) else row[0])


def inspect_active_embedding_state_sync(
    store: Any,
) -> tuple[EmbeddingFingerprint | None, int, tuple[str, ...], tuple[int, ...]]:
    """Inspect persisted active fingerprint alongside live ``memory_embeddings`` rows.

    Used by live write paths (``_embed_memory_record``) so upgraded legacy DBs
    that hold existing vectors without a stored ``active_embedding_fingerprint``
    still detect ``legacy_provider_changed`` / ``legacy_dimension_changed``
    before mutating ``memory_embeddings``.
    """
    with store._read_conn_sync() as conn:
        try:
            fp_row = conn.execute(
                "SELECT value FROM schema_metadata WHERE key = ?",
                (ACTIVE_FINGERPRINT_METADATA_KEY,),
            ).fetchone()
        except sqlite3.Error:
            fp_row = None
        try:
            active_rows = conn.execute(
                "SELECT provider_id, dimension, COUNT(*) AS cnt "
                "FROM memory_embeddings GROUP BY provider_id, dimension"
            ).fetchall()
        except sqlite3.Error:
            active_rows = []
    stored_fp = (
        EmbeddingFingerprint.from_json(
            fp_row["value"] if isinstance(fp_row, sqlite3.Row) else fp_row[0]
        )
        if fp_row is not None
        else None
    )
    active_total = 0
    observed_providers: set[str] = set()
    observed_dims: set[int] = set()
    for row in active_rows:
        active_total += int(row["cnt"] or 0)
        pid = clean_text(row["provider_id"], 160)
        if pid:
            observed_providers.add(pid)
        dim = int(row["dimension"] or 0)
        if dim > 0:
            observed_dims.add(dim)
    return (
        stored_fp,
        active_total,
        tuple(sorted(observed_providers)),
        tuple(sorted(observed_dims)),
    )


def set_active_embedding_fingerprint_sync(
    store: Any,
    fingerprint: EmbeddingFingerprint,
    *,
    commit: bool = True,
) -> None:
    """Persist the active embedding fingerprint into ``schema_metadata``."""
    now = utc_now()
    payload = fingerprint.to_json()
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO schema_metadata(key, value, updated_at)
            VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (ACTIVE_FINGERPRINT_METADATA_KEY, payload, now),
        )
        if commit:
            store._conn.commit()


def clamp_batch_size(value: Any, default: int = DEFAULT_BATCH_SIZE) -> int:
    try:
        parsed = int(value) if value is not None else int(default)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(MIN_BATCH_SIZE, min(MAX_BATCH_SIZE, parsed))


def clamp_batch_delay_ms(value: Any, default: int = DEFAULT_BATCH_DELAY_MS) -> int:
    try:
        parsed = int(value) if value is not None else int(default)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(MIN_BATCH_DELAY_MS, min(MAX_BATCH_DELAY_MS, parsed))


def _pack_vector_for_store(store: Any, values: list[float]) -> bytes:
    from .store import DEFAULT_VECTOR_PRECISION, _pack_embedding_vector, normalize_vector_precision

    precision = normalize_vector_precision(
        getattr(store, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
    )
    return _pack_embedding_vector(values, precision=precision)


def _clear_store_vector_caches(store: Any, service: Any = None) -> None:
    cancel_warmup = getattr(store, "_cancel_vector_warmup_tasks", None)
    if callable(cancel_warmup):
        try:
            cancel_warmup()
        except Exception:
            pass
    invalidate_vec = getattr(store, "invalidate_vector_caches_sync", None)
    if callable(invalidate_vec):
        invalidate_vec()
    else:
        lock = getattr(store, "_vector_search_lock", None) or getattr(store, "_lock", None)
        if lock is not None:
            with lock:
                for attr in ("_vector_search_cache", "_vector_corpus_cache"):
                    cache = getattr(store, attr, None)
                    if hasattr(cache, "clear"):
                        cache.clear()
                if hasattr(store, "_vector_cache_sync_sig"):
                    store._vector_cache_sync_sig = None
        else:
            for attr in ("_vector_search_cache", "_vector_corpus_cache"):
                cache = getattr(store, attr, None)
                if hasattr(cache, "clear"):
                    cache.clear()
            if hasattr(store, "_vector_cache_sync_sig"):
                store._vector_cache_sync_sig = None
    if service is not None:
        for attr in ("_query_vector_cache", "_retrieval_result_cache", "_injection_cache"):
            cache = getattr(service, attr, None)
            if hasattr(cache, "clear"):
                try:
                    cache.clear()
                except Exception:
                    pass
    from .vector_search import clear_shared_query_embedding_cache

    clear_shared_query_embedding_cache()
    invalidator = getattr(store, "invalidate_registered_caches", None)
    if callable(invalidator):
        try:
            invalidator(reason="shadow_embedding_cutover")
        except Exception:
            pass


class ShadowEmbeddingRebuilder:
    """Rate-limited, checkpoint-resumable shadow vector index rebuilder."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self._task: asyncio.Task[Any] | None = None
        self._pause_requested: bool = False
        self._cancel_requested: bool = False
        self._wake_event: asyncio.Event | None = None
        self._control_lock: asyncio.Lock | None = None
        self._control_lock_loop: asyncio.AbstractEventLoop | None = None

    @property
    def store(self) -> Any:
        return self.service.store

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._control_lock is None or self._control_lock_loop is not loop:
            self._control_lock = asyncio.Lock()
            self._control_lock_loop = loop
        return self._control_lock

    def _is_worker_active(self) -> bool:
        return self._task is not None and not self._task.done()

    def _signal_wake(self) -> None:
        ev = self._wake_event
        if ev is not None:
            try:
                ev.set()
            except Exception:
                pass

    def _include_pending(self) -> bool:
        cfg = getattr(self.service, "config", None)
        if cfg is not None and callable(getattr(cfg, "bool", None)):
            return bool(cfg.bool("retrieval.embedding_index_pending", False))
        return False

    def _eligible_memory_where_sql(self, alias: str, include_pending: bool) -> str:
        """Canonical SQL eligibility predicate shared across scan, replay, and cutover."""
        prefix = f"{alias}." if alias else ""
        where = f"{prefix}lifecycle != 'archived' AND {self.store._recallable_memory_sql(alias)}"
        if not include_pending:
            where += f" AND {prefix}review_status != 'pending'"
        return where

    async def _resolve_live_provider_and_fingerprint(self) -> tuple[Any, EmbeddingFingerprint | None]:
        resolver = getattr(self.service, "_resolve_embedding_provider", None)
        if not callable(resolver):
            return None, None
        provider, provider_id = await resolver(SessionContext())
        provider_id = clean_text(provider_id, 160)
        if provider is None or not provider_id:
            return None, None
        cfg = getattr(self.service, "config", None)
        doc_pfx = cfg.str("retrieval_advanced.embedding_doc_prefix", "") if cfg is not None and callable(getattr(cfg, "str", None)) else ""
        return provider, provider_fingerprint(provider, provider_id, doc_prefix=doc_pfx)

    def _read_state_and_stats_sync(self) -> dict[str, Any]:
        with self.store._read_conn_sync() as conn:
            state_row = conn.execute(
                "SELECT * FROM shadow_rebuild_state WHERE singleton = 1"
            ).fetchone()
            active_rows = conn.execute(
                "SELECT provider_id, dimension, COUNT(*) AS cnt "
                "FROM memory_embeddings GROUP BY provider_id, dimension"
            ).fetchall()
            dirty_row = conn.execute("SELECT COUNT(*) AS cnt FROM shadow_rebuild_dirty").fetchone()
            generation = int(state_row["generation"] or 0) if state_row is not None else 0
            shadow_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_vectors_shadow WHERE generation = ?",
                (generation,),
            ).fetchone()
            include_pending = self._include_pending()
            where = self._eligible_memory_where_sql("m", include_pending)
            eligible_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM memories m WHERE {where}"
            ).fetchone()

        active_total = 0
        observed_providers: list[str] = []
        observed_dims: list[int] = []
        for row in active_rows:
            cnt = int(row["cnt"] or 0)
            active_total += cnt
            pid = clean_text(row["provider_id"], 160)
            if pid:
                observed_providers.append(pid)
            dim = int(row["dimension"] or 0)
            if dim > 0:
                observed_dims.append(dim)

        state = dict(state_row) if state_row is not None else {
            "generation": 0,
            "status": "idle",
            "target_fingerprint_json": "",
            "source_fingerprint_json": "",
            "cursor_memory_id": "",
            "total_candidates": 0,
            "processed_count": 0,
            "succeeded_count": 0,
            "failed_count": 0,
            "dirty_replayed_count": 0,
            "batch_size": DEFAULT_BATCH_SIZE,
            "batch_delay_ms": DEFAULT_BATCH_DELAY_MS,
            "last_error": "",
            "abort_reason": "",
            "started_at": "",
            "updated_at": "",
            "completed_at": "",
        }
        return {
            "state": state,
            "stored_fingerprint": get_active_embedding_fingerprint_sync(self.store),
            "active_vector_count": active_total,
            "observed_provider_ids": tuple(sorted(set(observed_providers))),
            "observed_dims": tuple(sorted(set(observed_dims))),
            "shadow_vector_count": int(shadow_row["cnt"] or 0) if shadow_row is not None else 0,
            "dirty_pending_count": int(dirty_row["cnt"] or 0) if dirty_row is not None else 0,
            "eligible_memory_count": int(eligible_row["cnt"] or 0) if eligible_row is not None else 0,
        }

    async def status(self) -> dict[str, Any]:
        """Return complete fingerprint comparison and shadow rebuild progress."""
        _provider, live_fp = await self._resolve_live_provider_and_fingerprint()
        snapshot = await self._run_store_sync(self._read_state_and_stats_sync)
        state = snapshot["state"]
        stored_fp: EmbeddingFingerprint | None = snapshot["stored_fingerprint"]

        # When provider declares dim=0 (unknown before probing), infer dim from
        # stored fingerprint ONLY if provider_id + model_name match so we never
        # fabricate a fake dimension match across different models.
        effective_live_fp = live_fp
        if (
            live_fp is not None
            and live_fp.dim == 0
            and stored_fp is not None
            and stored_fp.dim > 0
            and stored_fp.provider_id.lower() == live_fp.provider_id.lower()
            and (
                not stored_fp.model_name
                or not live_fp.model_name
                or stored_fp.model_name.lower() == live_fp.model_name.lower()
            )
        ):
            effective_live_fp = build_embedding_fingerprint(
                live_fp.provider_id,
                live_fp.model_name or stored_fp.model_name,
                stored_fp.dim,
                live_fp.revision,
            )

        cmp = compare_embedding_fingerprints(
            stored_fp,
            effective_live_fp,
            active_vector_count=snapshot["active_vector_count"],
            observed_provider_ids=snapshot["observed_provider_ids"],
            observed_dims=snapshot["observed_dims"],
        )

        worker_active = self._is_worker_active()
        raw_status = clean_text(state.get("status"), 32) or "idle"
        generation = int(state.get("generation") or 0)
        interrupted = (not worker_active) and raw_status in {"running", "replaying"}
        effective_status = "interrupted" if interrupted else raw_status

        total_candidates = max(0, int(state.get("total_candidates") or 0))
        processed_count = max(0, int(state.get("processed_count") or 0))
        succeeded_count = max(0, int(state.get("succeeded_count") or 0))
        failed_count = max(0, int(state.get("failed_count") or 0))
        dirty_replayed_count = max(0, int(state.get("dirty_replayed_count") or 0))
        attempted = succeeded_count + failed_count
        failure_rate = round(failed_count / attempted, 6) if attempted > 0 else 0.0
        if total_candidates > 0:
            progress_pct = round(min(100.0, (processed_count / total_candidates) * 100.0), 1)
        elif effective_status == "completed":
            progress_pct = 100.0
        else:
            progress_pct = 0.0

        can_resume = (
            generation > 0
            and (not worker_active)
            and raw_status in ACTIVE_BUILD_STATUSES
        )
        can_pause = worker_active and raw_status in {"running", "replaying"}
        can_cancel = worker_active or (generation > 0 and raw_status in ACTIVE_BUILD_STATUSES)
        can_start = (not worker_active) and raw_status not in ACTIVE_BUILD_STATUSES

        target_fp = EmbeddingFingerprint.from_json(state.get("target_fingerprint_json"))
        source_fp = EmbeddingFingerprint.from_json(state.get("source_fingerprint_json"))

        return {
            "ok": True,
            "status": effective_status,
            "raw_status": raw_status,
            "worker_active": worker_active,
            "interrupted": interrupted,
            "generation": generation,
            "active_fingerprint": stored_fp.to_dict() if stored_fp is not None else None,
            "live_fingerprint": effective_live_fp.to_dict() if effective_live_fp is not None else None,
            "target_fingerprint": target_fp.to_dict() if target_fp is not None else None,
            "source_fingerprint": source_fp.to_dict() if source_fp is not None else None,
            "model_fingerprint_mismatch": bool(cmp["mismatch"]),
            "mismatch_reason": cmp["reason"],
            "mismatch_detail": cmp["detail"],
            "cursor_memory_id": clean_text(state.get("cursor_memory_id"), 120),
            "eligible_memory_count": snapshot["eligible_memory_count"],
            "active_vector_count": snapshot["active_vector_count"],
            "shadow_vector_count": snapshot["shadow_vector_count"],
            "dirty_pending_count": snapshot["dirty_pending_count"],
            "total_candidates": total_candidates,
            "processed_count": processed_count,
            "succeeded_count": succeeded_count,
            "failed_count": failed_count,
            "dirty_replayed_count": dirty_replayed_count,
            "failure_rate": failure_rate,
            "max_failure_rate": MAX_CUTOVER_FAILURE_RATE,
            "progress_pct": progress_pct,
            "batch_size": clamp_batch_size(state.get("batch_size")),
            "batch_delay_ms": clamp_batch_delay_ms(state.get("batch_delay_ms")),
            "last_error": clean_text(state.get("last_error"), 300),
            "abort_reason": clean_text(state.get("abort_reason"), 200),
            "started_at": clean_text(state.get("started_at"), 64),
            "updated_at": clean_text(state.get("updated_at"), 64),
            "completed_at": clean_text(state.get("completed_at"), 64),
            "can_start": can_start,
            "can_pause": can_pause,
            "can_resume": can_resume,
            "can_cancel": can_cancel,
        }

    async def control(
        self,
        action: str,
        *,
        batch_size: int | None = None,
        batch_delay_ms: int | None = None,
        wait_for_completion: bool = False,
    ) -> dict[str, Any]:
        """Dispatch ``status | start | pause | resume | cancel`` safely."""
        normalized = clean_text(action, 32).lower() or "status"
        if normalized not in ALLOWED_CONTROL_ACTIONS:
            return {
                "ok": False,
                "error_code": "invalid_action",
                "error": "action 必须为 status、start、pause、resume 或 cancel",
            }
        if normalized == "status":
            return await self.status()

        async with self._get_lock():
            if normalized == "start":
                return await self._action_start(
                    batch_size=batch_size,
                    batch_delay_ms=batch_delay_ms,
                    wait_for_completion=wait_for_completion,
                )
            if normalized == "pause":
                return await self._action_pause()
            if normalized == "resume":
                return await self._action_resume(
                    batch_size=batch_size,
                    batch_delay_ms=batch_delay_ms,
                    wait_for_completion=wait_for_completion,
                )
            return await self._action_cancel()

    async def _action_start(
        self,
        *,
        batch_size: int | None,
        batch_delay_ms: int | None,
        wait_for_completion: bool,
    ) -> dict[str, Any]:
        if self._is_worker_active():
            snap = await self.status()
            return {
                "ok": False,
                "error_code": "shadow_rebuild_in_progress",
                "error": "已有影子索引重建任务正在运行，请先暂停或取消。",
                "state": snap,
            }

        provider, live_fp = await self._resolve_live_provider_and_fingerprint()
        if provider is None or live_fp is None:
            return {
                "ok": False,
                "error_code": "embedding_provider_unavailable",
                "error": "未找到可用的 Embedding Provider，无法启动影子索引重建。",
            }

        bsize = clamp_batch_size(batch_size, DEFAULT_BATCH_SIZE)
        bdelay = clamp_batch_delay_ms(batch_delay_ms, DEFAULT_BATCH_DELAY_MS)
        include_pending = self._include_pending()

        generation = await self._run_store_sync(
            self._prepare_start_sync,
            live_fp,
            bsize,
            bdelay,
            include_pending,
        )
        self._pause_requested = False
        self._cancel_requested = False
        self._wake_event = asyncio.Event()
        self._task = asyncio.create_task(
            self._worker_loop(generation),
            name=f"shadow-embedding-rebuild-g{generation}",
        )
        if wait_for_completion:
            await self._task
        snap = await self.status()
        snap["action"] = "start"
        return snap

    def _prepare_start_sync(
        self,
        target_fp: EmbeddingFingerprint,
        batch_size: int,
        batch_delay_ms: int,
        include_pending: bool,
    ) -> int:
        now = utc_now()
        source_fp = get_active_embedding_fingerprint_sync(self.store)
        where = self._eligible_memory_where_sql("m", include_pending)
        with self.store._lock:
            with self.store._transaction_sync():
                row = self.store._conn.execute(
                    "SELECT generation FROM shadow_rebuild_state WHERE singleton = 1"
                ).fetchone()
                prev_gen = int(row["generation"] or 0) if row is not None else 0
                next_gen = prev_gen + 1
                total_row = self.store._conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM memories m WHERE {where}"
                ).fetchone()
                total_candidates = int(total_row["cnt"] or 0) if total_row is not None else 0
                self.store._conn.execute("DELETE FROM memory_vectors_shadow")
                self.store._conn.execute("DELETE FROM shadow_rebuild_dirty")
                self.store._conn.execute(
                    """
                    UPDATE shadow_rebuild_state
                    SET generation = ?,
                        status = 'running',
                        target_fingerprint_json = ?,
                        source_fingerprint_json = ?,
                        cursor_memory_id = '',
                        total_candidates = ?,
                        processed_count = 0,
                        succeeded_count = 0,
                        failed_count = 0,
                        dirty_replayed_count = 0,
                        batch_size = ?,
                        batch_delay_ms = ?,
                        last_error = '',
                        abort_reason = '',
                        started_at = ?,
                        updated_at = ?,
                        completed_at = ''
                    WHERE singleton = 1
                    """,
                    (
                        next_gen,
                        target_fp.to_json(),
                        source_fp.to_json() if source_fp is not None else "",
                        total_candidates,
                        batch_size,
                        batch_delay_ms,
                        now,
                        now,
                    ),
                )
        return next_gen

    async def _action_pause(self) -> dict[str, Any]:
        task = self._task
        if task is not None and not task.done():
            self._pause_requested = True
            self._signal_wake()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10.0)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                pass
        else:
            await self._run_store_sync(self._mark_paused_if_active_sync)
        snap = await self.status()
        snap["action"] = "pause"
        return snap

    def _mark_paused_if_active_sync(self) -> bool:
        now = utc_now()
        with self.store._lock:
            cur = self.store._conn.execute(
                """
                UPDATE shadow_rebuild_state
                SET status = 'paused', updated_at = ?
                WHERE singleton = 1 AND status IN ('running', 'replaying')
                """,
                (now,),
            )
            self.store._conn.commit()
            return bool(cur.rowcount)

    async def _action_resume(
        self,
        *,
        batch_size: int | None,
        batch_delay_ms: int | None,
        wait_for_completion: bool,
    ) -> dict[str, Any]:
        if self._is_worker_active():
            snap = await self.status()
            snap["action"] = "resume"
            return snap

        snapshot = await self._run_store_sync(self._read_state_and_stats_sync)
        state = snapshot["state"]
        generation = int(state.get("generation") or 0)
        raw_status = clean_text(state.get("status"), 32)
        if generation <= 0 or raw_status not in ACTIVE_BUILD_STATUSES:
            return {
                "ok": False,
                "error_code": "nothing_to_resume",
                "error": "当前没有可继续的影子索引重建检查点，请点击启动重建。",
            }

        provider, live_fp = await self._resolve_live_provider_and_fingerprint()
        if provider is None or live_fp is None:
            return {
                "ok": False,
                "error_code": "embedding_provider_unavailable",
                "error": "未找到可用的 Embedding Provider，无法继续影子索引重建。",
            }

        saved_target = EmbeddingFingerprint.from_json(state.get("target_fingerprint_json"))
        if saved_target is not None:
            if saved_target.provider_id.lower() != live_fp.provider_id.lower() or (
                saved_target.model_name
                and live_fp.model_name
                and saved_target.model_name.lower() != live_fp.model_name.lower()
            ):
                return {
                    "ok": False,
                    "error_code": "target_fingerprint_changed",
                    "error": (
                        f"当前 Provider/模型（{live_fp.provider_id}/{live_fp.model_name or '-'}）"
                        f"与暂停时目标（{saved_target.provider_id}/{saved_target.model_name or '-'}）不一致，"
                        "请先取消旧批次再启动新重建。"
                    ),
                }

        raw_saved_batch_size = state.get("batch_size")
        raw_saved_delay_ms = state.get("batch_delay_ms")
        bsize = clamp_batch_size(
            batch_size,
            int(raw_saved_batch_size) if raw_saved_batch_size is not None else DEFAULT_BATCH_SIZE,
        )
        bdelay = clamp_batch_delay_ms(
            batch_delay_ms,
            int(raw_saved_delay_ms) if raw_saved_delay_ms is not None else DEFAULT_BATCH_DELAY_MS,
        )
        await self._run_store_sync(self._prepare_resume_sync, bsize, bdelay)
        self._pause_requested = False
        self._cancel_requested = False
        self._wake_event = asyncio.Event()
        self._task = asyncio.create_task(
            self._worker_loop(generation),
            name=f"shadow-embedding-rebuild-g{generation}",
        )
        if wait_for_completion:
            await self._task
        snap = await self.status()
        snap["action"] = "resume"
        return snap

    def _prepare_resume_sync(self, batch_size: int, batch_delay_ms: int) -> None:
        now = utc_now()
        with self.store._lock:
            self.store._conn.execute(
                """
                UPDATE shadow_rebuild_state
                SET status = 'running',
                    batch_size = ?,
                    batch_delay_ms = ?,
                    updated_at = ?
                WHERE singleton = 1
                """,
                (batch_size, batch_delay_ms, now),
            )
            self.store._conn.commit()

    async def _action_cancel(self) -> dict[str, Any]:
        task = self._task
        if task is not None and not task.done():
            self._cancel_requested = True
            self._signal_wake()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10.0)
            except asyncio.TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except asyncio.CancelledError:
                pass
        await self._run_store_sync(self._finalize_cancelled_sync)
        snap = await self.status()
        snap["action"] = "cancel"
        return snap

    def _finalize_cancelled_sync(self) -> None:
        now = utc_now()
        with self.store._lock:
            with self.store._transaction_sync():
                self.store._conn.execute("DELETE FROM memory_vectors_shadow")
                self.store._conn.execute("DELETE FROM shadow_rebuild_dirty")
                self.store._conn.execute(
                    """
                    UPDATE shadow_rebuild_state
                    SET status = 'cancelled',
                        abort_reason = 'cancelled_by_operator',
                        updated_at = ?,
                        completed_at = ?
                    WHERE singleton = 1
                      AND status IN ('running', 'paused', 'replaying')
                    """,
                    (now, now),
                )

    async def cancel_for_clear(self) -> None:
        """Cancel and await any active worker before ``clear_all_memory_data`` runs."""
        task = self._task
        self._cancel_requested = True
        self._signal_wake()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._task = None

    async def _run_store_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous main-store operation through ``store._run_sync`` when available."""
        run_sync = getattr(self.store, "_run_sync", None)
        if callable(run_sync):
            return await run_sync(operation, *args, **kwargs)
        return await asyncio.to_thread(operation, *args, **kwargs)

    def shutdown(self) -> asyncio.Task[Any] | None:
        """Stop any running worker cleanly on service shutdown, keeping checkpoint resumable."""
        self._pause_requested = True
        self._signal_wake()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        self._task = None
        return task

    async def _sleep_interruptible(self, delay_ms: int) -> None:
        if delay_ms <= 0:
            return
        if self._pause_requested or self._cancel_requested:
            return
        ev = self._wake_event
        if ev is None:
            await asyncio.sleep(delay_ms / 1000.0)
            return
        try:
            await asyncio.wait_for(ev.wait(), timeout=delay_ms / 1000.0)
        except asyncio.TimeoutError:
            pass

    async def _worker_loop(self, generation: int) -> None:
        try:
            self.service._sync_store_vector_precision()
            provider, live_fp = await self._resolve_live_provider_and_fingerprint()
            if provider is None or live_fp is None:
                await self._run_store_sync(
                    self._abort_generation_sync,
                    generation,
                    "embedding_provider_unavailable",
                    "未找到可用的 Embedding Provider",
                )
                return

            state = (await self._run_store_sync(self._read_state_and_stats_sync))["state"]
            if int(state.get("generation") or 0) != generation:
                return

            target_fp = EmbeddingFingerprint.from_json(state.get("target_fingerprint_json")) or live_fp
            if compare_embedding_fingerprints(target_fp, live_fp)["mismatch"]:
                await self._run_store_sync(
                    self._abort_generation_sync, generation, "model_changed", "运行模型与本次重建目标不再匹配。"
                )
                return
            if target_fp.dim == 0 and live_fp.dim > 0:
                target_fp = build_embedding_fingerprint(
                    target_fp.provider_id,
                    target_fp.model_name or live_fp.model_name,
                    live_fp.dim,
                    target_fp.revision,
                )

            cursor_id = clean_text(state.get("cursor_memory_id"), 120)
            processed_count = max(0, int(state.get("processed_count") or 0))
            succeeded_count = max(0, int(state.get("succeeded_count") or 0))
            failed_count = max(0, int(state.get("failed_count") or 0))
            dirty_replayed_count = max(0, int(state.get("dirty_replayed_count") or 0))
            total_candidates = max(0, int(state.get("total_candidates") or 0))
            batch_size = clamp_batch_size(state.get("batch_size"))
            batch_delay_ms = clamp_batch_delay_ms(state.get("batch_delay_ms"))
            last_error = clean_text(state.get("last_error"), 300)
            include_pending = self._include_pending()

            # Phase 1: Deterministic cursor scan over active memories
            while True:
                if self._cancel_requested:
                    await self._run_store_sync(self._finalize_cancelled_sync)
                    return
                if self._pause_requested:
                    await self._run_store_sync(
                        self._save_checkpoint_sync,
                        generation=generation,
                        status="paused",
                        target_fp=target_fp,
                        cursor_memory_id=cursor_id,
                        total_candidates=max(total_candidates, processed_count),
                        processed_count=processed_count,
                        succeeded_count=succeeded_count,
                        failed_count=failed_count,
                        dirty_replayed_count=dirty_replayed_count,
                        last_error=last_error,
                    )
                    return

                batch = await self._run_store_sync(
                    self._fetch_candidate_batch_sync,
                    cursor_id,
                    batch_size,
                    include_pending,
                )
                if not batch:
                    break

                existing_hashes = await self._run_store_sync(
                    self._fetch_shadow_hashes_sync,
                    generation,
                    [rec.id for rec in batch],
                )
                shadow_writes: list[tuple[str, str, int, bytes]] = []

                for record in batch:
                    if self._cancel_requested:
                        await self._run_store_sync(self._finalize_cancelled_sync)
                        return
                    if self._pause_requested:
                        break

                    text = self.service._memory_embedding_text(record)
                    text_hash = self.service._memory_embedding_text_hash(record)
                    cursor_id = record.id
                    processed_count += 1

                    if not text or not text_hash:
                        continue
                    if existing_hashes.get(record.id) == text_hash:
                        continue

                    ok, vec, err_msg = await self._embed_one_for_shadow(
                        provider,
                        target_fp.provider_id,
                        text,
                        expected_dim=target_fp.dim,
                    )
                    if ok and vec:
                        if target_fp.dim == 0:
                            target_fp = build_embedding_fingerprint(
                                target_fp.provider_id,
                                target_fp.model_name,
                                len(vec),
                                target_fp.revision,
                            )
                        packed = _pack_vector_for_store(self.store, vec)
                        shadow_writes.append((record.id, text_hash, len(vec), packed))
                        succeeded_count += 1
                    else:
                        failed_count += 1
                        if err_msg:
                            last_error = clean_text(err_msg, 300)

                if shadow_writes:
                    await self._run_store_sync(
                        self._upsert_shadow_vectors_sync,
                        generation,
                        target_fp,
                        shadow_writes,
                    )

                next_status = "paused" if self._pause_requested else "running"
                saved = await self._run_store_sync(
                    self._save_checkpoint_sync,
                    generation=generation,
                    status=next_status,
                    target_fp=target_fp,
                    cursor_memory_id=cursor_id,
                    total_candidates=max(total_candidates, processed_count),
                    processed_count=processed_count,
                    succeeded_count=succeeded_count,
                    failed_count=failed_count,
                    dirty_replayed_count=dirty_replayed_count,
                    last_error=last_error,
                )
                if not saved or self._pause_requested:
                    return
                if batch_delay_ms > 0:
                    await self._sleep_interruptible(batch_delay_ms)

            # If there are no eligible candidates and target_fp.dim is still unknown,
            # probe once to verify provider health and capture the exact vector dim.
            if processed_count == 0 and target_fp.dim == 0:
                ok, vec, err_msg = await self._embed_one_for_shadow(
                    provider,
                    target_fp.provider_id,
                    "embedding_fingerprint_probe",
                    expected_dim=0,
                )
                if ok and vec:
                    target_fp = build_embedding_fingerprint(
                        target_fp.provider_id,
                        target_fp.model_name,
                        len(vec),
                        target_fp.revision,
                    )
                else:
                    failed_count += 1
                    last_error = clean_text(err_msg or "embedding_probe_failed", 300)

            # Phase 2 & 3: Replay dirty writes and perform atomic cutover
            max_replay_batches = max(200, (max(total_candidates, processed_count) // max(1, batch_size)) + 64)
            replay_batches_run = 0

            for _cutover_attempt in range(3):
                saved = await self._run_store_sync(
                    self._save_checkpoint_sync,
                    generation=generation,
                    status="replaying",
                    target_fp=target_fp,
                    cursor_memory_id=cursor_id,
                    total_candidates=max(total_candidates, processed_count),
                    processed_count=processed_count,
                    succeeded_count=succeeded_count,
                    failed_count=failed_count,
                    dirty_replayed_count=dirty_replayed_count,
                    last_error=last_error,
                )
                if not saved:
                    return

                while replay_batches_run < max_replay_batches:
                    if self._cancel_requested:
                        await self._run_store_sync(self._finalize_cancelled_sync)
                        return
                    if self._pause_requested:
                        await self._run_store_sync(
                            self._save_checkpoint_sync,
                            generation=generation,
                            status="paused",
                            target_fp=target_fp,
                            cursor_memory_id=cursor_id,
                            total_candidates=max(total_candidates, processed_count),
                            processed_count=processed_count,
                            succeeded_count=succeeded_count,
                            failed_count=failed_count,
                            dirty_replayed_count=dirty_replayed_count,
                            last_error=last_error,
                        )
                        return

                    dirty_rows = await self._run_store_sync(
                        self._fetch_dirty_batch_sync,
                        batch_size,
                    )
                    if not dirty_rows:
                        break
                    replay_batches_run += 1

                    shadow_writes = []
                    shadow_deletes: list[str] = []
                    acked_dirty: list[tuple[str, int]] = []

                    for memory_id, _op, rev in dirty_rows:
                        if self._cancel_requested:
                            await self._run_store_sync(self._finalize_cancelled_sync)
                            return
                        if self._pause_requested:
                            break

                        record = await self._run_store_sync(
                            self._fetch_eligible_memory_sync,
                            memory_id,
                            include_pending,
                        )
                        if record is None:
                            shadow_deletes.append(memory_id)
                            acked_dirty.append((memory_id, rev))
                            dirty_replayed_count += 1
                            continue

                        text = self.service._memory_embedding_text(record)
                        text_hash = self.service._memory_embedding_text_hash(record)
                        if not text or not text_hash:
                            shadow_deletes.append(memory_id)
                            acked_dirty.append((memory_id, rev))
                            dirty_replayed_count += 1
                            continue

                        existing = await self._run_store_sync(
                            self._fetch_shadow_hashes_sync,
                            generation,
                            [memory_id],
                        )
                        if existing.get(memory_id) == text_hash:
                            acked_dirty.append((memory_id, rev))
                            dirty_replayed_count += 1
                            continue

                        ok, vec, err_msg = await self._embed_one_for_shadow(
                            provider,
                            target_fp.provider_id,
                            text,
                            expected_dim=target_fp.dim,
                        )
                        if ok and vec:
                            if target_fp.dim == 0:
                                target_fp = build_embedding_fingerprint(
                                    target_fp.provider_id,
                                    target_fp.model_name,
                                    len(vec),
                                    target_fp.revision,
                                )
                            packed = _pack_vector_for_store(self.store, vec)
                            shadow_writes.append((memory_id, text_hash, len(vec), packed))
                            succeeded_count += 1
                            dirty_replayed_count += 1
                        else:
                            failed_count += 1
                            dirty_replayed_count += 1
                            if err_msg:
                                last_error = clean_text(err_msg, 300)
                        acked_dirty.append((memory_id, rev))

                    await self._run_store_sync(
                        self._apply_dirty_replay_batch_sync,
                        generation,
                        target_fp,
                        shadow_writes,
                        shadow_deletes,
                        acked_dirty,
                    )
                    saved = await self._run_store_sync(
                        self._save_checkpoint_sync,
                        generation=generation,
                        status="paused" if self._pause_requested else "replaying",
                        target_fp=target_fp,
                        cursor_memory_id=cursor_id,
                        total_candidates=max(total_candidates, processed_count),
                        processed_count=processed_count,
                        succeeded_count=succeeded_count,
                        failed_count=failed_count,
                        dirty_replayed_count=dirty_replayed_count,
                        last_error=last_error,
                    )
                    if not saved or self._pause_requested:
                        return
                    if batch_delay_ms > 0:
                        await self._sleep_interruptible(batch_delay_ms)

                if self._cancel_requested:
                    await self._run_store_sync(self._finalize_cancelled_sync)
                    return

                # Strict Cutover Guard (failure_rate <= 0.02)
                attempted = succeeded_count + failed_count
                failure_rate = (failed_count / attempted) if attempted > 0 else 0.0
                if failure_rate > MAX_CUTOVER_FAILURE_RATE:
                    reason = (
                        f"failure_rate_exceeded:{failure_rate:.4f}>{MAX_CUTOVER_FAILURE_RATE:.2f}"
                    )
                    logger.warning(
                        "[MemoryCompanion] 影子索引重建失败率超阈值，已中止切换并保留原活跃向量: "
                        "generation=%s failed=%s attempted=%s rate=%.4f",
                        generation,
                        failed_count,
                        attempted,
                        failure_rate,
                    )
                    await self._run_store_sync(
                        self._abort_generation_sync,
                        generation,
                        reason,
                        last_error,
                    )
                    return

                current_provider, current_fp = await self._resolve_live_provider_and_fingerprint()
                if current_provider is None or current_fp is None or compare_embedding_fingerprints(
                    target_fp, current_fp
                )["mismatch"]:
                    await self._run_store_sync(
                        self._abort_generation_sync, generation, "model_changed", "切换前模型身份发生变化，保留原索引。"
                    )
                    return
                cutover_result = await self._run_store_sync(
                    self._atomic_cutover_sync,
                    generation,
                    target_fp,
                    include_pending=include_pending,
                    allow_retry=_cutover_attempt < 2,
                )
                if cutover_result == "retry_replay":
                    continue
                if cutover_result == "swapped":
                    _clear_store_vector_caches(self.store, self.service)
                    logger.info(
                        "[MemoryCompanion] 影子索引重建已原子切换生效: generation=%s provider=%s model=%s dim=%s succeeded=%s failed=%s dirty_replayed=%s",
                        generation,
                        target_fp.provider_id,
                        target_fp.model_name,
                        target_fp.dim,
                        succeeded_count,
                        failed_count,
                        dirty_replayed_count,
                    )
                return
        except asyncio.CancelledError:
            # Leave DB checkpoint intact so a restart or operator can resume cleanly.
            raise
        except Exception as exc:
            err_text = clean_text(exc, 300)
            logger.warning(
                "[MemoryCompanion] 影子索引重建异常中止，已保留原活跃向量: generation=%s error=%s",
                generation,
                err_text,
            )
            try:
                await self._run_store_sync(
                    self._abort_generation_sync,
                    generation,
                    "unexpected_worker_error",
                    err_text,
                )
            except Exception:
                pass

    async def _embed_one_for_shadow(
        self,
        provider: Any,
        provider_id: str,
        text: str,
        *,
        expected_dim: int,
    ) -> tuple[bool, list[float], str]:
        try:
            raw_vec = await self.service._embed_text_with_provider(
                provider,
                text,
                provider_id=provider_id,
                usage_task="shadow_embedding_rebuild",
            )
            vec = self.service._normalize_embedding_vector(raw_vec)
            if not vec:
                return False, [], "empty_embedding_vector"
            if expected_dim > 0 and len(vec) != expected_dim:
                return False, [], f"dimension_mismatch:expected={expected_dim},got={len(vec)}"
            return True, vec, ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return False, [], clean_text(exc, 240)

    def _fetch_candidate_batch_sync(
        self,
        cursor_memory_id: str,
        batch_size: int,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        where = f"m.id > ? AND {self._eligible_memory_where_sql('m', include_pending)}"
        with self.store._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memories m
                WHERE {where}
                ORDER BY m.id ASC
                LIMIT ?
                """,
                (cursor_memory_id, max(1, int(batch_size))),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    def _fetch_eligible_memory_sync(
        self,
        memory_id: str,
        include_pending: bool,
    ) -> MemoryRecord | None:
        where = self._eligible_memory_where_sql("m", include_pending)
        with self.store._read_conn_sync() as conn:
            row = conn.execute(
                f"SELECT m.* FROM memories m WHERE m.id = ? AND {where}",
                (memory_id,),
            ).fetchone()
        return MemoryRecord.from_row(row) if row is not None else None

    def _fetch_shadow_hashes_sync(
        self,
        generation: int,
        memory_ids: list[str],
    ) -> dict[str, str]:
        if not memory_ids:
            return {}
        marks = ",".join("?" for _ in memory_ids)
        with self.store._read_conn_sync() as conn:
            rows = conn.execute(
                f"SELECT memory_id, text_hash FROM memory_vectors_shadow "
                f"WHERE generation = ? AND memory_id IN ({marks})",
                [generation, *memory_ids],
            ).fetchall()
        return {str(row["memory_id"]): str(row["text_hash"]) for row in rows}

    def _upsert_shadow_vectors_sync(
        self,
        generation: int,
        target_fp: EmbeddingFingerprint,
        writes: list[tuple[str, str, int, bytes]],
    ) -> None:
        if not writes:
            return
        now = utc_now()
        with self.store._lock:
            with self.store._transaction_sync():
                self.store._conn.executemany(
                    """
                    INSERT INTO memory_vectors_shadow(
                        generation, memory_id, provider_id, model_name,
                        text_hash, dimension, vector, created_at, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(generation, memory_id) DO UPDATE SET
                        provider_id = excluded.provider_id,
                        model_name = excluded.model_name,
                        text_hash = excluded.text_hash,
                        dimension = excluded.dimension,
                        vector = excluded.vector,
                        updated_at = excluded.updated_at
                    """,
                    [
                        (
                            generation,
                            memory_id,
                            target_fp.provider_id,
                            target_fp.model_name,
                            text_hash,
                            dim,
                            packed,
                            now,
                            now,
                        )
                        for memory_id, text_hash, dim, packed in writes
                    ],
                )

    def _fetch_dirty_batch_sync(self, batch_size: int) -> list[tuple[str, str, int]]:
        with self.store._read_conn_sync() as conn:
            rows = conn.execute(
                """
                SELECT memory_id, op, rev
                FROM shadow_rebuild_dirty
                ORDER BY updated_at ASC, memory_id ASC
                LIMIT ?
                """,
                (max(1, int(batch_size)),),
            ).fetchall()
        return [(str(r["memory_id"]), str(r["op"]), int(r["rev"] or 1)) for r in rows]

    def _apply_dirty_replay_batch_sync(
        self,
        generation: int,
        target_fp: EmbeddingFingerprint,
        writes: list[tuple[str, str, int, bytes]],
        deletes: list[str],
        acked_dirty: list[tuple[str, int]],
    ) -> None:
        now = utc_now()
        with self.store._lock:
            with self.store._transaction_sync():
                if writes:
                    self.store._conn.executemany(
                        """
                        INSERT INTO memory_vectors_shadow(
                            generation, memory_id, provider_id, model_name,
                            text_hash, dimension, vector, created_at, updated_at
                        )
                        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(generation, memory_id) DO UPDATE SET
                            provider_id = excluded.provider_id,
                            model_name = excluded.model_name,
                            text_hash = excluded.text_hash,
                            dimension = excluded.dimension,
                            vector = excluded.vector,
                            updated_at = excluded.updated_at
                        """,
                        [
                            (
                                generation,
                                memory_id,
                                target_fp.provider_id,
                                target_fp.model_name,
                                text_hash,
                                dim,
                                packed,
                                now,
                                now,
                            )
                            for memory_id, text_hash, dim, packed in writes
                        ],
                    )
                if deletes:
                    self.store._conn.executemany(
                        "DELETE FROM memory_vectors_shadow WHERE generation = ? AND memory_id = ?",
                        [(generation, mid) for mid in deletes],
                    )
                if acked_dirty:
                    self.store._conn.executemany(
                        "DELETE FROM shadow_rebuild_dirty WHERE memory_id = ? AND rev = ?",
                        acked_dirty,
                    )

    def _save_checkpoint_sync(
        self,
        *,
        generation: int,
        status: str,
        target_fp: EmbeddingFingerprint,
        cursor_memory_id: str,
        total_candidates: int,
        processed_count: int,
        succeeded_count: int,
        failed_count: int,
        dirty_replayed_count: int,
        last_error: str,
    ) -> bool:
        now = utc_now()
        with self.store._lock:
            cur = self.store._conn.execute(
                """
                UPDATE shadow_rebuild_state
                SET status = ?,
                    target_fingerprint_json = ?,
                    cursor_memory_id = ?,
                    total_candidates = ?,
                    processed_count = ?,
                    succeeded_count = ?,
                    failed_count = ?,
                    dirty_replayed_count = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE singleton = 1
                  AND generation = ?
                  AND status IN ('running', 'replaying')
                """,
                (
                    status,
                    target_fp.to_json(),
                    cursor_memory_id,
                    total_candidates,
                    processed_count,
                    succeeded_count,
                    failed_count,
                    dirty_replayed_count,
                    clean_text(last_error, 300),
                    now,
                    generation,
                ),
            )
            self.store._conn.commit()
            return bool(cur.rowcount)

    def _abort_generation_sync(
        self,
        generation: int,
        abort_reason: str,
        last_error: str,
    ) -> None:
        now = utc_now()
        with self.store._lock:
            with self.store._transaction_sync():
                self.store._conn.execute(
                    "DELETE FROM memory_vectors_shadow WHERE generation = ?",
                    (generation,),
                )
                self.store._conn.execute("DELETE FROM shadow_rebuild_dirty")
                self.store._conn.execute(
                    """
                    UPDATE shadow_rebuild_state
                    SET status = 'aborted',
                        abort_reason = ?,
                        last_error = ?,
                        updated_at = ?,
                        completed_at = ?
                    WHERE singleton = 1
                      AND generation = ?
                      AND status IN ('running', 'replaying')
                    """,
                    (
                        clean_text(abort_reason, 200),
                        clean_text(last_error, 300),
                        now,
                        now,
                        generation,
                    ),
                )

    def _atomic_cutover_sync(
        self,
        generation: int,
        target_fp: EmbeddingFingerprint,
        *,
        include_pending: bool = False,
        allow_retry: bool = True,
    ) -> str:
        """Atomically swap shadow generation into live ``memory_embeddings``."""
        now = utc_now()
        eligible_where = self._eligible_memory_where_sql("m", include_pending)
        with self.store._lock:
            with self.store._transaction_sync():
                row = self.store._conn.execute(
                    "SELECT generation, status FROM shadow_rebuild_state WHERE singleton = 1"
                ).fetchone()
                if (
                    row is None
                    or int(row["generation"] or 0) != generation
                    or clean_text(row["status"], 32) != "replaying"
                ):
                    return "skipped"

                if allow_retry:
                    pending_dirty = self.store._conn.execute(
                        "SELECT COUNT(*) AS cnt FROM shadow_rebuild_dirty"
                    ).fetchone()
                    if pending_dirty is not None and int(pending_dirty["cnt"] or 0) > 0:
                        return "retry_replay"

                # Remove any shadow rows whose backing memory is no longer eligible right before cutover.
                self.store._conn.execute(
                    f"""
                    DELETE FROM memory_vectors_shadow
                    WHERE generation = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM memories m
                          WHERE m.id = memory_vectors_shadow.memory_id
                            AND {eligible_where}
                      )
                    """,
                    (generation,),
                )

                # Atomic swap: clear old active index and promote the verified shadow generation.
                self.store._conn.execute("DELETE FROM memory_embeddings")
                self.store._conn.execute(
                    f"""
                    INSERT INTO memory_embeddings(
                        memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                    )
                    SELECT
                        s.memory_id, s.provider_id, s.text_hash, s.dimension,
                        s.vector, s.created_at, s.updated_at
                    FROM memory_vectors_shadow s
                    JOIN memories m ON m.id = s.memory_id
                    WHERE s.generation = ?
                      AND {eligible_where}
                    """,
                    (generation,),
                )

                # Atomically update active fingerprint in schema_metadata.
                self.store._conn.execute(
                    """
                    INSERT INTO schema_metadata(key, value, updated_at)
                    VALUES(?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (ACTIVE_FINGERPRINT_METADATA_KEY, target_fp.to_json(), now),
                )

                # Finalize checkpoint state and clean up shadow tables.
                self.store._conn.execute(
                    "DELETE FROM memory_vectors_shadow WHERE generation = ?",
                    (generation,),
                )
                self.store._conn.execute("DELETE FROM shadow_rebuild_dirty")
                self.store._conn.execute(
                    """
                    UPDATE shadow_rebuild_state
                    SET status = 'completed',
                        target_fingerprint_json = ?,
                        abort_reason = '',
                        updated_at = ?,
                        completed_at = ?
                    WHERE singleton = 1 AND generation = ?
                    """,
                    (target_fp.to_json(), now, now, generation),
                )
        return "swapped"

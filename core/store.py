from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os

from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import re
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from .absorb import RELATION_SOURCE_USER
from .identity import (
    clean_group_display_name,
    is_bloated_group_name_dump,
    parse_scope_from_session,
    sanitize_display_name,
    sanitize_group_name,
)
from .astrbot_compat import logger
from .memory_tier import (
    apply_tier_to_record,
    classify_tier,
    durability_for_tier,
    is_protected_from_retention,
    tier_of,
)
from .person_weight import (
    BAND_LABELS,
    band_of,
    clamp_weight,
    compute_person_weight,
)
from .memory_atom import (
    DURABILITY_LEVELS,
    SENSITIVITY_LEVELS,
    VALIDITY_STATUSES,
    clamp_score,
    normalize_durability,
    normalize_sensitivity,
    normalize_validity_status,
    row_value,
    validity_where_clause,
)
from .models import (
    EntityRef,
    MemoryRecord,
    clean_text,
    normalize_explicit_person_binding,
    is_memory_placeholder,
    json_dumps,
    json_loads,
    new_id,
    stable_fingerprint,
    utc_now,
)
from .assertions import ASSERTION_MEMORY_TYPE
from .memory_lifecycle import (
    OPEN_LOOP_CLOSED_STATUSES,
    REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
    REINFORCEMENT_HEAT_ZERO_EPSILON,
    compute_decayed_reinforcement,
    is_open_loop_candidate,
    is_open_loop_resolved,
    open_loop_expired,
)
from .models import memory_embedding_text_hash
from .memory_revision import (
    MemoryRevisionError, correction_owner, correction_scope, current_memory, digest, memory_ref, revised_memory,
)
from .portrait import cross_scene_whitelisted_fact, escalate_memory_sensitivity
from .profile_quality import normalize_profile_value, profile_quality_decision
from .portrait_namespace import portrait_scope_kind, portrait_scope_persona
from .sensitive_data import redact_sensitive_text, redact_sensitive_value
from .source_query import SourceQuery, SourceQueryError, source_partition
from .performance_tuning import MemoryPerformancePlan
from .backup_manager import (
    BackupManager,
    DEFAULT_MAX_TOTAL_MB,
    DEFAULT_RETENTION_DAYS,
    validate_custom_backup_dir,
)


_ACL_UNSET = object()
_RECORD_LIGHT_CACHE_MAX_ENTRIES = 16384
_PERSON_RELATION_FIELDS = ("relation_address", "relation_label", "relation_note")
DEFAULT_SQLITE_ANALYSIS_LIMIT = 400
SQLITE_IN_CHUNK_SIZE = 450
_CANONICAL_ROUTES_TO = frozenset({"routes_to_fact", "routes_to_topic", "routes_to_memory"})
_DYNAMIC_ROUTES_TO_RE = re.compile(
    r"^(routes_to_(?:fact|topic|memory))_([0-9a-f]{6,16})$",
    re.IGNORECASE,
)


def is_dynamic_routes_to_relation(relation_type: Any) -> bool:
    """Return True when ``relation_type`` carries a legacy dynamic ``_<hex>`` suffix."""
    cleaned = clean_text(relation_type, 60)
    return bool(cleaned and _DYNAMIC_ROUTES_TO_RE.match(cleaned))


def normalize_knowledge_relation_type(relation_type: Any) -> str:
    """Normalize dynamic ``routes_to_{fact,topic,memory}_<hex>`` relations to canonical enum names."""
    cleaned = clean_text(relation_type, 60)
    if not cleaned:
        return ""
    match = _DYNAMIC_ROUTES_TO_RE.match(cleaned)
    if match:
        return match.group(1).lower()
    return cleaned


def _merge_association_tags(primary: dict[str, Any], previous: dict[str, Any]) -> None:
    tags = [primary.get("associative_tag"), previous.get("associative_tag")]
    for metadata in (primary, previous):
        extras = metadata.get("extra_associative_tags")
        if isinstance(extras, list):
            tags.extend(extras)
    distinct = list(dict.fromkeys(clean_text(tag, 80) for tag in tags if isinstance(tag, str) and tag.strip()))
    if distinct:
        primary["associative_tag"] = distinct[0]
    if len(distinct) > 1:
        primary["extra_associative_tags"] = distinct[1:9]


def _chunk_sequence(items: list[Any] | tuple[Any, ...], chunk_size: int = SQLITE_IN_CHUNK_SIZE) -> list[list[Any]]:
    """Split a sequence into bounded chunks so SQLite IN (...) stays safely below parameter limits."""
    size = max(1, min(500, int(chunk_size)))
    seq = list(items)
    return [seq[idx:idx + size] for idx in range(0, len(seq), size)]


def _run_bounded_pragma_optimize(
    conn: sqlite3.Connection,
    *,
    analysis_limit: int = DEFAULT_SQLITE_ANALYSIS_LIMIT,
) -> None:
    """Run ``PRAGMA optimize`` under an explicit ``analysis_limit`` bound.

    Without ``PRAGMA analysis_limit``, SQLite's ``PRAGMA optimize`` may trigger
    an unbounded full-table ``ANALYZE`` on large tables while holding the write
    lock. Bounding to 400 rows per index matches SQLite's official guidance.
    """
    limit = max(100, int(analysis_limit))
    try:
        conn.execute(f"PRAGMA analysis_limit={limit}")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("PRAGMA optimize")
    except sqlite3.OperationalError:
        pass


def _text_fingerprint(value: Any) -> tuple[int, bytes]:
    """Return a tiny (byte_len, blake2b_16) fingerprint to avoid pinning multi-KB JSON strings in RAM."""
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("utf-8", errors="surrogatepass")
    else:
        raw = str(value or "").encode("utf-8", errors="surrogatepass")
    return len(raw), hashlib.blake2b(raw, digest_size=16).digest()


class _RecordLightCacheEntry:
    """Cached immutable row template with per-max-chars embedding text hashes."""

    __slots__ = (
        "updated_at",
        "metadata_digest",
        "tags_digest",
        "template",
        "revision",
        "embedding_hashes",
    )

    def __init__(
        self,
        updated_at: Any,
        metadata_digest: tuple[int, bytes],
        tags_digest: tuple[int, bytes],
        template: MemoryRecord,
        revision: str,
    ) -> None:
        self.updated_at = updated_at
        self.metadata_digest = metadata_digest
        self.tags_digest = tags_digest
        self.template = template
        self.revision = revision
        self.embedding_hashes: dict[int, str] | None = None


_DETECTED_TOTAL_MEMORY_MB_CACHE: int | None = None
_DETECTED_TOTAL_MEMORY_PROBED = False


def _detect_total_memory_mb() -> int | None:
    """Best-effort stdlib detection of host physical RAM in MiB for adaptive SQLite PRAGMAs."""
    global _DETECTED_TOTAL_MEMORY_MB_CACHE, _DETECTED_TOTAL_MEMORY_PROBED
    if _DETECTED_TOTAL_MEMORY_PROBED:
        return _DETECTED_TOTAL_MEMORY_MB_CACHE
    _DETECTED_TOTAL_MEMORY_PROBED = True
    detected: int | None = None
    try:
        if os.name == "nt":
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                detected = max(1, int(status.ullTotalPhys // (1024 * 1024)))
        elif os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo", "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            detected = max(1, int(parts[1]) // 1024)
                        break
        elif hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                detected = max(1, int((pages * page_size) // (1024 * 1024)))
    except Exception:
        detected = None
    _DETECTED_TOTAL_MEMORY_MB_CACHE = detected
    return detected


def _detect_cpu_count() -> int:
    try:
        count = os.cpu_count()
        if isinstance(count, int) and count > 0:
            return count
    except Exception:
        pass
    return 2


def _sqlite_hardware_tier(
    *,
    total_memory_mb: int | None = None,
) -> str:
    """Classify host memory into ``low`` / ``mid`` / ``high`` tuning tiers.

    - ``low``  (<= 2.5 GiB): 1-2 GiB cloud VPS; prioritize lean RSS and zero swap.
    - ``mid``  (2.5-10 GiB or unknown): 4-8 GiB machines; balanced cache & mmap.
    - ``high`` (> 10 GiB): 16-32 GiB+ desktops/servers; maximize SQLite page cache,
      mmap coverage, and parallel reader concurrency so large databases stay hot.
    """
    ram_mb = _detect_total_memory_mb() if total_memory_mb is None else total_memory_mb
    if ram_mb is not None and ram_mb <= 2560:
        return "low"
    if ram_mb is not None and ram_mb > 10240:
        return "high"
    return "mid"


def _read_pool_capacity(
    *,
    total_memory_mb: int | None = None,
    cpu_count: int | None = None,
) -> int:
    """Return total concurrent read-only connections for the persistent LIFO pool."""
    cpus = max(1, int(_detect_cpu_count() if cpu_count is None else cpu_count))
    tier = _sqlite_hardware_tier(total_memory_mb=total_memory_mb)
    if tier == "low":
        return 2
    if tier == "high":
        return max(6, min(12, cpus))
    return max(3, min(6, cpus))


def _sqlite_connection_pragmas(
    *,
    role: str = "main",
    total_memory_mb: int | None = None,
    cpu_count: int | None = None,
) -> dict[str, Any]:
    """Return hardware-adaptive SQLite cache_size / temp_store / mmap_size PRAGMAs.

    Scales across three host memory tiers without crippling high-spec machines
    or risking OOM/swap thrashing on 1-2 GiB cloud servers:
    - Low  (<= 2.5 GiB):  8 MiB cache, mmap disabled (0), pool=2.
    - Mid  (4-8 GiB):    32 MiB cache, 256 MiB mmap, pool=3-6.
    - High (16 GiB+):    64 MiB cache, 512 MiB-1 GiB mmap, pool=6-12.
    """
    ram_mb = _detect_total_memory_mb() if total_memory_mb is None else total_memory_mb
    tier = _sqlite_hardware_tier(total_memory_mb=ram_mb)
    if tier == "low":
        return {
            "cache_size": -8192,
            "temp_store": "MEMORY",
            "mmap_size": 0,
            "tier": "low",
            "read_pool_size": _read_pool_capacity(total_memory_mb=ram_mb, cpu_count=cpu_count),
        }
    if tier == "high":
        # >= 20 GiB hosts can safely map up to 1 GiB so ~850 MiB production DBs
        # stay resident in OS page cache without ReadFile syscall churn.
        mmap_bytes = 1073741824 if (ram_mb is not None and ram_mb >= 20480) else 536870912
        return {
            "cache_size": -65536,
            "temp_store": "MEMORY",
            "mmap_size": mmap_bytes,
            "tier": "high",
            "read_pool_size": _read_pool_capacity(total_memory_mb=ram_mb, cpu_count=cpu_count),
        }
    return {
        "cache_size": -32768,
        "temp_store": "MEMORY",
        "mmap_size": 268435456,
        "tier": "mid",
        "read_pool_size": _read_pool_capacity(total_memory_mb=ram_mb, cpu_count=cpu_count),
    }


def _row_scalar_fields_match(row: Any, template: MemoryRecord) -> bool:
    """Return whether all non-counter columns of ``row`` still match ``template``."""
    subject = template.subject
    obj = template.object
    return (
        row_value(row, "content", "") == template.content
        and row_value(row, "visibility", "internal") == template.visibility
        and row_value(row, "lifecycle", "raw_event") == template.lifecycle
        and row_value(row, "validity_status", "active") == template.validity_status
        and row_value(row, "valid_from", "") == template.valid_from
        and row_value(row, "valid_to", "") == template.valid_to
        and row_value(row, "review_status", "auto") == template.review_status
        and row_value(row, "evidence", "") == template.evidence
        and row_value(row, "memory_type", "observation") == template.memory_type
        and row_value(row, "scope", "unknown") == template.scope
        and row_value(row, "session_id", "") == template.session_id
        and row_value(row, "platform", "") == template.platform
        and row_value(row, "message_id", "") == template.message_id
        and row_value(row, "group_id", "") == template.group_id
        and row_value(row, "sayability", "indirect") == template.sayability
        and row_value(row, "reality_level", "imported_summary") == template.reality_level
        and row_value(row, "owner_bot_id", "") == template.owner_bot_id
        and row_value(row, "subject_person_id", "") == template.subject_person_id
        and row_value(row, "identity_assurance", "") == template.identity_assurance
        and row_value(row, "durability", "normal") == template.durability
        and row_value(row, "sensitivity", "private") == template.sensitivity
        and row_value(row, "canonical_key", "") == template.canonical_key
        and row_value(row, "created_at", "") == template.created_at
        and row_value(row, "occurred_at", "") == template.occurred_at
        and row_value(row, "source_plugin", "memory_companion") == template.source_plugin
        and row_value(row, "import_batch_id", "") == template.import_batch_id
        and row_value(row, "content_fingerprint", "") == template.content_fingerprint
        and row_value(row, "supersedes_id", "") == template.supersedes_id
        and row_value(row, "subject_kind", "user") == subject.kind
        and row_value(row, "subject_id", "") == subject.id
        and row_value(row, "subject_name", "") == subject.name
        and row_value(row, "subject_role", "unknown") == subject.role
        and row_value(row, "object_kind", "user") == obj.kind
        and row_value(row, "object_id", "") == obj.id
        and row_value(row, "object_name", "") == obj.name
        and row_value(row, "object_role", "unknown") == obj.role
        and float(row_value(row, "confidence", 0.5) or 0.0) == template.confidence
        and float(row_value(row, "importance", 0.3) or 0.0) == template.importance
        and float(row_value(row, "salience", 0.3) or 0.0) == template.salience
        and int(row_value(row, "merged_count", 1) or 1) == template.merged_count
    )


class MemoryStoreUnavailableError(sqlite3.OperationalError):
    """The memory database cannot be opened for writing.

    SQLite reports every kind of "cannot open" as the same opaque
    ``unable to open database file``: a missing file, a read-only data
    directory, an antivirus/backup process holding the file, or a path that is
    no longer a database all look identical.  Callers used to surface that
    string as a bare HTTP 500, which tells the user nothing and hides whether
    the failure is transient or permanent.

    This error subclasses ``sqlite3.OperationalError`` so existing ``except``
    clauses keep working, and carries the diagnostics collected while the
    connection was being rebuilt (file presence/size, directory writability,
    the original SQLite error code and a human readable hint).
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = "",
        diagnostics: dict[str, Any] | None = None,
        original: BaseException | None = None,
    ):
        super().__init__(message)
        self.reason = clean_text(reason, 80)
        self.diagnostics = dict(diagnostics or {})
        self.original = original


def _timeline_time_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"COALESCE(julianday(NULLIF({prefix}occurred_at, '')), "
        f"julianday(NULLIF({prefix}created_at, '')), 0)"
    )


def _memory_time_sql(
    alias: str = "",
    *,
    include_updated: bool = False,
    include_valid_from: bool = False,
) -> str:
    prefix = f"{alias}." if alias else ""
    columns = (["valid_from"] if include_valid_from else []) + ["occurred_at"]
    if include_updated:
        columns.append("updated_at")
    columns.append("created_at")
    values = [f"julianday(NULLIF({prefix}{column}, ''))" for column in columns]
    return f"COALESCE({', '.join(values)}, 0)"


def _timeline_order_key(row: dict[str, Any]) -> tuple[float, str, str]:
    for value in (row.get("occurred_at"), row.get("created_at")):
        text = clean_text(value, 80)
        if not text:
            continue
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            timestamp = moment.astimezone(timezone.utc).timestamp()
            return timestamp, clean_text(row.get("created_at"), 80), clean_text(row.get("id"), 160)
        except (TypeError, ValueError, OverflowError):
            continue
    return float("-inf"), clean_text(row.get("created_at"), 80), clean_text(row.get("id"), 160)


class SharedTextCache:
    """Bounded, thread-safe text cache owned by the store.

    Consumers such as the retrieval engine are rebuilt per call, so a cache
    held on the instance only survives a single recall.  Keeping the entries
    here lets one invalidation broadcast drop them together with the other
    projections instead of leaving a copy that nobody can reach.
    """

    def __init__(self, max_entries: int = 4096) -> None:
        self._max_entries = max(1, int(max_entries or 1))
        self._entries: dict[Any, str] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> str | None:
        with self._lock:
            return self._entries.get(key)

    def put(self, key: Any, value: str) -> None:
        with self._lock:
            if len(self._entries) >= self._max_entries:
                self._entries.clear()
            self._entries[key] = value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# 向量二进制格式常量：默认 little-endian float32（标准精度，比旧版 float64 省 50%），
# 可选 float16（半精度省流，省 75%），自动兼容读取历史 float64 / float32 / float16 / JSON。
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

# H2：分量要按真实证据算，不是按关键词猜。
# 取样上限与情绪事件窗口保证一次刷新不会把整张表读进来，
# 也保证三年前的旧事不会无限期压着一个人现在的分量。
PERSON_WEIGHT_EVIDENCE_LIMIT = 400
PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS = 180.0
# 负面情绪事件：这些事件出现说明关系里有过真实裂缝（道歉与和好属于修复，不算负面；
# 被动回忆触发的 scar_touched 只是旧记忆浮现，不代表当下关系恶化）。
PERSON_WEIGHT_NEGATIVE_EVENTS = frozenset(
    {"hurt", "boundary", "external_negative"}
)
# 正面情绪事件：修复、亲近、被需要，都会让分量回升。
PERSON_WEIGHT_POSITIVE_EVENTS = frozenset(
    {
        "apology",
        "comfort",
        "praise",
        "warm_memory",
        "intimacy",
        "play",
        "vulnerable_resonance",
        "comfort_need",
    }
)


def _pack_embedding_vector(values: list[float], *, precision: str = DEFAULT_VECTOR_PRECISION) -> bytes:
    """把向量按指定精度（float32 / float16 / float64）序列化为二进制 bytes。"""
    floats = [float(item) for item in values if isinstance(item, (int, float))]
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
    return struct.pack(f"<{len(floats)}{fmt_char}", *floats)


def _unpack_embedding_vector(raw: Any, *, dimension: int = 0) -> list[float]:
    """自动识别 float64 / float32 / float16 二进制或历史 JSON 文本并反序列化为 float 列表。"""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        payload = bytes(raw)
        if not payload:
            return []
        if dimension > 0:
            detected = detect_embedding_blob_precision(len(payload), dimension)
            if not detected:
                return []
            fmt_char, _ = _VECTOR_PRECISION_SPEC[detected]
            return list(struct.unpack(f"<{dimension}{fmt_char}", payload))
        # Legacy dimension-less caller fallback: prefer float32, else float16.
        if len(payload) % 4 == 0:
            count = len(payload) // 4
            return list(struct.unpack(f"<{count}f", payload))
        if len(payload) % 2 == 0:
            count = len(payload) // 2
            return list(struct.unpack(f"<{count}e", payload))
        return []
    if isinstance(raw, str) and raw:
        payload = json_loads(raw, [])
        if isinstance(payload, list):
            vector: list[float] = []
            for item in payload:
                try:
                    vector.append(float(item))
                except Exception:
                    return []
            return vector
    return []


def _normalize_embedding_vector_values(values: list[float]) -> list[float]:
    """对向量做 L2 归一化，供候选缓存一次性归一化，避免每次召回重复计算。"""
    if not values or not all(math.isfinite(value) for value in values):
        return []
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm <= 0:
        return []
    return [value / norm for value in values]


from .summary_batches import SummaryBatchStore


class MemoryStore(SummaryBatchStore):
    EMBEDDING_CANDIDATE_CACHE_MAX = 64
    MAINTENANCE_REPAIR_BATCH_SIZE = 200
    MAINTENANCE_FINGERPRINT_REPAIR_VERSION = "v1"
    MEMORY_ATOM_BACKFILL_VERSION = "v1"
    SCHEMA_VERSION = "memory-atom-v2"
    # Redaction is idempotent but scanning the whole history at every startup
    # is needlessly expensive for large installations.  Bump this when the
    # storage redaction rules change so existing data gets one fresh pass.
    MAINTENANCE_REPAIR_BATCH_SIZE = 200
    MAINTENANCE_FINGERPRINT_REPAIR_VERSION = "v1"
    MEMORY_ATOM_BACKFILL_VERSION = "v1"
    SENSITIVE_REDACTION_VERSION = "storage-redaction-v1"
    # A reopen can lose a race with antivirus/backup/sync tools that hold the
    # database file for a moment; one attempt made recovery look random.
    DATABASE_RECOVERY_OPEN_ATTEMPTS = 3
    DATABASE_RECOVERY_OPEN_BACKOFF_SECONDS = (0.05, 0.2, 0.5)
    # 2.3.7 给旧库补一次"轻重"：不够格的保持原样，够格的钉住，一条都不删。
    MEMORY_TIER_BACKFILL_VERSION = "memory-tier-v1"
    MEMORY_TIER_BACKFILL_CHUNK = 500

    PROFILE_MEMORY_TYPES = frozenset({"user_profile", "user_preference", "user_habit"})

    PROFILE_RULE_EXTRACTORS = frozenset({"rule_v1", "rule_v2"})

    PROFILE_RULE_PORTRAIT_VERSIONS = frozenset(
        {"req036.rule.v1", "req036.rule.v2"}
    )

    # Keep storage-only archive references out of every recall index while
    # retaining the rows for the dedicated Bot Personal profile bridge.
    def _recallable_memory_sql(self, alias: str = "") -> str:
        """可索引的召回判定（S4）。

        以前这里是 `lower(content) NOT LIKE 'bot personal archive reference [%]'`：
        函数作用在列上，任何索引都用不上，于是每个调用点都要拼一次字符串，
        全表扫描也躲不掉。现在归档引用由 `is_archive_ref` 生成列预先算好，
        谓词退化成普通的整数比较，配合索引可以直接走索引。

        只读连接打开的是还没跑过迁移的老库时（`initialize` 只读分支不做 ALTER），
        谓词退回旧写法，保证快照/离线工具不因缺列而报错。
        """
        normalized_alias = clean_text(alias, 40)
        prefix = f"{normalized_alias}." if normalized_alias else ""
        if self._memory_archive_ref_available_sync():
            return (
                f"{prefix}source_plugin != 'bot_personal_bridge' AND "
                f"{prefix}is_archive_ref = 0"
            )
        return (
            f"{prefix}source_plugin != 'bot_personal_bridge' AND "
            f"lower({prefix}content) NOT LIKE 'bot personal archive reference [%]'"
        )

    def _memory_archive_ref_available_sync(self) -> bool:
        """探测一次 `memories.is_archive_ref` 是否存在，结果缓存。"""
        available = self._archive_ref_column_available
        if available is not None:
            return available
        try:
            # 必须用 table_xinfo：table_info 不返回 VIRTUAL 生成列（hidden=2）。
            available = bool(
                self._conn.execute(
                    "SELECT 1 FROM pragma_table_xinfo('memories') "
                    "WHERE name='is_archive_ref'"
                ).fetchone()
            )
        except sqlite3.Error:
            available = False
        self._archive_ref_column_available = available
        return available

    RECALLABLE_MEMORY_VIEW = "recallable_memories"

    def _ensure_memory_archive_ref_column_sync(self) -> None:
        """S4：老库补生成列 + 索引；新库已在建表语句里带上了。

        VIRTUAL 生成列不重写数据、不占存储，只影响读取时的表达式求值，
        所以对 8000 行的老库也是瞬间完成。
        """
        # PRAGMA table_info 不返回 VIRTUAL 生成列（hidden=2），这里必须用 xinfo，
        # 否则新库里建表语句已经带了列，还会再 ALTER 一次直接 duplicate column。
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_xinfo(memories)").fetchall()
        }
        if "is_archive_ref" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE memories ADD COLUMN is_archive_ref INTEGER "
                    "GENERATED ALWAYS AS (CASE WHEN lower(content) LIKE "
                    "'bot personal archive reference [%]' THEN 1 ELSE 0 END) VIRTUAL"
                )
            except sqlite3.OperationalError as exc:
                # 并发/旧 schema 缓存导致的重复列不算失败，索引照样补。
                if "duplicate column name" not in str(exc).lower():
                    raise
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_archive_ref "
            "ON memories(is_archive_ref, source_plugin)"
        )
        time_no_updated_sql = _memory_time_sql(include_updated=False)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_archive_time_order_nullif "
            f"ON memories(is_archive_ref, {time_no_updated_sql} DESC)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_archive_importance_time_nullif "
            f"ON memories(is_archive_ref, importance DESC, {time_no_updated_sql} DESC)"
        )
        self._archive_ref_column_available = True

    def _memory_timeline_ref_available_sync(self) -> bool:
        """探测一次 `memories.has_timeline_ref` 是否存在，结果缓存。"""
        available = self._timeline_ref_column_available
        if available is not None:
            return available
        try:
            available = bool(
                self._conn.execute(
                    "SELECT 1 FROM pragma_table_xinfo('memories') "
                    "WHERE name='has_timeline_ref'"
                ).fetchone()
            )
        except sqlite3.Error:
            available = False
        self._timeline_ref_column_available = available
        return available

    def _ensure_memory_timeline_ref_column_sync(self) -> None:
        """S5：老库补 has_timeline_ref 生成列 + 部分索引。

        时间线引用（metadata 里的 tl_ 事件 id）以前要 SELECT 全表再逐行 json.loads，
        8000 行就是 8000 次解析。生成列把「这行到底有没有时间线引用」变成整数，
        查询侧先 WHERE has_timeline_ref=1 走部分索引，只解析真正可能是引用的行。
        """
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_xinfo(memories)").fetchall()
        }
        if "has_timeline_ref" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE memories ADD COLUMN has_timeline_ref INTEGER "
                    "GENERATED ALWAYS AS (CASE WHEN metadata LIKE '%\"tl_%' "
                    "OR metadata LIKE '%timeline:tl_%' THEN 1 ELSE 0 END) VIRTUAL"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_timeline_ref "
            "ON memories(has_timeline_ref) WHERE has_timeline_ref = 1"
        )
        self._timeline_ref_column_available = True

    def _initialize_recallable_memory_view(self) -> None:
        """Expose the recall filter as a view so no query can omit it.

        ``_recallable_memory_sql`` returns a bare predicate that every caller
        has to remember to splice into its own ``WHERE`` clause, which is why
        list-style queries silently drifted away from recall queries.  The
        view carries the same rule at the data entry point instead, and is
        recreated only when its stored SQL differs from the code predicate.
        """
        expected_sql = (
            f"CREATE VIEW {self.RECALLABLE_MEMORY_VIEW} AS "
            f"SELECT * FROM memories WHERE {self._recallable_memory_sql()}"
        )
        existing = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='view' AND name=?",
            (self.RECALLABLE_MEMORY_VIEW,),
        ).fetchone()
        if existing is not None and str(existing["sql"] or "").strip() == expected_sql:
            return
        self._conn.execute(f"DROP VIEW IF EXISTS {self.RECALLABLE_MEMORY_VIEW}")
        self._conn.execute(expected_sql)

    PROFILE_SINGLE_VALUE_DIMENSIONS = frozenset(
        {
            "preferred_address",
            "name",
            "birthday",
            "birth_date",
            "occupation",
            "profession",
            "education",
            "major",
            "zodiac",
            "zodiac_or_blood_type",
            "blood_type",
        }
    )

    def __init__(
        self,
        db_path: Path,
        *,
        read_only: bool = False,
        performance_plan: MemoryPerformancePlan | None = None,
        plugin_version: str = "",
        backup_max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
        backup_retention_days: int = DEFAULT_RETENTION_DAYS,
        backup_dir: str = "",
    ):
        self.db_path = Path(db_path)
        self._read_only = bool(read_only)
        self._performance_plan: MemoryPerformancePlan | None = performance_plan
        self._plugin_version: str = clean_text(plugin_version, 64)
        self._backup_max_total_mb: int = max(0, int(backup_max_total_mb))
        self._backup_retention_days: int = max(0, int(backup_retention_days))
        self._default_backups_dir: Path = self.db_path.parent / "backups"
        self._configured_backup_dir: str = ""
        self.backup_manager = BackupManager(
            self._default_backups_dir,
            db_stem=self.db_path.stem,
        )
        if str(backup_dir or "").strip():
            try:
                validated_dir = validate_custom_backup_dir(
                    str(backup_dir),
                    db_path=self.db_path,
                    check_writable=False,
                )
                if validated_dir is not None:
                    self._configured_backup_dir = str(validated_dir)
                    self.backup_manager = BackupManager(
                        validated_dir,
                        db_stem=self.db_path.stem,
                    )
            except ValueError as exc:
                logger.warning(
                    "[MemoryCompanion] 自定义备份目录无效，已回退默认 backups/ 目录: %s",
                    exc,
                )
        if self._read_only:
            if not self.db_path.is_file():
                raise FileNotFoundError(
                    f"memory database does not exist: {self.db_path}"
                )
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_connection()
        self._lock = threading.RLock()
        # 专用只读连接（WAL 下与主连接写入真正并行）：候选加载等纯读操作
        # 不再排队等主连接写锁，对应 optimization_plan.md §6.1。
        self._read_conn: sqlite3.Connection | None = None
        self._read_lock = threading.RLock()
        # 硬件自适应常驻 LIFO 只读连接池：低配 1-2G 保持 2 路瘦身，中高配扩展至 4-12 路，
        # 面板并发 10+ GET 突发时零排队且完全不与主写锁或 live timeline/vector 读连接争抢。
        self._read_pool_max: int = self._effective_read_pool_capacity()
        self._read_pool_idle: list[sqlite3.Connection] = []
        self._read_pool_all: set[sqlite3.Connection] = set()
        self._read_pool_conn_gen: dict[sqlite3.Connection, int] = {}
        self._read_pool_generation: int = 0
        self._read_pool_creating: int = 0
        self._read_pool_cond = threading.Condition()
        self._buckets_cache_lock = threading.Lock()
        self._buckets_cache: dict[tuple[str, bool, bool], list[dict[str, Any]]] = {}
        # 近期时间线单独使用连接，避免与候选读取共用同一把线程锁。
        self._timeline_read_conn: sqlite3.Connection | None = None
        self._timeline_read_lock = threading.RLock()
        # 向量扫描同样单独使用连接：它和候选包在 retrieval._rank_candidates 里
        # 由 asyncio.gather 同时发起，共用一个连接就只能排队（实测两段锁窗口
        # 首尾相接、零重叠，每轮白付约 1 秒）。WAL 下第三条读连接看到的仍是
        # 一致快照，语义不变。
        self._vector_read_conn: sqlite3.Connection | None = None
        self._vector_read_lock = threading.RLock()
        # 向量快照缓存的字节预算。None = 用 core.vector_search.CACHE_BYTES 默认值；
        # service 启动时按 retrieval_advanced.vector_snapshot_cache_mb 注入。
        self.vector_snapshot_cache_bytes: int | None = None
        # 向量存储与内存精度：float32（标准精度，默认）或 float16（半精度省流）。
        self.vector_storage_precision: str = DEFAULT_VECTOR_PRECISION
        # FTS5 是否使用 rowid=memories.rowid 绑定模式（v2 contentless/rowid 架构）。
        self._fts_uses_rowid: bool = True
        # S4：is_archive_ref 生成列是否可用。None = 还没探测（只读库打不开迁移），
        # False 时谓词退回旧的 lower(content) LIKE，老库/只读快照仍可查询。
        self._archive_ref_column_available: bool | None = None
        # S5：has_timeline_ref 生成列是否可用（口径同上）。
        self._timeline_ref_column_available: bool | None = None
        self._operation_condition = threading.Condition()
        self._active_tracked_operations = 0
        self._operation_waiters = 0
        self._operation_owner_stack = ""
        self._record_operation_stacks = False
        self._closing = False
        self._closed = False
        self._fts_enabled = False
        self._knowledge_trgm_enabled = False
        self._source_fts_enabled = False
        self._savepoint_counter = 0
        self._embedding_candidate_cache_revision = ""
        self._embedding_candidate_cache: dict[
            tuple[str, bool, int],
            list[tuple[MemoryRecord, list[float], str]],
        ] = {}
        self._vector_search_lock = threading.RLock()
        self._vector_search_cache: dict[tuple, Any] = {}
        self._vector_corpus_cache: dict[tuple, Any] = {}
        self._vector_cache_sync_sig: Any = None
        self._vector_warmup_lock = threading.Lock()
        self._vector_warmup_tasks: dict[tuple, tuple[asyncio.Task[Any], threading.Event]] = {}
        self._acl_feature_override_cache: dict[
            tuple[str, str], tuple[bool | None, bool | None]
        ] = {}
        # `memory_acl_policies` is administrator configuration: one row per
        # window, no hot writes.  The in-process projection above is therefore
        # authoritative for the synchronous hot path, refreshed by the write
        # path after its transaction commits and reconciled in the background.
        self._acl_projection_pending: dict[
            tuple[str, str], tuple[bool | None, bool | None]
        ] = {}
        self._acl_projection_lock = threading.Lock()
        self._acl_projection_revision = ""
        self._cache_invalidation_lock = threading.Lock()
        self._cache_invalidation_callbacks: dict[str, Callable[[], None]] = {}
        self.haystack_cache = SharedTextCache(4096)
        self._last_wal_health: dict[str, Any] = {}
        self._last_database_error: dict[str, Any] = {}
        self._last_recovery_failure: dict[str, Any] = {}
        self._database_recovery_attempts = 0
        self._database_recovery_successes = 0
        # Set once ``initialize`` proved the file really is our schema.  A
        # reconnect must never adopt a fresh/foreign file just because SQLite
        # happily created an empty database at the same path.
        self._schema_ready = False
        self.last_schema_backup_path = ""

    def _effective_sqlite_pragmas(self, *, role: str) -> dict[str, Any]:
        plan = getattr(self, "_performance_plan", None)
        if plan is not None:
            return plan.sqlite_pragmas()
        pragmas = _sqlite_connection_pragmas(role=role)
        pragmas.setdefault("synchronous", "NORMAL")
        return pragmas

    def _effective_read_pool_capacity(self) -> int:
        plan = getattr(self, "_performance_plan", None)
        if plan is not None:
            return max(1, int(plan.sqlite_read_pool_size))
        return _read_pool_capacity()

    def _apply_memory_pragmas(self, connection: sqlite3.Connection, *, role: str) -> None:
        pragmas = self._effective_sqlite_pragmas(role=role)
        statements = [
            f"PRAGMA cache_size={int(pragmas['cache_size'])}",
            f"PRAGMA temp_store={pragmas['temp_store']}",
            f"PRAGMA mmap_size={int(pragmas['mmap_size'])}",
        ]
        if role == "main" and not self._read_only:
            sync_mode = str(pragmas.get("synchronous", "NORMAL") or "NORMAL").upper()
            if sync_mode not in {"NORMAL", "FULL"}:
                sync_mode = "NORMAL"
            statements.append(f"PRAGMA synchronous={sync_mode}")
        for statement in statements:
            try:
                connection.execute(statement)
            except sqlite3.OperationalError:
                pass

    def apply_performance_plan(self, plan: MemoryPerformancePlan) -> dict[str, Any]:
        """Hot-reload SQLite PRAGMAs and roll over LIFO read-pool generation safely."""
        self._performance_plan = plan
        self.vector_storage_precision = plan.vector_precision
        if not self._closed:
            with self._lock:
                if not self._closed:
                    self._apply_memory_pragmas(self._conn, role="main")
            for conn_attr, lock_attr in (
                ("_read_conn", "_read_lock"),
                ("_timeline_read_conn", "_timeline_read_lock"),
                ("_vector_read_conn", "_vector_read_lock"),
            ):
                lock = getattr(self, lock_attr)
                with lock:
                    conn = getattr(self, conn_attr, None)
                    if conn is not None and not self._closed:
                        self._apply_memory_pragmas(conn, role="read")

        idle_to_close: list[sqlite3.Connection] = []
        with self._read_pool_cond:
            self._read_pool_max = max(1, int(plan.sqlite_read_pool_size))
            self._read_pool_generation += 1
            new_generation = self._read_pool_generation
            idle_to_close = list(self._read_pool_idle)
            self._read_pool_idle.clear()
            for conn in idle_to_close:
                self._read_pool_all.discard(conn)
                self._read_pool_conn_gen.pop(conn, None)
            self._read_pool_cond.notify_all()
        for conn in idle_to_close:
            try:
                conn.close()
            except sqlite3.Error:
                pass

        return {
            "read_pool_generation": new_generation,
            "read_pool_max": self._read_pool_max,
            "idle_connections_recycled": len(idle_to_close),
            "cache_size_mb": plan.sqlite_cache_size_mb,
            "mmap_size_mb": plan.sqlite_mmap_size_mb,
            "synchronous": plan.sqlite_synchronous,
            "vector_precision": plan.vector_precision,
        }

    def _open_connection(self) -> sqlite3.Connection:
        database = str(self.db_path)
        uri = False
        if self._read_only:
            database = f"{self.db_path.resolve().as_uri()}?mode=ro"
            uri = True
        connection = sqlite3.connect(
            database,
            timeout=3.0,
            check_same_thread=False,
            uri=uri,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=3000")
        if not self._read_only:
            connection.execute("PRAGMA wal_autocheckpoint=500")
            try:
                connection.execute(f"PRAGMA analysis_limit={DEFAULT_SQLITE_ANALYSIS_LIMIT}")
            except sqlite3.OperationalError:
                pass
        self._apply_memory_pragmas(connection, role="main")
        return connection

    def _open_dedicated_read_connection(self) -> sqlite3.Connection:
        """Open one worker-thread-shared read-only connection.

        Every dedicated reader (candidate bundle, timeline, vector scan) is a
        plain ``mode=ro`` handle with memory-adaptive cache/temp/mmap settings;
        only the owning attribute and its lock differ.
        """
        conn = sqlite3.connect(
            f"{self.db_path.resolve().as_uri()}?mode=ro",
            timeout=3.0,
            check_same_thread=False,
            uri=True,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=3000")
        self._apply_memory_pragmas(conn, role="read")
        return conn

    def _ensure_read_connection(self) -> sqlite3.Connection:
        """Lazily open a dedicated read-only connection.

        Under WAL this reader runs concurrently with the main connection's
        writes, so pure-read paths (candidate loading) stop queueing behind
        the main write lock. Read-only stores simply reuse the main
        connection, which is already opened with mode=ro.
        """
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            return self._conn
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        conn = self._read_conn
        if conn is None:
            with self._read_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                conn = self._read_conn
                if conn is None:
                    conn = self._open_dedicated_read_connection()
                    self._read_conn = conn
        return conn

    def _read_connection_for_bundle(self) -> tuple[sqlite3.Connection, threading.RLock]:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            return self._conn, self._lock
        return self._ensure_read_connection(), self._read_lock

    def _ensure_timeline_read_connection(self) -> sqlite3.Connection:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            return self._conn
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        conn = self._timeline_read_conn
        if conn is None:
            with self._timeline_read_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                conn = self._timeline_read_conn
                if conn is None:
                    conn = self._open_dedicated_read_connection()
                    self._timeline_read_conn = conn
        return conn

    def _timeline_read_connection(self) -> tuple[sqlite3.Connection, threading.RLock]:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            return self._conn, self._lock
        return self._ensure_timeline_read_connection(), self._timeline_read_lock

    def _ensure_vector_read_connection(self) -> sqlite3.Connection:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            return self._conn
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        conn = self._vector_read_conn
        if conn is None:
            with self._vector_read_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                conn = self._vector_read_conn
                if conn is None:
                    conn = self._open_dedicated_read_connection()
                    self._vector_read_conn = conn
        return conn

    def _vector_read_connection(self) -> tuple[sqlite3.Connection, threading.RLock]:
        """Reader pair for the exact embedding scan.

        Must stay distinct from ``_read_connection_for_bundle``: the candidate
        bundle and the vector scan are started together by ``asyncio.gather``
        in ``retrieval._rank_candidates``, so sharing one connection/lock
        serializes them (observed: lock windows [28..886ms] then
        [904..2437ms] with zero overlap, ~1.2s wasted per turn). Read-only
        stores keep reusing the main connection, which is already ``mode=ro``.
        """
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            return self._conn, self._lock
        return self._ensure_vector_read_connection(), self._vector_read_lock

    def _acquire_pooled_read_conn_sync(self) -> sqlite3.Connection:
        """Check out a warm read-only connection from the bounded LIFO overflow pool."""
        while True:
            should_open = False
            open_gen = 0
            stale_conn: sqlite3.Connection | None = None
            with self._read_pool_cond:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                extra_cap = max(1, int(getattr(self, "_read_pool_max", 2) or 2) - 1)
                if self._read_pool_idle:
                    candidate = self._read_pool_idle.pop()
                    if self._read_pool_conn_gen.get(candidate) == self._read_pool_generation:
                        return candidate
                    self._read_pool_all.discard(candidate)
                    self._read_pool_conn_gen.pop(candidate, None)
                    stale_conn = candidate
                elif len(self._read_pool_all) + self._read_pool_creating < extra_cap:
                    open_gen = self._read_pool_generation
                    self._read_pool_creating += 1
                    should_open = True
                else:
                    self._read_pool_cond.wait(timeout=0.05)
                    continue
            if stale_conn is not None:
                try:
                    stale_conn.close()
                except sqlite3.Error:
                    pass
                continue
            if should_open:
                try:
                    conn = self._open_dedicated_read_connection()
                except BaseException:
                    with self._read_pool_cond:
                        self._read_pool_creating = max(0, self._read_pool_creating - 1)
                        self._read_pool_cond.notify()
                    raise
                discard_stale = False
                with self._read_pool_cond:
                    self._read_pool_creating = max(0, self._read_pool_creating - 1)
                    if self._closed:
                        self._read_pool_cond.notify_all()
                        try:
                            conn.close()
                        except sqlite3.Error:
                            pass
                        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                    if open_gen != self._read_pool_generation:
                        discard_stale = True
                        self._read_pool_cond.notify()
                    else:
                        self._read_pool_all.add(conn)
                        self._read_pool_conn_gen[conn] = open_gen
                        return conn
                if discard_stale:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

    def _release_pooled_read_conn_sync(
        self,
        conn: sqlite3.Connection,
        *,
        broken: bool = False,
    ) -> None:
        close_now = broken
        with self._read_pool_cond:
            conn_gen = self._read_pool_conn_gen.get(conn)
            if self._closed or broken or conn_gen != self._read_pool_generation:
                self._read_pool_all.discard(conn)
                self._read_pool_conn_gen.pop(conn, None)
                close_now = True
            else:
                self._read_pool_idle.append(conn)
            self._read_pool_cond.notify()
        if close_now:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _close_read_pool_sync(self) -> None:
        with self._read_pool_cond:
            self._read_pool_generation += 1
            to_close = list(self._read_pool_idle)
            self._read_pool_idle.clear()
            for conn in to_close:
                self._read_pool_all.discard(conn)
                self._read_pool_conn_gen.pop(conn, None)
            self._read_pool_cond.notify_all()
        for conn in to_close:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def _read_conn_sync(self):
        """Yield a non-blocking read-only connection from the persistent LIFO pool.

        - Preserves read-your-own-writes when the calling thread has an open
          uncommitted transaction on ``self._conn``.
        - Uses ``_read_conn`` (slot #0) under ``_read_lock`` when immediately free,
          keeping the hottest page cache warm under light load.
        - On concurrent bursts (e.g. parallel dashboard GETs or multi-group hooks),
          immediately checks out additional persistent ``mode=ro`` handles from
          the hardware-scaled LIFO pool without queueing behind ``_read_lock``,
          ``_timeline_read_lock``, ``_vector_read_lock``, or main ``self._lock``.
        """
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._lock.acquire(blocking=False):
                try:
                    if self._closed:
                        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                    yield self._conn
                finally:
                    self._lock.release()
                return
            if self.db_path.is_file():
                conn = self._acquire_pooled_read_conn_sync()
                broken = False
                try:
                    yield conn
                except sqlite3.DatabaseError:
                    broken = True
                    raise
                finally:
                    self._release_pooled_read_conn_sync(conn, broken=broken)
                return
            with self._lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                yield self._conn
            return
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        if self._lock.acquire(blocking=False):
            try:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                if self._conn.in_transaction:
                    yield self._conn
                    return
            finally:
                self._lock.release()
        if self._read_lock.acquire(blocking=False):
            try:
                conn, _lock = self._read_connection_for_bundle()
                yield conn
            finally:
                self._read_lock.release()
            return
        conn = self._acquire_pooled_read_conn_sync()
        broken = False
        try:
            yield conn
        except sqlite3.DatabaseError:
            broken = True
            raise
        finally:
            self._release_pooled_read_conn_sync(conn, broken=broken)

    @staticmethod
    def _is_database_path_error(error: BaseException) -> bool:
        if not isinstance(error, sqlite3.OperationalError):
            return False
        if isinstance(error, MemoryStoreUnavailableError):
            # Already diagnosed: the reconnect was attempted and reported.
            # Retrying it again would just multiply the wait.
            return False
        message = str(error).strip().lower()
        return "unable to open database file" in message or "cannot open database" in message

    @staticmethod
    def _directory_is_writable(path: Path) -> bool:
        """Prove writability by creating a file, not by trusting ``os.access``.

        ``os.access`` returns the advisory bits and lies on Windows for
        inherited/deny ACEs, which is exactly the situation that makes SQLite
        report "unable to open database file" in the first place.
        """
        try:
            fd, probe = tempfile.mkstemp(prefix=".memory-write-probe-", dir=str(path))
        except OSError:
            return False
        try:
            os.close(fd)
            os.unlink(probe)
        except OSError:
            return False
        return True

    def _database_open_diagnostics_sync(self, error: BaseException | None = None) -> dict[str, Any]:
        """Collect everything needed to explain a failed database open."""
        snapshot = self._database_file_snapshot()
        directory = self.db_path.parent
        directory_exists = directory.is_dir()
        directory_writable = self._directory_is_writable(directory) if directory_exists else False
        message = clean_text(error, 500) if error is not None else ""
        lowered = message.lower()
        if not directory_exists:
            reason = "database_directory_missing"
            hint = f"记忆库目录不存在：{directory}。请检查数据目录是否被移动或删除。"
        elif not snapshot["db_exists"]:
            reason = "database_file_missing"
            hint = (
                f"记忆库文件不存在：{self.db_path}。"
                "请从备份恢复 memory_companion.db 后重启插件；插件不会用空库覆盖真实记忆。"
            )
        elif not directory_writable:
            reason = "database_directory_not_writable"
            hint = (
                f"记忆库目录不可写：{directory}。"
                "常见原因是目录权限被改、被设为只读，或被同步盘/杀毒软件的文件夹保护接管。"
            )
        elif "readonly" in lowered or "read-only" in lowered:
            reason = "database_readonly"
            hint = f"记忆库文件是只读的：{self.db_path}。请去掉只读属性或修正文件权限后重试。"
        elif "locked" in lowered or "busy" in lowered:
            reason = "database_locked"
            hint = f"记忆库被其它进程占用：{self.db_path}。请关闭占用该文件的备份/同步/扫描工具后重试。"
        elif "not a database" in lowered or "malformed" in lowered:
            reason = "database_not_a_database"
            hint = f"记忆库文件不是有效的 SQLite 数据库：{self.db_path}。请从备份恢复该文件。"
        else:
            reason = "database_open_failed"
            hint = (
                f"无法打开记忆库：{self.db_path}（{message or 'unknown error'}）。"
                f"数据目录可写={directory_writable}，库文件={snapshot['db_bytes']} 字节。"
            )
        return {
            "recorded_at": utc_now(),
            "db_path": str(self.db_path),
            "db_path_exists": snapshot["db_exists"],
            "db_bytes": snapshot["db_bytes"],
            "wal_bytes": snapshot["wal_bytes"],
            "shm_bytes": snapshot["shm_bytes"],
            "directory": str(directory),
            "directory_exists": directory_exists,
            "directory_writable": directory_writable,
            "message": message,
            "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
            "sqlite_errorname": clean_text(getattr(error, "sqlite_errorname", ""), 80),
            "reason": reason,
            "hint": hint,
        }

    def _database_unavailable_error(
        self,
        error: BaseException | None,
        *,
        reason: str = "",
        attempts: int = 0,
    ) -> MemoryStoreUnavailableError:
        diagnostics = self._database_open_diagnostics_sync(error)
        diagnostics["recovery_attempts"] = max(0, int(attempts))
        resolved_reason = reason or clean_text(diagnostics.get("reason"), 80) or "database_open_failed"
        hint = clean_text(diagnostics.get("hint"), 600)
        detail = clean_text(error, 300) if error is not None else ""
        message = f"记忆库暂时无法写入（{detail or resolved_reason}）"
        if hint:
            message = f"{message}。{hint}"
        return MemoryStoreUnavailableError(
            message,
            reason=resolved_reason,
            diagnostics=diagnostics,
            original=error,
        )

    def _open_verified_connection_sync(self) -> sqlite3.Connection:
        """Open a replacement connection and verify it is still our database."""
        replacement = self._open_connection()
        try:
            replacement.execute("PRAGMA journal_mode=WAL")
            replacement.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            if self._schema_ready and not self._connection_has_table(replacement, "memories"):
                raise MemoryStoreUnavailableError(
                    f"记忆库文件里没有 memories 表，已放弃用它替换当前连接：{self.db_path}",
                    reason="database_schema_missing",
                    diagnostics=self._database_open_diagnostics_sync(),
                )
        except BaseException:
            replacement.close()
            raise
        return replacement

    @staticmethod
    def _connection_has_table(connection: sqlite3.Connection, table: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        return row is not None

    def _recover_connection_sync(self) -> None:
        """Replace a broken connection without ever creating an empty database.

        A single reopen is not enough on Windows: antivirus/backup/sync tools
        hold the database file for a few hundred milliseconds at a time, and a
        reopen attempted inside that window fails with the very same
        "unable to open database file".  That is why "retry once" looked like a
        random failure to users.  Retry with a short backoff instead, and if it
        still fails, raise a diagnosable error that names the real cause.
        """
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("memory database is closed")
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.db_path.is_file():
                raise self._database_unavailable_error(None, reason="database_file_missing")
            backoff = self.DATABASE_RECOVERY_OPEN_BACKOFF_SECONDS
            last_error: BaseException | None = None
            for attempt in range(1, self.DATABASE_RECOVERY_OPEN_ATTEMPTS + 1):
                try:
                    replacement = self._open_verified_connection_sync()
                    break
                except MemoryStoreUnavailableError:
                    raise
                except (sqlite3.Error, OSError) as error:
                    last_error = error
                    if attempt >= self.DATABASE_RECOVERY_OPEN_ATTEMPTS:
                        raise self._database_unavailable_error(
                            error,
                            attempts=attempt,
                        ) from error
                    time.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
            else:  # pragma: no cover - the loop always breaks or raises
                raise self._database_unavailable_error(last_error)
            previous = self._conn
            self._conn = replacement
            try:
                previous.close()
            except sqlite3.Error:
                pass
        with self._buckets_cache_lock:
            self._buckets_cache.clear()
        self._close_read_pool_sync()

    def _run_with_database_recovery_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return operation(*args, **kwargs)
        except sqlite3.OperationalError as error:
            if not self._is_database_path_error(error):
                raise
            self._database_recovery_attempts += 1
            error_details = {
                "recorded_at": utc_now(),
                "message": clean_text(error, 500),
                "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
                "sqlite_errorname": clean_text(getattr(error, "sqlite_errorname", ""), 80),
                **self._database_file_snapshot(),
            }
            self._last_database_error = dict(error_details)
            try:
                health = self._wal_health_sync(checkpoint=False)
            except Exception as health_error:
                health = {
                    "health_error": clean_text(health_error, 500),
                    **self._database_file_snapshot(),
                }
            self._last_wal_health = {
                **health,
                "last_database_error": dict(error_details),
                "database_recovery_attempts": self._database_recovery_attempts,
                "database_recovery_successes": self._database_recovery_successes,
            }
            with self._lock:
                if self._conn.in_transaction:
                    self._conn.rollback()
            try:
                self._recover_connection_sync()
            except BaseException as recovery_error:
                failure = {
                    "recorded_at": utc_now(),
                    "operation": clean_text(getattr(operation, "__name__", ""), 120),
                    "sqlite_error": clean_text(error, 500),
                    "recovery_error": clean_text(recovery_error, 800),
                    "reason": clean_text(getattr(recovery_error, "reason", ""), 80)
                    or "database_unavailable",
                    "diagnostics": dict(
                        getattr(recovery_error, "diagnostics", {}) or self._database_file_snapshot()
                    ),
                    "database_recovery_attempts": self._database_recovery_attempts,
                }
                self._last_recovery_failure = failure
                self._last_wal_health = {
                    **self._last_wal_health,
                    "last_recovery_failure": dict(failure),
                }
                logger.warning(
                    "[MemoryCompanion] 记忆库连接重建失败 operation=%s reason=%s: %s",
                    failure["operation"] or "unknown",
                    failure["reason"],
                    failure["recovery_error"],
                )
                raise
            self._database_recovery_successes += 1
            # The standing failure is over; keep it only in the error history.
            self._last_recovery_failure = {}
            return operation(*args, **kwargs)

    async def _run_recoverable_database_operation(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._run_with_database_recovery_sync,
            operation,
            *args,
            **kwargs,
        )

    def _guard_operation_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a SQLite operation while participating in the close barrier."""
        with self._operation_condition:
            if self._closing or self._closed:
                raise sqlite3.OperationalError("database is closing")
            self._active_tracked_operations += 1
            self._operation_owner_stack = (
                "".join(traceback.format_stack(limit=8))
                if self._record_operation_stacks
                else ""
            )
        try:
            return operation(*args, **kwargs)
        finally:
            with self._operation_condition:
                self._active_tracked_operations -= 1
                self._operation_owner_stack = ""
                if self._operation_waiters:
                    self._operation_condition.notify_all()

    async def _run_tracked_operation(
        self,
        operation: Any,
        *args: Any,
        closed_result: Any = None,
    ) -> Any:
        """Keep a queued executor write alive until store shutdown can flush it."""

        with self._operation_condition:
            if self._closing or self._closed:
                return closed_result
            self._active_tracked_operations += 1

        def run() -> Any:
            try:
                return operation(*args)
            finally:
                with self._operation_condition:
                    self._active_tracked_operations -= 1
                    self._operation_condition.notify_all()

        try:
            future = asyncio.get_running_loop().run_in_executor(None, run)
        except BaseException:
            with self._operation_condition:
                self._active_tracked_operations -= 1
                self._operation_condition.notify_all()
            raise
        return await asyncio.shield(future)

    def _database_file_snapshot(self) -> dict[str, Any]:
        def size(path: Path) -> int:
            try:
                return int(path.stat().st_size)
            except OSError:
                return -1

        wal_path = Path(str(self.db_path) + "-wal")
        shm_path = Path(str(self.db_path) + "-shm")
        return {
            "db_exists": self.db_path.is_file(),
            "db_bytes": size(self.db_path),
            "wal_exists": wal_path.is_file(),
            "wal_bytes": size(wal_path),
            "shm_exists": shm_path.is_file(),
            "shm_bytes": size(shm_path),
        }

    async def wal_health(self, *, checkpoint: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self._guard_operation_sync, self._wal_health_sync, checkpoint)

    def _wal_health_sync(self, checkpoint: bool = False) -> dict[str, Any]:
        result = self._database_file_snapshot()
        result.update(
            {
                "checkpoint_attempted": False,
                "checkpoint_busy": None,
                "checkpoint_log_frames": None,
                "checkpointed_frames": None,
            }
        )
        with self._lock:
            result["in_transaction"] = bool(self._conn.in_transaction)
            result["busy_timeout_ms"] = int(self._conn.execute("PRAGMA busy_timeout").fetchone()[0] or 0)
            result["wal_autocheckpoint_pages"] = int(
                self._conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] or 0
            )
            if checkpoint and not self._conn.in_transaction:
                row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                result["checkpoint_attempted"] = True
                if row is not None and len(row) >= 3:
                    result["checkpoint_busy"] = int(row[0] or 0)
                    result["checkpoint_log_frames"] = int(row[1] or 0)
                    result["checkpointed_frames"] = int(row[2] or 0)
        result.update({f"after_{key}": value for key, value in self._database_file_snapshot().items()})
        result["database_recovery_attempts"] = self._database_recovery_attempts
        result["database_recovery_successes"] = self._database_recovery_successes
        if self._last_database_error:
            result["last_database_error"] = dict(self._last_database_error)
        self._last_wal_health = dict(result)
        return result

    async def wal_checkpoint_truncate(self, *, min_wal_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
        """Best-effort TRUNCATE checkpoint to bound the WAL file size.

        A long-running WAL reader (the dedicated candidate-load connection) can
        keep the passive auto-checkpoint from ever truncating the ``-wal`` file,
        so it grows to its high-water mark and stays there — a 146MB WAL was
        observed in production, which slows every subsequent read. This runs a
        ``wal_checkpoint(TRUNCATE)`` on the main connection only when the WAL is
        above ``min_wal_bytes`` and no write transaction is active; a busy
        result is not an error.
        """
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._wal_checkpoint_truncate_sync,
            min_wal_bytes,
        )

    def _wal_checkpoint_truncate_sync(self, min_wal_bytes: int) -> dict[str, Any]:
        result = self._database_file_snapshot()
        result.update(
            {
                "checkpoint_attempted": False,
                "checkpoint_mode": "truncate",
                "checkpoint_busy": None,
                "checkpoint_log_frames": None,
                "checkpointed_frames": None,
            }
        )
        if self._read_only:
            result["skipped"] = "read_only"
            return result
        if result.get("wal_bytes", -1) < max(0, int(min_wal_bytes)):
            result["skipped"] = "below_threshold"
            return result
        with self._lock:
            if self._conn.in_transaction:
                result["skipped"] = "in_transaction"
                return result
            try:
                row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                result["checkpoint_attempted"] = True
                if row is not None and len(row) >= 3:
                    result["checkpoint_busy"] = int(row[0] or 0)
                    result["checkpoint_log_frames"] = int(row[1] or 0)
                    result["checkpointed_frames"] = int(row[2] or 0)
            except sqlite3.Error as exc:
                result["checkpoint_error"] = clean_text(exc, 200)
        result.update({f"after_{key}": value for key, value in self._database_file_snapshot().items()})
        return result

    @contextmanager
    def _transaction_sync(self):
        """Run a write unit atomically; callers must hold ``self._lock``.

        Projection updates staged by write paths are published only after the
        outermost commit succeeds, so a rolled back unit (including a single
        failed item isolated by a SAVEPOINT) can never leak an uncommitted
        value into the in-process projections.
        """
        if self._conn.in_transaction:
            self._savepoint_counter += 1
            savepoint = f"memory_companion_{self._savepoint_counter}"
            with self._acl_projection_lock:
                staged_before = dict(self._acl_projection_pending)
            self._conn.execute(f"SAVEPOINT {savepoint}")
            try:
                yield
            except BaseException:
                self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                self._restore_acl_projection_pending_sync(staged_before)
                raise
            else:
                self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.rollback()
            self._discard_acl_projection_pending_sync()
            raise
        else:
            self._conn.commit()
            self._flush_acl_projection_pending_sync()

    def register_invalidation(self, name: str, callback: Callable[[], None]) -> None:
        """Register a cache that must be dropped whenever stored data changes.

        Caches register themselves instead of each one remembering to compare
        a revision: anything registered here is cleared by the same broadcast
        that refreshes the store-owned projections, so a new cache cannot be
        forgotten by the invalidation path.
        """
        key = clean_text(name, 80)
        if not key or not callable(callback):
            return
        with self._cache_invalidation_lock:
            self._cache_invalidation_callbacks[key] = callback

    def invalidate_registered_caches(self, *, reason: str = "") -> list[str]:
        """Broadcast an invalidation to every registered cache."""
        with self._cache_invalidation_lock:
            callbacks = list(self._cache_invalidation_callbacks.items())
        cleared: list[str] = []
        for name, callback in callbacks:
            try:
                callback()
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 缓存失效回调失败，已跳过: name=%s reason=%s error=%s",
                    name,
                    reason,
                    exc,
                    exc_info=True,
                )
                continue
            cleared.append(name)
        return cleared

    def _load_acl_projection_rows_sync(
        self,
    ) -> dict[tuple[str, str], tuple[bool | None, bool | None]]:
        """Read the whole window policy table; callers must hold ``self._lock``."""
        try:
            rows = self._conn.execute(
                "SELECT window_scope, window_id, capture_enabled, recall_enabled "
                "FROM memory_acl_policies"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "no such table" not in message and "no such column" not in message:
                raise
            return {}
        projection: dict[tuple[str, str], tuple[bool | None, bool | None]] = {}
        for row in rows:
            scope = clean_text(row["window_scope"], 40)
            window_id = clean_text(row["window_id"], 160)
            if scope not in {"private", "group"} or not window_id:
                continue
            projection[(scope, window_id)] = (
                None if row["capture_enabled"] is None else bool(row["capture_enabled"]),
                None if row["recall_enabled"] is None else bool(row["recall_enabled"]),
            )
        return projection

    def rebuild_acl_projection_sync(self) -> int:
        """Reload the authoritative window ACL projection from the database."""
        with self._lock:
            projection = self._load_acl_projection_rows_sync()
        with self._acl_projection_lock:
            self._acl_feature_override_cache = projection
        return len(projection)

    def clear_acl_projection_sync(self) -> None:
        """Drop the projection after the policy table itself was emptied."""
        with self._acl_projection_lock:
            self._acl_feature_override_cache = {}
            self._acl_projection_pending = {}

    def _publish_acl_projection_sync(
        self,
        key: tuple[str, str],
        values: tuple[bool | None, bool | None],
    ) -> None:
        """Publish an override whose write transaction already committed."""
        with self._acl_projection_lock:
            self._acl_projection_pending.pop(key, None)
        self._acl_feature_override_cache[key] = values

    def _drop_acl_projection_sync(self, key: tuple[str, str]) -> None:
        """Remove a deleted policy's override from the in-process projection."""
        with self._acl_projection_lock:
            self._acl_projection_pending.pop(key, None)
        self._acl_feature_override_cache.pop(key, None)

    def _stage_acl_projection_sync(
        self,
        key: tuple[str, str],
        values: tuple[bool | None, bool | None] | None,
    ) -> None:
        """Hold an override (or ``None`` for deletion) until the transaction commits."""
        with self._acl_projection_lock:
            self._acl_projection_pending[key] = values

    def _flush_acl_projection_pending_sync(self) -> None:
        with self._acl_projection_lock:
            if not self._acl_projection_pending:
                return
            pending = self._acl_projection_pending
            self._acl_projection_pending = {}
        for key, values in pending.items():
            if values is None:
                self._acl_feature_override_cache.pop(key, None)
            else:
                self._acl_feature_override_cache[key] = values

    def _discard_acl_projection_pending_sync(self) -> None:
        with self._acl_projection_lock:
            self._acl_projection_pending.clear()

    def _restore_acl_projection_pending_sync(
        self,
        snapshot: dict[tuple[str, str], tuple[bool | None, bool | None]],
    ) -> None:
        with self._acl_projection_lock:
            self._acl_projection_pending.clear()
            self._acl_projection_pending.update(snapshot)

    def reconcile_caches_sync(self, *, force: bool = False) -> dict[str, Any]:
        """Rebuild projections and broadcast invalidation when data changed.

        Runs in a worker thread: comparing the stored revision needs the store
        lock, which must never be taken from the event loop thread.
        """
        revision = self._memory_revision_sync()
        if not force and revision == self._acl_projection_revision:
            return {
                "revision": revision,
                "changed": False,
                "projection_entries": len(self._acl_feature_override_cache),
                "caches": [],
            }
        projection_entries = self.rebuild_acl_projection_sync()
        cleared = self.invalidate_registered_caches(reason="retrieval_revision")
        self.haystack_cache.clear()
        self._acl_projection_revision = revision
        return {
            "revision": revision,
            "changed": True,
            "projection_entries": projection_entries,
            "caches": cleared,
        }

    def initialize(self) -> None:
        if self._read_only:
            with self._lock:
                memories = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                ).fetchone()
                if memories is None:
                    raise sqlite3.DatabaseError(
                        "memory database schema is missing the memories table"
                    )
                fts_row = self._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
                ).fetchone()
                self._fts_enabled = bool(fts_row)
                self._fts_uses_rowid = (
                    "memory_id" not in str(fts_row["sql"] or "").lower()
                    if fts_row is not None
                    else True
                )
                self._source_fts_enabled = bool(self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timeline_source_fts'"
                ).fetchone())
                self._schema_ready = True
                self._memory_archive_ref_available_sync()
            return
        with self._lock:
            try:
                page_count = int(self._conn.execute("PRAGMA page_count").fetchone()[0] or 0)
                if page_count == 0:
                    self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            except sqlite3.OperationalError:
                pass
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self.last_schema_backup_path = self._backup_before_schema_upgrade_sync()
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    memory_type TEXT NOT NULL,
                    subject_kind TEXT NOT NULL DEFAULT '',
                    subject_id TEXT NOT NULL DEFAULT '',
                    subject_name TEXT NOT NULL DEFAULT '',
                    subject_role TEXT NOT NULL DEFAULT '',
                    object_kind TEXT NOT NULL DEFAULT '',
                    object_id TEXT NOT NULL DEFAULT '',
                    object_name TEXT NOT NULL DEFAULT '',
                    object_role TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    subject_person_id TEXT NOT NULL DEFAULT '',
                    identity_assurance TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT '',
                    sayability TEXT NOT NULL DEFAULT '',
                    reality_level TEXT NOT NULL DEFAULT '',
                    lifecycle TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    importance REAL NOT NULL DEFAULT 0.3,
                    owner_bot_id TEXT NOT NULL DEFAULT '',
                    validity_status TEXT NOT NULL DEFAULT 'active'
                        CHECK(validity_status IN ('active','superseded','expired','archived','deleted','quarantined')),
                    valid_from TEXT NOT NULL DEFAULT '',
                    valid_to TEXT NOT NULL DEFAULT '',
                    salience REAL NOT NULL DEFAULT 0.3 CHECK(salience >= 0 AND salience <= 1),
                    durability TEXT NOT NULL DEFAULT 'normal'
                        CHECK(durability IN ('ephemeral','short','normal','durable','pinned')),
                    sensitivity TEXT NOT NULL DEFAULT 'private'
                        CHECK(sensitivity IN ('public','internal','private','restricted')),
                    reinforcement_score REAL NOT NULL DEFAULT 0
                        CHECK(reinforcement_score >= 0 AND reinforcement_score <= 1),
                    injection_count INTEGER NOT NULL DEFAULT 0 CHECK(injection_count >= 0),
                    last_injected_at TEXT NOT NULL DEFAULT '',
                    canonical_key TEXT NOT NULL DEFAULT '',
                    review_status TEXT NOT NULL DEFAULT 'auto',
                    tags TEXT NOT NULL DEFAULT '[]',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    last_accessed_at TEXT NOT NULL DEFAULT '',
                    access_count INTEGER NOT NULL DEFAULT 0,
                    source_plugin TEXT NOT NULL DEFAULT '',
                    import_batch_id TEXT NOT NULL DEFAULT '',
                    content_fingerprint TEXT NOT NULL DEFAULT '',
                    merged_count INTEGER NOT NULL DEFAULT 1,
                    supersedes_id TEXT NOT NULL DEFAULT '',
                    is_archive_ref INTEGER GENERATED ALWAYS AS (
                        CASE WHEN lower(content) LIKE 'bot personal archive reference [%]'
                             THEN 1 ELSE 0 END
                    ) VIRTUAL,
                    has_timeline_ref INTEGER GENERATED ALWAYS AS (
                        CASE WHEN metadata LIKE '%"tl_%'
                                   OR metadata LIKE '%timeline:tl_%'
                             THEN 1 ELSE 0 END
                    ) VIRTUAL
                );

                CREATE INDEX IF NOT EXISTS idx_memories_scope_session
                    ON memories(scope, session_id, group_id, subject_id, object_id);
                CREATE INDEX IF NOT EXISTS idx_memories_visibility
                    ON memories(visibility, review_status, lifecycle);
                -- is_archive_ref / has_timeline_ref 的索引不在这里建：老库的
                -- memories 表还没有这两个生成列，executescript 里建索引会直接
                -- "no such column"。它们由 _ensure_memory_archive_ref_column_sync /
                -- _ensure_memory_timeline_ref_column_sync 在补列之后建（见 initialize）。
                CREATE INDEX IF NOT EXISTS idx_memories_reality
                    ON memories(reality_level, memory_type, occurred_at);

                CREATE TABLE IF NOT EXISTS identities (
                    id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL DEFAULT '',
                    entity_kind TEXT NOT NULL DEFAULT 'user',
                    entity_id TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'unknown',
                    aliases TEXT NOT NULL DEFAULT '[]',
                    profile TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(platform, entity_kind, entity_id)
                );

                -- 她心里给这个人留多大位置：一个人一行，自动算，也能被一句话改口。
                CREATE TABLE IF NOT EXISTS person_weights (
                    bot_id TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL,
                    weight INTEGER NOT NULL DEFAULT 0,
                    base REAL NOT NULL DEFAULT 0,
                    correction INTEGER NOT NULL DEFAULT 0,
                    band TEXT NOT NULL DEFAULT 'stranger',
                    source TEXT NOT NULL DEFAULT 'auto',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    components TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (bot_id, platform, user_id)
                );

                CREATE TABLE IF NOT EXISTS timeline (
                    id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    subject_id TEXT NOT NULL DEFAULT '',
                    object_id TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    message_id TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    summarized_at TEXT NOT NULL DEFAULT '',
                    retention_class TEXT NOT NULL DEFAULT 'normal',
                    import_batch_id TEXT NOT NULL DEFAULT '',
                    source_sequence INTEGER NOT NULL DEFAULT 0,
                    bot_id TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS summary_failures (
                    session_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL DEFAULT '',
                    start_timeline_id TEXT NOT NULL DEFAULT '',
                    end_timeline_id TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS chat_import_batches (
                    id TEXT PRIMARY KEY,
                    upload_id TEXT NOT NULL DEFAULT '',
                    source_name TEXT NOT NULL DEFAULT '',
                    source_hash TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'prepared',
                    session_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'private',
                    platform TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    user_name TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL DEFAULT '',
                    bot_name TEXT NOT NULL DEFAULT '',
                    speaker_map TEXT NOT NULL DEFAULT '{}',
                    options TEXT NOT NULL DEFAULT '{}',
                    stats TEXT NOT NULL DEFAULT '{}',
                    checkpoint_segment INTEGER NOT NULL DEFAULT 0,
                    total_segments INTEGER NOT NULL DEFAULT 0,
                    completed_segments INTEGER NOT NULL DEFAULT 0,
                    summary_memory_count INTEGER NOT NULL DEFAULT 0,
                    important_event_count INTEGER NOT NULL DEFAULT 0,
                    relationship_observation_count INTEGER NOT NULL DEFAULT 0,
                    backup_path TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS chat_import_segments (
                    id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL DEFAULT '',
                    segment_index INTEGER NOT NULL DEFAULT 0,
                    start_at TEXT NOT NULL DEFAULT '',
                    end_at TEXT NOT NULL DEFAULT '',
                    local_date TEXT NOT NULL DEFAULT '',
                    message_ids TEXT NOT NULL DEFAULT '[]',
                    transcript TEXT NOT NULL DEFAULT '',
                    char_count INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result TEXT NOT NULL DEFAULT '{}',
                    summary_memory_id TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(batch_id, segment_index)
                );

                CREATE TABLE IF NOT EXISTS relationship_edges (
                    id TEXT PRIMARY KEY,
                    subject_kind TEXT NOT NULL DEFAULT '',
                    subject_id TEXT NOT NULL DEFAULT '',
                    subject_name TEXT NOT NULL DEFAULT '',
                    object_kind TEXT NOT NULL DEFAULT '',
                    object_id TEXT NOT NULL DEFAULT '',
                    object_name TEXT NOT NULL DEFAULT '',
                    relation_type TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'internal',
                    evidence TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    review_status TEXT NOT NULL DEFAULT 'auto',
                    source_memory_id TEXT NOT NULL DEFAULT '',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(subject_kind, subject_id, object_kind, object_id, relation_type, scope, session_id)
                );

                CREATE INDEX IF NOT EXISTS idx_relationship_edges_subject
                    ON relationship_edges(subject_kind, subject_id, relation_type);
                CREATE INDEX IF NOT EXISTS idx_relationship_edges_object
                    ON relationship_edges(object_kind, object_id, relation_type);

                CREATE TABLE IF NOT EXISTS knowledge_nodes (
                    id TEXT PRIMARY KEY,
                    node_type TEXT NOT NULL DEFAULT '',
                    node_key TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(node_type, node_key, scope, session_id)
                );

                CREATE TABLE IF NOT EXISTS knowledge_edges (
                    id TEXT PRIMARY KEY,
                    source_node_id TEXT NOT NULL DEFAULT '',
                    target_node_id TEXT NOT NULL DEFAULT '',
                    relation_type TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    source_memory_id TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    review_status TEXT NOT NULL DEFAULT 'auto',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(source_node_id, target_node_id, relation_type, source_memory_id)
                );

                CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_lookup
                    ON knowledge_nodes(scope, session_id, node_type, label);
                CREATE INDEX IF NOT EXISTS idx_knowledge_edges_source
                    ON knowledge_edges(source_node_id, relation_type);
                CREATE INDEX IF NOT EXISTS idx_knowledge_edges_target
                    ON knowledge_edges(target_node_id, relation_type);

                CREATE TABLE IF NOT EXISTS cross_window_threads (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'open',
                    from_session TEXT NOT NULL DEFAULT '',
                    to_session TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'shareable',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS review_queue (
                    id TEXT PRIMARY KEY,
                    memory_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(memory_id, reason)
                );

                CREATE TABLE IF NOT EXISTS injection_logs (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    query TEXT NOT NULL DEFAULT '',
                    selected_memory_ids TEXT NOT NULL DEFAULT '[]',
                    blocked_reasons TEXT NOT NULL DEFAULT '[]',
                    retrieval_info TEXT NOT NULL DEFAULT '{}',
                    injection_chars INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS import_batches (
                    id TEXT PRIMARY KEY,
                    source_plugin TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT '',
                    stats TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS memory_acl_rules (
                    id TEXT PRIMARY KEY,
                    owner_scope TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    reader_scope TEXT NOT NULL DEFAULT '',
                    reader_id TEXT NOT NULL DEFAULT '',
                    effect TEXT NOT NULL DEFAULT 'allow',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(owner_scope, owner_id, reader_scope, reader_id)
                );

                CREATE TABLE IF NOT EXISTS memory_acl_policies (
                    id TEXT PRIMARY KEY,
                    window_scope TEXT NOT NULL DEFAULT '',
                    window_id TEXT NOT NULL DEFAULT '',
                    read_mode TEXT NOT NULL DEFAULT 'whitelist',
                    share_mode TEXT NOT NULL DEFAULT 'whitelist',
                    capture_enabled INTEGER CHECK(capture_enabled IS NULL OR capture_enabled IN (0, 1)),
                    recall_enabled INTEGER CHECK(recall_enabled IS NULL OR recall_enabled IN (0, 1)),
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(window_scope, window_id)
                );

                CREATE TABLE IF NOT EXISTS memory_embeddings (
                    memory_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL DEFAULT '',
                    text_hash TEXT NOT NULL DEFAULT '',
                    dimension INTEGER NOT NULL DEFAULT 0,
                    vector TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(memory_id, provider_id)
                );

                CREATE TABLE IF NOT EXISTS emotion_events (
                    event_id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    trace_id TEXT NOT NULL DEFAULT '',
                    producer_plugin TEXT NOT NULL DEFAULT '',
                    origin_kind TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    actor_ref TEXT NOT NULL DEFAULT '{}',
                    target_ref TEXT NOT NULL DEFAULT '{}',
                    quoted_target_ref TEXT NOT NULL DEFAULT '{}',
                    event_type TEXT NOT NULL DEFAULT 'neutral',
                    intensity REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    valence_hint REAL NOT NULL DEFAULT 0,
                    arousal_hint REAL NOT NULL DEFAULT 0,
                    vulnerability_hint REAL NOT NULL DEFAULT 0,
                    source_rule TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    payload_hash TEXT NOT NULL DEFAULT '',
                    privacy_level TEXT NOT NULL DEFAULT 'redacted',
                    applied_interaction TEXT NOT NULL DEFAULT '',
                    applied_energy_delta REAL NOT NULL DEFAULT 0,
                    correction_of TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'observed',
                    reason_codes TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(event_id, revision)
                );

                CREATE TABLE IF NOT EXISTS emotion_event_deliveries (
                    event_id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    consumer_id TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    first_delivered_at TEXT NOT NULL DEFAULT '',
                    last_delivered_at TEXT NOT NULL DEFAULT '',
                    acked_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(event_id, revision, consumer_id),
                    FOREIGN KEY(event_id, revision)
                        REFERENCES emotion_events(event_id, revision)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS portrait_people (
                    person_id TEXT PRIMARY KEY,
                    resolved_identity_key TEXT NOT NULL DEFAULT '',
                    projection_revision INTEGER NOT NULL DEFAULT 0,
                    identity_assurance TEXT NOT NULL DEFAULT '',
                    profile_status TEXT NOT NULL DEFAULT '',
                    capability_summary TEXT NOT NULL DEFAULT '{}',
                    portrait_revision INTEGER NOT NULL DEFAULT 0,
                    last_synced_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_scope_capabilities (
                    person_id TEXT NOT NULL DEFAULT '',
                    source_scope TEXT NOT NULL DEFAULT '',
                    capability_summary TEXT NOT NULL DEFAULT '{}',
                    projection_revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(person_id, source_scope)
                );

                CREATE TABLE IF NOT EXISTS portrait_evidence (
                    evidence_hash TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    origin_identity_key TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    statement_fingerprint TEXT NOT NULL DEFAULT '',
                    context_refs TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_facts (
                    id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    dimension TEXT NOT NULL DEFAULT '',
                    normalized_claim_hash TEXT NOT NULL DEFAULT '',
                    claim_summary TEXT NOT NULL DEFAULT '',
                    portrait_tier TEXT NOT NULL DEFAULT '',
                    producer_kind TEXT NOT NULL DEFAULT '',
                    producer_version TEXT NOT NULL DEFAULT '',
                    derivation_kind TEXT NOT NULL DEFAULT '',
                    epistemic_status TEXT NOT NULL DEFAULT '',
                    source_scope TEXT NOT NULL DEFAULT '',
                    usable_scope TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0,
                    sensitivity TEXT NOT NULL DEFAULT 'high',
                    status TEXT NOT NULL DEFAULT 'active',
                    evidence_hashes TEXT NOT NULL DEFAULT '[]',
                    context_refs TEXT NOT NULL DEFAULT '[]',
                    first_evidence_at TEXT NOT NULL DEFAULT '',
                    last_evidence_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    supersedes_id TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    operation_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(person_id, dimension, normalized_claim_hash, portrait_tier, source_scope)
                );

                CREATE TABLE IF NOT EXISTS portrait_suppressions (
                    suppression_key TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    dimension TEXT NOT NULL DEFAULT '',
                    normalized_claim_hash TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    actor TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    origin_identity_key TEXT NOT NULL DEFAULT '',
                    operation_id TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    revoked_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_operations (
                    operation_id TEXT PRIMARY KEY,
                    operation_kind TEXT NOT NULL DEFAULT '',
                    payload_hash TEXT NOT NULL DEFAULT '',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    state TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS profile_repair_operations (
                    operation_id TEXT PRIMARY KEY,
                    rule_version TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT '',
                    backup_path TEXT NOT NULL DEFAULT '',
                    plan_fingerprint TEXT NOT NULL DEFAULT '',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    result TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS portrait_learning_queue (
                    queue_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL DEFAULT '',
                    fact_id TEXT NOT NULL DEFAULT '',
                    evidence_hash TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(person_id, fact_id, evidence_hash)
                );

                CREATE TABLE IF NOT EXISTS portrait_daily_runs (
                    person_id TEXT NOT NULL DEFAULT '',
                    run_day TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    successes INTEGER NOT NULL DEFAULT 0,
                    last_code TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(person_id, run_day)
                );

                """
            )
            self._repair_internal_control_tables_sync()
            pre_memory_indexes = self._table_index_names_sync("memories")
            pre_timeline_indexes = self._table_index_names_sync("timeline")
            pre_knowledge_indexes = self._table_index_names_sync("knowledge_nodes")
            self._ensure_memory_columns_sync()
            try:
                # 旧库第一次启动时补一次"轻重"；失败也只警告，不能挡住她开机。
                self._backfill_memory_tier_sync()
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 旧记忆轻重补档失败（下次启动再试）: %s", exc
                )
            try:
                # 旧库升级后先按已有记忆把每个人的分量算出来，打开面板就能看到人，
                # 不用等到下一次聊天。只在分量表为空时做一次。
                seeded = self._seed_person_weights_if_empty_sync(500)
                if seeded:
                    logger.info(
                        "[MemoryCompanion] 旧记忆里的 %s 个人已先算好分量（人物面板直接能看）",
                        seeded,
                    )
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 旧记忆分量初始化失败（不影响记忆本身）: %s", exc
                )
            self._ensure_timeline_columns_sync()
            self._ensure_acl_columns_sync()
            self._ensure_portrait_columns_sync()
            self._ensure_injection_log_columns_sync()
            self._ensure_memory_fts_sync()
            self._ensure_knowledge_trgm_sync()
            self._remove_legacy_redaction_tracking_triggers_sync()
            self._ensure_retrieval_revision_sync()
            self._ensure_vector_corpus_delta_sync()
            self._ensure_source_query_indexes_sync()
            from .source_watches import initialize as initialize_life_source_watches
            initialize_life_source_watches(self._conn)
            from .source_capture import initialize as initialize_capture
            initialize_capture(self._conn)
            from .source_semantic import initialize as initialize_source_semantic
            initialize_source_semantic(self._conn)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_correction_receipts (
                    scope_ref TEXT NOT NULL, correction_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL, receipt TEXT NOT NULL,
                    PRIMARY KEY(scope_ref, correction_id)
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_fingerprint ON memories(content_fingerprint)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_atom_domain "
                "ON memories(owner_bot_id, platform, scope, validity_status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_validity_time "
                "ON memories(validity_status, valid_from, valid_to)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_canonical_key "
                "ON memories(canonical_key)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_candidate "
                "ON memories(importance DESC, occurred_at DESC, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_summary ON timeline(session_id, summarized_at, occurred_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized "
                "ON timeline(session_id, scope, occurred_at, created_at) WHERE summarized_at=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_scope_recent ON timeline(scope, occurred_at DESC)"
            )
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_subject_recent")
            self._conn.execute("DROP INDEX IF EXISTS idx_timeline_object_recent")
            self._conn.execute("DROP INDEX IF EXISTS idx_memories_content")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_type_lifecycle "
                "ON memories(memory_type, lifecycle, review_status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_updated "
                "ON knowledge_nodes(updated_at DESC, id, label, scope, session_id, group_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_scope_session_updated "
                "ON knowledge_nodes(scope, session_id, updated_at DESC, id DESC, label)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_retention ON timeline(occurred_at, created_at) WHERE summarized_at!=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_import_batch ON timeline(import_batch_id, source_sequence)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_injection_logs_created ON injection_logs(created_at)"
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_timeline_dedupe_key ON timeline(dedupe_key) WHERE dedupe_key!=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_summary_failures_updated ON summary_failures(updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_import_batches_state ON chat_import_batches(state, updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_import_segments_state ON chat_import_segments(batch_id, status, segment_index)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_import_batch ON memories(import_batch_id, memory_type)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_acl_owner ON memory_acl_rules(owner_scope, owner_id, enabled)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_acl_reader ON memory_acl_rules(reader_scope, reader_id, enabled)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_acl_policy_window ON memory_acl_policies(window_scope, window_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_provider ON memory_embeddings(provider_id, updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_trace ON emotion_events(trace_id, revision)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_session ON emotion_events(bot_id, scope, session_id, occurred_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_delivery_domain "
                "ON emotion_events(bot_id, scope, platform, occurred_at DESC, event_id DESC, revision DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_dedupe ON emotion_events(dedupe_key, event_type)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_event_deliveries_pending "
                "ON emotion_event_deliveries(consumer_id, acked_at, last_delivered_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_evidence_person ON portrait_evidence(person_id, created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_facts_person ON portrait_facts(person_id, status, sensitivity, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_scope_capabilities_person "
                "ON portrait_scope_capabilities(person_id, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_suppressions_person ON portrait_suppressions(person_id, status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_learning_queue_person ON portrait_learning_queue(person_id, state, updated_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_profile_domain "
                "ON memories(platform, subject_kind, subject_id, object_kind, "
                "object_id, scope, group_id, visibility, memory_type, lifecycle)"
            )
            # c1: 画像治理/修复按 fact_id 逐条查询，原无索引导致逐 fact 全表扫描
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portrait_learning_queue_fact "
                "ON portrait_learning_queue(fact_id, state)"
            )
            # c2: 回滚/删除按 source_memory_id 批量 IN 查询，原无索引导致全表扫描
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_relationship_edges_source_memory "
                "ON relationship_edges(source_memory_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_source_memory "
                "ON knowledge_edges(source_memory_id)"
            )
            # c3: 仅按 session_id 过滤 emotion 事件时现有索引（前缀 bot_id）无法命中；
            #     修复与上方 idx_emotion_events_session 的重名碰撞。
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_session_only "
                "ON emotion_events(session_id, occurred_at DESC)"
            )
            # c4: timeline 仅按 session_id（无 scope）过滤时无索引命中；
            #     memories 时间窗口查询的 created_at/updated_at 无索引
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_session_recent "
                "ON timeline(session_id, occurred_at DESC, created_at DESC)"
            )
            event_time_sql = _timeline_time_sql()
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized_event_time "
                f"ON timeline(session_id, scope, {event_time_sql} ASC, created_at ASC, id ASC) "
                "WHERE summarized_at=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_unsummarized_session_time "
                f"ON timeline(session_id, {event_time_sql} ASC, created_at ASC, id ASC) "
                "WHERE summarized_at=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_session_event_time "
                f"ON timeline(session_id, scope, {event_time_sql}, created_at, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_scope_event_time "
                f"ON timeline(scope, {event_time_sql}, created_at, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_subject_event_time "
                f"ON timeline(scope, session_id, subject_id, {event_time_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_object_event_time "
                f"ON timeline(scope, session_id, object_id, {event_time_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_cross_window_subject "
                f"ON timeline(scope, subject_id, event_type, {event_time_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_created_at ON memories(created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_updated_at ON memories(updated_at)"
            )
            # #47: 时间窗候选查询把列包进 julianday()，普通列索引对表达式无效，
            #      只能全表扫描。给三列各建一个表达式索引，谓词才能走索引。
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_jd_occurred "
                "ON memories(julianday(occurred_at))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_jd_created "
                "ON memories(julianday(created_at))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_jd_updated "
                "ON memories(julianday(updated_at))"
            )
            # 清理 3 个已实证严格冗余或已废弃的 memories 索引，降低写放大：
            # - idx_memories_session_id：被 idx_memories_session_order 严格左前缀覆盖；
            # - idx_memories_time_order_nullif：被 idx_memories_list_order 严格左前缀覆盖；
            # - idx_memories_time_order：旧的无 NULLIF 表达式僵尸索引，已无任何查询使用。
            self._conn.execute("DROP INDEX IF EXISTS idx_memories_session_id")
            self._conn.execute("DROP INDEX IF EXISTS idx_memories_time_order_nullif")
            self._conn.execute("DROP INDEX IF EXISTS idx_memories_time_order")
            time_no_updated_sql = _memory_time_sql(include_updated=False)
            time_with_updated_sql = _memory_time_sql(include_updated=True)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_list_order "
                f"ON memories({time_no_updated_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_validity_list_order "
                f"ON memories(validity_status, {time_no_updated_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_list_order "
                f"ON memories(scope, {time_no_updated_sql} DESC, created_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_type_review_created "
                "ON memories(memory_type, review_status, created_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_user_subject_active "
                "ON memories(subject_id, owner_bot_id, durability, importance DESC, occurred_at DESC) "
                "WHERE subject_kind='user' AND lifecycle!='archived'"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_updated "
                "ON knowledge_edges(updated_at DESC, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timeline_empty_content "
                "ON timeline(id) "
                "WHERE trim(COALESCE(content,''),char(9)||char(10)||char(13)||' ')=''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_time_order_updated_nullif "
                f"ON memories({time_with_updated_sql})"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_session_order "
                f"ON memories(session_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_group_order "
                f"ON memories(scope, group_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_subject_order "
                f"ON memories(scope, subject_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_object_order "
                f"ON memories(scope, object_id, importance DESC, {time_with_updated_sql} DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_person_order "
                "ON memories(scope, visibility, subject_person_id, identity_assurance, "
                f"importance DESC, {time_with_updated_sql} DESC)"
            )
            # c5: emotion 投递查询使用 LOWER(scope) 导致 scope 列索引失效，
            #     用表达式索引精确匹配 LOWER(scope) 谓词
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emotion_events_delivery_scope "
                "ON emotion_events(bot_id, LOWER(scope), platform)"
            )
            self._ensure_memory_archive_ref_column_sync()
            self._ensure_memory_timeline_ref_column_sync()
            self._refresh_memories_stats_if_needed_sync(pre_memory_indexes)
            self._refresh_timeline_stats_if_needed_sync(pre_timeline_indexes)
            self._refresh_knowledge_nodes_stats_if_needed_sync(pre_knowledge_indexes)
            _run_bounded_pragma_optimize(self._conn)
            self._redact_existing_sensitive_rows_sync()
            self._cleanup_placeholder_memory_indexes_sync()
            self._conn.execute(
                """INSERT INTO schema_metadata(key,value,updated_at) VALUES('schema_version',?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (self.SCHEMA_VERSION, utc_now()),
            )
            if self._plugin_version:
                self._conn.execute(
                    """INSERT INTO schema_metadata(key,value,updated_at) VALUES('last_backup_plugin_version',?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (self._plugin_version, utc_now()),
                )
            self._initialize_summary_batches()
            self._initialize_recallable_memory_view()
            self._conn.commit()
            try:
                from .proactive_identity_repair import run_startup_auto_heal_sync

                heal_report = run_startup_auto_heal_sync(self)
                if not heal_report.get("skipped") and int(heal_report.get("affected_total") or 0) > 0:
                    logger.info(
                        "[MemoryCompanion] 启动自动无损修复主动消息身份完成: "
                        "proactive=%s summaries=%s text_restored=%s kg_nodes=%s timeline=%s",
                        heal_report.get("proactive_messages_rebound", 0),
                        heal_report.get("summaries_repaired", 0),
                        heal_report.get("summaries_text_restored", 0),
                        heal_report.get("kg_nodes_repaired", 0),
                        heal_report.get("timeline_presettled", 0),
                    )
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 启动自动无损修复主动消息身份失败（不影响正常启动）: %s",
                    exc,
                )
            self._migrate_summary_batch_retry_state_sync()
            self.rebuild_acl_projection_sync()
            self._acl_projection_revision = self._memory_revision_sync()
            # From here on a reconnect must find this schema, never a fresh file.
            self._schema_ready = True

    def _table_index_names_sync(self, table_name: str) -> set[str]:
        return {
            row["name"]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?",
                (table_name,),
            ).fetchall()
        }

    def _refresh_table_stats_if_needed_sync(
        self,
        table_name: str,
        pre_indexes: set[str],
        required_stats: set[str],
    ) -> None:
        """Run ANALYZE on a table only when indexes were newly added or stats are missing."""
        if table_name not in {"memories", "timeline", "knowledge_nodes"}:
            raise ValueError(f"Unsupported stats refresh table: {table_name}")
        post_indexes = self._table_index_names_sync(table_name)
        needs_analyze = bool(post_indexes - pre_indexes)
        if not needs_analyze:
            try:
                has_rows = (
                    self._conn.execute(f"SELECT 1 FROM {table_name} LIMIT 1").fetchone()
                    is not None
                )
                if has_rows:
                    stat_table = self._conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
                    ).fetchone()
                    if stat_table is None:
                        needs_analyze = True
                    else:
                        analyzed_indexes = {
                            row["idx"]
                            for row in self._conn.execute(
                                "SELECT idx FROM sqlite_stat1 WHERE tbl=?",
                                (table_name,),
                            ).fetchall()
                        }
                        needs_analyze = not required_stats.issubset(analyzed_indexes)
            except sqlite3.OperationalError:
                needs_analyze = True
        if not needs_analyze:
            return
        try:
            self._conn.execute(f"PRAGMA analysis_limit={DEFAULT_SQLITE_ANALYSIS_LIMIT}")
        except sqlite3.OperationalError:
            pass
        try:
            self._conn.execute(f"ANALYZE {table_name}")
        except sqlite3.OperationalError:
            # 只读快照/离线工具打开老库时 sqlite_stat1 不可写，忽略即可。
            pass

    def _refresh_memories_stats_if_needed_sync(self, pre_memory_indexes: set[str]) -> None:
        """Run ANALYZE memories only when indexes were newly added or stats are missing."""
        self._refresh_table_stats_if_needed_sync(
            "memories",
            pre_memory_indexes,
            {
                "idx_memories_session_order",
                "idx_memories_list_order",
                "idx_memories_validity_list_order",
                "idx_memories_time_order_updated_nullif",
                "idx_memories_archive_time_order_nullif",
                "idx_memories_archive_importance_time_nullif",
            },
        )

    def _refresh_knowledge_nodes_stats_if_needed_sync(self, pre_knowledge_indexes: set[str]) -> None:
        """Run ANALYZE knowledge_nodes only when indexes were newly added or stats are missing."""
        self._refresh_table_stats_if_needed_sync(
            "knowledge_nodes",
            pre_knowledge_indexes,
            {
                "idx_knowledge_nodes_scope_session_updated",
            },
        )

    def _refresh_timeline_stats_if_needed_sync(self, pre_timeline_indexes: set[str]) -> None:
        """Run ANALYZE timeline only when indexes were newly added or stats are missing."""
        self._refresh_table_stats_if_needed_sync(
            "timeline",
            pre_timeline_indexes,
            {
                "idx_timeline_session_event_time",
                "idx_timeline_scope_event_time",
                "idx_timeline_subject_event_time",
                "idx_timeline_object_event_time",
                "idx_timeline_unsummarized",
            },
        )

    def _cleanup_placeholder_memory_indexes_sync(self) -> int:
        """Remove historical placeholder entries from recall-only indexes.

        The memory rows themselves are intentionally retained because the
        Bot Personal bridge reads their structured metadata.  Deleting stale
        FTS/vector entries is sufficient to keep ordinary recall clean and is
        safe to repeat during startup.
        """
        if self._memory_archive_ref_available_sync():
            rows = self._conn.execute(
                "SELECT rowid AS _rid, id FROM memories "
                "WHERE is_archive_ref=1 OR source_plugin='bot_personal_bridge'"
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT rowid AS _rid, id FROM memories WHERE NOT ({self._recallable_memory_sql()})"
            ).fetchall()
        pairs = [
            (int(row["_rid"]), clean_text(row["id"], 120))
            for row in rows
            if clean_text(row["id"], 120)
        ]
        if not pairs:
            return 0
        deleted = 0
        for index in range(0, len(pairs), 500):
            chunk = pairs[index : index + 500]
            chunk_ids = [mid for _rid, mid in chunk]
            chunk_rids = [rid for rid, _mid in chunk]
            marks = ",".join("?" for _ in chunk_ids)
            deleted += int(
                self._conn.execute(
                    f"DELETE FROM memory_embeddings WHERE memory_id IN ({marks})",
                    chunk_ids,
                ).rowcount
                or 0
            )
            if self._fts_enabled:
                if self._fts_uses_rowid:
                    self._conn.execute(
                        f"DELETE FROM memory_fts WHERE rowid IN ({marks})",
                        chunk_rids,
                    )
                else:
                    self._conn.execute(
                        f"DELETE FROM memory_fts WHERE memory_id IN ({marks})",
                        chunk_ids,
                    )
        return deleted

    def _read_schema_meta_value_locked(self, key: str) -> str:
        schema_columns = self._table_column_names_sync("schema_metadata")
        if schema_columns != {"key", "value", "updated_at"}:
            return ""
        row = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?",
            (key,),
        ).fetchone()
        return clean_text(row["value"], 120) if row is not None else ""

    def _backup_before_schema_upgrade_sync(self) -> str:
        """Create a verified rollback snapshot before schema migrations or plugin version changes.

        Fail-closed: if the backup or its ``PRAGMA integrity_check`` fails, this
        method raises so ``initialize()`` aborts before mutating the database schema.
        """
        tables = {
            clean_text(row["name"], 160)
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if not tables:
            return ""

        existing_schema_version = self._read_schema_meta_value_locked("schema_version")
        needs_migration = existing_schema_version != self.SCHEMA_VERSION
        stored_plugin_version = self._read_schema_meta_value_locked("last_backup_plugin_version")
        version_changed = bool(self._plugin_version) and stored_plugin_version != self._plugin_version

        if not needs_migration and not version_changed:
            return ""

        trigger = "pre_migration" if needs_migration else "version_upgrade"
        note = (
            f"schema {existing_schema_version or 'legacy'} -> {self.SCHEMA_VERSION}"
            if needs_migration
            else f"plugin {stored_plugin_version or 'unknown'} -> {self._plugin_version}"
        )
        created = self.backup_manager.create_backup(
            self._conn,
            trigger=trigger,
            plugin_version=self._plugin_version,
            schema_version=existing_schema_version or "legacy",
            note=note,
            auto_prune=True,
            max_total_mb=self._backup_max_total_mb,
            retention_days=self._backup_retention_days,
        )
        return str(created["path"])

    def _table_column_names_sync(self, table: str) -> set[str]:
        return {
            clean_text(row["name"], 160)
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }

    def _repair_internal_control_tables_sync(self) -> None:
        """Canonicalize disposable control tables left by interrupted/foreign upgrades.

        schema_metadata 里存着 schema_version 和一整排 backfill marker，丢了下次
        启动就要重做全库备份 + 全表回填。所以这里不走裸 DROP：先在旧表旁边建好
        新表、把旧表所有行复制过去、再原子替换掉旧表；两处重建整段包在一个事务
        里，异常整体回滚。DROP 之前还会把旧行读进内存，万一回滚也救不回来，就
        照着内存快照把 marker 原样补回去——任何时刻已有的 key 都不能少一条。
        """

        schema_columns = self._table_column_names_sync("schema_metadata")
        revision_columns = self._table_column_names_sync("retrieval_revision")
        schema_needs_repair = bool(schema_columns) and schema_columns != {
            "key",
            "value",
            "updated_at",
        }
        revision_needs_repair = bool(revision_columns) and revision_columns != {
            "singleton",
            "revision",
        }
        if not schema_needs_repair and not revision_needs_repair:
            return

        # DROP 之前先把旧内容完整读进内存：事务/回滚万一失效，还能照着写回。
        schema_snapshot = (
            [
                dict(row)
                for row in self._conn.execute("SELECT * FROM schema_metadata").fetchall()
            ]
            if schema_needs_repair
            else []
        )
        revision_snapshot = (
            [
                dict(row)
                for row in self._conn.execute("SELECT * FROM retrieval_revision").fetchall()
            ]
            if revision_needs_repair
            else []
        )
        try:
            with self._transaction_sync():
                if schema_needs_repair:
                    self._rebuild_schema_metadata_sync(schema_snapshot)
                if revision_needs_repair:
                    self._rebuild_retrieval_revision_sync(revision_snapshot)
        except BaseException:
            # 事务已回滚；若连回滚都没能留下旧表（例如 DDL 被隐式提交），
            # 就用上面的内存快照把 marker 补回原表，宁可多写也不丢一条。
            self._restore_schema_metadata_snapshot_sync(schema_snapshot, schema_columns)
            self._restore_retrieval_revision_snapshot_sync(
                revision_snapshot, revision_columns
            )
            raise

    @staticmethod
    def _control_cell_text(value: Any, limit: int = 0) -> str:
        """Coerce a legacy control-table cell to text without losing content."""

        if value is None:
            return ""
        if isinstance(value, bytes):
            text = value.decode("utf-8", "replace")
        elif isinstance(value, str):
            text = value
        else:
            text = str(value)
        return clean_text(text, limit) if limit else text

    def _rebuild_schema_metadata_sync(self, snapshot: list[dict[str, Any]]) -> None:
        """Copy every legacy key into a freshly created canonical table, then swap."""

        seen: set[str] = set()
        canonical: list[tuple[str, str, str]] = []
        for row in snapshot:
            key = self._control_cell_text(
                row.get("key") if "key" in row else row.get("name"), 160
            )
            if not key or key in seen:
                continue
            seen.add(key)
            canonical.append(
                (
                    key,
                    self._control_cell_text(row.get("value")),
                    self._control_cell_text(row.get("updated_at")),
                )
            )
        self._conn.execute("DROP TABLE IF EXISTS schema_metadata_repaired")
        self._conn.execute(
            """
            CREATE TABLE schema_metadata_repaired (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._conn.executemany(
            "INSERT INTO schema_metadata_repaired(key,value,updated_at) VALUES(?,?,?)",
            canonical,
        )
        self._conn.execute("DROP TABLE schema_metadata")
        self._conn.execute(
            "ALTER TABLE schema_metadata_repaired RENAME TO schema_metadata"
        )

    def _rebuild_retrieval_revision_sync(self, snapshot: list[dict[str, Any]]) -> None:
        """Keep the revision counter across the table swap (it only has one row)."""

        remembered_revision = 0
        for row in snapshot:
            if str(row.get("singleton", 1)).strip() not in {"", "1"}:
                continue
            try:
                remembered_revision = max(0, int(row.get("revision") or 0))
            except (TypeError, ValueError):
                remembered_revision = 0
            break
        self._conn.execute("DROP TABLE IF EXISTS retrieval_revision_repaired")
        self._conn.execute(
            """
            CREATE TABLE retrieval_revision_repaired (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            "INSERT INTO retrieval_revision_repaired(singleton,revision) VALUES(1,?)",
            (remembered_revision,),
        )
        self._conn.execute("DROP TABLE retrieval_revision")
        self._conn.execute(
            "ALTER TABLE retrieval_revision_repaired RENAME TO retrieval_revision"
        )

    def _restore_schema_metadata_snapshot_sync(
        self, snapshot: list[dict[str, Any]], old_columns: set[str]
    ) -> None:
        """Best-effort write-back of the in-memory marker snapshot after a failure."""

        if not snapshot:
            return
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        current = self._table_column_names_sync("schema_metadata")
        if not {"key", "value"}.issubset(current):
            return
        has_updated_at = "updated_at" in current
        existing = {
            self._control_cell_text(row[0], 160)
            for row in self._conn.execute("SELECT key FROM schema_metadata").fetchall()
        }
        for row in snapshot:
            key = self._control_cell_text(
                row.get("key") if "key" in row else row.get("name"), 160
            )
            if not key or key in existing:
                continue
            existing.add(key)
            if has_updated_at:
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_metadata(key,value,updated_at) "
                    "VALUES(?,?,?)",
                    (
                        key,
                        self._control_cell_text(row.get("value")),
                        self._control_cell_text(row.get("updated_at")),
                    ),
                )
            else:
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_metadata(key,value) VALUES(?,?)",
                    (key, self._control_cell_text(row.get("value"))),
                )

    def _restore_retrieval_revision_snapshot_sync(
        self, snapshot: list[dict[str, Any]], old_columns: set[str]
    ) -> None:
        """Best-effort write-back of the revision counter after a failed swap."""

        if not snapshot:
            return
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS retrieval_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        current = self._table_column_names_sync("retrieval_revision")
        if not {"singleton", "revision"}.issubset(current):
            return
        try:
            row = self._conn.execute(
                "SELECT revision FROM retrieval_revision WHERE singleton=1"
            ).fetchone()
            if row is not None and int(row[0] or 0) > 0:
                return
        except (TypeError, ValueError):
            pass
        for item in snapshot:
            try:
                remembered_revision = max(0, int(item.get("revision") or 0))
            except (TypeError, ValueError):
                remembered_revision = 0
            self._conn.execute(
                "INSERT OR IGNORE INTO retrieval_revision(singleton,revision) VALUES(1,?)",
                (remembered_revision,),
            )
            break

    def _redact_existing_sensitive_rows_sync(self) -> None:
        """Idempotently scrub legacy rows before recall, embedding, or export."""
        marker = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='sensitive_redaction_version'"
        ).fetchone()
        if marker is not None and clean_text(marker["value"], 80) == self.SENSITIVE_REDACTION_VERSION:
            return
        rekeyed = False
        for row in self._conn.execute("SELECT id, content, evidence, metadata FROM memories").fetchall():
            content = redact_sensitive_text(row["content"])
            evidence = redact_sensitive_text(row["evidence"])
            metadata = redact_sensitive_value(json_loads(row["metadata"], {}))
            encoded_metadata = json_dumps(metadata)
            if content != row["content"] or evidence != row["evidence"] or encoded_metadata != row["metadata"]:
                content_changed = content != row["content"]
                self._conn.execute(
                    """UPDATE memories
                       SET content=?, evidence=?, metadata=?,
                           canonical_key=CASE WHEN ? THEN '' ELSE canonical_key END,
                           content_fingerprint=CASE WHEN ? THEN '' ELSE content_fingerprint END
                       WHERE id=?""",
                    (content, evidence, encoded_metadata, content_changed, content_changed, row["id"]),
                )
                if content_changed:
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (row["id"],),
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed)
                rekeyed = rekeyed or content_changed
        for row in self._conn.execute("SELECT id, content, metadata FROM timeline").fetchall():
            content = redact_sensitive_text(row["content"])
            metadata = redact_sensitive_value(json_loads(row["metadata"], {}))
            encoded_metadata = json_dumps(metadata)
            if content != row["content"] or encoded_metadata != row["metadata"]:
                self._conn.execute(
                    "UPDATE timeline SET content=?, metadata=? WHERE id=?",
                    (content, encoded_metadata, row["id"]),
                )
        self._redact_legacy_auxiliary_tables_sync()
        if rekeyed:
            self._backfill_memory_atom_v2_sync()
        self._conn.execute(
            """INSERT INTO schema_metadata(key,value,updated_at) VALUES('sensitive_redaction_version',?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (self.SENSITIVE_REDACTION_VERSION, utc_now()),
        )

    def _remove_legacy_redaction_tracking_triggers_sync(self) -> None:
        """Remove legacy triggers that made every safe write rescan the full store.

        Store write APIs redact text and metadata before persistence. The old
        triggers could not distinguish those safe writes from legacy data, so
        one new chat message invalidated the marker and forced an O(N) scan on
        the next startup.
        """
        self._conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_redaction_memories_insert;
            DROP TRIGGER IF EXISTS trg_redaction_memories_update;
            DROP TRIGGER IF EXISTS trg_redaction_timeline_insert;
            DROP TRIGGER IF EXISTS trg_redaction_timeline_update;
            """
        )

    def _redact_legacy_auxiliary_tables_sync(self) -> None:
        """Scrub older secondary projections that can surface memory text."""
        secret_node_ids: list[str] = []
        for row in self._conn.execute("SELECT id,label FROM knowledge_nodes").fetchall():
            if redact_sensitive_text(row["label"]) != row["label"]:
                secret_node_ids.append(row["id"])
        if secret_node_ids:
            for chunk in _chunk_sequence(secret_node_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM knowledge_edges WHERE source_node_id IN ({placeholders}) OR target_node_id IN ({placeholders})",
                    [*chunk, *chunk],
                )
                self._conn.execute(
                    f"DELETE FROM knowledge_nodes WHERE id IN ({placeholders})",
                    chunk,
                )

        secret_fact_ids: list[str] = []
        for row in self._conn.execute("SELECT id,claim_summary FROM portrait_facts").fetchall():
            if redact_sensitive_text(row["claim_summary"]) != row["claim_summary"]:
                secret_fact_ids.append(row["id"])
        if secret_fact_ids:
            for chunk in _chunk_sequence(secret_fact_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM portrait_learning_queue WHERE fact_id IN ({placeholders})",
                    chunk,
                )
                self._conn.execute(
                    f"DELETE FROM portrait_facts WHERE id IN ({placeholders})",
                    chunk,
                )

        table_columns = {
            "identities": ((), ("profile",)),
            "summary_failures": (("last_error",), ("metadata",)),
            "chat_import_batches": (("error",), ("speaker_map", "options", "stats")),
            "chat_import_segments": (("transcript", "error"), ("result",)),
            "relationship_edges": (("evidence",), ("metadata",)),
            "knowledge_nodes": (("label",), ("metadata",)),
            "knowledge_edges": (("evidence",), ("metadata",)),
            "cross_window_threads": (("topic", "content"), ("metadata",)),
            "injection_logs": (("query",), ("blocked_reasons",)),
            "portrait_people": ((), ("capability_summary",)),
            "portrait_facts": (("claim_summary",), ("context_refs",)),
            "portrait_suppressions": (("reason",), ()),
            "portrait_operations": ((), ("snapshot",)),
        }
        for table, (text_columns, json_columns) in table_columns.items():
            columns = [*text_columns, *json_columns]
            if not columns:
                continue
            selected = ",".join(columns)
            rows = self._conn.execute(
                f"SELECT rowid AS _redact_rowid,{selected} FROM {table}"
            ).fetchall()
            for row in rows:
                values: list[str] = []
                changed = False
                for column in text_columns:
                    raw = str(row[column] or "")
                    safe = redact_sensitive_text(raw)
                    values.append(safe)
                    changed = changed or safe != raw
                for column in json_columns:
                    raw = str(row[column] or "")
                    decoded = json_loads(raw, {})
                    safe = json_dumps(redact_sensitive_value(decoded))
                    values.append(safe)
                    changed = changed or safe != raw
                if changed:
                    assignments = ",".join(f"{column}=?" for column in columns)
                    self._conn.execute(
                        f"UPDATE {table} SET {assignments} WHERE rowid=?",
                        [*values, row["_redact_rowid"]],
                    )


    def _ensure_retrieval_revision_sync(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS retrieval_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO retrieval_revision(singleton, revision) VALUES(1, 0);

            CREATE TRIGGER IF NOT EXISTS trg_memories_retrieval_revision_insert
            AFTER INSERT ON memories
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_memories_retrieval_revision_delete
            AFTER DELETE ON memories
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            DROP TRIGGER IF EXISTS trg_memories_retrieval_revision_update;
            CREATE TRIGGER IF NOT EXISTS trg_memories_retrieval_revision_update
            AFTER UPDATE OF
                memory_type, subject_kind, subject_id, subject_name, subject_role,
                object_kind, object_id, object_name, object_role, scope, session_id,
                subject_person_id, identity_assurance,
                platform, message_id, group_id, visibility, sayability, reality_level,
                lifecycle, content, evidence, confidence, importance, review_status,
                tags, metadata, created_at, updated_at, occurred_at, source_plugin,
                import_batch_id, content_fingerprint, merged_count, supersedes_id,
                owner_bot_id, validity_status, valid_from, valid_to, salience,
                durability, sensitivity, canonical_key
            ON memories
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_retrieval_revision_insert
            AFTER INSERT ON memory_acl_rules
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_retrieval_revision_update
            AFTER UPDATE ON memory_acl_rules
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_retrieval_revision_delete
            AFTER DELETE ON memory_acl_rules
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_retrieval_revision_insert
            AFTER INSERT ON memory_acl_policies
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_retrieval_revision_update
            AFTER UPDATE ON memory_acl_policies
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_retrieval_revision_delete
            AFTER DELETE ON memory_acl_policies
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_retrieval_revision_insert
            AFTER INSERT ON memory_embeddings
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_embeddings_retrieval_revision_update
            AFTER UPDATE ON memory_embeddings
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_embeddings_retrieval_revision_delete
            AFTER DELETE ON memory_embeddings
            BEGIN
                UPDATE retrieval_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TABLE IF NOT EXISTS knowledge_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO knowledge_revision(singleton, revision) VALUES(1, 0);

            DROP TRIGGER IF EXISTS trg_knowledge_nodes_retrieval_revision_insert;
            DROP TRIGGER IF EXISTS trg_knowledge_nodes_retrieval_revision_update;
            DROP TRIGGER IF EXISTS trg_knowledge_nodes_retrieval_revision_delete;
            DROP TRIGGER IF EXISTS trg_knowledge_edges_retrieval_revision_insert;
            DROP TRIGGER IF EXISTS trg_knowledge_edges_retrieval_revision_update;
            DROP TRIGGER IF EXISTS trg_knowledge_edges_retrieval_revision_delete;

            CREATE TRIGGER IF NOT EXISTS trg_knowledge_nodes_knowledge_revision_insert
            AFTER INSERT ON knowledge_nodes
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_nodes_knowledge_revision_update
            AFTER UPDATE ON knowledge_nodes
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_nodes_knowledge_revision_delete
            AFTER DELETE ON knowledge_nodes
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_knowledge_edges_knowledge_revision_insert
            AFTER INSERT ON knowledge_edges
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_edges_knowledge_revision_update
            AFTER UPDATE ON knowledge_edges
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_knowledge_edges_knowledge_revision_delete
            AFTER DELETE ON knowledge_edges
            BEGIN
                UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TABLE IF NOT EXISTS buckets_meta_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO buckets_meta_revision(singleton, revision) VALUES(1, 0);

            CREATE TRIGGER IF NOT EXISTS trg_identities_buckets_meta_revision_insert
            AFTER INSERT ON identities
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_identities_buckets_meta_revision_update
            AFTER UPDATE ON identities
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_identities_buckets_meta_revision_delete
            AFTER DELETE ON identities
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_relationship_edges_buckets_meta_revision_insert
            AFTER INSERT ON relationship_edges
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_relationship_edges_buckets_meta_revision_update
            AFTER UPDATE ON relationship_edges
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_relationship_edges_buckets_meta_revision_delete
            AFTER DELETE ON relationship_edges
            BEGIN
                UPDATE buckets_meta_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            """
        )

    def _ensure_vector_corpus_delta_sync(self) -> None:
        """Create trigger-backed delta log for incremental VectorCorpus synchronization.

        Only ``memories`` semantic columns (matching ``retrieval_revision``) and
        ``memory_embeddings`` record into ``vector_corpus_changes`` and bump
        ``vector_corpus_revision``. Knowledge-graph and counter-only updates leave
        the corpus revision untouched, while ACL tables bump ``acl_revision`` so
        per-window selection caches invalidate without rescanning vectors.
        """
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS vector_corpus_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO vector_corpus_revision(singleton, revision) VALUES(1, 0);

            CREATE TABLE IF NOT EXISTS vector_corpus_changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_id TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS acl_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO acl_revision(singleton, revision) VALUES(1, 0);

            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_corpus_insert
            AFTER INSERT ON memories
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_corpus_delete
            AFTER DELETE ON memories
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(OLD.id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            DROP TRIGGER IF EXISTS trg_memories_vector_corpus_update;
            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_corpus_update
            AFTER UPDATE OF
                memory_type, subject_kind, subject_id, subject_name, subject_role,
                object_kind, object_id, object_name, object_role, scope, session_id,
                subject_person_id, identity_assurance,
                platform, message_id, group_id, visibility, sayability, reality_level,
                lifecycle, content, evidence, confidence, importance, review_status,
                tags, metadata, created_at, updated_at, occurred_at, source_plugin,
                import_batch_id, content_fingerprint, merged_count, supersedes_id,
                owner_bot_id, validity_status, valid_from, valid_to, salience,
                durability, sensitivity, canonical_key
            ON memories
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id)
                SELECT OLD.id WHERE OLD.id != NEW.id;
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_vector_corpus_insert
            AFTER INSERT ON memory_embeddings
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.memory_id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_vector_corpus_update
            AFTER UPDATE ON memory_embeddings
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id)
                SELECT OLD.memory_id WHERE OLD.memory_id != NEW.memory_id;
                INSERT INTO vector_corpus_changes(memory_id) VALUES(NEW.memory_id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_embeddings_vector_corpus_delete
            AFTER DELETE ON memory_embeddings
            BEGIN
                INSERT INTO vector_corpus_changes(memory_id) VALUES(OLD.memory_id);
                UPDATE vector_corpus_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_acl_revision_insert
            AFTER INSERT ON memory_acl_rules
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_acl_revision_update
            AFTER UPDATE ON memory_acl_rules
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_rules_acl_revision_delete
            AFTER DELETE ON memory_acl_rules
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;

            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_acl_revision_insert
            AFTER INSERT ON memory_acl_policies
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_acl_revision_update
            AFTER UPDATE ON memory_acl_policies
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS trg_acl_policies_acl_revision_delete
            AFTER DELETE ON memory_acl_policies
            BEGIN
                UPDATE acl_revision SET revision = revision + 1 WHERE singleton = 1;
            END;
            """
        )

    def _ensure_source_query_indexes_sync(self) -> None:
        """Incremental, rebuildable raw-message index and cursor revision."""
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS source_query_revision (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO source_query_revision VALUES(1,0);
            CREATE TRIGGER IF NOT EXISTS trg_source_query_revision_ai AFTER INSERT ON timeline
            BEGIN UPDATE source_query_revision SET revision=revision+1 WHERE singleton=1; END;
            CREATE TRIGGER IF NOT EXISTS trg_source_query_revision_ad AFTER DELETE ON timeline
            BEGIN UPDATE source_query_revision SET revision=revision+1 WHERE singleton=1; END;
            CREATE TRIGGER IF NOT EXISTS trg_source_query_revision_au
            AFTER UPDATE OF id,scope,session_id,subject_id,object_id,event_type,content,metadata,occurred_at,created_at ON timeline
            BEGIN UPDATE source_query_revision SET revision=revision+1 WHERE singleton=1; END;
            CREATE INDEX IF NOT EXISTS idx_timeline_source_page
            ON timeline(scope,session_id,julianday(occurred_at) DESC,created_at DESC,id DESC);
        """)
        initialized = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='timeline_source_fts_version'"
        ).fetchone()
        index_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timeline_source_fts'"
        ).fetchone() is not None
        try:
            self._conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS timeline_source_fts
                USING fts5(content, content='timeline', content_rowid='rowid', tokenize='trigram')
            """)
            self._conn.executescript("""
                CREATE TRIGGER IF NOT EXISTS trg_timeline_source_fts_ai AFTER INSERT ON timeline
                BEGIN INSERT INTO timeline_source_fts(rowid,content) VALUES(new.rowid,new.content); END;
                CREATE TRIGGER IF NOT EXISTS trg_timeline_source_fts_ad AFTER DELETE ON timeline
                BEGIN INSERT INTO timeline_source_fts(timeline_source_fts,rowid,content)
                    VALUES('delete',old.rowid,old.content); END;
                CREATE TRIGGER IF NOT EXISTS trg_timeline_source_fts_au AFTER UPDATE OF content ON timeline
                BEGIN
                    INSERT INTO timeline_source_fts(timeline_source_fts,rowid,content)
                        VALUES('delete',old.rowid,old.content);
                    INSERT INTO timeline_source_fts(rowid,content) VALUES(new.rowid,new.content);
                END;
            """)
            if not index_exists or initialized is None or initialized[0] != "trigram-v1":
                self._conn.execute("INSERT INTO timeline_source_fts(timeline_source_fts) VALUES('rebuild')")
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_metadata(key,value,updated_at) VALUES('timeline_source_fts_version','trigram-v1',?)",
                    (utc_now(),),
                )
            self._source_fts_enabled = True
        except sqlite3.OperationalError as exc:
            if "no such tokenizer" not in str(exc) and "no such module" not in str(exc):
                raise
            self._source_fts_enabled = False

    MEMORY_FTS_SCHEMA_VERSION = "contentless-rowid-v2"

    def _create_memory_fts_table_sync(self) -> None:
        """Create rowid-keyed contentless FTS5 table (fallback to regular rowid FTS5 on SQLite < 3.43)."""
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts
                USING fts5(search_text, content='', contentless_delete=1, tokenize='unicode61')
                """
            )
        except sqlite3.OperationalError as exc:
            if "contentless_delete" not in str(exc).lower():
                raise
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts
                USING fts5(search_text, tokenize='unicode61')
                """
            )

    def _ensure_memory_fts_sync(self) -> None:
        try:
            existing = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
            ).fetchone()
            marker = self._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='memory_fts_schema_version'"
            ).fetchone()
            existing_sql = str(existing["sql"] or "").lower() if existing is not None else ""
            migrated = False
            if (
                existing is None
                or "memory_id" in existing_sql
                or marker is None
                or clean_text(marker["value"], 64) != self.MEMORY_FTS_SCHEMA_VERSION
            ):
                if existing is not None:
                    self._conn.execute("DROP TABLE IF EXISTS memory_fts")
                self._create_memory_fts_table_sync()
                migrated = True
            self._fts_enabled = True
            self._fts_uses_rowid = True
            # Placeholder rows remain available to the dedicated Bot Personal
            # bridge, but are intentionally absent from the recall index.
            memory_count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM memories WHERE {self._recallable_memory_sql()}"
                ).fetchone()[0]
                or 0
            )
            fts_count = int(self._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0] or 0)
            if migrated or memory_count != fts_count:
                self._rebuild_memory_fts_sync()
            if migrated:
                self._conn.execute(
                    """INSERT INTO schema_metadata(key,value,updated_at)
                       VALUES('memory_fts_schema_version',?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (self.MEMORY_FTS_SCHEMA_VERSION, utc_now()),
                )
        except sqlite3.Error:
            self._fts_enabled = False

    def _ensure_knowledge_trgm_sync(self) -> None:
        """Maintain a trigram index over knowledge node labels via triggers.

        LIKE '%term%' cannot use a b-tree index, so substring recall over
        ~100k labels needs FTS5 trigram. Triggers keep the index in sync for
        every write path (upsert, cascade delete, clear); a count mismatch at
        startup triggers a full rebuild.
        """
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_label_trgm
                USING fts5(label, node_id UNINDEXED, tokenize='trigram')
                """
            )
            self._conn.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_trgm_ai
                AFTER INSERT ON knowledge_nodes
                BEGIN
                    INSERT INTO knowledge_label_trgm(rowid, node_id, label)
                    VALUES(new.rowid, new.id, new.label);
                END;
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_trgm_ad
                AFTER DELETE ON knowledge_nodes
                BEGIN
                    DELETE FROM knowledge_label_trgm WHERE rowid=old.rowid;
                END;
                CREATE TRIGGER IF NOT EXISTS trg_knowledge_label_trgm_au
                AFTER UPDATE OF label ON knowledge_nodes
                BEGIN
                    DELETE FROM knowledge_label_trgm WHERE rowid=old.rowid;
                    INSERT INTO knowledge_label_trgm(rowid, node_id, label)
                    VALUES(new.rowid, new.id, new.label);
                END;
                """
            )
            node_count = int(self._conn.execute("SELECT COUNT(*) FROM knowledge_nodes").fetchone()[0] or 0)
            trgm_count = int(self._conn.execute("SELECT COUNT(*) FROM knowledge_label_trgm").fetchone()[0] or 0)
            if node_count != trgm_count:
                self._conn.execute("DELETE FROM knowledge_label_trgm")
                self._conn.execute(
                    """
                    INSERT INTO knowledge_label_trgm(rowid, node_id, label)
                    SELECT rowid, id, label FROM knowledge_nodes
                    """
                )
            self._knowledge_trgm_enabled = True
        except sqlite3.Error:
            self._knowledge_trgm_enabled = False

    def _rebuild_memory_fts_sync(self) -> int:
        if not self._fts_enabled:
            return 0
        self._conn.execute("DELETE FROM memory_fts")
        cursor = self._conn.execute(
            f"SELECT rowid AS _fts_rowid, * FROM memories WHERE {self._recallable_memory_sql()}"
        )
        count = 0
        while True:
            rows = cursor.fetchmany(500)
            if not rows:
                break
            batch: list[tuple[int, str]] = []
            for row in rows:
                search_text = self._memory_fts_text(row)
                if search_text:
                    batch.append((int(row["_fts_rowid"]), search_text))
            if batch:
                self._conn.executemany(
                    "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                    batch,
                )
                count += len(batch)
        return count

    async def rebuild_memory_indexes(self) -> dict[str, Any]:
        """Ensure local lexical indexes exist after an external database import."""
        return await asyncio.to_thread(self._rebuild_memory_indexes_sync)

    def _rebuild_memory_indexes_sync(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_memory_fts_sync()
            rebuilt = self._rebuild_memory_fts_sync() if self._fts_enabled else 0
            self._conn.commit()
            return {"fts_enabled": self._fts_enabled, "fts_rebuilt": rebuilt}

    def _memory_rowid_sync(self, memory_id: str) -> int | None:
        row = self._conn.execute(
            "SELECT rowid FROM memories WHERE id=?",
            (memory_id,),
        ).fetchone()
        if row is None:
            return None
        return int(row[0])

    def _upsert_memory_fts_row(self, row: sqlite3.Row | None) -> None:
        if not self._fts_enabled or row is None:
            return
        memory_id = clean_text(row["id"], 120)
        if not memory_id:
            return
        rowid: int | None = None
        for key in ("_fts_rowid", "rowid"):
            val = row_value(row, key, None)
            if isinstance(val, int) and val > 0:
                rowid = val
                break
        if rowid is None:
            rowid = self._memory_rowid_sync(memory_id)
        if rowid is None:
            return
        # Do not index storage-only Bot Personal archive references.  This
        # also removes stale entries when an existing row changes source.
        if is_memory_placeholder(MemoryRecord.from_row_light(row)):
            self._conn.execute("DELETE FROM memory_fts WHERE rowid=?", (rowid,))
            return
        search_text = self._memory_fts_text(row)
        self._conn.execute("DELETE FROM memory_fts WHERE rowid=?", (rowid,))
        if search_text:
            self._conn.execute(
                "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                (rowid, search_text),
            )

    def _delete_memory_fts_row(self, memory_id: str, *, rowid: int | None = None) -> None:
        if not self._fts_enabled:
            return
        target_rowid = rowid
        if target_rowid is None:
            memory_id = clean_text(memory_id, 120)
            if not memory_id:
                return
            target_rowid = self._memory_rowid_sync(memory_id)
        if target_rowid is not None:
            self._conn.execute("DELETE FROM memory_fts WHERE rowid=?", (int(target_rowid),))

    def _memory_fts_text(self, row: sqlite3.Row) -> str:
        if is_memory_placeholder(MemoryRecord.from_row_light(row)):
            return ""
        metadata = json_loads(row["metadata"], {})
        if not isinstance(metadata, dict):
            metadata = {}
        tags = json_loads(row["tags"], [])
        if not isinstance(tags, list):
            tags = []
        metadata_parts: list[str] = []
        for key in (
            "canonical_summary",
            "persona_summary",
            "memory_reason",
            "title",
            "topic",
            "fact_key",
        ):
            value = metadata.get(key)
            if isinstance(value, dict):
                value = json_dumps(value)
            if value:
                metadata_parts.append(clean_text(value, 800))
        for key in ("key_facts", "routine_check_notes", "topics", "participants", "aliases", "query_anchors"):
            value = metadata.get(key)
            if isinstance(value, list):
                metadata_parts.extend(clean_text(item, 160) for item in value if clean_text(item, 160))
        parts = [
            row["memory_type"],
            row["subject_id"],
            row["subject_name"],
            row["object_id"],
            row["object_name"],
            row["session_id"],
            row["group_id"],
            row["content"],
            row["evidence"],
            " ".join(clean_text(tag, 80) for tag in tags if clean_text(tag, 80)),
            " ".join(metadata_parts),
        ]
        text = clean_text(" ".join(part for part in parts if part), 8000)
        bigrams = self._cjk_bigrams(text)
        return clean_text(f"{text} {' '.join(bigrams)}", 12000)

    @staticmethod
    def _cjk_bigrams(text: str) -> list[str]:
        compact = re.sub(r"\s+", "", clean_text(text, 8000))
        chunks = re.findall(r"[\u4e00-\u9fff]{2,}", compact)
        result: list[str] = []
        seen: set[str] = set()
        for chunk in chunks:
            for index in range(0, len(chunk) - 1):
                gram = chunk[index : index + 2]
                if gram not in seen:
                    seen.add(gram)
                    result.append(gram)
                if len(result) >= 512:
                    return result
        return result

    def _ensure_memory_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        salience_added = "salience" not in existing
        atom_columns_added = False
        additions = {
            "content_fingerprint": "TEXT NOT NULL DEFAULT ''",
            "merged_count": "INTEGER NOT NULL DEFAULT 1",
            "supersedes_id": "TEXT NOT NULL DEFAULT ''",
            "owner_bot_id": "TEXT NOT NULL DEFAULT ''",
            "validity_status": (
                "TEXT NOT NULL DEFAULT 'active' "
                "CHECK(validity_status IN ('active','superseded','expired','archived','deleted','quarantined'))"
            ),
            "valid_from": "TEXT NOT NULL DEFAULT ''",
            "valid_to": "TEXT NOT NULL DEFAULT ''",
            # SQLite cannot reliably add a NOT NULL column with a fractional
            # default to a populated legacy table.  Use an integer default for
            # the ALTER TABLE path; _backfill_memory_atom_v2_sync restores the
            # legacy metadata/importance-derived value immediately afterwards.
            "salience": "REAL NOT NULL DEFAULT 0 CHECK(salience >= 0 AND salience <= 1)",
            "durability": (
                "TEXT NOT NULL DEFAULT 'normal' "
                "CHECK(durability IN ('ephemeral','short','normal','durable','pinned'))"
            ),
            "sensitivity": (
                "TEXT NOT NULL DEFAULT 'private' "
                "CHECK(sensitivity IN ('public','internal','private','restricted'))"
            ),
            "reinforcement_score": (
                "REAL NOT NULL DEFAULT 0 CHECK(reinforcement_score >= 0 AND reinforcement_score <= 1)"
            ),
            "injection_count": "INTEGER NOT NULL DEFAULT 0 CHECK(injection_count >= 0)",
            "last_injected_at": "TEXT NOT NULL DEFAULT ''",
            "canonical_key": "TEXT NOT NULL DEFAULT ''",
            "subject_person_id": "TEXT NOT NULL DEFAULT ''",
            "identity_assurance": "TEXT NOT NULL DEFAULT ''",
        }
        for name, ddl in additions.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")
                if name not in {"subject_person_id", "identity_assurance"}:
                    atom_columns_added = True

        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_subject_person "
            "ON memories(subject_person_id, identity_assurance, visibility, lifecycle)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_active_reinforcement "
            "ON memories(id) WHERE lifecycle != 'archived' AND reinforcement_score > 0"
        )

        marker = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='memory_atom_v2_backfill_version'"
        ).fetchone()
        needs_backfill = (
            atom_columns_added
            or marker is None
            or clean_text(marker["value"], 40) != self.MEMORY_ATOM_BACKFILL_VERSION
        )
        if not needs_backfill:
            return

        self._backfill_memory_atom_v2_sync(restore_legacy_salience=salience_added)
        self._conn.execute(
            """
            INSERT INTO schema_metadata(key,value,updated_at)
            VALUES('memory_atom_v2_backfill_version',?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (self.MEMORY_ATOM_BACKFILL_VERSION, utc_now()),
        )

    def _backfill_memory_atom_v2_sync(self, *, restore_legacy_salience: bool = False) -> int:
        """Populate v2 atom columns without rewriting legacy content or timestamps."""

        rows = self._conn.execute("SELECT * FROM memories").fetchall()
        updated = 0
        columns = (
            "owner_bot_id",
            "validity_status",
            "valid_from",
            "valid_to",
            "salience",
            "durability",
            "sensitivity",
            "reinforcement_score",
            "injection_count",
            "last_injected_at",
            "canonical_key",
            "content_fingerprint",
        )
        for row in rows:
            record = MemoryRecord.from_row(row)
            if restore_legacy_salience and not row["salience"]:
                metadata = json_loads(row["metadata"], {})
                if isinstance(metadata, dict):
                    # The migration default is deliberately zero for SQLite
                    # compatibility; recover the legacy semantic default or
                    # explicit metadata value before writing the atom fields.
                    record.salience = metadata.get("salience", record.importance)
            values = record.to_db()
            current = tuple(row[name] for name in columns)
            desired = tuple(values[name] for name in columns)
            if current == desired:
                continue
            self._conn.execute(
                """
                UPDATE memories
                SET owner_bot_id=?, validity_status=?, valid_from=?, valid_to=?,
                    salience=?, durability=?, sensitivity=?, reinforcement_score=?,
                    injection_count=?, last_injected_at=?, canonical_key=?,
                    content_fingerprint=?
                WHERE id=?
                """,
                [*desired, record.id],
            )
            updated += 1
        return updated

    def _backfill_memory_tier_sync(self) -> int:
        """给旧记忆补一次"她该记多久"的判断（2.3.7）。

        只碰 durability 还是 normal/short/ephemeral 的行：够刻骨的钉住、够要紧的
        留久一点，其余原样不动；正文一个字都不改，也不删任何一行。分块提交，
        几十万行也不会卡住启动；跑完写 schema_metadata 标记，之后启动不再扫。
        """
        key = "memory_tier_backfill_version"
        marker_row = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?", (key,)
        ).fetchone()
        marker = clean_text(marker_row["value"], 240) if marker_row else ""
        version, _, cursor = marker.partition("|")
        if version == self.MEMORY_TIER_BACKFILL_VERSION and not cursor:
            return 0

        retiered = 0
        while True:
            rows = self._conn.execute(
                """
                SELECT id, memory_type, content, durability, importance, tags, metadata
                FROM memories
                WHERE id > ?
                  AND lifecycle != 'archived'
                  AND COALESCE(validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                  AND COALESCE(durability, 'normal') IN ('normal', 'short', 'ephemeral')
                ORDER BY id ASC
                LIMIT ?
                """,
                (cursor, self.MEMORY_TIER_BACKFILL_CHUNK),
            ).fetchall()
            if not rows:
                break
            for memory_row in rows:
                cursor = clean_text(memory_row["id"], 120)
                tags = json_loads(memory_row["tags"], [])
                metadata = json_loads(memory_row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                tier = classify_tier(
                    memory_row["content"],
                    memory_type=clean_text(memory_row["memory_type"], 60),
                    durability=clean_text(memory_row["durability"], 20) or "normal",
                    importance=float(memory_row["importance"] or 0.0),
                    tags=tags if isinstance(tags, list) else [],
                    metadata=metadata,
                )
                if tier not in {"imprint", "important"}:
                    continue
                wanted = durability_for_tier(tier)
                if (
                    metadata.get("memory_tier") == tier
                    and clean_text(memory_row["durability"], 20) == wanted
                ):
                    continue
                metadata["memory_tier"] = tier
                self._conn.execute(
                    "UPDATE memories SET durability=?, metadata=? WHERE id=?",
                    (wanted, json_dumps(metadata), memory_row["id"]),
                )
                retiered += 1
            exhausted = len(rows) < self.MEMORY_TIER_BACKFILL_CHUNK
            next_marker = (
                self.MEMORY_TIER_BACKFILL_VERSION
                if exhausted
                else f"{self.MEMORY_TIER_BACKFILL_VERSION}|{cursor}"
            )
            self._conn.execute(
                """
                INSERT INTO schema_metadata(key,value,updated_at)
                VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, next_marker, utc_now()),
            )
            self._conn.commit()
            if exhausted:
                break
        return retiered

    def _ensure_timeline_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(timeline)").fetchall()
        }
        additions = {
            "summarized_at": "TEXT NOT NULL DEFAULT ''",
            "message_id": "TEXT NOT NULL DEFAULT ''",
            "dedupe_key": "TEXT NOT NULL DEFAULT ''",
            "retention_class": "TEXT NOT NULL DEFAULT 'normal'",
            "import_batch_id": "TEXT NOT NULL DEFAULT ''",
            "source_sequence": "INTEGER NOT NULL DEFAULT 0",
            # 多 bot 隔离：timeline 原先没有归属列，多个 bot 共用同一 session_id
            # 时会互相读到对方的事件。旧库用幂等 ALTER 补列，历史行默认 ''
            # （按「公共」处理，保持旧数据可读）。
            "bot_id": "TEXT NOT NULL DEFAULT ''",
        }
        for name, ddl in additions.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE timeline ADD COLUMN {name} {ddl}")
        if "bot_id" not in existing:
            # 历史行 metadata 里本来就有 owner_bot_id（service 写入时带的），
            # 补列后回填一次，让老数据按真实归属过滤而不是全成了公共数据。
            try:
                self._conn.execute(
                    """UPDATE timeline SET bot_id=COALESCE(json_extract(metadata,'$.owner_bot_id'),'')
                       WHERE bot_id='' AND metadata LIKE '%"owner_bot_id"%'"""
                )
            except sqlite3.OperationalError:
                # 极老的 SQLite 没有 JSON1：保留 ''（公共）语义，绝不阻断启动。
                pass

    def _ensure_acl_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(memory_acl_rules)").fetchall()
        }
        if "effect" not in existing:
            self._conn.execute("ALTER TABLE memory_acl_rules ADD COLUMN effect TEXT NOT NULL DEFAULT 'allow'")
        policy_columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(memory_acl_policies)").fetchall()
        }
        if "capture_enabled" not in policy_columns:
            self._conn.execute(
                "ALTER TABLE memory_acl_policies ADD COLUMN capture_enabled INTEGER"
            )
        if "recall_enabled" not in policy_columns:
            self._conn.execute(
                "ALTER TABLE memory_acl_policies ADD COLUMN recall_enabled INTEGER"
            )

    def _ensure_injection_log_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(injection_logs)").fetchall()
        }
        if "user_id" not in existing:
            self._conn.execute(
                "ALTER TABLE injection_logs ADD COLUMN user_id TEXT NOT NULL DEFAULT ''"
            )
        if "bot_id" not in existing:
            self._conn.execute(
                "ALTER TABLE injection_logs ADD COLUMN bot_id TEXT NOT NULL DEFAULT ''"
            )

        if "retrieval_info" not in existing:
            self._conn.execute(
                "ALTER TABLE injection_logs ADD COLUMN retrieval_info TEXT NOT NULL DEFAULT '{}'"
            )

    def _ensure_portrait_columns_sync(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(portrait_evidence)").fetchall()
        }
        if "statement_fingerprint" not in existing:
            self._conn.execute("ALTER TABLE portrait_evidence ADD COLUMN statement_fingerprint TEXT NOT NULL DEFAULT ''")

    async def upsert_portrait_person_projection(
        self,
        person_ref: dict[str, Any],
        capability_summary: dict[str, Any],
        *,
        source_scope: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._upsert_portrait_person_projection_sync,
            deepcopy(person_ref),
            deepcopy(capability_summary),
            source_scope,
        )

    def _upsert_portrait_person_projection_sync(
        self,
        person_ref: dict[str, Any],
        capability_summary: dict[str, Any],
        source_scope: str,
    ) -> dict[str, Any]:
        person_id = clean_text(person_ref.get("person_id"), 80)
        identity_key = clean_text(person_ref.get("resolved_identity_key"), 96)
        revision = int(person_ref.get("projection_revision") or 0)
        assurance = clean_text(person_ref.get("identity_assurance"), 40)
        status = clean_text(person_ref.get("profile_status"), 40)
        source_scope = clean_text(source_scope, 80)
        if (
            not person_id
            or not identity_key
            or revision < 1
            or assurance not in {"unverified", "observed", "verified", "explicit_linked"}
            or status not in {"active", "suspended", "quarantined", "deleted"}
        ):
            return {"ok": False, "code": "bridge_person_mismatch", "state": "invalid"}
        now = utc_now()
        with self._lock:
            previous = self._conn.execute(
                "SELECT * FROM portrait_people WHERE person_id=?", (person_id,)
            ).fetchone()
            if previous is not None:
                old_revision = int(previous["projection_revision"] or 0)
                if old_revision > revision:
                    return {"ok": False, "code": "bridge_stale_revision", "state": "stale", "projection_revision": old_revision}
                if old_revision == revision and previous["resolved_identity_key"] != identity_key:
                    return {"ok": False, "code": "bridge_person_mismatch", "state": "invalid"}
            portrait_revision = int(previous["portrait_revision"] or 0) if previous is not None else 0
            durable_capability_summary = capability_summary
            if previous is not None and source_scope and not (
                source_scope == "private" or source_scope.startswith("private@")
            ):
                durable_capability_summary = json_loads(previous["capability_summary"], {})
            self._conn.execute(
                """
                INSERT INTO portrait_people(
                    person_id, resolved_identity_key, projection_revision, identity_assurance,
                    profile_status, capability_summary, portrait_revision, last_synced_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(person_id) DO UPDATE SET
                    resolved_identity_key=excluded.resolved_identity_key,
                    projection_revision=excluded.projection_revision,
                    identity_assurance=excluded.identity_assurance,
                    profile_status=excluded.profile_status,
                    capability_summary=excluded.capability_summary,
                    last_synced_at=excluded.last_synced_at,
                    updated_at=excluded.updated_at
                """,
                (
                    person_id,
                    identity_key,
                    revision,
                    clean_text(person_ref.get("identity_assurance"), 40),
                    clean_text(person_ref.get("profile_status"), 40),
                    json_dumps(durable_capability_summary),
                    portrait_revision,
                    now,
                    now,
                ),
            )
            if source_scope:
                self._conn.execute(
                    """
                    INSERT INTO portrait_scope_capabilities(
                        person_id, source_scope, capability_summary, projection_revision, updated_at
                    ) VALUES(?,?,?,?,?)
                    ON CONFLICT(person_id, source_scope) DO UPDATE SET
                        capability_summary=excluded.capability_summary,
                        projection_revision=excluded.projection_revision,
                        updated_at=excluded.updated_at
                    """,
                    (person_id, source_scope, json_dumps(capability_summary), revision, now),
                )
            self._conn.commit()
        return {"ok": True, "code": "profile_exact", "state": "ready", "portrait_revision": portrait_revision}

    async def portrait_projection_decision(self, person_ref: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._portrait_projection_decision_sync, deepcopy(person_ref))

    def _portrait_projection_decision_sync(self, person_ref: dict[str, Any]) -> dict[str, Any]:
        person_id = clean_text(person_ref.get("person_id"), 80)
        identity_key = clean_text(person_ref.get("resolved_identity_key"), 96)
        revision = int(person_ref.get("projection_revision") or 0)
        assurance = clean_text(person_ref.get("identity_assurance"), 40)
        if not person_id or not identity_key or revision < 1 or assurance not in {"observed", "verified", "explicit_linked"}:
            return {"ok": False, "code": "bridge_person_mismatch"}
        with self._lock:
            row = self._conn.execute(
                "SELECT resolved_identity_key, projection_revision, identity_assurance, profile_status FROM portrait_people WHERE person_id=?",
                (person_id,),
            ).fetchone()
        if row is None:
            return {"ok": False, "code": "bridge_unavailable"}
        if clean_text(row["resolved_identity_key"], 96) != identity_key:
            return {"ok": False, "code": "bridge_person_mismatch"}
        if int(row["projection_revision"] or 0) != revision:
            return {"ok": False, "code": "bridge_stale_revision"}
        if clean_text(row["identity_assurance"], 40) not in {"observed", "verified", "explicit_linked"}:
            return {"ok": False, "code": "bridge_person_mismatch"}
        if clean_text(row["profile_status"], 40) != "active":
            return {"ok": False, "code": "bridge_person_mismatch"}
        return {"ok": True, "code": "profile_exact"}

    async def add_portrait_evidence(self, evidence: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._add_portrait_evidence_sync, deepcopy(evidence))

    def _add_portrait_evidence_sync(self, evidence: dict[str, Any]) -> dict[str, Any]:
        person_id = clean_text(evidence.get("person_id"), 80)
        evidence_key = clean_text(evidence.get("evidence_hash"), 80)
        if not person_id or not re.fullmatch(r"[0-9a-f]{64}", evidence_key):
            return {"ok": False, "code": "portrait_evidence_invalid", "created": False}
        statement_key = clean_text(evidence.get("statement_fingerprint"), 80)
        if not re.fullmatch(r"[0-9a-f]{64}", statement_key):
            statement_key = evidence_key
        context_refs = evidence.get("context_refs") if isinstance(evidence.get("context_refs"), list) else []
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO portrait_evidence(
                    evidence_hash, person_id, origin_identity_key, scope, session_id, message_id, statement_fingerprint, context_refs, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    evidence_key,
                    person_id,
                    clean_text(evidence.get("origin_identity_key"), 96),
                    clean_text(evidence.get("scope"), 80),
                    clean_text(evidence.get("session_id"), 200),
                    clean_text(evidence.get("message_id"), 120),
                    statement_key,
                    json_dumps([clean_text(item, 160) for item in context_refs if clean_text(item, 160)][:8]),
                    now,
                ),
            )
            self._conn.commit()
        return {"ok": True, "code": "portrait_evidence_recorded", "created": bool(cur.rowcount)}

    def _portrait_suppressed_sync(self, person_id: str, dimension: str, claim_hash: str, scope: str) -> bool:
        now = utc_now()
        row = self._conn.execute(
            """
            SELECT 1 FROM portrait_suppressions
            WHERE person_id=? AND dimension=? AND normalized_claim_hash=?
              AND status IN ('active', 'reconfirmation_pending')
              AND (scope='' OR scope=?)
              AND (expires_at='' OR expires_at>?)
            LIMIT 1
            """,
            (person_id, dimension, claim_hash, scope, now),
        ).fetchone()
        return row is not None

    @staticmethod
    def _portrait_timestamp_is_fresh(value: Any, freshness_days: int) -> bool:
        """Treat malformed or stale inferred timestamps as unusable."""
        text = clean_text(value, 80)
        if not text:
            return False
        try:
            observed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return False
        age = datetime.now(timezone.utc) - observed.astimezone(timezone.utc)
        return age.total_seconds() <= max(1, freshness_days) * 86400

    @staticmethod
    def _portrait_scope_allows_row(
        row: sqlite3.Row,
        requested_scope: str,
        legacy_scope: str = "",
    ) -> bool:
        usable_scope = clean_text(row["usable_scope"], 80)
        source_scope = clean_text(row["source_scope"], 80)
        if usable_scope == "self_low_global":
            source_persona = portrait_scope_persona(source_scope)
            requested_persona = portrait_scope_persona(requested_scope)
            return not source_persona or (
                bool(requested_persona) and source_persona == requested_persona
            )
        return usable_scope == "source_only" and bool(requested_scope) and source_scope in {
            requested_scope,
            legacy_scope,
        }

    def _portrait_scope_capability_sync(
        self,
        person_id: str,
        source_scope: str,
        *,
        legacy_scope: str = "",
    ) -> dict[str, Any]:
        source_scope = clean_text(source_scope, 80)
        row = self._conn.execute(
            "SELECT capability_summary FROM portrait_scope_capabilities WHERE person_id=? AND source_scope=?",
            (person_id, source_scope),
        ).fetchone()
        if row is not None:
            value = json_loads(row["capability_summary"], {})
            return value if isinstance(value, dict) else {}
        if (
            source_scope == "private"
            or source_scope.startswith("group:")
        ):
            person = self._conn.execute(
                "SELECT capability_summary FROM portrait_people WHERE person_id=?",
                (person_id,),
            ).fetchone()
            value = json_loads(person["capability_summary"], {}) if person is not None else {}
            return value if isinstance(value, dict) else {}
        return {}

    def _bump_portrait_revision_sync(self, person_id: str) -> int:
        self._conn.execute(
            "UPDATE portrait_people SET portrait_revision=portrait_revision+1, updated_at=? WHERE person_id=?",
            (utc_now(), person_id),
        )
        row = self._conn.execute("SELECT portrait_revision FROM portrait_people WHERE person_id=?", (person_id,)).fetchone()
        return int(row["portrait_revision"] or 0) if row is not None else 0

    async def upsert_portrait_fact(self, fact: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._upsert_portrait_fact_sync, deepcopy(fact))

    def _upsert_portrait_fact_sync(self, fact: dict[str, Any]) -> dict[str, Any]:
        fact = redact_sensitive_value(fact)
        person_id = clean_text(fact.get("person_id"), 80)
        dimension = clean_text(fact.get("dimension"), 80)
        claim_hash = clean_text(fact.get("normalized_claim_hash"), 80)
        tier = clean_text(fact.get("portrait_tier"), 24)
        source_scope = clean_text(fact.get("source_scope"), 80)
        if not person_id or not dimension or not re.fullmatch(r"[0-9a-f]{64}", claim_hash) or tier not in {"base", "intelligent"}:
            return {"ok": False, "code": "portrait_fact_invalid", "created": False}
        if not source_scope:
            source_scope = "private"
        now = utc_now()
        evidence_hashes = [
            clean_text(item, 80) for item in (fact.get("evidence_hashes") or [])
            if re.fullmatch(r"[0-9a-f]{64}", clean_text(item, 80))
        ][:16]
        status = clean_text(fact.get("status"), 40) or "active"
        cardinality = clean_text(fact.get("profile_cardinality"), 20).lower()
        single_value = (
            cardinality == "single"
            or dimension in self.PROFILE_SINGLE_VALUE_DIMENSIONS
        )
        with self._lock:
            with self._transaction_sync():
                if self._portrait_suppressed_sync(person_id, dimension, claim_hash, source_scope):
                    return {"ok": False, "code": "portrait_suppressed", "created": False}
                previous = self._conn.execute(
                    """
                    SELECT * FROM portrait_facts WHERE person_id=? AND dimension=?
                      AND normalized_claim_hash=? AND portrait_tier=? AND source_scope=?
                    """,
                    (person_id, dimension, claim_hash, tier, source_scope),
                ).fetchone()
                previous_hashes = json_loads(previous["evidence_hashes"], []) if previous is not None else []
                merged_hashes = list(dict.fromkeys([
                    clean_text(item, 80) for item in previous_hashes + evidence_hashes if clean_text(item, 80)
                ]))[:16]
                fact_id = clean_text(previous["id"], 120) if previous is not None else f"portrait_{stable_fingerprint(person_id, dimension, claim_hash, tier, source_scope)[:24]}"
                revision = int(previous["revision"] or 0) + 1 if previous is not None else 1
                first_at = clean_text(previous["first_evidence_at"], 80) if previous is not None else now
                sensitivity = clean_text(fact.get("sensitivity"), 24)
                if sensitivity not in {"low", "sensitive", "high"}:
                    sensitivity = "high"
                usable_scope = clean_text(fact.get("usable_scope"), 80)
                raw_llm_cross_scene = fact.get("llm_cross_scene_safe")
                llm_cross_scene_safe: bool | None = None
                if raw_llm_cross_scene is False:
                    llm_cross_scene_safe = False
                elif (
                    raw_llm_cross_scene is True
                    and clean_text(fact.get("producer_kind"), 40) == "summary_assertion"
                ):
                    llm_cross_scene_safe = True
                if usable_scope == "self_low_global" and cross_scene_whitelisted_fact(
                    dimension=dimension,
                    claim_summary=fact.get("claim_summary"),
                    sensitivity=sensitivity,
                    source_scope=source_scope,
                    llm_cross_scene_safe=llm_cross_scene_safe,
                ):
                    usable_scope = "self_low_global"
                else:
                    usable_scope = "source_only"
                self._conn.execute(
                    """
                    INSERT INTO portrait_facts(
                        id, person_id, dimension, normalized_claim_hash, claim_summary, portrait_tier,
                        producer_kind, producer_version, derivation_kind, epistemic_status, source_scope,
                        usable_scope, confidence, sensitivity, status, evidence_hashes, context_refs,
                        first_evidence_at, last_evidence_at, expires_at, supersedes_id, revision,
                        operation_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(person_id, dimension, normalized_claim_hash, portrait_tier, source_scope) DO UPDATE SET
                        claim_summary=excluded.claim_summary,
                        producer_kind=excluded.producer_kind,
                        producer_version=excluded.producer_version,
                        derivation_kind=excluded.derivation_kind,
                        epistemic_status=excluded.epistemic_status,
                        usable_scope=excluded.usable_scope,
                        confidence=max(portrait_facts.confidence, excluded.confidence),
                        sensitivity=excluded.sensitivity,
                        status=excluded.status,
                        evidence_hashes=excluded.evidence_hashes,
                        context_refs=excluded.context_refs,
                        last_evidence_at=excluded.last_evidence_at,
                        expires_at=excluded.expires_at,
                        supersedes_id=excluded.supersedes_id,
                        revision=excluded.revision,
                        operation_id=excluded.operation_id,
                        updated_at=excluded.updated_at
                    """,
                    (
                        fact_id, person_id, dimension, claim_hash, clean_text(fact.get("claim_summary"), 180), tier,
                        clean_text(fact.get("producer_kind"), 80), clean_text(fact.get("producer_version"), 80),
                        clean_text(fact.get("derivation_kind"), 80), clean_text(fact.get("epistemic_status"), 80),
                        source_scope, usable_scope, max(0.0, min(1.0, float(fact.get("confidence") or 0.0))),
                        sensitivity, status, json_dumps(merged_hashes),
                        json_dumps([clean_text(item, 160) for item in (fact.get("context_refs") or []) if clean_text(item, 160)][:8]),
                        first_at, now, clean_text(fact.get("expires_at"), 80), clean_text(fact.get("supersedes_id"), 120),
                        revision, clean_text(fact.get("operation_id"), 120),
                        clean_text(previous["created_at"], 80) if previous is not None else now, now,
                    ),
                )
                superseded_ids: list[str] = []
                if status == "active" and single_value:
                    superseded_rows = self._conn.execute(
                        """
                        SELECT id FROM portrait_facts
                        WHERE person_id=? AND dimension=?
                          AND source_scope=? AND status='active' AND id!=?
                        """,
                        (person_id, dimension, source_scope, fact_id),
                    ).fetchall()
                    superseded_ids = [clean_text(row["id"], 120) for row in superseded_rows]
                    if superseded_ids:
                        placeholders = ",".join("?" for _ in superseded_ids)
                        self._conn.execute(
                            f"""
                            UPDATE portrait_facts
                            SET status='superseded', supersedes_id=?, revision=revision+1,
                                operation_id=?, updated_at=?
                            WHERE id IN ({placeholders})
                            """,
                            [fact_id, clean_text(fact.get("operation_id"), 120), now, *superseded_ids],
                        )
                        self._conn.execute(
                            f"""
                            UPDATE portrait_learning_queue
                            SET state='superseded', updated_at=?
                            WHERE fact_id IN ({placeholders}) AND state='pending'
                            """,
                            [now, *superseded_ids],
                        )
                portrait_revision = self._bump_portrait_revision_sync(person_id)
        return {
            "ok": True,
            "code": "portrait_fact_upserted",
            "created": previous is None,
            "fact_id": fact_id,
            "portrait_revision": portrait_revision,
            "superseded": len(superseded_ids),
        }

    async def list_portrait_evidence(self, person_id: str, *, limit: int = 64) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_portrait_evidence_sync, person_id, limit)

    def _list_portrait_evidence_sync(self, person_id: str, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM portrait_evidence WHERE person_id=? ORDER BY created_at DESC LIMIT ?",
                (clean_text(person_id, 80), max(1, min(512, int(limit)))),
            ).fetchall()
        return [
            {
                "evidence_hash": row["evidence_hash"], "scope": row["scope"], "session_id": row["session_id"],
                "message_id": row["message_id"], "statement_fingerprint": row["statement_fingerprint"],
                "context_refs": json_loads(row["context_refs"], []), "created_at": row["created_at"],
            }
            for row in rows
        ]

    async def enqueue_portrait_learning(self, *, person_id: str, fact_id: str, evidence_hash: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._enqueue_portrait_learning_sync, person_id, fact_id, evidence_hash)

    async def list_pending_portrait_people(self, *, limit: int = 500) -> list[str]:
        return await asyncio.to_thread(self._list_pending_portrait_people_sync, limit)

    def _list_pending_portrait_people_sync(self, limit: int) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT q.person_id
                FROM portrait_learning_queue q
                JOIN portrait_people p ON p.person_id=q.person_id
                WHERE q.state='pending' AND p.profile_status='active'
                ORDER BY q.updated_at ASC
                LIMIT ?
                """,
                (max(1, min(2000, int(limit))),),
            ).fetchall()
        return [clean_text(row["person_id"], 80) for row in rows if clean_text(row["person_id"], 80)]

    def _enqueue_portrait_learning_sync(self, person_id: str, fact_id: str, evidence_hash: str) -> dict[str, Any]:
        person_id = clean_text(person_id, 80)
        fact_id = clean_text(fact_id, 120)
        evidence_hash = clean_text(evidence_hash, 80)
        if not person_id or not fact_id or not re.fullmatch(r"[0-9a-f]{64}", evidence_hash):
            return {"ok": False, "code": "portrait_queue_invalid"}
        queue_id = f"portrait_queue_{stable_fingerprint(person_id, fact_id, evidence_hash)[:24]}"
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO portrait_learning_queue(queue_id, person_id, fact_id, evidence_hash, state, created_at, updated_at)
                VALUES(?,?,?,?, 'pending', ?, ?)
                """,
                (queue_id, person_id, fact_id, evidence_hash, now, now),
            )
            self._conn.commit()
        return {"ok": True, "code": "portrait_queued", "created": bool(cur.rowcount), "queue_id": queue_id}

    async def run_portrait_daily_batch(
        self,
        *,
        person_id: str,
        run_day: str,
        min_independent_evidence: int = 3,
        success_limit: int = 1,
        attempt_limit: int = 2,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._run_portrait_daily_batch_sync,
            person_id,
            run_day,
            min_independent_evidence,
            success_limit,
            attempt_limit,
        )

    def _portrait_distinct_statement_count_sync(self, evidence_hashes: list[Any]) -> int:
        hashes = list(dict.fromkeys(
            clean_text(item, 80)
            for item in evidence_hashes
            if re.fullmatch(r"[0-9a-f]{64}", clean_text(item, 80))
        ))[:16]
        if not hashes:
            return 0
        placeholders = ",".join("?" for _ in hashes)
        rows = self._conn.execute(
            f"SELECT evidence_hash, statement_fingerprint FROM portrait_evidence WHERE evidence_hash IN ({placeholders})",
            hashes,
        ).fetchall()
        fingerprints = {
            clean_text(row["statement_fingerprint"], 80) or clean_text(row["evidence_hash"], 80)
            for row in rows
            if clean_text(row["statement_fingerprint"], 80) or clean_text(row["evidence_hash"], 80)
        }
        return len(fingerprints)

    def _run_portrait_daily_batch_sync(
        self,
        person_id: str,
        run_day: str,
        min_independent_evidence: int,
        success_limit: int,
        attempt_limit: int,
    ) -> dict[str, Any]:
        person_id = clean_text(person_id, 80)
        run_day = clean_text(run_day, 16)
        if not person_id or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", run_day):
            return {"ok": False, "code": "invalid_request"}
        min_independent_evidence = max(1, min(16, int(min_independent_evidence)))
        success_limit = max(1, min(4, int(success_limit)))
        attempt_limit = max(success_limit, min(8, int(attempt_limit)))
        now = utc_now()
        with self._lock:
            person = self._conn.execute("SELECT * FROM portrait_people WHERE person_id=?", (person_id,)).fetchone()
            if person is None:
                return {"ok": False, "code": "bridge_unavailable"}
            run = self._conn.execute(
                "SELECT * FROM portrait_daily_runs WHERE person_id=? AND run_day=?", (person_id, run_day)
            ).fetchone()
            attempts = int(run["attempts"] or 0) if run is not None else 0
            successes = int(run["successes"] or 0) if run is not None else 0
            if successes >= success_limit:
                return {"ok": False, "code": "portrait_daily_limit", "attempts": attempts, "successes": successes}
            if attempts >= attempt_limit:
                return {"ok": False, "code": "portrait_daily_limit", "attempts": attempts, "successes": successes}
            pending_scopes = self._conn.execute(
                """
                SELECT DISTINCT f.source_scope
                FROM portrait_learning_queue q
                JOIN portrait_facts f ON f.id=q.fact_id
                WHERE q.person_id=? AND q.state='pending' AND f.status='active'
                """,
                (person_id,),
            ).fetchall()
            if not any(
                bool(
                    self._portrait_scope_capability_sync(
                        person_id,
                        clean_text(row["source_scope"], 80),
                        legacy_scope=(
                            "private"
                            if clean_text(row["source_scope"], 80) == "private"
                            else ""
                        ),
                    ).get("portrait_learning_enabled")
                )
                for row in pending_scopes
            ):
                return {"ok": False, "code": "portrait_learning_disabled"}
            attempts += 1
            self._conn.execute(
                """
                INSERT INTO portrait_daily_runs(person_id, run_day, attempts, successes, last_code, updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(person_id, run_day) DO UPDATE SET attempts=excluded.attempts, updated_at=excluded.updated_at
                """,
                (person_id, run_day, attempts, successes, "portrait_insufficient_evidence", now),
            )
            rows = self._conn.execute(
                """
                SELECT q.queue_id, q.fact_id, f.* FROM portrait_learning_queue q
                JOIN portrait_facts f ON f.id=q.fact_id
                WHERE q.person_id=? AND q.state='pending' AND f.status='active' AND f.portrait_tier='base'
                ORDER BY q.created_at ASC
                """,
                (person_id,),
            ).fetchall()
            created = 0
            for row in rows:
                row_scope = clean_text(row["source_scope"], 80)
                row_capabilities = self._portrait_scope_capability_sync(
                    person_id,
                    row_scope,
                    legacy_scope="private" if row_scope == "private" else "",
                )
                if not bool(row_capabilities.get("portrait_learning_enabled")):
                    continue
                evidence_hashes = json_loads(row["evidence_hashes"], [])
                if self._portrait_distinct_statement_count_sync(evidence_hashes) < min_independent_evidence:
                    continue
                if self._portrait_suppressed_sync(person_id, row["dimension"], row["normalized_claim_hash"], row["source_scope"]):
                    self._conn.execute(
                        "UPDATE portrait_learning_queue SET state='suppressed', updated_at=? "
                        "WHERE person_id=? AND fact_id=? AND state='pending'",
                        (now, person_id, row["fact_id"]),
                    )
                    continue
                inferred = {
                    "person_id": person_id,
                    "dimension": row["dimension"],
                    "normalized_claim_hash": row["normalized_claim_hash"],
                    "claim_summary": clean_text(f"可能{row['claim_summary']}", 180),
                    "portrait_tier": "intelligent",
                    "producer_kind": "daily_evidence_batch",
                    "producer_version": "req036.batch.v1",
                    "derivation_kind": "independent_evidence_aggregate",
                    "epistemic_status": "inferred",
                    "source_scope": row["source_scope"],
                    "usable_scope": (
                        "self_low_global"
                        if portrait_scope_kind(row["source_scope"]) == "private"
                        else "source_only"
                    ),
                    "confidence": min(0.95, max(0.75, float(row["confidence"] or 0.0))),
                    "sensitivity": row["sensitivity"],
                    "evidence_hashes": evidence_hashes,
                    "context_refs": json_loads(row["context_refs"], []),
                    "operation_id": f"portrait.daily:{person_id[-12:]}:{run_day}",
                }
                result = self._upsert_portrait_fact_sync(inferred)
                if result.get("ok"):
                    self._conn.execute(
                        "UPDATE portrait_learning_queue SET state='processed', updated_at=? "
                        "WHERE person_id=? AND fact_id=? AND state='pending'",
                        (now, person_id, row["fact_id"]),
                    )
                    created += 1
                    break
            successes += 1 if created else 0
            code = "portrait_fact_upserted" if created else "portrait_insufficient_evidence"
            self._conn.execute(
                "UPDATE portrait_daily_runs SET successes=?, last_code=?, updated_at=? WHERE person_id=? AND run_day=?",
                (successes, code, now, person_id, run_day),
            )
            self._conn.commit()
        return {"ok": bool(created), "code": code, "attempts": attempts, "successes": successes, "created": created}

    async def portrait_summary(
        self,
        person_id: str,
        *,
        scope: str = "",
        legacy_scope: str = "",
        limit: int = 8,
        low_only: bool = True,
        usage_min_confidence: float = 0.75,
        inferred_freshness_days: int = 90,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._portrait_summary_sync,
            person_id,
            scope,
            legacy_scope,
            limit,
            low_only,
            usage_min_confidence,
            inferred_freshness_days,
        )

    def _portrait_summary_sync(
        self,
        person_id: str,
        scope: str,
        legacy_scope: str,
        limit: int,
        low_only: bool,
        usage_min_confidence: float,
        inferred_freshness_days: int,
    ) -> dict[str, Any]:
        person_id = clean_text(person_id, 80)
        scope = clean_text(scope, 80)
        legacy_scope = clean_text(legacy_scope, 80)
        confidence_floor = max(0.0, min(1.0, float(usage_min_confidence or 0.75)))
        freshness_days = max(1, min(3650, int(inferred_freshness_days or 90)))
        with self._lock:
            person = self._conn.execute("SELECT * FROM portrait_people WHERE person_id=?", (person_id,)).fetchone()
            if person is None:
                return {"ok": False, "code": "bridge_unavailable", "items": [], "portrait_revision": 0}
            if clean_text(person["profile_status"], 40) != "active" or clean_text(person["identity_assurance"], 40) not in {
                "observed", "verified", "explicit_linked"
            }:
                return {
                    "ok": False,
                    "code": "bridge_person_mismatch",
                    "items": [],
                    "portrait_revision": int(person["portrait_revision"] or 0),
                }
            capabilities = self._portrait_scope_capability_sync(
                person_id, scope, legacy_scope=legacy_scope
            )
            if not bool(capabilities.get("portrait_usage_enabled")):
                return {"ok": False, "code": "portrait_usage_disabled", "items": [], "portrait_revision": int(person["portrait_revision"] or 0)}
            query = (
                "SELECT * FROM portrait_facts "
                "WHERE person_id=? AND status='active' "
                "AND producer_version!='req036.rule.v1'"
            )
            params: list[Any] = [person_id]
            if low_only:
                query += " AND sensitivity='low'"
            # Read a bounded superset before filtering scope, suppression,
            # confidence and freshness.  The bridge never sees rejected rows.
            query += " ORDER BY confidence DESC, updated_at DESC LIMIT ?"
            params.append(max(16, min(128, int(limit) * 8)))
            rows = self._conn.execute(query, params).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                if not self._portrait_scope_allows_row(row, scope, legacy_scope):
                    continue
                if self._portrait_suppressed_sync(person_id, row["dimension"], row["normalized_claim_hash"], row["source_scope"]):
                    continue
                confidence = float(row["confidence"] or 0)
                if confidence < confidence_floor:
                    continue
                if row["portrait_tier"] == "intelligent" and not self._portrait_timestamp_is_fresh(row["updated_at"], freshness_days):
                    continue
                items.append(
                    {
                        "dimension": row["dimension"],
                        "summary": row["claim_summary"],
                        "portrait_tier": row["portrait_tier"],
                        "epistemic_status": row["epistemic_status"],
                        "confidence": confidence,
                        "sensitivity": row["sensitivity"],
                        "usable_scope": row["usable_scope"],
                        "updated_at": row["updated_at"],
                    }
                )
                if len(items) >= max(1, min(32, int(limit))):
                    break
        return {
            "ok": True,
            "code": "profile_exact",
            "items": items,
            "portrait_revision": int(person["portrait_revision"] or 0),
            "last_synced_at": clean_text(person["last_synced_at"], 80),
        }

    async def upsert_portrait_suppression(self, marker: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._upsert_portrait_suppression_sync, deepcopy(marker))

    def _upsert_portrait_suppression_sync(self, marker: dict[str, Any]) -> dict[str, Any]:
        key = clean_text(marker.get("suppression_key"), 80)
        person_id = clean_text(marker.get("person_id"), 80)
        status = clean_text(marker.get("status"), 40) or "active"
        operation_id = clean_text(marker.get("operation_id"), 120)
        if not key or not person_id or not operation_id or status not in {"active", "reconfirmation_pending", "revoked", "superseded", "expired"}:
            return {"ok": False, "code": "suppression_invalid"}
        now = utc_now()
        with self._lock:
            previous = self._conn.execute("SELECT * FROM portrait_suppressions WHERE suppression_key=?", (key,)).fetchone()
            if previous is not None and clean_text(previous["operation_id"], 120) == operation_id:
                return {"ok": True, "code": "suppression_idempotent_replay", "revision": int(previous["revision"] or 1)}
            revision = int(previous["revision"] or 0) + 1 if previous is not None else 1
            self._conn.execute(
                """
                INSERT INTO portrait_suppressions(
                    suppression_key, person_id, dimension, normalized_claim_hash, scope, reason, actor, status,
                    origin_identity_key, operation_id, revision, created_at, updated_at, expires_at, revoked_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(suppression_key) DO UPDATE SET
                    reason=excluded.reason, actor=excluded.actor, status=excluded.status,
                    operation_id=excluded.operation_id, revision=excluded.revision, updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at, revoked_at=excluded.revoked_at
                """,
                (
                    key, person_id, clean_text(marker.get("dimension"), 80), clean_text(marker.get("normalized_claim_hash"), 80),
                    clean_text(marker.get("scope"), 80), clean_text(marker.get("reason"), 80), clean_text(marker.get("actor"), 80), status,
                    clean_text(marker.get("origin_identity_key"), 96), operation_id, revision,
                    now if previous is None else clean_text(marker.get("created_at"), 80) or now, now,
                    clean_text(marker.get("expires_at"), 80), clean_text(marker.get("revoked_at"), 80),
                ),
            )
            self._bump_portrait_revision_sync(person_id)
            self._conn.commit()
        return {"ok": True, "code": "suppression_upserted", "revision": revision}

    async def list_portrait_people(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_portrait_people_sync, limit)

    async def portrait_status(self, person_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._portrait_status_sync, person_id)

    def _portrait_status_sync(self, person_id: str) -> dict[str, Any]:
        person_id = clean_text(person_id, 80)
        with self._lock:
            row = self._conn.execute(
                "SELECT portrait_revision, last_synced_at, profile_status FROM portrait_people WHERE person_id=?",
                (person_id,),
            ).fetchone()
        if row is None:
            return {"ok": False, "code": "bridge_unavailable", "person_id": person_id, "last_synced_at": "", "portrait_revision": 0}
        return {
            "ok": clean_text(row["profile_status"], 40) == "active",
            "code": "profile_exact" if clean_text(row["profile_status"], 40) == "active" else "bridge_person_mismatch",
            "person_id": person_id,
            "portrait_revision": int(row["portrait_revision"] or 0),
            "last_synced_at": clean_text(row["last_synced_at"], 80),
        }

    def _list_portrait_people_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.*, COUNT(DISTINCT f.id) AS fact_count, COUNT(DISTINCT e.evidence_hash) AS evidence_count
                FROM portrait_people p
                LEFT JOIN portrait_facts f ON f.person_id=p.person_id
                LEFT JOIN portrait_evidence e ON e.person_id=p.person_id
                GROUP BY p.person_id
                ORDER BY p.updated_at DESC
                LIMIT ?
                """,
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [
            {
                "person_id": clean_text(row["person_id"], 80),
                "identity_assurance": clean_text(row["identity_assurance"], 40),
                "profile_status": clean_text(row["profile_status"], 40),
                "projection_revision": int(row["projection_revision"] or 0),
                "portrait_revision": int(row["portrait_revision"] or 0),
                "last_synced_at": clean_text(row["last_synced_at"], 80),
                "updated_at": clean_text(row["updated_at"], 80),
                "capability_summary": json_loads(row["capability_summary"], {}),
                "fact_count": int(row["fact_count"] or 0),
                "evidence_count": int(row["evidence_count"] or 0),
            }
            for row in rows
        ]

    async def portrait_governance_detail(self, person_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._portrait_governance_detail_sync, person_id)

    def _portrait_governance_detail_sync(self, person_id: str) -> dict[str, Any]:
        person_id = clean_text(person_id, 80)
        with self._lock:
            person = self._conn.execute("SELECT * FROM portrait_people WHERE person_id=?", (person_id,)).fetchone()
            if person is None:
                return {"ok": False, "code": "bridge_unavailable", "person": {}, "facts": [], "suppressions": []}
            facts = self._conn.execute(
                """
                SELECT id, dimension, normalized_claim_hash, claim_summary, portrait_tier, producer_kind,
                       derivation_kind, epistemic_status, source_scope, usable_scope, confidence,
                       sensitivity, status, first_evidence_at, last_evidence_at, expires_at, revision
                FROM portrait_facts WHERE person_id=? ORDER BY updated_at DESC LIMIT 200
                """,
                (person_id,),
            ).fetchall()
            suppressions = self._conn.execute(
                """
                SELECT suppression_key, dimension, normalized_claim_hash, scope, reason, actor, status,
                       operation_id, revision, created_at, updated_at, expires_at
                FROM portrait_suppressions WHERE person_id=? ORDER BY updated_at DESC LIMIT 200
                """,
                (person_id,),
            ).fetchall()
        return {
            "ok": True,
            "code": "profile_exact",
            "person": {
                "person_id": person_id,
                "identity_assurance": clean_text(person["identity_assurance"], 40),
                "profile_status": clean_text(person["profile_status"], 40),
                "portrait_revision": int(person["portrait_revision"] or 0),
                "last_synced_at": clean_text(person["last_synced_at"], 80),
                "capability_summary": json_loads(person["capability_summary"], {}),
            },
            "facts": [dict(row) for row in facts],
            "suppressions": [dict(row) for row in suppressions],
        }

    async def govern_portrait_fact(
        self,
        *,
        person_id: str,
        fact_id: str,
        action: str,
        actor: str,
        operation_id: str,
        expires_at: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._govern_portrait_fact_sync,
            person_id,
            fact_id,
            action,
            actor,
            operation_id,
            expires_at,
        )

    def _govern_portrait_fact_sync(
        self,
        person_id: str,
        fact_id: str,
        action: str,
        actor: str,
        operation_id: str,
        expires_at: str,
    ) -> dict[str, Any]:
        person_id = clean_text(person_id, 80)
        fact_id = clean_text(fact_id, 120)
        action = clean_text(action, 40)
        actor = clean_text(actor, 80) or "administrator"
        operation_id = clean_text(operation_id, 120)
        expires_at = clean_text(expires_at, 80)
        if not person_id or not fact_id or not operation_id or action not in {"suppress", "freeze", "reconfirmation_pending"}:
            return {"ok": False, "code": "invalid_request"}
        if action == "freeze" and not expires_at:
            return {"ok": False, "code": "suppression_expiry_required"}
        with self._lock:
            fact = self._conn.execute(
                "SELECT * FROM portrait_facts WHERE id=? AND person_id=?", (fact_id, person_id)
            ).fetchone()
            if fact is None:
                return {"ok": False, "code": "portrait_fact_not_found"}
        reason = {
            "suppress": "administrator_delete_or_forget",
            "freeze": "administrator_temporary_freeze",
            "reconfirmation_pending": "reconfirmation_requested",
        }[action]
        status = "reconfirmation_pending" if action == "reconfirmation_pending" else "active"
        marker = {
            "suppression_key": stable_fingerprint(
                "portrait_suppression", person_id, fact["dimension"], fact["normalized_claim_hash"], fact["source_scope"]
            ),
            "person_id": person_id,
            "dimension": clean_text(fact["dimension"], 80),
            "normalized_claim_hash": clean_text(fact["normalized_claim_hash"], 80),
            "scope": clean_text(fact["source_scope"], 80),
            "reason": reason,
            "actor": actor,
            "status": status,
            "operation_id": operation_id,
            "expires_at": expires_at if action == "freeze" else "",
        }
        result = self._upsert_portrait_suppression_sync(marker)
        return {**result, "fact_id": fact_id, "action": action}

    async def portrait_migration(self, *, operation_id: str, dry_run: bool = True) -> dict[str, Any]:
        return await asyncio.to_thread(self._portrait_migration_sync, operation_id, dry_run)

    def _portrait_migration_sync(self, operation_id: str, dry_run: bool) -> dict[str, Any]:
        operation_id = clean_text(operation_id, 120)
        if not operation_id:
            return {"ok": False, "code": "invalid_request"}
        with self._lock:
            count = int(self._conn.execute(
                "SELECT COUNT(*) FROM memories WHERE memory_type IN ('user_profile', 'user_preference', 'user_habit')"
            ).fetchone()[0] or 0)
            if dry_run:
                return {"ok": True, "code": "migration_dry_run", "write_count": 0, "legacy_candidate_count": count}
            prior = self._conn.execute("SELECT * FROM portrait_operations WHERE operation_id=?", (operation_id,)).fetchone()
            if prior is not None:
                return {"ok": True, "code": "migration_idempotent_replay", "operation_id": operation_id}
            now = utc_now()
            self._conn.execute(
                "INSERT INTO portrait_operations(operation_id, operation_kind, payload_hash, snapshot, state, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                (operation_id, "legacy_portrait_projection", stable_fingerprint("portrait", operation_id, count), json_dumps({"fact_ids": []}), "applied", now, now),
            )
            self._conn.commit()
        return {"ok": True, "code": "migration_applied", "operation_id": operation_id, "legacy_candidate_count": count}

    async def rollback_portrait_migration(self, *, operation_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._rollback_portrait_migration_sync, operation_id)

    def _rollback_portrait_migration_sync(self, operation_id: str) -> dict[str, Any]:
        operation_id = clean_text(operation_id, 120)
        with self._lock:
            row = self._conn.execute("SELECT snapshot FROM portrait_operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None:
                return {"ok": False, "code": "migration_not_found"}
            snapshot = json_loads(row["snapshot"], {})
            fact_ids = snapshot.get("fact_ids") if isinstance(snapshot, dict) and isinstance(snapshot.get("fact_ids"), list) else []
            if fact_ids:
                self._conn.executemany("DELETE FROM portrait_facts WHERE id=?", [(clean_text(item, 120),) for item in fact_ids if clean_text(item, 120)])
            self._conn.execute("UPDATE portrait_operations SET state='rolled_back', updated_at=? WHERE operation_id=?", (utc_now(), operation_id))
            self._conn.commit()
        return {"ok": True, "code": "migration_rolled_back", "operation_id": operation_id}

    def normalize_legacy_manual_visibility(self) -> int:
        """收回早期版本中过宽的手动记忆默认可见性。"""
        with self._lock:
            with self._transaction_sync():
                return self._normalize_legacy_manual_visibility_sync()

    def normalize_internal_bot_self_scopes(self) -> int:
        """Move legacy internal Bot memories out of user-facing private scopes."""
        with self._lock:
            with self._transaction_sync():
                return self._normalize_internal_bot_self_scopes_sync()

    def _normalize_legacy_manual_visibility_sync(self) -> int:
        private_cur = self._conn.execute(
            """
            UPDATE memories
            SET visibility='private_pair', updated_at=?
            WHERE memory_type='manual_memory' AND visibility='shareable' AND scope='private'
            """,
            (utc_now(),),
        )
        group_cur = self._conn.execute(
            """
            UPDATE memories
            SET visibility='group_public', updated_at=?
            WHERE memory_type='manual_memory' AND visibility='shareable' AND scope='group'
            """,
            (utc_now(),),
        )
        unknown_cur = self._conn.execute(
            """
            UPDATE memories
            SET visibility='internal', updated_at=?
            WHERE memory_type='manual_memory' AND visibility='shareable' AND scope NOT IN ('private', 'group')
            """,
            (utc_now(),),
        )
        return int(private_cur.rowcount or 0) + int(group_cur.rowcount or 0) + int(unknown_cur.rowcount or 0)

    def _normalize_internal_bot_self_scopes_sync(self) -> int:
        rows = self._conn.execute(
            """
            SELECT * FROM memories
            WHERE scope='private'
              AND visibility='bot_self'
              AND source_plugin='private_companion'
              AND (
                    session_id='private_companion:dream'
                    OR id LIKE 'private_companion_dream_%'
                    OR tags LIKE '%"dream_fragment"%'
              )
            """,
        ).fetchall()
        now = utc_now()
        for row in rows:
            record = MemoryRecord.from_row(row)
            record.scope = "unknown"
            record.group_id = ""
            record.content_fingerprint = ""
            record.ensure_defaults()
            self._conn.execute(
                """
                UPDATE memories
                SET scope='unknown', group_id='', content_fingerprint=?, updated_at=?
                WHERE id=?
                """,
                (record.content_fingerprint, now, record.id),
            )
        return len(rows)

    def shutdown_state(self) -> dict[str, Any]:
        """Return a lightweight snapshot for plugin shutdown diagnostics."""
        with self._operation_condition:
            tracked_ops = int(self._active_tracked_operations)
            owner_stack = self._operation_owner_stack
        with self._read_pool_cond:
            read_pool_open = len(self._read_pool_all)
        return {
            "main_conn_closed": bool(self._closed),
            "read_conn_closed": self._read_conn is None,
            "read_pool_closed": read_pool_open == 0,
            "timeline_read_conn_closed": self._timeline_read_conn is None,
            "vector_read_conn_closed": self._vector_read_conn is None,
            "tracked_ops": tracked_ops,
            "operation_owner_stack": owner_stack,
        }

    def reset_connection_after_failed_initialize(self) -> None:
        # A failed initialize() must not leave a half-open handle behind, but
        # the store still has to stay retryable: the next initialize() call
        # re-runs the whole schema upgrade.  Closing and immediately reopening
        # gives both - no leaked connection and no "closed store" state.
        if self._read_only or self._closed:
            return
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = self._open_connection()

    def _cancel_vector_warmup_tasks(self) -> list[asyncio.Task[Any]]:
        """Signal and cancel all active background vector snapshot warmup tasks."""
        with self._vector_warmup_lock:
            entries = list(self._vector_warmup_tasks.values())
            self._vector_warmup_tasks.clear()
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        cancelled_tasks: list[asyncio.Task[Any]] = []
        for task, cancel_event in entries:
            cancel_event.set()
            if task is current_task or task.done():
                continue
            cancelled_tasks.append(task)
            task_loop = task.get_loop()
            if running_loop is task_loop:
                task.cancel()
            elif task_loop.is_running():
                try:
                    task_loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass
            elif not task_loop.is_closed():
                task.cancel()
        return cancelled_tasks

    def close(self) -> None:
        with self._operation_condition:
            if self._closed:
                return
            self._closing = True
        self._cancel_vector_warmup_tasks()
        with self._operation_condition:
            if self._closed:
                return
            if self._active_tracked_operations:
                self._operation_waiters += 1
                try:
                    while self._active_tracked_operations:
                        self._operation_condition.wait()
                finally:
                    self._operation_waiters -= 1
        with self._lock:
            if self._closed:
                return
            self._conn.commit()
            self._conn.close()
            self._closed = True
            self._vector_search_cache.clear()
            self._vector_corpus_cache.clear()
            self._vector_cache_sync_sig = None
        with self._buckets_cache_lock:
            self._buckets_cache.clear()
        light_lock = getattr(self, "_record_light_cache_lock", None)
        light_cache = self.__dict__.get("_record_light_cache")
        if light_lock is not None and light_cache is not None:
            with light_lock:
                light_cache.clear()
        self._close_read_pool_sync()
        with self._read_lock:
            if self._read_conn is not None:
                try:
                    self._read_conn.close()
                except sqlite3.Error:
                    pass
                self._read_conn = None
        with self._timeline_read_lock:
            if self._timeline_read_conn is not None:
                try:
                    self._timeline_read_conn.close()
                except sqlite3.Error:
                    pass
                self._timeline_read_conn = None
        with self._vector_read_lock:
            if self._vector_read_conn is not None:
                try:
                    self._vector_read_conn.close()
                except sqlite3.Error:
                    pass
                self._vector_read_conn = None

    async def aclose(self) -> None:
        """Cancel active vector warmup tasks, drain tracked operations, and close handles."""
        with self._operation_condition:
            if self._closed:
                return
            self._closing = True
        tasks = self._cancel_vector_warmup_tasks()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.to_thread(self.close)

    def backup(self, suffix: str = "") -> Path:
        stamp = utc_now().replace(":", "").replace("-", "").replace("+", "_")
        target = self.db_path.with_name(f"{self.db_path.stem}.backup.{stamp}{suffix}.db")
        with self._lock:
            self._conn.commit()
            with closing(sqlite3.connect(str(target))) as target_conn:
                self._conn.backup(target_conn)
        return target

    async def backup_async(self, suffix: str = "") -> Path:
        """Copy the whole database without blocking the event loop.

        ``sqlite3.Connection.backup`` rewrites every page while holding the
        store write lock.  On a production-sized database that stalls the
        event loop for the entire copy, so asynchronous callers must use this
        wrapper; the synchronous variant stays for callers that already run
        inside a worker thread.
        """
        return await asyncio.to_thread(self.backup, suffix)

    def configure_backup_dir(
        self,
        raw_backup_dir: str = "",
        *,
        check_writable: bool = False,
    ) -> Path:
        """Hot-switch the active backup directory without touching previous snapshots."""
        validated = validate_custom_backup_dir(
            raw_backup_dir,
            db_path=self.db_path,
            check_writable=check_writable,
        )
        target_dir = validated if validated is not None else self._default_backups_dir
        configured = str(validated) if validated is not None else ""
        with self._lock:
            self._configured_backup_dir = configured
            if self.backup_manager.backups_dir != target_dir:
                self.backup_manager = BackupManager(
                    target_dir,
                    db_stem=self.db_path.stem,
                )
        return target_dir

    def _last_backup_plugin_version_sync(self) -> str:
        with self._lock:
            return self._read_schema_meta_value_locked("last_backup_plugin_version")

    def list_backups_sync(
        self,
        *,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        daily_enabled: bool = True,
    ) -> dict[str, Any]:
        last_ver = self._last_backup_plugin_version_sync()
        try:
            db_size = int(self.db_path.stat().st_size) if self.db_path.is_file() else 0
        except OSError:
            db_size = 0
        with self._lock:
            manager = self.backup_manager
            configured_dir = self._configured_backup_dir
        return manager.list_backups(
            max_total_mb=self._backup_max_total_mb if max_total_mb is None else max_total_mb,
            retention_days=self._backup_retention_days if retention_days is None else retention_days,
            daily_enabled=daily_enabled,
            plugin_version=self._plugin_version,
            last_backup_plugin_version=last_ver,
            last_pre_migration_backup=Path(self.last_schema_backup_path).name if self.last_schema_backup_path else "",
            db_size_bytes=db_size,
            using_custom_dir=bool(configured_dir),
            configured_backup_dir=configured_dir,
        )

    async def list_backups_async(
        self,
        *,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        daily_enabled: bool = True,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.list_backups_sync,
            max_total_mb=max_total_mb,
            retention_days=retention_days,
            daily_enabled=daily_enabled,
        )

    def create_managed_backup_sync(
        self,
        *,
        trigger: str = "manual",
        note: str = "",
        pinned: bool = False,
        auto_prune: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self.backup_manager.create_backup(
                self._conn,
                trigger=trigger,
                plugin_version=self._plugin_version,
                schema_version=self.SCHEMA_VERSION,
                note=note,
                pinned=pinned,
                auto_prune=auto_prune,
                max_total_mb=self._backup_max_total_mb if max_total_mb is None else max_total_mb,
                retention_days=self._backup_retention_days if retention_days is None else retention_days,
            )

    async def create_managed_backup_async(
        self,
        *,
        trigger: str = "manual",
        note: str = "",
        pinned: bool = False,
        auto_prune: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.create_managed_backup_sync,
            trigger=trigger,
            note=note,
            pinned=pinned,
            auto_prune=auto_prune,
            max_total_mb=max_total_mb,
            retention_days=retention_days,
        )

    def verify_managed_backup_sync(self, backup_id: str) -> dict[str, Any]:
        with self._lock:
            manager = self.backup_manager
        return manager.verify_backup(backup_id)

    async def verify_managed_backup_async(self, backup_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.verify_managed_backup_sync, backup_id)

    def delete_managed_backup_sync(self, backup_id: str) -> dict[str, Any]:
        with self._lock:
            manager = self.backup_manager
        return manager.delete_backup(backup_id)

    async def delete_managed_backup_async(self, backup_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.delete_managed_backup_sync, backup_id)

    def maybe_run_daily_backup_sync(
        self,
        *,
        enabled: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self.backup_manager.maybe_create_daily_backup(
                self._conn,
                enabled=enabled,
                plugin_version=self._plugin_version,
                schema_version=self.SCHEMA_VERSION,
                max_total_mb=self._backup_max_total_mb if max_total_mb is None else max_total_mb,
                retention_days=self._backup_retention_days if retention_days is None else retention_days,
            )

    async def maybe_run_daily_backup_async(
        self,
        *,
        enabled: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.maybe_run_daily_backup_sync,
            enabled=enabled,
            max_total_mb=max_total_mb,
            retention_days=retention_days,
        )

    async def clear_all_memory_data(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._clear_all_memory_data_sync)

    def _clear_all_memory_data_sync(self) -> dict[str, Any]:
        backup = self.backup(".before_clear_all")
        tables = [
            "memory_fts",
            "emotion_event_deliveries",
            "emotion_events",
            "portrait_learning_queue",
            "portrait_daily_runs",
            "portrait_suppressions",
            "portrait_facts",
            "portrait_evidence",
            "portrait_operations",
            "portrait_people",
            "review_queue",
            "injection_logs",
            "summary_failures",
            "summary_batches",
            "chat_import_segments",
            "chat_import_batches",
            "relationship_edges",
            "knowledge_edges",
            "knowledge_nodes",
            "timeline",
            "cross_window_threads",
            "memory_acl_rules",
            "memory_acl_policies",
            "memory_embeddings",
            "identities",
            "memories",
            "import_batches",
        ]
        deleted: dict[str, int] = {}
        with self._lock:
            with self._transaction_sync():
                for table in tables:
                    try:
                        cur = self._conn.execute(f"DELETE FROM {table}")
                    except sqlite3.Error:
                        if table == "memory_fts":
                            continue
                        raise
                    deleted[table] = int(cur.rowcount or 0)
            # The policy table was just emptied; the projection has to follow,
            # otherwise window switches would keep answering with deleted rows.
            self.clear_acl_projection_sync()
        return {"backup": str(backup), "deleted": deleted}

    async def preview_scoped_memory_clear(
        self,
        *,
        target_type: str,
        group_id: str = "",
        user_id: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._scoped_memory_clear_sync,
            target_type,
            group_id,
            user_id,
            False,
        )

    async def clear_scoped_memory(
        self,
        *,
        target_type: str,
        group_id: str = "",
        user_id: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._scoped_memory_clear_sync,
            target_type,
            group_id,
            user_id,
            True,
        )

    def _scoped_memory_clear_sync(
        self,
        target_type: str,
        group_id: str,
        user_id: str,
        execute: bool,
    ) -> dict[str, Any]:
        target_type = clean_text(target_type, 40).lower()
        group_id = clean_text(group_id, 120)
        user_id = clean_text(user_id, 120)
        if target_type not in {"group", "private", "group_member"}:
            raise ValueError("target_type must be group, private or group_member")
        if target_type == "group" and not group_id:
            raise ValueError("group_id is required")
        if target_type == "private" and not user_id:
            raise ValueError("user_id is required")
        if target_type == "group_member" and (not group_id or not user_id):
            raise ValueError("group_id and user_id are required")

        memory_where, memory_params = self._scoped_memory_where(target_type, group_id, user_id)
        timeline_where, timeline_params = self._scoped_timeline_where(target_type, group_id, user_id)
        relation_where, relation_params = self._scoped_relation_where(target_type, group_id, user_id)
        knowledge_node_where, knowledge_node_params = self._scoped_knowledge_node_where(target_type, group_id, user_id)
        knowledge_edge_where, knowledge_edge_params = self._scoped_knowledge_edge_where(target_type, group_id, user_id)
        injection_where, injection_params = self._scoped_session_log_where(target_type, group_id, user_id)
        thread_where, thread_params = self._scoped_thread_where(target_type, group_id, user_id)

        with self._lock:
            memory_ids = [
                row["id"]
                for row in self._conn.execute(
                    f"SELECT id FROM memories WHERE {memory_where}",
                    memory_params,
                ).fetchall()
            ]
            timeline_ids = [
                row["id"]
                for row in self._conn.execute(
                    f"SELECT id FROM timeline WHERE {timeline_where}", timeline_params
                ).fetchall()
            ]
            linked_memory_ids = [
                memory_id
                for memory_id, _metadata in self._timeline_reference_memories_sync(set(timeline_ids))
            ]
            all_memory_ids = list(dict.fromkeys([*memory_ids, *linked_memory_ids]))
            counts = {
                "memories": len(all_memory_ids),
                "timeline": len(timeline_ids),
                "relationship_edges": self._count_relationship_edges_for_scope_or_memory_ids(
                    relation_where,
                    relation_params,
                    all_memory_ids,
                ),
                "knowledge_nodes": self._count_where("knowledge_nodes", knowledge_node_where, knowledge_node_params),
                "knowledge_edges": self._count_knowledge_edges_for_scope_or_memory_ids(
                    knowledge_edge_where,
                    knowledge_edge_params,
                    all_memory_ids,
                ),
                "injection_logs": self._count_where("injection_logs", injection_where, injection_params),
                "summary_failures": self._count_where("summary_failures", injection_where, injection_params),
                "summary_batches": self._count_where("summary_batches", injection_where, injection_params),
                "cross_window_threads": self._count_where("cross_window_threads", thread_where, thread_params),
            }
            if not execute:
                return {
                    "target_type": target_type,
                    "group_id": group_id,
                    "user_id": user_id,
                    "preview": True,
                    "counts": counts,
                }

            backup = self.backup(f".before_clear_{target_type}")
            deleted: dict[str, int] = {}
            with self._transaction_sync():
                if all_memory_ids:
                    self._delete_many_by_ids("review_queue", "memory_id", all_memory_ids, deleted)
                    self._delete_many_by_ids("memory_embeddings", "memory_id", all_memory_ids, deleted)
                    self._delete_many_by_ids("knowledge_edges", "source_memory_id", all_memory_ids, deleted)
                    self._delete_many_by_ids("relationship_edges", "source_memory_id", all_memory_ids, deleted)
                    for memory_id in all_memory_ids:
                        self._delete_memory_fts_row(memory_id)
                deleted["memories"] = self._delete_where("memories", memory_where, memory_params)
                deleted["memories"] += self._delete_memories_referencing_timeline_ids_sync(timeline_ids)
                deleted["timeline"] = self._delete_where("timeline", timeline_where, timeline_params)
                deleted["relationship_edges"] = deleted.get("relationship_edges", 0) + self._delete_where(
                    "relationship_edges", relation_where, relation_params
                )
                deleted["knowledge_edges"] = deleted.get("knowledge_edges", 0) + self._delete_where(
                    "knowledge_edges",
                    knowledge_edge_where,
                    knowledge_edge_params,
                )
                deleted["knowledge_nodes"] = self._delete_where("knowledge_nodes", knowledge_node_where, knowledge_node_params)
                deleted["injection_logs"] = self._delete_where("injection_logs", injection_where, injection_params)
                deleted["summary_failures"] = self._delete_where("summary_failures", injection_where, injection_params)
                deleted["summary_batches"] = self._delete_where("summary_batches", injection_where, injection_params)
                deleted["cross_window_threads"] = self._delete_where("cross_window_threads", thread_where, thread_params)
        return {
            "target_type": target_type,
            "group_id": group_id,
            "user_id": user_id,
            "preview": False,
            "backup": str(backup),
            "counts": counts,
            "deleted": deleted,
        }

    def _count_where(self, table: str, where: str, params: list[Any]) -> int:
        row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}", params).fetchone()
        return int(row["c"] if row else 0)

    def _delete_where(self, table: str, where: str, params: list[Any]) -> int:
        cur = self._conn.execute(f"DELETE FROM {table} WHERE {where}", params)
        return int(cur.rowcount or 0)

    def _delete_many_by_ids(self, table: str, column: str, ids: list[str], deleted: dict[str, int]) -> None:
        total = 0
        for index in range(0, len(ids), 500):
            chunk = ids[index:index + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = self._conn.execute(f"DELETE FROM {table} WHERE {column} IN ({placeholders})", chunk)
            total += int(cur.rowcount or 0)
        deleted[table] = deleted.get(table, 0) + total

    @staticmethod
    def _like_id(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}"

    def _session_target_where(self, column: str, scope: str, target_id: str) -> tuple[str, list[Any]]:
        target_id = clean_text(target_id, 120)
        lowered = target_id.lower()
        if scope == "group":
            tokens = (":groupmessage:", ":group:")
        else:
            tokens = (":friendmessage:", ":privatemessage:", ":friend:", ":private:")
        clauses = [f"{column}=?"]
        params: list[Any] = [target_id]
        for token in tokens:
            clauses.append(f"LOWER({column}) LIKE ? ESCAPE '\\'")
            params.append(self._like_id(f"{token}{lowered}"))
        return f"({' OR '.join(clauses)})", params

    def _count_knowledge_edges_for_scope_or_memory_ids(
        self,
        where: str,
        params: list[Any],
        memory_ids: list[str],
    ) -> int:
        edge_ids = {
            row["id"]
            for row in self._conn.execute(f"SELECT id FROM knowledge_edges WHERE {where}", params).fetchall()
        }
        for index in range(0, len(memory_ids), 500):
            chunk = memory_ids[index:index + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT id FROM knowledge_edges WHERE source_memory_id IN ({placeholders})",
                chunk,
            ).fetchall()
            edge_ids.update(row["id"] for row in rows)
        return len(edge_ids)

    def _count_relationship_edges_for_scope_or_memory_ids(
        self,
        where: str,
        params: list[Any],
        memory_ids: list[str],
    ) -> int:
        edge_ids = {
            row["id"]
            for row in self._conn.execute(
                f"SELECT id FROM relationship_edges WHERE {where}", params
            ).fetchall()
        }
        for index in range(0, len(memory_ids), 500):
            chunk = memory_ids[index:index + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT id FROM relationship_edges WHERE source_memory_id IN ({placeholders})",
                chunk,
            ).fetchall()
            edge_ids.update(row["id"] for row in rows)
        return len(edge_ids)

    def _scoped_memory_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (
                f"scope='group' AND (group_id=? OR object_id=? OR {session_where})",
                [group_id, group_id, *session_params],
            )
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (
                f"scope='private' AND (subject_id=? OR object_id=? OR {session_where})",
                [user_id, user_id, *session_params],
            )
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND (group_id=? OR {session_where}) AND (subject_id=? OR object_id=?)",
            [group_id, *session_params, user_id, user_id],
        )

    def _scoped_timeline_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND ({session_where} OR object_id=?)", [*session_params, group_id])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (
                f"scope='private' AND (subject_id=? OR object_id=? OR {session_where})",
                [user_id, user_id, *session_params],
            )
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND {session_where} AND (subject_id=? OR object_id=?)",
            [*session_params, user_id, user_id],
        )

    def _scoped_relation_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND (group_id=? OR {session_where})", [group_id, *session_params])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (
                f"scope='private' AND (subject_id=? OR object_id=? OR {session_where})",
                [user_id, user_id, *session_params],
            )
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND (group_id=? OR {session_where}) AND (subject_id=? OR object_id=?)",
            [group_id, *session_params, user_id, user_id],
        )

    def _scoped_knowledge_node_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND (group_id=? OR {session_where})", [group_id, *session_params])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (f"scope='private' AND {session_where}", session_params)
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND (group_id=? OR {session_where}) AND node_type='user' AND node_key=?",
            [group_id, *session_params, user_id.lower()],
        )

    def _scoped_knowledge_edge_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND (group_id=? OR {session_where})", [group_id, *session_params])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (f"scope='private' AND {session_where}", session_params)
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"""scope='group' AND (group_id=? OR {session_where}) AND (
                source_node_id IN (SELECT id FROM knowledge_nodes WHERE node_type='user' AND node_key=?)
                OR target_node_id IN (SELECT id FROM knowledge_nodes WHERE node_type='user' AND node_key=?)
            )""",
            [group_id, *session_params, user_id.lower(), user_id.lower()],
        )

    def _scoped_session_log_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND {session_where}", session_params)
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (f"scope='private' AND {session_where}", session_params)
        return ("1=0", [])

    def _scoped_thread_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group_member":
            return ("1=0", [])
        value = group_id if target_type in {"group", "group_member"} else user_id
        scope = "group" if target_type == "group" else "private"
        from_where, from_params = self._session_target_where("from_session", scope, value)
        to_where, to_params = self._session_target_where("to_session", scope, value)
        return (f"{from_where} OR {to_where}", [*from_params, *to_params])

    @staticmethod
    def profile_memory_fingerprint(record: MemoryRecord) -> str:
        """Fingerprint fields governed by profile repair, excluding access counters."""
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        payload = {
            "id": record.id,
            "memory_type": record.memory_type,
            "subject": {
                "kind": record.subject.kind,
                "id": record.subject.id,
                "name": record.subject.name,
                "role": record.subject.role,
            },
            "object": {
                "kind": record.object.kind,
                "id": record.object.id,
                "name": record.object.name,
                "role": record.object.role,
            },
            "scope": record.scope,
            "session_id": record.session_id,
            "platform": record.platform,
            "message_id": record.message_id,
            "group_id": record.group_id,
            "visibility": record.visibility,
            "sayability": record.sayability,
            "reality_level": record.reality_level,
            "lifecycle": record.lifecycle,
            "content": record.content,
            "evidence": record.evidence,
            "confidence": record.confidence,
            "importance": record.importance,
            "review_status": record.review_status,
            "tags": list(record.tags or []),
            "metadata": metadata,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "occurred_at": record.occurred_at,
            "source_plugin": record.source_plugin,
            "import_batch_id": record.import_batch_id,
            "content_fingerprint": record.content_fingerprint,
            "merged_count": record.merged_count,
            "supersedes_id": record.supersedes_id,
        }
        raw = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def profile_repair_plan_fingerprint(actions: list[dict[str, Any]]) -> str:
        """Return a deterministic fingerprint for an ordered repair action plan."""
        raw = json.dumps(
            actions, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def profile_repair_group_id(record_id: Any) -> str:
        record_id = clean_text(record_id, 120)
        return (
            "profile_group_"
            + stable_fingerprint("profile_repair_group", record_id)[:24]
            if record_id
            else ""
        )

    @staticmethod
    def profile_portrait_fact_fingerprint(fact: Any) -> str:
        data = dict(fact) if fact is not None else {}
        fields = (
            "id",
            "person_id",
            "dimension",
            "normalized_claim_hash",
            "claim_summary",
            "portrait_tier",
            "producer_kind",
            "producer_version",
            "derivation_kind",
            "epistemic_status",
            "source_scope",
            "usable_scope",
            "confidence",
            "sensitivity",
            "status",
            "evidence_hashes",
            "context_refs",
            "first_evidence_at",
            "last_evidence_at",
            "expires_at",
            "supersedes_id",
            "revision",
            "operation_id",
            "created_at",
            "updated_at",
        )
        payload = {field: data.get(field) for field in fields}
        raw = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def profile_portrait_queue_fingerprint(rows: Any) -> str:
        normalized = sorted(
            (dict(row) for row in (rows or [])),
            key=lambda item: (
                clean_text(item.get("queue_id"), 120),
                clean_text(item.get("evidence_hash"), 80),
            ),
        )
        raw = json.dumps(
            normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _memory_db_snapshot(record: MemoryRecord) -> dict[str, Any]:
        return dict(record.to_db())

    @staticmethod
    def _memory_from_db_snapshot(snapshot: dict[str, Any]) -> MemoryRecord:
        return MemoryRecord.from_row(snapshot)

    def _write_memory_record_sync(self, record: MemoryRecord) -> sqlite3.Row:
        record.ensure_defaults()
        data = record.to_db()
        columns = ", ".join(data.keys())
        placeholders = ", ".join(f":{key}" for key in data)
        updates = ", ".join(f"{key}=excluded.{key}" for key in data if key != "id")
        self._conn.execute(
            f"INSERT INTO memories ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}",
            data,
        )
        row = self._conn.execute(
            "SELECT * FROM memories WHERE id=?", (record.id,)
        ).fetchone()
        self._upsert_memory_fts_row(row)
        return row

    @staticmethod
    def _profile_evidence_refs(record: MemoryRecord) -> list[str]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        raw_refs: list[Any] = []
        for key in ("profile_evidence_refs", "source_memory_ids", "evidence_refs"):
            value = metadata.get(key)
            if isinstance(value, list):
                raw_refs.extend(value)
        source_memory_id = clean_text(metadata.get("source_memory_id"), 160)
        if source_memory_id:
            raw_refs.append(source_memory_id)
        elif not raw_refs and record.message_id:
            raw_refs.append(record.message_id)
        refs = [clean_text(value, 160) for value in raw_refs if clean_text(value, 160)]
        if not refs:
            refs = [
                "fallback:"
                + stable_fingerprint(
                    record.scope,
                    record.session_id,
                    record.subject.id,
                    record.evidence,
                )
            ]
        return list(dict.fromkeys(refs))[:256]

    @staticmethod
    def _profile_incoming_evidence_refs(record: MemoryRecord) -> list[str]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        source_memory_id = clean_text(metadata.get("source_memory_id"), 160)
        if source_memory_id:
            return [source_memory_id]
        message_id = clean_text(record.message_id, 160)
        if message_id:
            return [message_id]
        return [
            "fallback:"
            + stable_fingerprint(
                record.scope,
                record.session_id,
                record.subject.id,
                record.evidence,
            )
        ]

    @staticmethod
    def _profile_evidence_text(records: list[MemoryRecord]) -> str:
        parts: list[str] = []
        for record in records:
            for part in clean_text(record.evidence, 4000).split("\n---\n"):
                cleaned = clean_text(part, 1200)
                if cleaned and cleaned not in parts:
                    parts.append(cleaned)
        return clean_text("\n---\n".join(parts), 4000)

    @staticmethod
    def _profile_statement_fingerprints(record: MemoryRecord) -> list[str]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        raw = metadata.get("profile_statement_fingerprints")
        values = (
            [clean_text(item, 80) for item in raw if clean_text(item, 80)]
            if isinstance(raw, list)
            else []
        )
        if not values and clean_text(record.evidence, 4000):
            values.append(
                stable_fingerprint("profile_statement", record.evidence.casefold())
            )
        return list(dict.fromkeys(values))[:256]

    @staticmethod
    def _profile_incoming_statement_fingerprints(
        record: MemoryRecord,
    ) -> list[str]:
        evidence = clean_text(record.evidence, 4000)
        if not evidence:
            return []
        return [stable_fingerprint("profile_statement", evidence.casefold())]

    @staticmethod
    def _profile_evidence_passes_quality_gate(record: MemoryRecord) -> bool:
        """Ask whether this evidence may count toward promotion, honestly.

        The previous version wrote profile_state="active" and
        independent_evidence_count=2 into a throwaway copy before asking, so any
        record with a high enough score counted as qualified evidence -- even
        one already marked rejected.  This method exists to ask a promotion
        question, so it reads the stored state: records that say
        rejected/archived/superseded/pending never qualify, and an unlabelled
        record is judged as a candidate without rewriting it as active.
        """
        metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        state = clean_text(
            metadata.get("profile_state") or metadata.get("profile_status"), 40
        ).lower()
        if state in {"rejected", "archived", "superseded", "pending"}:
            return False
        probe = {
            "memory_type": record.memory_type,
            "metadata": {
                **metadata,
                "profile_state": "candidate",
                "profile_status": "candidate",
            },
        }
        # Judge a single statement on its own merits: require_active=False keeps
        # the "how many independent statements" question out of this check,
        # because that count is what this method's callers are computing.
        allowed, _reason = profile_quality_decision(probe, require_active=False)
        return allowed

    @staticmethod
    def _profile_domain(record: MemoryRecord) -> tuple[str, ...]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        return (
            clean_text(record.platform, 80).lower(),
            clean_text(record.subject.kind, 40).lower(),
            clean_text(record.subject.id, 120),
            clean_text(record.object.kind, 40).lower(),
            clean_text(record.object.id, 120),
            clean_text(record.scope, 40).lower(),
            clean_text(record.group_id, 120),
            clean_text(record.visibility, 40).lower(),
            clean_text(metadata.get("owner_bot_id"), 120),
        )

    def _profile_domain_rows_sync(self, record: MemoryRecord) -> list[sqlite3.Row]:
        rows = self._conn.execute(
            """
            SELECT * FROM memories
            WHERE memory_type IN ('user_profile', 'user_preference', 'user_habit')
              AND platform=? AND subject_kind=? AND subject_id=?
              AND object_kind=? AND object_id=? AND scope=? AND group_id=? AND visibility=?
              AND lifecycle!='archived'
            """,
            (
                clean_text(record.platform, 80),
                clean_text(record.subject.kind, 40),
                clean_text(record.subject.id, 120),
                clean_text(record.object.kind, 40),
                clean_text(record.object.id, 120),
                clean_text(record.scope, 40),
                clean_text(record.group_id, 120),
                clean_text(record.visibility, 40),
            ),
        ).fetchall()
        domain = self._profile_domain(record)
        return [
            row
            for row in rows
            if self._profile_domain(MemoryRecord.from_row(row)) == domain
        ]

    def _profile_single_value_domain_conflict_sync(
        self, record: MemoryRecord
    ) -> bool:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        extractor = clean_text(metadata.get("extractor"), 40).lower()
        dimension = clean_text(metadata.get("profile_dimension"), 80).lower()
        cardinality = (
            "single"
            if dimension in self.PROFILE_SINGLE_VALUE_DIMENSIONS
            else clean_text(metadata.get("profile_cardinality"), 20).lower()
            or "multi"
        )
        if not (
            record.memory_type in self.PROFILE_MEMORY_TYPES
            and extractor in self.PROFILE_RULE_EXTRACTORS
            and dimension
            and cardinality == "single"
            and self._profile_state(record) == "active"
        ):
            return False
        for domain_row in self._profile_domain_rows_sync(record):
            other = MemoryRecord.from_row(domain_row)
            other_metadata = (
                other.metadata if isinstance(other.metadata, dict) else {}
            )
            if (
                other.id != record.id
                and self._profile_state(other) == "active"
                and clean_text(
                    other_metadata.get("profile_dimension"), 80
                ).lower()
                == dimension
            ):
                return True
        return False

    def _profile_single_value_invariant_signature(
        self, record: MemoryRecord
    ) -> tuple[Any, ...]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        dimension = clean_text(metadata.get("profile_dimension"), 80).lower()
        cardinality = (
            "single"
            if dimension in self.PROFILE_SINGLE_VALUE_DIMENSIONS
            else clean_text(metadata.get("profile_cardinality"), 20).lower()
            or "multi"
        )
        return (
            clean_text(record.memory_type, 80),
            self._profile_domain(record),
            self._profile_state(record),
            clean_text(record.lifecycle, 40),
            clean_text(record.review_status, 40),
            clean_text(metadata.get("extractor"), 40).lower(),
            dimension,
            cardinality,
            normalize_profile_value(metadata.get("normalized_value")),
        )

    @staticmethod
    def _profile_state(record: MemoryRecord) -> str:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        state = clean_text(
            metadata.get("profile_state") or metadata.get("profile_status"),
            32,
        ).lower()
        if state in {"candidate", "active", "rejected", "superseded"}:
            return state
        if record.lifecycle == "archived":
            return "superseded" if record.supersedes_id else "rejected"
        if record.review_status == "pending":
            return "candidate"
        return "active"

    async def upsert_assertion(self, record: MemoryRecord) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._upsert_assertion_sync, deepcopy(record),
        )

    def _upsert_assertion_sync(self, record: MemoryRecord) -> dict[str, Any]:
        """Merge one assertion into the canonical record for its claim slot.

        Assertions are ordinary ``memories`` rows so recall, injection, ACL,
        decay and the panel all apply to them without a second runtime.  What
        this adds is the merge: the same claim extracted from ten conversations
        must become one row with ten sources, not ten rows that compete for the
        same injection slot.

        Merging keys on (domain, dimension, polarity, normalized value).  A
        single-value dimension also supersedes the previous value, because
        "now lives in Beijing" really does replace "lived in Shanghai"; a
        multi-value dimension never does, because two different habits are not
        two versions of one habit.  A polarity flip on the same wording is
        treated as a correction rather than a contradiction, and the older row
        is kept with a pointer to its successor so past-tense questions can
        still be answered.
        """
        record.ensure_defaults()
        metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        dimension = clean_text(metadata.get("profile_dimension"), 80).lower()
        polarity = clean_text(metadata.get("profile_polarity"), 40).lower() or "positive"
        normalized = normalize_profile_value(metadata.get("normalized_value"))
        profile_value = clean_text(metadata.get("profile_value"), 240)
        if (
            clean_text(record.memory_type, 80).lower() != ASSERTION_MEMORY_TYPE
            or not dimension
            or not profile_value
            or not normalized
            or normalize_profile_value(profile_value) != normalized
        ):
            return {"ok": False, "code": "assertion_invalid", "memory_id": ""}

        now = utc_now()
        incoming_refs = [
            clean_text(item, 160)
            for item in (metadata.get("assertion_evidence_refs") or [])
            if clean_text(item, 160)
        ][:16]
        cardinality = clean_text(metadata.get("profile_cardinality"), 20).lower() or "multi"
        incoming_qualifier = clean_text(
            metadata.get("assertion_qualifier") or metadata.get("qualifier"), 120
        )
        incoming_qualifier_norm = normalize_profile_value(incoming_qualifier)
        if incoming_qualifier:
            metadata["assertion_qualifier"] = incoming_qualifier
        raw_supersedes_ids = metadata.pop("assertion_supersedes_ids", None)
        explicit_supersedes_ids: list[str] = (
            list(
                dict.fromkeys(
                    clean_text(item, 120)
                    for item in raw_supersedes_ids
                    if clean_text(item, 120)
                )
            )[:4]
            if isinstance(raw_supersedes_ids, list)
            else []
        )
        explicit_merges_with_id = clean_text(
            metadata.pop("assertion_merges_with_id", ""), 120
        )
        with self._lock:
            with self._transaction_sync():
                domain_rows = self._assertion_domain_rows_sync(record)
                exact: list[MemoryRecord] = []
                same_dimension: list[MemoryRecord] = []
                corrected: list[MemoryRecord] = []
                active_domain_by_id: dict[str, MemoryRecord] = {}
                for row in domain_rows:
                    candidate = MemoryRecord.from_row(row)
                    if candidate.lifecycle == "archived" or candidate.validity_status != "active":
                        continue
                    active_domain_by_id[candidate.id] = candidate
                    candidate_metadata = (
                        candidate.metadata if isinstance(candidate.metadata, dict) else {}
                    )
                    candidate_dimension = clean_text(
                        candidate_metadata.get("profile_dimension"), 80
                    ).lower()
                    if candidate_dimension != dimension:
                        continue
                    candidate_qualifier = clean_text(
                        candidate_metadata.get("assertion_qualifier")
                        or candidate_metadata.get("qualifier"),
                        120,
                    )
                    candidate_qualifier_norm = normalize_profile_value(candidate_qualifier)
                    qualifiers_distinct = incoming_qualifier_norm != candidate_qualifier_norm
                    if clean_text(candidate_metadata.get("profile_polarity"), 40).lower() != polarity:
                        # Same dimension, same value, opposite polarity: the
                        # claim was corrected rather than duplicated.
                        if (
                            not qualifiers_distinct
                            and normalize_profile_value(
                                candidate_metadata.get("normalized_value")
                            )
                            == normalized
                        ):
                            corrected.append(candidate)
                        continue
                    if not qualifiers_distinct:
                        same_dimension.append(candidate)
                        if normalize_profile_value(
                            candidate_metadata.get("normalized_value")
                        ) == normalized:
                            exact.append(candidate)

                incoming_stable = record.lifecycle == "stable_memory" and record.review_status != "pending"
                semantic_merged = False
                if not exact and incoming_stable and explicit_merges_with_id:
                    merge_target = active_domain_by_id.get(explicit_merges_with_id)
                    if merge_target is not None:
                        target_meta = (
                            merge_target.metadata if isinstance(merge_target.metadata, dict) else {}
                        )
                        target_dim = clean_text(target_meta.get("profile_dimension"), 80).lower()
                        target_pol = clean_text(target_meta.get("profile_polarity"), 40).lower() or "positive"
                        target_qual_norm = normalize_profile_value(
                            target_meta.get("assertion_qualifier") or target_meta.get("qualifier")
                        )
                        if (
                            target_dim == dimension
                            and target_pol == polarity
                            and (
                                not incoming_qualifier_norm
                                or not target_qual_norm
                                or incoming_qualifier_norm == target_qual_norm
                            )
                        ):
                            exact = [merge_target]
                            semantic_merged = True

                canonical = exact[0] if exact else record
                previous_value_before_merge = ""
                if exact and incoming_stable:
                    preserved_qualifier = ""
                    if semantic_merged:
                        prev_meta = canonical.metadata if isinstance(canonical.metadata, dict) else {}
                        previous_value_before_merge = clean_text(
                            prev_meta.get("profile_value") or canonical.content, 240
                        )
                        if not incoming_qualifier:
                            preserved_qualifier = clean_text(
                                prev_meta.get("assertion_qualifier") or prev_meta.get("qualifier"),
                                120,
                            )
                    canonical.lifecycle = record.lifecycle
                    canonical.review_status = record.review_status
                    canonical.content = (
                        f"{preserved_qualifier}：{profile_value}"
                        if preserved_qualifier
                        else record.content
                    )
                    canonical.sayability = record.sayability
                    canonical.durability = record.durability
                    canonical.valid_to = ""
                merged_metadata = dict(
                    canonical.metadata if isinstance(canonical.metadata, dict) else {}
                )
                merged_refs = [
                    clean_text(item, 160)
                    for item in (
                        merged_metadata.get("assertion_evidence_refs")
                        if isinstance(merged_metadata.get("assertion_evidence_refs"), list)
                        else []
                    )
                    if clean_text(item, 160)
                ]
                merged_refs = list(dict.fromkeys([*merged_refs, *incoming_refs]))[:32]
                if exact and not incoming_stable and canonical.review_status != "pending":
                    # An uncertain repeat may add provenance without demoting a
                    # previously supported fact or replacing its active state.
                    metadata = {key: value for key, value in metadata.items() if key not in {
                        "profile_state", "assertion_durability", "extraction_quality_score",
                    }}
                merged_metadata.update(metadata)
                if previous_value_before_merge and previous_value_before_merge != profile_value:
                    aliases = list(
                        merged_metadata.get("assertion_merged_aliases")
                        if isinstance(merged_metadata.get("assertion_merged_aliases"), list)
                        else []
                    )
                    if previous_value_before_merge not in aliases:
                        aliases.append(previous_value_before_merge)
                    merged_metadata["assertion_merged_aliases"] = aliases[-8:]
                merged_metadata["assertion_evidence_refs"] = merged_refs
                merged_metadata["assertion_evidence_count"] = len(merged_refs)
                merged_metadata["profile_dimension"] = dimension
                merged_metadata["profile_polarity"] = polarity
                merged_metadata["normalized_value"] = normalized
                merged_metadata["profile_cardinality"] = cardinality
                merged_metadata["extraction_quality_score"] = round(
                    max(
                        float(merged_metadata.get("extraction_quality_score") or 0.0),
                        float(metadata.get("extraction_quality_score") or 0.0),
                    ),
                    4,
                )
                if incoming_refs:
                    merged_metadata["assertion_first_seen_at"] = clean_text(
                        merged_metadata.get("assertion_first_seen_at") or record.created_at, 80
                    ) or now
                    merged_metadata["assertion_last_seen_at"] = now
                canonical.metadata = merged_metadata
                if exact:
                    canonical.sensitivity = escalate_memory_sensitivity(
                        canonical.sensitivity,
                        floor=record.sensitivity or "internal",
                    )
                canonical.confidence = max(
                    float(canonical.confidence or 0.0), float(record.confidence or 0.0)
                )
                canonical.importance = max(
                    float(canonical.importance or 0.0), float(record.importance or 0.0)
                )
                canonical.merged_count = max(1, int(canonical.merged_count or 1) + (1 if exact else 0))
                canonical.updated_at = now
                canonical.content_fingerprint = ""
                canonical.ensure_defaults()
                self._write_memory_record_sync(canonical)

                superseded: list[str] = []
                if incoming_stable:
                    replaced = same_dimension if cardinality == "single" else []
                    explicit_replaced: list[MemoryRecord] = []
                    seen_replace_ids = {canonical.id, *(item.id for item in replaced), *(item.id for item in corrected)}
                    for sid in explicit_supersedes_ids:
                        if sid in seen_replace_ids:
                            continue
                        target = active_domain_by_id.get(sid)
                        if target is not None:
                            explicit_replaced.append(target)
                            seen_replace_ids.add(target.id)
                    explicit_replace_ids = {item.id for item in explicit_replaced}
                    for other in [*replaced, *corrected, *explicit_replaced]:
                        if other.id == canonical.id:
                            continue
                        other_metadata = (
                            dict(other.metadata) if isinstance(other.metadata, dict) else {}
                        )
                        other_metadata["profile_state"] = "superseded"
                        other_metadata["assertion_superseded_by"] = canonical.id
                        other_metadata["assertion_superseded_at"] = now
                        if other.id in explicit_replace_ids:
                            other_metadata["assertion_superseded_reason"] = "llm_explicit_supersedes"
                        other.metadata = other_metadata
                        other.lifecycle = "archived"
                        other.validity_status = "superseded"
                        other.supersedes_id = canonical.id
                        other.updated_at = now
                        self._write_memory_record_sync(other)
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?", (other.id,)
                        )
                        self._conn.execute(
                            "UPDATE review_queue SET status='superseded', updated_at=? "
                            "WHERE memory_id=? AND status='pending'",
                            (now, other.id),
                        )
                        superseded.append(other.id)
        self._embedding_candidate_cache.clear()
        self._embedding_candidate_cache_revision = ""
        return {
            "ok": True,
            "memory_id": canonical.id,
            "created": not exact,
            "merged_sources": len(merged_refs),
            "superseded": superseded,
            "semantic_merged": semantic_merged,
        }

    def _assertion_domain_rows_sync(self, record: MemoryRecord) -> list[sqlite3.Row]:
        """Rows sharing the assertion's owner/scope domain.

        ``_profile_domain`` reads the owner from metadata, which nothing keeps in
        sync with the column: reusing it made every lookup miss and turned each
        re-extraction into a duplicate row.
        """
        domain = list(self._profile_domain(record))
        domain[-1] = clean_text(record.owner_bot_id, 120)
        return self._conn.execute(
            """
            SELECT * FROM memories
            WHERE memory_type=?
              AND platform=? AND subject_kind=? AND subject_id=?
              AND object_kind=? AND object_id=? AND scope=? AND group_id=? AND visibility=?
              AND owner_bot_id=?
            """,
            (ASSERTION_MEMORY_TYPE, *domain),
        ).fetchall()

    async def list_active_open_loops(
        self,
        *,
        session_id: str,
        owner_bot_id: str = "",
        scope: str = "private",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """List active unresolved open-loop memories for summary prompt injection."""
        return await self._run_recoverable_database_operation(
            self._list_active_open_loops_sync,
            session_id=session_id,
            owner_bot_id=owner_bot_id,
            scope=scope,
            limit=limit,
        )

    def _list_active_open_loops_sync(
        self,
        *,
        session_id: str,
        owner_bot_id: str = "",
        scope: str = "private",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        session_id = clean_text(session_id, 200)
        owner_bot_id = clean_text(owner_bot_id, 120)
        scope = clean_text(scope, 40) or "private"
        bounded_limit = max(1, min(int(limit or 8), 8))
        if not session_id:
            return []
        params: list[Any] = [session_id, scope]
        owner_clause = ""
        if owner_bot_id:
            owner_clause = "AND owner_bot_id=?"
            params.append(owner_bot_id)
        scan_limit = max(bounded_limit * 10, 60)
        params.append(scan_limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE session_id=?
                  AND scope=?
                  {owner_clause}
                  AND lifecycle!='archived'
                  AND validity_status='active'
                  AND review_status!='pending'
                  AND sensitivity!='restricted'
                  AND COALESCE(visibility, '') != 'internal'
                ORDER BY COALESCE(NULLIF(occurred_at, ''), updated_at, created_at) DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            record = MemoryRecord.from_row(row)
            if is_open_loop_resolved(record) or open_loop_expired(record):
                continue
            if not is_open_loop_candidate(record):
                continue
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            structured = metadata.get("open_loops")
            topics: list[str] = []
            if isinstance(structured, list):
                for item in structured:
                    if isinstance(item, dict):
                        topic = clean_text(item.get("topic") or item.get("summary"), 100)
                    else:
                        topic = clean_text(item, 100)
                    if topic and topic not in topics:
                        topics.append(topic)
            topic_summary = clean_text("；".join(topics), 140) if topics else clean_text(record.content, 140)
            if not topic_summary:
                continue
            results.append(
                {
                    "memory_id": record.id,
                    "topic": topic_summary,
                    "occurred_at": clean_text(record.occurred_at or record.created_at, 40),
                    "open_loop_weight": float(metadata.get("open_loop_weight") or 0.0),
                    "promise_weight": float(metadata.get("promise_weight") or 0.0),
                    "emotional_debt_weight": float(metadata.get("emotional_debt_weight") or 0.0),
                    "memory_reason": clean_text(metadata.get("memory_reason"), 200),
                    "content": clean_text(record.content, 300),
                    "session_id": record.session_id,
                }
            )
            if len(results) >= bounded_limit:
                break
        return results

    async def resolve_open_loops(
        self,
        resolutions: list[dict[str, Any]],
        *,
        session_id: str,
        owner_bot_id: str,
        batch_id: str = "",
        summary_memory_id: str = "",
    ) -> list[str]:
        """Soft-close open-loop memories strictly within (session_id, owner_bot_id)."""
        return await self._run_recoverable_database_operation(
            self._resolve_open_loops_sync,
            deepcopy(resolutions),
            session_id=session_id,
            owner_bot_id=owner_bot_id,
            batch_id=batch_id,
            summary_memory_id=summary_memory_id,
        )

    def _resolve_open_loops_sync(
        self,
        resolutions: list[dict[str, Any]],
        *,
        session_id: str,
        owner_bot_id: str,
        batch_id: str = "",
        summary_memory_id: str = "",
    ) -> list[str]:
        session_id = clean_text(session_id, 200)
        owner_bot_id = clean_text(owner_bot_id, 120)
        batch_id = clean_text(batch_id, 120)
        summary_memory_id = clean_text(summary_memory_id, 120)
        if not session_id or not owner_bot_id or not isinstance(resolutions, list) or not resolutions:
            return []
        now = utc_now()
        resolved_ids: list[str] = []
        seen: set[str] = set()
        with self._lock:
            with self._transaction_sync():
                for item in resolutions[:8]:
                    if not isinstance(item, dict):
                        continue
                    memory_id = clean_text(item.get("memory_id") or item.get("id"), 120)
                    if not memory_id or memory_id in seen:
                        continue
                    raw_refs = item.get("refs")
                    if isinstance(raw_refs, str):
                        raw_refs = [raw_refs]
                    refs = (
                        list(
                            dict.fromkeys(
                                clean_text(ref, 160)
                                for ref in raw_refs
                                if clean_text(ref, 160)
                            )
                        )[:6]
                        if isinstance(raw_refs, list)
                        else []
                    )
                    if not refs:
                        continue
                    status = clean_text(item.get("status"), 24).lower()
                    if status not in {"resolved", "cancelled"}:
                        status = "resolved"
                    row = self._conn.execute(
                        """
                        SELECT * FROM memories
                        WHERE id=? AND session_id=? AND owner_bot_id=?
                          AND lifecycle!='archived' AND validity_status='active'
                        """,
                        (memory_id, session_id, owner_bot_id),
                    ).fetchone()
                    if row is None:
                        continue
                    record = MemoryRecord.from_row(row)
                    if is_open_loop_resolved(record) or not is_open_loop_candidate(record):
                        continue
                    metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
                    metadata["resolved_at"] = now
                    metadata["open_loop_status"] = status
                    if batch_id:
                        metadata["resolved_by_batch_id"] = batch_id
                    if summary_memory_id:
                        metadata["resolved_by_memory_id"] = summary_memory_id
                    metadata["resolved_refs"] = refs
                    self._conn.execute(
                        "UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                        (json_dumps(metadata), now, memory_id),
                    )
                    seen.add(memory_id)
                    resolved_ids.append(memory_id)
        if resolved_ids:
            light_lock = getattr(self, "_record_light_cache_lock", None)
            light_cache = self.__dict__.get("_record_light_cache")
            if light_cache is not None and light_lock is not None:
                with light_lock:
                    for mid in resolved_ids:
                        light_cache.pop(mid, None)
            self._embedding_candidate_cache.clear()
            self._embedding_candidate_cache_revision = ""
        return resolved_ids

    async def list_active_assertions_for_summary(
        self,
        *,
        platform: str,
        scope: str,
        group_id: str = "",
        visibility: str = "",
        owner_bot_id: str = "",
        subject_ids: list[str] | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """List active assertions in the exact speaker/scope domain for summary deduplication."""
        return await self._run_recoverable_database_operation(
            self._list_active_assertions_for_summary_sync,
            platform=platform,
            scope=scope,
            group_id=group_id,
            visibility=visibility,
            owner_bot_id=owner_bot_id,
            subject_ids=list(subject_ids or []),
            limit=limit,
        )

    def _list_active_assertions_for_summary_sync(
        self,
        *,
        platform: str,
        scope: str,
        group_id: str = "",
        visibility: str = "",
        owner_bot_id: str = "",
        subject_ids: list[str] | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        platform_clean = clean_text(platform, 80).lower()
        scope_clean = clean_text(scope, 40).lower() or "private"
        group_clean = clean_text(group_id, 120)
        vis_clean = clean_text(visibility, 40).lower() or (
            "group_public" if scope_clean == "group" else "private_pair"
        )
        owner_clean = clean_text(owner_bot_id, 120)
        clean_subjects = list(
            dict.fromkeys(
                clean_text(sid, 120)
                for sid in (subject_ids or [])
                if clean_text(sid, 120) and clean_text(sid, 120).lower() != "self"
            )
        )[:20]
        if not clean_subjects or not owner_clean:
            return []
        bounded_limit = max(1, min(int(limit or 15), 15))
        placeholders = ",".join("?" for _ in clean_subjects)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT id, subject_id, content, metadata
                FROM memories
                WHERE memory_type=?
                  AND lower(platform)=?
                  AND subject_kind='user'
                  AND subject_id IN ({placeholders})
                  AND lower(scope)=?
                  AND group_id=?
                  AND lower(visibility)=?
                  AND owner_bot_id=?
                  AND lifecycle!='archived'
                  AND validity_status='active'
                  AND review_status!='pending'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (
                    ASSERTION_MEMORY_TYPE,
                    platform_clean,
                    *clean_subjects,
                    scope_clean,
                    group_clean,
                    vis_clean,
                    owner_clean,
                    bounded_limit,
                ),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            dim = clean_text(meta.get("profile_dimension"), 80).lower()
            pol = clean_text(meta.get("profile_polarity"), 40).lower() or "positive"
            qual = clean_text(meta.get("assertion_qualifier") or meta.get("qualifier"), 80)
            val = clean_text(meta.get("profile_value") or row["content"], 140)
            if not dim or not val:
                continue
            out.append(
                {
                    "memory_id": clean_text(row["id"], 120),
                    "subject_id": clean_text(row["subject_id"], 120),
                    "dimension": dim,
                    "polarity": pol,
                    "qualifier": qual,
                    "value": val,
                }
            )
        return out

    async def upsert_profile_candidate(self, record: MemoryRecord) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._upsert_profile_candidate_sync,
            deepcopy(record),
        )

    def _upsert_profile_candidate_sync(self, record: MemoryRecord) -> dict[str, Any]:
        record.ensure_defaults()
        metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        extractor = clean_text(metadata.get("extractor"), 40).lower()
        dimension = clean_text(metadata.get("profile_dimension"), 80).lower()
        profile_value = clean_text(metadata.get("profile_value"), 240)
        normalized = normalize_profile_value(metadata.get("normalized_value"))
        polarity = clean_text(metadata.get("profile_polarity"), 40).lower()
        if (
            record.memory_type not in self.PROFILE_MEMORY_TYPES
            or extractor not in self.PROFILE_RULE_EXTRACTORS
            or not dimension
            or not profile_value
            or not normalized
            or normalize_profile_value(profile_value) != normalized
        ):
            return {"ok": False, "code": "profile_candidate_invalid", "memory_id": ""}
        try:
            raw_quality_score = float(metadata.get("extraction_quality_score"))
        except (TypeError, ValueError):
            return {"ok": False, "code": "profile_candidate_invalid", "memory_id": ""}
        if not math.isfinite(raw_quality_score):
            return {"ok": False, "code": "profile_candidate_invalid", "memory_id": ""}
        quality_score = max(0.0, min(1.0, raw_quality_score))

        requested_state = clean_text(
            metadata.get("profile_state") or metadata.get("profile_status"),
            32,
        ).lower()
        explicit_active = bool(
            requested_state == "active"
            and clean_text(metadata.get("extraction_quality"), 40).lower() == "explicit"
            and clean_text(metadata.get("evidence_strength"), 40).lower()
            == "direct_statement"
            and metadata.get("quality_gate_passed") is True
            and quality_score >= 0.8
        )
        requested_state = "active" if explicit_active else "candidate"
        try:
            required_evidence = max(
                1 if explicit_active else 2,
                min(10, int(metadata.get("required_evidence_count") or 2)),
            )
        except (TypeError, ValueError):
            required_evidence = 1 if explicit_active else 2
        incoming_refs = self._profile_incoming_evidence_refs(record)
        incoming_statement_fingerprints = (
            self._profile_incoming_statement_fingerprints(record)
        )
        now = utc_now()

        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                domain_rows = self._profile_domain_rows_sync(record)
                exact_records: list[MemoryRecord] = []
                for row in domain_rows:
                    candidate = MemoryRecord.from_row(row)
                    candidate_metadata = (
                        candidate.metadata
                        if isinstance(candidate.metadata, dict)
                        else {}
                    )
                    if (
                        clean_text(
                            candidate_metadata.get("profile_dimension"), 80
                        ).lower()
                        != dimension
                    ):
                        continue
                    candidate_polarity = clean_text(
                        candidate_metadata.get("profile_polarity"),
                        40,
                    ).lower()
                    if (
                        normalize_profile_value(
                            candidate_metadata.get("normalized_value")
                        )
                        == normalized
                        and candidate_polarity == polarity
                    ):
                        exact_records.append(candidate)

                exact_records.sort(
                    key=lambda item: (
                        self._profile_state(item) == "active",
                        int(item.merged_count or 1),
                        item.updated_at,
                    ),
                    reverse=True,
                )
                if exact_records:
                    canonical = exact_records[0]
                    existing_metadata = (
                        dict(canonical.metadata)
                        if isinstance(canonical.metadata, dict)
                        else {}
                    )
                    existing_state = self._profile_state(canonical)
                else:
                    canonical = deepcopy(record)
                    profile_key = stable_fingerprint(
                        *self._profile_domain(record),
                        dimension,
                        polarity,
                        normalized,
                    )
                    canonical.id = f"profile_{profile_key}"
                    if self._conn.execute(
                        "SELECT 1 FROM memories WHERE id=?", (canonical.id,)
                    ).fetchone():
                        collision_seed = stable_fingerprint(
                            profile_key,
                            record.id,
                            *incoming_refs,
                            *incoming_statement_fingerprints,
                        )
                        sequence = 1
                        while True:
                            candidate_id = f"profile_{stable_fingerprint(collision_seed, str(sequence))}"
                            if self._conn.execute(
                                "SELECT 1 FROM memories WHERE id=?", (candidate_id,)
                            ).fetchone() is None:
                                canonical.id = candidate_id
                                break
                            sequence += 1
                    existing_metadata = {}
                    existing_state = "candidate"

                all_records = [*exact_records, record]
                refs: list[str] = []
                statement_fingerprints: list[str] = []
                for item in exact_records:
                    refs.extend(self._profile_evidence_refs(item))
                    statement_fingerprints.extend(
                        self._profile_statement_fingerprints(item)
                    )
                refs.extend(incoming_refs)
                statement_fingerprints.extend(incoming_statement_fingerprints)
                refs = list(dict.fromkeys(refs))[:256]
                statement_fingerprints = list(dict.fromkeys(statement_fingerprints))[
                    :256
                ]
                qualified_refs: list[str] = []
                qualified_statement_fingerprints: list[str] = []
                for item in exact_records:
                    item_metadata = (
                        item.metadata if isinstance(item.metadata, dict) else {}
                    )
                    stored_refs = item_metadata.get(
                        "profile_qualified_evidence_refs"
                    )
                    stored_statements = item_metadata.get(
                        "profile_qualified_statement_fingerprints"
                    )
                    if isinstance(stored_refs, list) and isinstance(
                        stored_statements, list
                    ):
                        qualified_refs.extend(stored_refs)
                        qualified_statement_fingerprints.extend(stored_statements)
                    elif self._profile_evidence_passes_quality_gate(item):
                        qualified_refs.extend(self._profile_evidence_refs(item))
                        qualified_statement_fingerprints.extend(
                            self._profile_statement_fingerprints(item)
                        )
                if self._profile_evidence_passes_quality_gate(record):
                    qualified_refs.extend(incoming_refs)
                    qualified_statement_fingerprints.extend(
                        incoming_statement_fingerprints
                    )
                qualified_refs = list(dict.fromkeys(qualified_refs))[:256]
                qualified_statement_fingerprints = list(
                    dict.fromkeys(qualified_statement_fingerprints)
                )[:256]
                independent_evidence_count = min(
                    len(qualified_refs),
                    len(qualified_statement_fingerprints),
                )
                existing_refs: list[str] = []
                for item in exact_records:
                    existing_refs.extend(self._profile_evidence_refs(item))
                existing_refs = list(dict.fromkeys(existing_refs))
                evidence_added = any(ref not in existing_refs for ref in incoming_refs)

                merged_metadata = dict(existing_metadata)
                merged_metadata.update(metadata)
                merged_metadata["extractor"] = extractor
                merged_metadata["profile_dimension"] = dimension
                merged_metadata["profile_polarity"] = polarity
                merged_metadata["normalized_value"] = clean_text(
                    metadata.get("normalized_value"), 240
                )
                merged_metadata["profile_value"] = profile_value
                try:
                    existing_quality_score = float(
                        existing_metadata.get("extraction_quality_score") or 0.0
                    )
                except (TypeError, ValueError):
                    existing_quality_score = 0.0
                merged_metadata["extraction_quality_score"] = round(
                    max(quality_score, existing_quality_score),
                    4,
                )
                merged_metadata["profile_evidence_refs"] = refs
                merged_metadata["profile_statement_fingerprints"] = (
                    statement_fingerprints
                )
                merged_metadata["profile_qualified_evidence_refs"] = qualified_refs
                merged_metadata["profile_qualified_statement_fingerprints"] = (
                    qualified_statement_fingerprints
                )
                merged_metadata["evidence_count"] = len(refs)
                merged_metadata["independent_evidence_count"] = (
                    independent_evidence_count
                )
                merged_metadata["required_evidence_count"] = required_evidence
                merged_metadata["profile_cardinality"] = (
                    "single"
                    if dimension in self.PROFILE_SINGLE_VALUE_DIMENSIONS
                    else clean_text(metadata.get("profile_cardinality"), 20)
                    or "multi"
                )

                activation_metadata = {
                    **merged_metadata,
                    "profile_state": "active",
                    "profile_status": "active",
                }
                activation_allowed, _activation_reason = profile_quality_decision(
                    activation_metadata,
                    require_active=True,
                )

                next_state = (
                    "active"
                    if (
                        existing_state == "active"
                        or activation_allowed
                        and (
                            requested_state == "active"
                            or independent_evidence_count >= required_evidence
                        )
                    )
                    else "candidate"
                )
                merged_metadata["profile_state"] = next_state
                merged_metadata["profile_status"] = next_state
                merged_metadata["profile_status_updated_at"] = now
                canonical.metadata = merged_metadata
                if not exact_records or requested_state == "active":
                    canonical.content = record.content
                    canonical.memory_type = record.memory_type
                    canonical.tags = list(
                        dict.fromkeys([*(canonical.tags or []), *(record.tags or [])])
                    )
                canonical.evidence = self._profile_evidence_text(all_records)
                canonical.confidence = max(
                    float(canonical.confidence or 0.0), quality_score
                )
                canonical.importance = max(
                    float(canonical.importance or 0.0), float(record.importance or 0.0)
                )
                canonical.merged_count = max(1, len(refs))
                canonical.lifecycle = (
                    "stable_memory" if next_state == "active" else "raw_event"
                )
                canonical.review_status = (
                    "auto" if next_state == "active" else "pending"
                )
                canonical.updated_at = now
                canonical.content_fingerprint = ""
                canonical.ensure_defaults()
                self._write_memory_record_sync(canonical)

                superseded_ids: list[str] = []
                duplicate_ids = [item.id for item in exact_records[1:]]
                cardinality = clean_text(
                    merged_metadata.get("profile_cardinality"), 20
                ).lower()
                if next_state == "active" and cardinality == "single":
                    for row in domain_rows:
                        other = MemoryRecord.from_row(row)
                        other_metadata = (
                            other.metadata if isinstance(other.metadata, dict) else {}
                        )
                        if other.id == canonical.id:
                            continue
                        if (
                            clean_text(
                                other_metadata.get("profile_dimension"), 80
                            ).lower()
                            != dimension
                        ):
                            continue
                        if self._profile_state(other) == "active":
                            duplicate_ids.append(other.id)
                for memory_id in list(dict.fromkeys(duplicate_ids)):
                    row = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?", (memory_id,)
                    ).fetchone()
                    if row is None:
                        continue
                    other = MemoryRecord.from_row(row)
                    other_metadata = (
                        dict(other.metadata) if isinstance(other.metadata, dict) else {}
                    )
                    other_metadata["profile_state"] = "superseded"
                    other_metadata["profile_status"] = "superseded"
                    other_metadata["profile_superseded_by"] = canonical.id
                    other_metadata["profile_status_updated_at"] = now
                    other.metadata = other_metadata
                    other.lifecycle = "archived"
                    other.supersedes_id = canonical.id
                    other.updated_at = now
                    self._write_memory_record_sync(other)
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?", (other.id,)
                    )
                    self._conn.execute(
                        "UPDATE review_queue SET status='superseded', updated_at=? WHERE memory_id=?",
                        (now, other.id),
                    )
                    superseded_ids.append(other.id)

                if next_state == "candidate":
                    self._upsert_review_sync(
                        canonical.id, "profile_candidate_requires_evidence"
                    )
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (canonical.id,),
                    )
                else:
                    self._conn.execute(
                        "UPDATE review_queue SET status='auto', updated_at=? WHERE memory_id=? AND status='pending'",
                        (now, canonical.id),
                    )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""

        return {
            "ok": True,
            "code": "profile_candidate_upserted",
            "memory_id": canonical.id,
            "profile_status": next_state,
            "evidence_count": len(refs),
            "independent_evidence_count": independent_evidence_count,
            "evidence_added": evidence_added,
            "superseded_ids": superseded_ids,
        }

    async def list_rule_profile_memories(
        self,
        *,
        user_id: str = "",
        scope: str = "",
        memory_types: list[str] | None = None,
        extractors: list[str] | None = None,
        include_archived: bool = True,
        limit: int = 5000,
        offset: int = 0,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_rule_profile_memories_sync,
            user_id,
            scope,
            list(memory_types or []),
            list(extractors or []),
            include_archived,
            limit,
            offset,
        )

    def _list_rule_profile_memories_sync(
        self,
        user_id: str,
        scope: str,
        memory_types: list[str],
        extractors: list[str],
        include_archived: bool,
        limit: int,
        offset: int,
    ) -> list[MemoryRecord]:
        requested_types = [clean_text(value, 80) for value in memory_types]
        invalid_types = sorted(
            {
                value or "<empty>"
                for value in requested_types
                if value not in self.PROFILE_MEMORY_TYPES
            }
        )
        if invalid_types:
            raise ValueError(
                "unsupported profile memory type filter: " + ", ".join(invalid_types)
            )
        selected_types = list(dict.fromkeys(requested_types)) or sorted(
            self.PROFILE_MEMORY_TYPES
        )

        requested_extractors = [clean_text(value, 40).lower() for value in extractors]
        invalid_extractors = sorted(
            {
                value or "<empty>"
                for value in requested_extractors
                if value not in self.PROFILE_RULE_EXTRACTORS
            }
        )
        if invalid_extractors:
            raise ValueError(
                "unsupported profile extractor filter: " + ", ".join(invalid_extractors)
            )
        selected_extractors = list(dict.fromkeys(requested_extractors)) or sorted(
            self.PROFILE_RULE_EXTRACTORS
        )
        type_marks = ",".join("?" for _ in selected_types)
        extractor_marks = ",".join("?" for _ in selected_extractors)
        where = [
            f"memory_type IN ({type_marks})",
            "json_valid(metadata)",
            f"LOWER(COALESCE(CAST(json_extract(metadata, '$.extractor') AS TEXT), '')) IN ({extractor_marks})",
        ]
        params: list[Any] = [*selected_types, *selected_extractors]
        if user_id:
            where.append("subject_id=?")
            params.append(clean_text(user_id, 120))
        if scope:
            where.append("scope=?")
            params.append(clean_text(scope, 40))
        if not include_archived:
            where.append("lifecycle!='archived'")
        safe_limit = max(1, min(100000, int(limit or 5000)))
        safe_offset = max(0, int(offset or 0))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {" AND ".join(where)}
                ORDER BY subject_id, scope, {_memory_time_sql()}, created_at, id
                LIMIT ? OFFSET ?
                """,
                [*params, safe_limit, safe_offset],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def list_rule_portrait_facts(
        self,
        *,
        person_id: str = "",
        source_scope: str = "",
        include_inactive: bool = True,
        limit: int = 5000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._list_rule_portrait_facts_sync,
            person_id,
            source_scope,
            include_inactive,
            limit,
            offset,
        )

    def _list_rule_portrait_facts_sync(
        self,
        person_id: str,
        source_scope: str,
        include_inactive: bool,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        versions = sorted(self.PROFILE_RULE_PORTRAIT_VERSIONS)
        marks = ",".join("?" for _ in versions)
        where = [
            "producer_kind='rule_explicit'",
            f"producer_version IN ({marks})",
        ]
        params: list[Any] = [*versions]
        if person_id:
            where.append("person_id=?")
            params.append(clean_text(person_id, 80))
        if source_scope:
            where.append("source_scope=?")
            params.append(clean_text(source_scope, 80))
        if not include_inactive:
            where.append("status='active'")
        safe_limit = max(1, min(100000, int(limit or 5000)))
        safe_offset = max(0, int(offset or 0))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM portrait_facts
                WHERE {" AND ".join(where)}
                ORDER BY person_id, source_scope, dimension,
                         last_evidence_at, created_at, id
                LIMIT ? OFFSET ?
                """,
                [*params, safe_limit, safe_offset],
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                queue_rows = self._conn.execute(
                    """
                    SELECT * FROM portrait_learning_queue
                    WHERE fact_id=? ORDER BY queue_id
                    """,
                    (row["id"],),
                ).fetchall()
                item["queue_fingerprint"] = (
                    self.profile_portrait_queue_fingerprint(queue_rows)
                )
                results.append(item)
        return results

    @staticmethod
    def _valid_profile_operation_id(operation_id: Any) -> str:
        value = clean_text(operation_id, 120)
        return value if re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", value) else ""

    def _profile_repair_record_snapshot_sync(
        self,
        record: MemoryRecord,
        *,
        group_id: str = "",
        guard_only: bool = False,
    ) -> dict[str, Any]:
        review_rows = self._conn.execute(
            "SELECT * FROM review_queue WHERE memory_id=? ORDER BY created_at, id",
            (record.id,),
        ).fetchall()
        embedding_rows = self._conn.execute(
            "SELECT * FROM memory_embeddings WHERE memory_id=? ORDER BY provider_id",
            (record.id,),
        ).fetchall()
        embedding_snapshots: list[dict[str, Any]] = []
        for row in embedding_rows:
            snapshot = dict(row)
            raw_vector = snapshot.get("vector")
            # 二进制向量转回 JSON 文本，保证快照可 json 序列化且恢复路径兼容
            if isinstance(raw_vector, (bytes, bytearray, memoryview)):
                dim = int(snapshot.get("dimension") or 0)
                snapshot["vector"] = json_dumps(_unpack_embedding_vector(raw_vector, dimension=dim))
            embedding_snapshots.append(snapshot)
        return {
            "record_kind": "memory",
            "record_id": record.id,
            "memory_id": record.id,
            "group_id": clean_text(group_id, 120),
            "guard_only": bool(guard_only),
            "before": self._memory_db_snapshot(record),
            "review_queue": [dict(row) for row in review_rows],
            "embeddings": embedding_snapshots,
            "after_fingerprint": "",
        }

    def _profile_repair_portrait_snapshot_sync(
        self,
        fact: Any,
        *,
        group_id: str = "",
        guard_only: bool = False,
    ) -> dict[str, Any]:
        fact_data = dict(fact)
        fact_id = clean_text(fact_data.get("id"), 120)
        queue_rows = self._conn.execute(
            """
            SELECT * FROM portrait_learning_queue
            WHERE fact_id=? ORDER BY queue_id
            """,
            (fact_id,),
        ).fetchall()
        return {
            "record_kind": "portrait_fact",
            "record_id": fact_id,
            "group_id": clean_text(group_id, 120),
            "guard_only": bool(guard_only),
            "person_id": clean_text(fact_data.get("person_id"), 80),
            "before": fact_data,
            "learning_queue": [dict(row) for row in queue_rows],
            "after_fingerprint": "",
            "after_queue_fingerprint": "",
        }

    def _write_portrait_fact_snapshot_sync(
        self, snapshot: dict[str, Any]
    ) -> bool:
        columns = (
            "id",
            "person_id",
            "dimension",
            "normalized_claim_hash",
            "claim_summary",
            "portrait_tier",
            "producer_kind",
            "producer_version",
            "derivation_kind",
            "epistemic_status",
            "source_scope",
            "usable_scope",
            "confidence",
            "sensitivity",
            "status",
            "evidence_hashes",
            "context_refs",
            "first_evidence_at",
            "last_evidence_at",
            "expires_at",
            "supersedes_id",
            "revision",
            "operation_id",
            "created_at",
            "updated_at",
        )
        if any(column not in snapshot for column in columns):
            return False
        names = ", ".join(columns)
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f"{column}=excluded.{column}" for column in columns if column != "id"
        )
        self._conn.execute(
            f"""
            INSERT INTO portrait_facts ({names}) VALUES ({placeholders})
            ON CONFLICT(id) DO UPDATE SET {updates}
            """,
            [snapshot[column] for column in columns],
        )
        return True

    def _restore_portrait_queue_snapshot_sync(
        self, fact_id: str, rows: list[Any]
    ) -> bool:
        columns = (
            "queue_id",
            "person_id",
            "fact_id",
            "evidence_hash",
            "state",
            "created_at",
            "updated_at",
        )
        normalized: list[dict[str, Any]] = []
        for raw in rows:
            if not isinstance(raw, dict):
                return False
            row = dict(raw)
            if (
                any(column not in row for column in columns)
                or clean_text(row.get("fact_id"), 120) != fact_id
            ):
                return False
            normalized.append(row)
        self._conn.execute(
            "DELETE FROM portrait_learning_queue WHERE fact_id=?", (fact_id,)
        )
        for row in normalized:
            self._conn.execute(
                """
                INSERT INTO portrait_learning_queue(
                    queue_id, person_id, fact_id, evidence_hash, state,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?)
                """,
                [row[column] for column in columns],
            )
        return True

    @staticmethod
    def _profile_repair_history(
        metadata: dict[str, Any],
        *,
        operation_id: str,
        action: str,
        reason: str,
        now: str,
    ) -> dict[str, Any]:
        updated = dict(metadata)
        history = updated.get("profile_repair_history")
        history = list(history) if isinstance(history, list) else []
        history.append(
            {
                "operation_id": operation_id,
                "action": action,
                "reason": clean_text(reason, 240),
                "applied_at": now,
            }
        )
        updated["profile_repair_history"] = history[-20:]
        return updated

    def _profile_repair_merge_sync(
        self,
        source: MemoryRecord,
        canonical: MemoryRecord,
        *,
        operation_id: str,
        reason: str,
        now: str,
    ) -> tuple[MemoryRecord, MemoryRecord] | None:
        source_metadata = source.metadata if isinstance(source.metadata, dict) else {}
        canonical_metadata = (
            canonical.metadata if isinstance(canonical.metadata, dict) else {}
        )
        if self._profile_domain(source) != self._profile_domain(canonical):
            return None
        source_dimension = clean_text(
            source_metadata.get("profile_dimension"), 80
        ).lower()
        canonical_dimension = clean_text(
            canonical_metadata.get("profile_dimension"), 80
        ).lower()
        source_value = clean_text(
            source_metadata.get("normalized_value"), 240
        ).casefold()
        canonical_value = clean_text(
            canonical_metadata.get("normalized_value"), 240
        ).casefold()
        source_polarity = clean_text(
            source_metadata.get("profile_polarity"), 40
        ).lower()
        canonical_polarity = clean_text(
            canonical_metadata.get("profile_polarity"), 40
        ).lower()
        if (
            not source_dimension
            or source_dimension != canonical_dimension
            or source_value != canonical_value
            or source_polarity != canonical_polarity
        ):
            return None

        refs = list(
            dict.fromkeys(
                [
                    *self._profile_evidence_refs(canonical),
                    *self._profile_evidence_refs(source),
                ]
            )
        )[:256]
        statement_fingerprints = list(
            dict.fromkeys(
                [
                    *self._profile_statement_fingerprints(canonical),
                    *self._profile_statement_fingerprints(source),
                ]
            )
        )[:256]
        next_state = (
            "active"
            if "active" in {self._profile_state(source), self._profile_state(canonical)}
            else "candidate"
        )
        merged_metadata = self._profile_repair_history(
            canonical_metadata,
            operation_id=operation_id,
            action="merge_target",
            reason=reason,
            now=now,
        )
        merged_metadata["profile_evidence_refs"] = refs
        merged_metadata["profile_statement_fingerprints"] = statement_fingerprints
        merged_metadata["evidence_count"] = len(refs)
        merged_metadata["independent_evidence_count"] = min(
            len(refs),
            len(statement_fingerprints),
        )
        merged_metadata["profile_state"] = next_state
        merged_metadata["profile_status"] = next_state
        canonical.metadata = merged_metadata
        canonical.evidence = self._profile_evidence_text([canonical, source])
        canonical.confidence = max(canonical.confidence, source.confidence)
        canonical.importance = max(canonical.importance, source.importance)
        canonical.merged_count = max(1, len(refs))
        canonical.lifecycle = "stable_memory" if next_state == "active" else "raw_event"
        canonical.review_status = "auto" if next_state == "active" else "pending"
        canonical.updated_at = now

        superseded_metadata = self._profile_repair_history(
            source_metadata,
            operation_id=operation_id,
            action="merge_source",
            reason=reason,
            now=now,
        )
        superseded_metadata["profile_state"] = "superseded"
        superseded_metadata["profile_status"] = "superseded"
        superseded_metadata["profile_superseded_by"] = canonical.id
        source.metadata = superseded_metadata
        source.lifecycle = "archived"
        source.review_status = "auto"
        source.supersedes_id = canonical.id
        source.updated_at = now
        return source, canonical

    async def apply_profile_repairs(
        self,
        *,
        operation_id: str,
        rule_version: str,
        actions: list[dict[str, Any]],
        backup_path: str,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._apply_profile_repairs_sync,
            operation_id,
            rule_version,
            deepcopy(actions),
            backup_path,
        )

    def _apply_profile_repairs_sync(
        self,
        operation_id: str,
        rule_version: str,
        actions: list[dict[str, Any]],
        backup_path: str,
    ) -> dict[str, Any]:
        operation_id = self._valid_profile_operation_id(operation_id)
        rule_version = clean_text(rule_version, 80)
        backup_path = clean_text(backup_path, 2000)
        if not operation_id or not rule_version or not backup_path:
            raise ValueError("profile repair operation metadata is invalid")
        if len(actions) > 100000:
            raise ValueError("profile repair action limit exceeded")
        plan_fingerprint = self.profile_repair_plan_fingerprint(actions)
        now = utc_now()

        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                prior = self._conn.execute(
                    "SELECT * FROM profile_repair_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()
                if prior is not None:
                    if (
                        clean_text(prior["rule_version"], 80) != rule_version
                        or clean_text(prior["plan_fingerprint"], 80) != plan_fingerprint
                    ):
                        raise ValueError(
                            "profile repair operation id already used with a different plan"
                        )
                    if clean_text(prior["state"], 40) == "rolled_back":
                        raise ValueError(
                            "profile repair operation has already been rolled back"
                        )
                    result = json_loads(prior["result"], {})
                    return {
                        **(result if isinstance(result, dict) else {}),
                        "ok": True,
                        "code": "profile_repair_idempotent_replay",
                        "operation_id": operation_id,
                    }

                snapshots: dict[str, dict[str, Any]] = {}
                validated_targets: set[str] = set()
                validated_portrait_targets: set[str] = set()
                changed_ids: set[str] = set()
                affected_portrait_people: set[str] = set()
                results: list[dict[str, Any]] = []
                for raw_action in actions:
                    if not isinstance(raw_action, dict):
                        continue
                    record_kind = clean_text(
                        raw_action.get("record_kind"), 32
                    ).lower() or "memory"
                    memory_id = clean_text(
                        raw_action.get("record_id")
                        or raw_action.get("memory_id"),
                        120,
                    )
                    action = clean_text(raw_action.get("action"), 24).lower()
                    reason = clean_text(raw_action.get("reason"), 240)
                    if record_kind == "portrait_fact":
                        portrait_key = f"portrait_fact:{memory_id}"
                        fact_row = self._conn.execute(
                            "SELECT * FROM portrait_facts WHERE id=?",
                            (memory_id,),
                        ).fetchone()
                        if fact_row is None:
                            results.append(
                                {
                                    "record_kind": record_kind,
                                    "record_id": memory_id,
                                    "status": "missing",
                                }
                            )
                            continue
                        fact = dict(fact_row)
                        if (
                            clean_text(fact.get("producer_kind"), 80)
                            != "rule_explicit"
                            or clean_text(fact.get("producer_version"), 80)
                            not in self.PROFILE_RULE_PORTRAIT_VERSIONS
                        ):
                            results.append(
                                {
                                    "record_kind": record_kind,
                                    "record_id": memory_id,
                                    "status": "unsupported",
                                }
                            )
                            continue
                        expected = clean_text(
                            raw_action.get("expected_fingerprint"), 80
                        )
                        queue_rows = self._conn.execute(
                            """
                            SELECT * FROM portrait_learning_queue
                            WHERE fact_id=? ORDER BY queue_id
                            """,
                            (memory_id,),
                        ).fetchall()
                        expected_queue = clean_text(
                            raw_action.get("expected_queue_fingerprint"), 80
                        )
                        if (
                            not expected
                            or self.profile_portrait_fact_fingerprint(fact)
                            != expected
                            or (
                                expected_queue
                                and self.profile_portrait_queue_fingerprint(
                                    queue_rows
                                )
                                != expected_queue
                            )
                        ):
                            results.append(
                                {
                                    "record_kind": record_kind,
                                    "record_id": memory_id,
                                    "status": "skip-stale",
                                }
                            )
                            continue
                        if action == "keep":
                            results.append(
                                {
                                    "record_kind": record_kind,
                                    "record_id": memory_id,
                                    "status": "kept",
                                }
                            )
                            continue
                        if action not in {"pending", "archive"}:
                            results.append(
                                {
                                    "record_kind": record_kind,
                                    "record_id": memory_id,
                                    "status": "invalid-action",
                                }
                            )
                            continue
                        snapshots.setdefault(
                            portrait_key,
                            self._profile_repair_portrait_snapshot_sync(
                                fact,
                                group_id=self.profile_repair_group_id(memory_id),
                            ),
                        )
                        target_state = "pending"
                        canonical_id = ""
                        queue_state = "pending_review"
                        if action == "archive":
                            target_state = clean_text(
                                raw_action.get("target_state"), 32
                            ).lower()
                            if target_state not in {"rejected", "superseded"}:
                                target_state = "rejected"
                            queue_state = target_state
                        if target_state == "superseded":
                            canonical_id = clean_text(
                                raw_action.get("canonical_id"), 120
                            )
                            group_id = self.profile_repair_group_id(canonical_id)
                            snapshots[portrait_key]["group_id"] = group_id
                            canonical_row = self._conn.execute(
                                "SELECT * FROM portrait_facts WHERE id=?",
                                (canonical_id,),
                            ).fetchone()
                            if canonical_row is None or canonical_id == memory_id:
                                results.append(
                                    {
                                        "record_kind": record_kind,
                                        "record_id": memory_id,
                                        "status": "invalid-canonical",
                                    }
                                )
                                continue
                            canonical = dict(canonical_row)
                            canonical_queue = self._conn.execute(
                                """
                                SELECT * FROM portrait_learning_queue
                                WHERE fact_id=? ORDER BY queue_id
                                """,
                                (canonical_id,),
                            ).fetchall()
                            if canonical_id not in validated_portrait_targets:
                                canonical_expected = clean_text(
                                    raw_action.get(
                                        "canonical_expected_fingerprint"
                                    ),
                                    80,
                                )
                                canonical_queue_expected = clean_text(
                                    raw_action.get(
                                        "canonical_expected_queue_fingerprint"
                                    ),
                                    80,
                                )
                                if (
                                    not canonical_expected
                                    or self.profile_portrait_fact_fingerprint(
                                        canonical
                                    )
                                    != canonical_expected
                                    or (
                                        canonical_queue_expected
                                        and self.profile_portrait_queue_fingerprint(
                                            canonical_queue
                                        )
                                        != canonical_queue_expected
                                    )
                                ):
                                    results.append(
                                        {
                                            "record_kind": record_kind,
                                            "record_id": memory_id,
                                            "status": "skip-stale",
                                        }
                                    )
                                    continue
                                validated_portrait_targets.add(canonical_id)
                            if (
                                clean_text(fact.get("person_id"), 80)
                                != clean_text(canonical.get("person_id"), 80)
                                or clean_text(fact.get("dimension"), 80).lower()
                                != clean_text(
                                    canonical.get("dimension"), 80
                                ).lower()
                                or clean_text(fact.get("source_scope"), 80)
                                != clean_text(
                                    canonical.get("source_scope"), 80
                                )
                                or clean_text(canonical.get("status"), 40)
                                != "active"
                            ):
                                results.append(
                                    {
                                        "record_kind": record_kind,
                                        "record_id": memory_id,
                                        "status": "acl-domain-mismatch",
                                    }
                                )
                                continue
                            canonical_key = f"portrait_fact:{canonical_id}"
                            snapshots.setdefault(
                                canonical_key,
                                self._profile_repair_portrait_snapshot_sync(
                                    canonical,
                                    group_id=group_id,
                                    guard_only=True,
                                ),
                            )
                            snapshots[canonical_key]["group_id"] = group_id

                        self._conn.execute(
                            """
                            UPDATE portrait_facts
                            SET status=?, supersedes_id=?, revision=revision+1,
                                operation_id=?, updated_at=?
                            WHERE id=?
                            """,
                            (
                                target_state,
                                canonical_id,
                                operation_id,
                                now,
                                memory_id,
                            ),
                        )
                        self._conn.execute(
                            """
                            UPDATE portrait_learning_queue
                            SET state=?, updated_at=?
                            WHERE fact_id=? AND state='pending'
                            """,
                            (queue_state, now, memory_id),
                        )
                        person_id = clean_text(fact.get("person_id"), 80)
                        if person_id:
                            affected_portrait_people.add(person_id)
                        changed_ids.add(portrait_key)
                        results.append(
                            {
                                "record_kind": record_kind,
                                "record_id": memory_id,
                                "status": "applied",
                                "action": action,
                                "canonical_id": canonical_id,
                            }
                        )
                        continue
                    if record_kind != "memory":
                        results.append(
                            {
                                "record_kind": record_kind,
                                "record_id": memory_id,
                                "memory_id": memory_id,
                                "status": "unsupported",
                            }
                        )
                        continue
                    row = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?", (memory_id,)
                    ).fetchone()
                    if row is None:
                        results.append({"memory_id": memory_id, "status": "missing"})
                        continue
                    current = MemoryRecord.from_row(row)
                    metadata = (
                        current.metadata if isinstance(current.metadata, dict) else {}
                    )
                    if (
                        current.memory_type not in self.PROFILE_MEMORY_TYPES
                        or clean_text(metadata.get("extractor"), 40).lower()
                        not in self.PROFILE_RULE_EXTRACTORS
                    ):
                        results.append(
                            {"memory_id": memory_id, "status": "unsupported"}
                        )
                        continue
                    expected = clean_text(raw_action.get("expected_fingerprint"), 80)
                    if (
                        not expected
                        or self.profile_memory_fingerprint(current) != expected
                    ):
                        results.append({"memory_id": memory_id, "status": "skip-stale"})
                        continue
                    if action == "keep":
                        results.append({"memory_id": memory_id, "status": "kept"})
                        continue
                    if action not in {"pending", "archive", "merge"}:
                        results.append(
                            {"memory_id": memory_id, "status": "invalid-action"}
                        )
                        continue
                    snapshots.setdefault(
                        memory_id,
                        self._profile_repair_record_snapshot_sync(
                            current,
                            group_id=self.profile_repair_group_id(memory_id),
                        ),
                    )

                    records_to_write: list[MemoryRecord] = []
                    if action == "merge":
                        canonical_id = clean_text(raw_action.get("canonical_id"), 120)
                        group_id = self.profile_repair_group_id(canonical_id)
                        snapshots[memory_id]["group_id"] = group_id
                        canonical_row = self._conn.execute(
                            "SELECT * FROM memories WHERE id=?",
                            (canonical_id,),
                        ).fetchone()
                        if canonical_row is None or canonical_id == memory_id:
                            results.append(
                                {"memory_id": memory_id, "status": "invalid-canonical"}
                            )
                            continue
                        canonical = MemoryRecord.from_row(canonical_row)
                        if canonical_id not in validated_targets:
                            canonical_expected = clean_text(
                                raw_action.get("canonical_expected_fingerprint"),
                                80,
                            )
                            if (
                                not canonical_expected
                                or self.profile_memory_fingerprint(canonical)
                                != canonical_expected
                            ):
                                results.append(
                                    {"memory_id": memory_id, "status": "skip-stale"}
                                )
                                continue
                            validated_targets.add(canonical_id)
                            snapshots.setdefault(
                                canonical_id,
                                self._profile_repair_record_snapshot_sync(
                                    canonical,
                                    group_id=group_id,
                                ),
                            )
                        snapshots[canonical_id]["group_id"] = group_id
                        merged = self._profile_repair_merge_sync(
                            current,
                            canonical,
                            operation_id=operation_id,
                            reason=reason,
                            now=now,
                        )
                        if merged is None:
                            results.append(
                                {
                                    "memory_id": memory_id,
                                    "status": "acl-domain-mismatch",
                                }
                            )
                            continue
                        records_to_write.extend(merged)
                    else:
                        metadata_patch = raw_action.get("metadata_patch")
                        if isinstance(metadata_patch, dict):
                            allowed_patch_keys = {
                                "profile_dimension",
                                "profile_value",
                                "normalized_value",
                                "profile_polarity",
                                "profile_cardinality",
                                "extraction_quality",
                                "extraction_quality_score",
                                "evidence_strength",
                                "quality_gate_passed",
                            }
                            metadata = {
                                **metadata,
                                **{
                                    key: value
                                    for key, value in metadata_patch.items()
                                    if key in allowed_patch_keys
                                },
                            }
                        next_metadata = self._profile_repair_history(
                            metadata,
                            operation_id=operation_id,
                            action=action,
                            reason=reason,
                            now=now,
                        )
                        if action == "pending":
                            next_metadata["profile_state"] = "candidate"
                            next_metadata["profile_status"] = "candidate"
                            current.lifecycle = "raw_event"
                            current.review_status = "pending"
                        else:
                            target_state = clean_text(
                                raw_action.get("target_state"),
                                32,
                            ).lower()
                            if target_state not in {"rejected", "superseded"}:
                                target_state = "rejected"
                            if target_state == "superseded":
                                canonical_id = clean_text(
                                    raw_action.get("canonical_id"),
                                    120,
                                )
                                group_id = self.profile_repair_group_id(canonical_id)
                                snapshots[memory_id]["group_id"] = group_id
                                canonical_row = self._conn.execute(
                                    "SELECT * FROM memories WHERE id=?",
                                    (canonical_id,),
                                ).fetchone()
                                if canonical_row is None or canonical_id == memory_id:
                                    results.append(
                                        {
                                            "memory_id": memory_id,
                                            "status": "invalid-canonical",
                                        }
                                    )
                                    continue
                                canonical = MemoryRecord.from_row(canonical_row)
                                if canonical_id not in validated_targets:
                                    canonical_expected = clean_text(
                                        raw_action.get(
                                            "canonical_expected_fingerprint"
                                        ),
                                        80,
                                    )
                                    if (
                                        not canonical_expected
                                        or self.profile_memory_fingerprint(canonical)
                                        != canonical_expected
                                    ):
                                        results.append(
                                            {
                                                "memory_id": memory_id,
                                                "status": "skip-stale",
                                            }
                                        )
                                        continue
                                    validated_targets.add(canonical_id)
                                snapshots.setdefault(
                                    canonical_id,
                                    self._profile_repair_record_snapshot_sync(
                                        canonical,
                                        group_id=group_id,
                                        guard_only=True,
                                    ),
                                )
                                snapshots[canonical_id]["group_id"] = group_id
                                canonical_metadata = (
                                    canonical.metadata
                                    if isinstance(canonical.metadata, dict)
                                    else {}
                                )
                                if (
                                    self._profile_domain(current)
                                    != self._profile_domain(canonical)
                                    or clean_text(
                                        metadata.get("profile_dimension"),
                                        80,
                                    ).lower()
                                    != clean_text(
                                        canonical_metadata.get("profile_dimension"),
                                        80,
                                    ).lower()
                                    or self._profile_state(canonical) != "active"
                                ):
                                    results.append(
                                        {
                                            "memory_id": memory_id,
                                            "status": "acl-domain-mismatch",
                                        }
                                    )
                                    continue
                            next_metadata["profile_state"] = target_state
                            next_metadata["profile_status"] = target_state
                            next_metadata["profile_archive_reason"] = reason
                            current.lifecycle = "archived"
                            current.review_status = "auto"
                            if target_state == "superseded":
                                current.supersedes_id = canonical_id
                                next_metadata["profile_superseded_by"] = (
                                    current.supersedes_id
                                )
                        current.metadata = next_metadata
                        current.updated_at = now
                        records_to_write.append(current)

                    for changed in records_to_write:
                        self._write_memory_record_sync(changed)
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?",
                            (changed.id,),
                        )
                        if changed.review_status == "pending":
                            self._upsert_review_sync(
                                changed.id,
                                "profile_repair_pending",
                            )
                        else:
                            self._conn.execute(
                                "UPDATE review_queue SET status=?, updated_at=? WHERE memory_id=? AND status='pending'",
                                (
                                    "superseded" if changed.supersedes_id else "auto",
                                    now,
                                    changed.id,
                                ),
                            )
                        changed_ids.add(changed.id)
                    results.append(
                        {
                            "memory_id": memory_id,
                            "status": "applied",
                            "action": action,
                            "canonical_id": clean_text(
                                raw_action.get("canonical_id"), 120
                            ),
                        }
                    )

                for person_id in sorted(affected_portrait_people):
                    self._bump_portrait_revision_sync(person_id)
                for snapshot in snapshots.values():
                    record_kind = clean_text(
                        snapshot.get("record_kind"), 32
                    ).lower() or "memory"
                    record_id = clean_text(
                        snapshot.get("record_id")
                        or snapshot.get("memory_id"),
                        120,
                    )
                    if record_kind == "portrait_fact":
                        row = self._conn.execute(
                            "SELECT * FROM portrait_facts WHERE id=?",
                            (record_id,),
                        ).fetchone()
                        if row is not None:
                            snapshot["after_fingerprint"] = (
                                self.profile_portrait_fact_fingerprint(row)
                            )
                            queue_rows = self._conn.execute(
                                """
                                SELECT * FROM portrait_learning_queue
                                WHERE fact_id=? ORDER BY queue_id
                                """,
                                (record_id,),
                            ).fetchall()
                            snapshot["after_queue_fingerprint"] = (
                                self.profile_portrait_queue_fingerprint(
                                    queue_rows
                                )
                            )
                        continue
                    row = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?", (record_id,)
                    ).fetchone()
                    if row is not None:
                        snapshot["after_fingerprint"] = self.profile_memory_fingerprint(
                            MemoryRecord.from_row(row)
                        )
                snapshot_payload = {
                    "schema_version": "profile.repair.snapshot.v2",
                    "records": list(snapshots.values()),
                }
                stale_count = sum(
                    1 for item in results if item.get("status") == "skip-stale"
                )
                result = {
                    "ok": True,
                    "code": "profile_repair_applied",
                    "operation_id": operation_id,
                    "rule_version": rule_version,
                    "plan_fingerprint": plan_fingerprint,
                    "backup_path": backup_path,
                    "results": results,
                    "changed": len(changed_ids),
                    "stale": stale_count,
                }
                state = (
                    "partial"
                    if any(
                        item.get("status")
                        in {
                            "skip-stale",
                            "missing",
                            "unsupported",
                            "invalid-action",
                            "invalid-canonical",
                            "acl-domain-mismatch",
                        }
                        for item in results
                    )
                    else "applied"
                )
                self._conn.execute(
                    """
                    INSERT INTO profile_repair_operations(
                        operation_id, rule_version, state, backup_path, plan_fingerprint,
                        snapshot, result, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        operation_id,
                        rule_version,
                        state,
                        backup_path,
                        plan_fingerprint,
                        json_dumps(snapshot_payload),
                        json_dumps(result),
                        now,
                        now,
                    ),
                )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        return result

    async def get_profile_repair_operation(
        self, operation_id: str
    ) -> dict[str, Any] | None:
        return await self._run_recoverable_database_operation(
            self._get_profile_repair_operation_sync,
            operation_id,
        )

    def _get_profile_repair_operation_sync(
        self, operation_id: str
    ) -> dict[str, Any] | None:
        operation_id = self._valid_profile_operation_id(operation_id)
        if not operation_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM profile_repair_operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["snapshot"] = json_loads(result.get("snapshot"), {})
        result["result"] = json_loads(result.get("result"), {})
        return result

    async def rollback_profile_repairs(
        self,
        *,
        operation_id: str,
        rollback_backup_path: str = "",
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._rollback_profile_repairs_sync,
            operation_id,
            rollback_backup_path,
        )

    def _rollback_profile_repairs_sync(
        self,
        operation_id: str,
        rollback_backup_path: str,
    ) -> dict[str, Any]:
        operation_id = self._valid_profile_operation_id(operation_id)
        if not operation_id:
            raise ValueError("invalid profile repair operation id")
        now = utc_now()
        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                operation = self._conn.execute(
                    "SELECT * FROM profile_repair_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()
                if operation is None:
                    raise ValueError("profile repair operation not found")
                if clean_text(operation["state"], 40) == "rolled_back":
                    previous = json_loads(operation["result"], {})
                    return {
                        **(previous if isinstance(previous, dict) else {}),
                        "ok": True,
                        "code": "profile_repair_rollback_idempotent",
                        "operation_id": operation_id,
                    }
                if clean_text(operation["state"], 40) not in {"applied", "partial"}:
                    raise ValueError("profile repair operation is not rollbackable")
                snapshot = json_loads(operation["snapshot"], {})
                records = snapshot.get("records") if isinstance(snapshot, dict) else []
                records = records if isinstance(records, list) else []
                results: list[dict[str, Any]] = []
                groups: dict[str, list[dict[str, Any]]] = {}
                for index, item in enumerate(records):
                    if not isinstance(item, dict):
                        continue
                    record_kind = clean_text(
                        item.get("record_kind"), 32
                    ).lower() or "memory"
                    record_id = clean_text(
                        item.get("record_id") or item.get("memory_id"), 120
                    )
                    group_id = clean_text(item.get("group_id"), 120)
                    if not group_id:
                        group_id = f"legacy:{record_kind}:{record_id}:{index}"
                    groups.setdefault(group_id, []).append(item)

                restored_portrait_people: set[str] = set()
                for group_id, group in groups.items():
                    prepared: list[dict[str, Any]] = []
                    failures: dict[tuple[str, str], str] = {}
                    for item in group:
                        record_kind = clean_text(
                            item.get("record_kind"), 32
                        ).lower() or "memory"
                        record_id = clean_text(
                            item.get("record_id") or item.get("memory_id"), 120
                        )
                        failure_key = (record_kind, record_id)
                        before = (
                            item.get("before")
                            if isinstance(item.get("before"), dict)
                            else {}
                        )
                        if record_kind == "portrait_fact":
                            row = self._conn.execute(
                                "SELECT * FROM portrait_facts WHERE id=?",
                                (record_id,),
                            ).fetchone()
                            if row is None:
                                failures[failure_key] = "missing"
                                continue
                            queue_rows = self._conn.execute(
                                """
                                SELECT * FROM portrait_learning_queue
                                WHERE fact_id=? ORDER BY queue_id
                                """,
                                (record_id,),
                            ).fetchall()
                            if (
                                self.profile_portrait_fact_fingerprint(row)
                                != clean_text(
                                    item.get("after_fingerprint"), 80
                                )
                                or self.profile_portrait_queue_fingerprint(
                                    queue_rows
                                )
                                != clean_text(
                                    item.get("after_queue_fingerprint"), 80
                                )
                            ):
                                failures[failure_key] = "skip-stale"
                                continue
                            queue_snapshot = item.get("learning_queue")
                            if (
                                clean_text(before.get("id"), 120) != record_id
                                or not isinstance(queue_snapshot, list)
                                or any(
                                    not isinstance(queue_item, dict)
                                    or clean_text(
                                        queue_item.get("fact_id"), 120
                                    )
                                    != record_id
                                    for queue_item in queue_snapshot
                                )
                            ):
                                failures[failure_key] = "invalid-snapshot"
                                continue
                            prepared.append(
                                {
                                    "item": item,
                                    "record_kind": record_kind,
                                    "record_id": record_id,
                                    "restored": before,
                                }
                            )
                            continue
                        if record_kind != "memory":
                            failures[failure_key] = "invalid-snapshot"
                            continue
                        row = self._conn.execute(
                            "SELECT * FROM memories WHERE id=?", (record_id,)
                        ).fetchone()
                        if row is None:
                            failures[failure_key] = "missing"
                            continue
                        current = MemoryRecord.from_row(row)
                        if self.profile_memory_fingerprint(current) != clean_text(
                            item.get("after_fingerprint"), 80
                        ):
                            failures[failure_key] = "skip-stale"
                            continue
                        try:
                            restored = self._memory_from_db_snapshot(before)
                        except (KeyError, TypeError, ValueError):
                            failures[failure_key] = "invalid-snapshot"
                            continue
                        prepared.append(
                            {
                                "item": item,
                                "record_kind": record_kind,
                                "record_id": record_id,
                                "restored": restored,
                            }
                        )

                    if failures:
                        for item in group:
                            record_kind = clean_text(
                                item.get("record_kind"), 32
                            ).lower() or "memory"
                            record_id = clean_text(
                                item.get("record_id")
                                or item.get("memory_id"),
                                120,
                            )
                            result_item = {
                                "record_kind": record_kind,
                                "record_id": record_id,
                                "group_id": group_id,
                                "status": failures.get(
                                    (record_kind, record_id),
                                    "skip-group-stale",
                                ),
                            }
                            if record_kind == "memory":
                                result_item["memory_id"] = record_id
                            results.append(result_item)
                        continue

                    for prepared_item in prepared:
                        item = prepared_item["item"]
                        record_kind = prepared_item["record_kind"]
                        record_id = prepared_item["record_id"]
                        result_item = {
                            "record_kind": record_kind,
                            "record_id": record_id,
                            "group_id": group_id,
                        }
                        if record_kind == "memory":
                            result_item["memory_id"] = record_id
                        if bool(item.get("guard_only")):
                            result_item["status"] = "guard-verified"
                            results.append(result_item)
                            continue
                        if record_kind == "portrait_fact":
                            restored_fact = prepared_item["restored"]
                            if not self._write_portrait_fact_snapshot_sync(
                                restored_fact
                            ) or not self._restore_portrait_queue_snapshot_sync(
                                record_id, item.get("learning_queue", [])
                            ):
                                raise ValueError(
                                    "invalid portrait repair snapshot"
                                )
                            person_id = clean_text(
                                restored_fact.get("person_id"), 80
                            )
                            if person_id:
                                restored_portrait_people.add(person_id)
                            result_item["status"] = "rolled-back"
                            results.append(result_item)
                            continue

                        restored = prepared_item["restored"]
                        self._write_memory_record_sync(restored)
                        self._conn.execute(
                            "DELETE FROM review_queue WHERE memory_id=?",
                            (record_id,),
                        )
                        for review in item.get("review_queue", []):
                            if not isinstance(review, dict):
                                continue
                            self._conn.execute(
                                """
                                INSERT INTO review_queue(id, memory_id, reason, status, created_at, updated_at)
                                VALUES(?,?,?,?,?,?)
                                """,
                                (
                                    clean_text(review.get("id"), 120),
                                    record_id,
                                    clean_text(review.get("reason"), 500),
                                    clean_text(review.get("status"), 40),
                                    clean_text(review.get("created_at"), 80),
                                    clean_text(review.get("updated_at"), 80),
                                ),
                            )
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?",
                            (record_id,),
                        )
                        for embedding in item.get("embeddings", []):
                            if not isinstance(embedding, dict):
                                continue
                            self._conn.execute(
                                """
                                INSERT INTO memory_embeddings(
                                    memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                                ) VALUES(?,?,?,?,?,?,?)
                                """,
                                (
                                    record_id,
                                    clean_text(embedding.get("provider_id"), 160),
                                    clean_text(embedding.get("text_hash"), 80),
                                    max(0, int(embedding.get("dimension") or 0)),
                                    clean_text(embedding.get("vector"), 100000),
                                    clean_text(embedding.get("created_at"), 80),
                                    clean_text(embedding.get("updated_at"), 80),
                                ),
                            )
                        result_item["status"] = "rolled-back"
                        results.append(result_item)

                for person_id in sorted(restored_portrait_people):
                    self._bump_portrait_revision_sync(person_id)

                rolled_back = sum(
                    1 for item in results if item.get("status") == "rolled-back"
                )
                stale = sum(
                    1
                    for item in results
                    if item.get("status")
                    in {
                        "skip-stale",
                        "skip-group-stale",
                        "missing",
                        "invalid-snapshot",
                    }
                )
                guards = sum(
                    1 for item in results if item.get("status") == "guard-verified"
                )
                previous_result = json_loads(operation["result"], {})
                result = (
                    dict(previous_result) if isinstance(previous_result, dict) else {}
                )
                result.update(
                    {
                        "ok": True,
                        "code": "profile_repair_rolled_back",
                        "operation_id": operation_id,
                        "rollback_backup_path": clean_text(rollback_backup_path, 2000),
                        "rollback_results": results,
                        "rolled_back": rolled_back,
                        "rollback_stale": stale,
                    }
                )
                state = (
                    "rolled_back"
                    if rolled_back + guards == len(results) and stale == 0
                    else "partial"
                )
                self._conn.execute(
                    "UPDATE profile_repair_operations SET state=?, result=?, updated_at=? WHERE operation_id=?",
                    (state, json_dumps(result), now, operation_id),
                )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        return result

    @staticmethod
    def _memory_atom_record_for_row(
        row: sqlite3.Row,
        *,
        reset_semantic_keys: bool = False,
        **changes: Any,
    ) -> MemoryRecord:
        payload = dict(row)
        payload.update(changes)
        if reset_semantic_keys:
            payload["canonical_key"] = ""
            payload["content_fingerprint"] = ""
        return MemoryRecord.from_row(payload)

    async def insert_memory(self, record: MemoryRecord, review_reason: str = "") -> str:
        return await self._run_recoverable_database_operation(
            self._insert_memory_sync,
            record,
            review_reason,
        )

    async def upsert_bot_personal_archive(self, record: MemoryRecord) -> dict[str, Any]:
        """Commit the archive version check and row update in one transaction."""
        return await self._run_recoverable_database_operation(self._upsert_bot_personal_archive_sync, record)

    def _upsert_bot_personal_archive_sync(self, record: MemoryRecord) -> dict[str, Any]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        version = metadata.get("version")
        fingerprint = metadata.get("payload_fingerprint")
        if metadata.get("bot_personal") is not True or type(version) is not int or version < 1 or not fingerprint:
            raise ValueError("invalid_bot_personal_archive_record")
        receipt = {"ok": False, "record_id": record.id, "version": version,
                   "deduplicated": False, "error_code": None, "state": "sent"}
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT metadata FROM memories WHERE id=?", (record.id,)).fetchone()
            if row is not None:
                previous = json_loads(row["metadata"], {})
                old_version = int(previous.get("version") or 0)
                if old_version > version:
                    return {**receipt, "version": old_version, "state": "stale_version", "error_code": "stale_version"}
                if old_version == version:
                    if previous.get("payload_fingerprint") == fingerprint:
                        return {**receipt, "ok": True, "state": "deduplicated", "deduplicated": True}
                    return {**receipt, "state": "version_conflict", "error_code": "version_conflict"}
            stored_id = self._insert_memory_sync(record, _commit=False)
            if stored_id != record.id:
                raise RuntimeError("archive_identity_conflict")
        return {**receipt, "ok": True}

    def _insert_memory_sync(
        self,
        record: MemoryRecord,
        review_reason: str = "",
        _commit: bool = True,
    ) -> str:
        # _commit=False 用于批量写链：由外层事务统一提交，避免逐次 fsync。
        record.ensure_defaults()
        # 写进来的那一刻就分好轻重：刻骨的留住原文，日常的照常衰减。
        apply_tier_to_record(record)
        data = record.to_db()
        columns = ", ".join(data.keys())
        placeholders = ", ".join(f":{key}" for key in data.keys())
        updates = ", ".join(f"{key}=excluded.{key}" for key in data.keys() if key != "id")
        with self._lock:
            duplicate = None
            if record.content_fingerprint:
                duplicate = self._conn.execute(
                    """
                    SELECT id, importance, confidence, merged_count, evidence, metadata,
                           subject_person_id, identity_assurance
                    FROM memories
                    WHERE content_fingerprint=? AND id<>? AND lifecycle!='archived'
                      AND subject_person_id IN ('', ?)
                    ORDER BY merged_count DESC, updated_at DESC
                    LIMIT 1
                    """,
                    (record.content_fingerprint, record.id, record.subject_person_id),
                ).fetchone()
            if duplicate is None and record.subject and record.memory_type:
                duplicate = self._person_duplicate_sync(record)
            if duplicate:
                duplicate_person_id, duplicate_assurance = normalize_explicit_person_binding(
                    duplicate["subject_person_id"],
                    duplicate["identity_assurance"],
                )
                merged_person_id = duplicate_person_id or record.subject_person_id
                merged_assurance = duplicate_assurance or record.identity_assurance
                merged_metadata = json_loads(duplicate["metadata"], {})
                incoming_metadata = record.metadata if isinstance(record.metadata, dict) else {}
                merged_metadata.setdefault("merged_from", [])
                merged_from = merged_metadata.get("merged_from")
                if isinstance(merged_from, list) and record.id not in merged_from:
                    merged_from.append(record.id)
                merged_metadata["last_merge_source"] = record.source_plugin
                for key, value in incoming_metadata.items():
                    if key in {
                        "persona_importance",
                        "relationship_weight",
                        "emotional_weight",
                        "promise_weight",
                        "open_loop_weight",
                        "creative_weight",
                        "preference_weight",
                        "self_continuity_weight",
                        "freshness_weight",
                        "scar_weight",
                        "emotional_debt_weight",
                    }:
                        try:
                            merged_metadata[key] = max(float(merged_metadata.get(key) or 0.0), float(value or 0.0))
                        except Exception:
                            merged_metadata.setdefault(key, value)
                    elif key in {
                        "memory_reason",
                        "relationship_phase",
                        "decay_mode",
                        "last_emotional_touch_at",
                        "importance_evaluator",
                        "importance_source",
                    }:
                        if value:
                            merged_metadata[key] = value
                    elif key == "mention_policy":
                        incoming_policy = clean_text(value, 60)
                        existing_policy = clean_text(merged_metadata.get(key), 60)
                        policy_rank = {
                            "direct": 0,
                            "soft_echo": 1,
                            "tone_only": 2,
                            "avoid_unless_asked": 3,
                        }
                        if incoming_policy and policy_rank.get(incoming_policy, 1) > policy_rank.get(existing_policy, -1):
                            merged_metadata[key] = incoming_policy
                    elif key == "mentionability_score":
                        try:
                            incoming_score = float(value or 0.5)
                            existing_score = float(merged_metadata.get(key, 0.5) or 0.5)
                            merged_metadata[key] = round(min(incoming_score, existing_score), 3)
                        except Exception:
                            merged_metadata.setdefault(key, value)
                    elif key == "mention_policy_source":
                        merged_metadata.setdefault(key, value)
                    elif key == "persona_dimensions" and isinstance(value, list):
                        old_dimensions = merged_metadata.get("persona_dimensions")
                        if not isinstance(old_dimensions, list):
                            old_dimensions = []
                        merged_metadata[key] = list(dict.fromkeys([*old_dimensions, *value]))
                merged_metadata["last_merged_at"] = utc_now()
                if record.session_id:
                    merged_sessions = merged_metadata.get("merged_sessions")
                    if not isinstance(merged_sessions, list):
                        merged_sessions = []
                    session_key = clean_text(record.session_id, 120)
                    if session_key and session_key not in merged_sessions:
                        merged_sessions.append(session_key)
                    merged_metadata["merged_sessions"] = merged_sessions[-8:]
                evidence = duplicate["evidence"] or record.evidence
                if record.evidence and record.evidence not in evidence:
                    evidence = clean_text(f"{evidence}\n---\n{record.evidence}", 4000)
                self._conn.execute(
                    """
                    UPDATE memories
                    SET subject_person_id=?, identity_assurance=?,
                        importance=max(importance, ?),
                        confidence=max(confidence, ?),
                        evidence=?,
                        metadata=?,
                        merged_count=COALESCE(merged_count, 1) + 1,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        merged_person_id,
                        merged_assurance,
                        record.importance,
                        record.confidence,
                        evidence,
                        json_dumps(merged_metadata),
                        utc_now(),
                        duplicate["id"],
                    ),
                )
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (duplicate["id"],)).fetchone()
                self._upsert_memory_fts_row(row)
                if _commit:
                    self._conn.commit()
                return str(duplicate["id"])
            self._conn.execute(
                f"INSERT INTO memories ({columns}) VALUES ({placeholders}) "
                f"ON CONFLICT(id) DO UPDATE SET {updates}",
                data,
            )
            if record.review_status == "pending" or review_reason:
                self._upsert_review_sync(record.id, review_reason or "待人工确认")
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (record.id,)).fetchone()
            self._upsert_memory_fts_row(row)
            if _commit:
                self._conn.commit()
        return record.id

    def _person_duplicate_sync(self, record: MemoryRecord) -> Any:
        """跨会话去重（P0-4）。

        旧的 content_fingerprint 把 session_id / group_id 也算进摘要，同一个人的同一句话
        换一个会话就是新指纹，于是 merged_count 永远停在 1（真实库 7696/7724 从没合并过）。
        这里补一条「按人 + 按内容」的去重：同一个人、同一类记忆、同一句话，就算重复，
        并入最早那条并把合并次数记进 metadata，换会话也认。
        """
        subject = getattr(record, "subject", None)
        subject_id = clean_text(getattr(subject, "id", ""), 120)
        content = clean_text(record.content, 8000)
        if not subject_id or not content or len(content) < 8:
            return None
        # 带幂等键的记录是「别人点名要写进去的第 N 件事」，键不同就代表本来就该是两行
        # （bot 自我记忆 / 外部插件写入都靠这个键区分），不能被内容相同合并掉。
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        if clean_text(metadata.get("idempotency_key"), 200):
            return None
        # 规则抽取的档案记忆（用户档案/偏好/习惯）一条一个证据来源：同样一句「喜欢宝宝」
        # 从两个会话抽出来是两条独立证据，合并会丢掉来源，也会把档案修复计划打残。
        if record.memory_type in self.PROFILE_MEMORY_TYPES:
            return None
        if clean_text(metadata.get("extractor"), 40) or clean_text(
            metadata.get("source_memory_id"), 120
        ):
            return None
        subject_kind = clean_text(getattr(subject, "kind", ""), 40) or "user"
        return self._conn.execute(
            """
            SELECT id, importance, confidence, merged_count, evidence, metadata,
                   subject_person_id, identity_assurance
            FROM memories
            WHERE subject_kind=?
              AND subject_id=?
              AND memory_type=?
              AND COALESCE(owner_bot_id, '')=?
              AND lifecycle!='archived'
              AND COALESCE(validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
              AND content=?
              AND id<>?
              AND subject_person_id IN ('', ?)
              AND COALESCE(
                  CASE WHEN json_valid(metadata)
                       THEN json_extract(metadata, '$.idempotency_key')
                       ELSE '' END, ''
              ) = ''
            ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
            LIMIT 1
            """,
            (
                subject_kind,
                subject_id,
                record.memory_type,
                clean_text(record.owner_bot_id, 120),
                content,
                record.id,
                record.subject_person_id,
            ),
        ).fetchone()

    def _upsert_review_sync(self, memory_id: str, reason: str) -> None:
        now = utc_now()
        self._conn.execute(
            """
            INSERT INTO review_queue(id, memory_id, reason, status, created_at, updated_at)
            VALUES(:id, :memory_id, :reason, 'pending', :created_at, :updated_at)
            ON CONFLICT(memory_id, reason) DO UPDATE SET updated_at=excluded.updated_at
            """,
            {
                "id": new_id("review"),
                "memory_id": memory_id,
                "reason": clean_text(reason, 500),
                "created_at": now,
                "updated_at": now,
            },
        )

    async def upsert_identity(
        self,
        *,
        platform: str,
        entity: EntityRef,
        aliases: list[str] | None = None,
        profile: dict[str, Any] | None = None,
        confidence: float = 0.6,
    ) -> str:
        return await asyncio.to_thread(
            self._upsert_identity_sync,
            platform,
            entity,
            aliases or [],
            profile or {},
            confidence,
        )

    async def upsert_identities(
        self, identities: list[dict[str, Any]]
    ) -> list[str]:
        """批量写入多条身份记录，合并为单事务提交（减少独立 commit）。"""
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._upsert_identities_sync,
            identities,
        )

    def _upsert_identity_row_locked(
        self,
        platform: str,
        entity: EntityRef,
        aliases: list[str],
        profile: dict[str, Any],
        confidence: float,
    ) -> str:
        """写入单行身份记录；调用方须已持有 ``self._lock`` 且处于事务中。"""
        now = utc_now()
        entity_id = clean_text(entity.id, 120)
        if not entity_id:
            entity_id = "unknown"
        row_id = f"{platform or 'unknown'}:{entity.kind}:{entity_id}"
        cleaner = (
            clean_group_display_name
            if entity.kind == "group"
            else sanitize_display_name
        )
        sanitized_name = cleaner(entity.name)
        aliases = [
            cleaned
            for alias in aliases
            if (cleaned := cleaner(alias))
        ]
        if sanitized_name and sanitized_name not in aliases:
            aliases.append(sanitized_name)
        old = self._conn.execute(
            "SELECT display_name, aliases, profile, created_at FROM identities WHERE id=?",
            (row_id,),
        ).fetchone()
        created_at = now
        if old:
            created_at = old["created_at"] or now
            old_display_name = cleaner(old["display_name"])
            if not sanitized_name and old_display_name:
                sanitized_name = old_display_name
            old_aliases = [
                cleaned
                for alias in json_loads(old["aliases"], [])
                if (cleaned := cleaner(alias))
            ]
            merged_aliases = list(dict.fromkeys(old_aliases + aliases))
            merged_profile = json_loads(old["profile"], {})
            merged_profile.update(profile)
        else:
            merged_aliases = list(dict.fromkeys(aliases))
            merged_profile = profile
        self._conn.execute(
            """
            INSERT INTO identities(
                id, platform, entity_kind, entity_id, display_name, role, aliases,
                profile, confidence, created_at, updated_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(platform, entity_kind, entity_id) DO UPDATE SET
                display_name=CASE
                    WHEN excluded.display_name!='' THEN excluded.display_name
                    ELSE identities.display_name
                END,
                role=excluded.role,
                aliases=excluded.aliases,
                profile=excluded.profile,
                confidence=max(identities.confidence, excluded.confidence),
                updated_at=excluded.updated_at
            """,
            (
                row_id,
                platform,
                entity.kind,
                entity_id,
                sanitized_name,
                clean_text(entity.role, 80),
                json_dumps(merged_aliases),
                json_dumps(merged_profile),
                confidence,
                created_at,
                now,
            ),
        )
        return row_id

    def _upsert_identity_sync(
        self,
        platform: str,
        entity: EntityRef,
        aliases: list[str],
        profile: dict[str, Any],
        confidence: float,
    ) -> str:
        with self._lock:
            row_id = self._upsert_identity_row_locked(
                platform, entity, aliases, profile, confidence
            )
            self._conn.commit()
        return row_id

    def _upsert_identities_sync(
        self, identities: list[dict[str, Any]]
    ) -> list[str]:
        """批量身份写入：单事务（BEGIN IMMEDIATE + 一次 commit）。"""
        if not identities:
            return []
        with self._lock:
            with self._transaction_sync():
                return [
                    self._upsert_identity_row_locked(
                        platform=identity.get("platform") or "",
                        entity=identity.get("entity") or EntityRef(kind="user", id="unknown"),
                        aliases=identity.get("aliases") or [],
                        profile=identity.get("profile") or {},
                        confidence=float(identity.get("confidence") or 0.0),
                    )
                    for identity in identities
                ]

    async def list_identities(self, limit: int = 1000, *, offset: int = 0) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_identities_sync, limit, offset)

    def _list_identities_sync(self, limit: int, offset: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM identities ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["aliases"] = json_loads(item.get("aliases"), [])
            item["profile"] = json_loads(item.get("profile"), {})
            result.append(item)
        return result

    async def upsert_relationship(
        self,
        *,
        subject: EntityRef,
        object: EntityRef,
        relation_type: str,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        visibility: str = "internal",
        evidence: str = "",
        confidence: float = 0.6,
        review_status: str = "auto",
        source_memory_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await self._run_tracked_operation(
            self._upsert_relationship_sync,
            subject,
            object,
            relation_type,
            scope,
            session_id,
            group_id,
            visibility,
            evidence,
            confidence,
            review_status,
            source_memory_id,
            metadata or {},
            closed_result="",
        )

    def _upsert_relationship_sync(
        self,
        subject: EntityRef,
        object: EntityRef,
        relation_type: str,
        scope: str,
        session_id: str,
        group_id: str,
        visibility: str,
        evidence: str,
        confidence: float,
        review_status: str,
        source_memory_id: str,
        metadata: dict[str, Any],
        _commit: bool = True,
    ) -> str:
        now = utc_now()
        row_id = new_id("rel")
        evidence = redact_sensitive_text(evidence)
        metadata = redact_sensitive_value(metadata)
        with self._lock:
            old = self._conn.execute(
                """
                SELECT id, metadata, created_at FROM relationship_edges
                WHERE subject_kind=? AND subject_id=? AND object_kind=? AND object_id=?
                  AND relation_type=? AND scope=? AND session_id=?
                """,
                (
                    subject.kind,
                    subject.id,
                    object.kind,
                    object.id,
                    clean_text(relation_type, 80),
                    clean_text(scope, 40),
                    clean_text(session_id, 200),
                ),
            ).fetchone()
            if old:
                row_id = old["id"]
                merged_metadata = json_loads(old["metadata"], {})
                merged_metadata.update(metadata)
            else:
                merged_metadata = metadata
            self._conn.execute(
                """
                INSERT INTO relationship_edges(
                    id, subject_kind, subject_id, subject_name, object_kind, object_id,
                    object_name, relation_type, scope, session_id, group_id, visibility,
                    evidence, confidence, review_status, source_memory_id, metadata,
                    created_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(subject_kind, subject_id, object_kind, object_id, relation_type, scope, session_id)
                DO UPDATE SET
                    subject_name=excluded.subject_name,
                    object_name=excluded.object_name,
                    visibility=excluded.visibility,
                    evidence=excluded.evidence,
                    confidence=max(relationship_edges.confidence, excluded.confidence),
                    review_status=excluded.review_status,
                    source_memory_id=excluded.source_memory_id,
                    metadata=excluded.metadata,
                    updated_at=excluded.updated_at
                """,
                (
                    row_id,
                    clean_text(subject.kind, 40),
                    clean_text(subject.id, 120),
                    clean_text(subject.name, 80),
                    clean_text(object.kind, 40),
                    clean_text(object.id, 120),
                    clean_text(object.name, 80),
                    clean_text(relation_type, 80),
                    clean_text(scope, 40),
                    clean_text(session_id, 200),
                    clean_text(group_id, 120),
                    clean_text(visibility, 40),
                    clean_text(evidence, 1000),
                    max(0.0, min(1.0, float(confidence or 0.0))),
                    clean_text(review_status, 40),
                    clean_text(source_memory_id, 120),
                    json_dumps(merged_metadata),
                    now,
                    now,
                ),
            )
            if _commit:
                self._conn.commit()
        return row_id

    async def capture_write_batch(
        self, ops: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """批量执行采集写链，合并为单事务一次 commit。

        ops 为有序写操作描述列表，元素形如：
          - {"kind": "relationship", "source_memory_id": str,
             "params": {详见 _upsert_relationship_sync 关键字参数}}
          - {"kind": "profile", "record": MemoryRecord}
          - {"kind": "memory", "record": MemoryRecord}
        可附加字段：
          - "requires_ok": list[int] 仅当这些索引对应的 op 均成功才执行
          - "source_memory_id_from": int 从该索引 op 的结果中取 memory_id
        profile 项内部已含 SAVEPOINT（_transaction_sync），在外层事务中自动降级嵌套；
        memory 项通过 _commit=False 复用内部无 commit 变体。
        返回与 ops 等长的结果列表；单项失败被 SAVEPOINT 隔离，不拖累整批。
        """
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._capture_write_batch_sync,
            ops,
        )

    def _capture_write_batch_sync(
        self, ops: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not ops:
            return results
        with self._lock:
            with self._transaction_sync():
                for index, op in enumerate(ops):
                    kind = "unknown"
                    try:
                        if not isinstance(op, dict):
                            raise TypeError("batch operation must be a mapping")
                        kind = clean_text(op.get("kind"), 40) or "unknown"
                        required_indexes = op.get("requires_ok") or []
                        if any(
                            not isinstance(i, int)
                            or i < 0
                            or i >= len(results)
                            or not results[i].get("ok")
                            for i in required_indexes
                        ):
                            results.append(
                                {"ok": False, "code": "skip_required_op_failed"}
                            )
                            continue
                        with self._transaction_sync():  # 单项 SAVEPOINT 隔离失败
                            if kind == "relationship":
                                params = dict(op["params"])
                                if op.get("source_memory_id_from") is not None:
                                    src_index = op["source_memory_id_from"]
                                    src = (
                                        results[src_index].get("memory_id") or ""
                                        if src_index < len(results)
                                        else ""
                                    )
                                    params["source_memory_id"] = src
                                elif op.get("source_memory_id"):
                                    params["source_memory_id"] = op["source_memory_id"]
                                elif "source_memory_id" not in params:
                                    params["source_memory_id"] = ""
                                row_id = self._upsert_relationship_sync(
                                    _commit=False, **params
                                )
                                results.append({"ok": True, "row_id": row_id})
                            elif kind == "profile":
                                results.append(
                                    self._upsert_profile_candidate_sync(op["record"])
                                )
                            elif kind == "memory":
                                memory_id = self._insert_memory_sync(
                                    op["record"],
                                    op.get("review_reason") or "",
                                    _commit=False,
                                )
                                results.append({"ok": True, "memory_id": memory_id})
                            else:
                                results.append(
                                    {"ok": False, "code": f"unknown_batch_op:{kind}"}
                                )
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 批量写入单项失败 index=%s kind=%s error=%s",
                            index,
                            kind,
                            exc,
                            exc_info=True,
                        )
                        results.append(
                            {
                                "ok": False,
                                "code": "batch_op_error",
                                "error": clean_text(str(exc), 300),
                            }
                        )
        return results

    async def list_relationships(
        self,
        limit: int = 20,
        entity_id: str = "",
        memory_types: list[str] | tuple[str, ...] | None = None,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        *,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._list_relationships_sync,
            limit,
            entity_id,
            memory_types,
            scope,
            session_id,
            group_id,
            offset,
        )

    def _list_relationships_sync(
        self,
        limit: int,
        entity_id: str,
        memory_types: list[str] | tuple[str, ...] | None,
        scope: str,
        session_id: str,
        group_id: str,
        offset: int,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if entity_id:
            where += " AND (subject_id=? OR object_id=?)"
            params.extend([entity_id, entity_id])
        if scope:
            where += " AND scope=?"
            params.append(scope)
        if session_id:
            where += " AND session_id=?"
            params.append(session_id)
        if group_id:
            where += " AND group_id=?"
            params.append(group_id)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM relationship_edges
                WHERE {where}
                ORDER BY updated_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [max(1, int(limit)), max(0, int(offset))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def identity_profile(
        self, *, platform: str, entity: EntityRef
    ) -> dict[str, Any]:
        """读这个人已有的身份档案（profile 字典）；没录过就返回空字典。

        只读，不建行：这里被每轮请求调用，读不到不该顺手写一条空档案。
        """
        return await asyncio.to_thread(self._identity_profile_sync, platform, entity)

    def _identity_profile_sync(self, platform: str, entity: EntityRef) -> dict[str, Any]:
        entity_id = clean_text(getattr(entity, "id", ""), 120) or "unknown"
        kind = clean_text(getattr(entity, "kind", "user"), 40) or "user"
        platform = clean_text(platform, 40)
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT profile FROM identities "
                "WHERE platform=? AND entity_kind=? AND entity_id=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (platform, kind, entity_id),
            ).fetchone()
        if not row:
            return {}
        profile = json_loads(row["profile"], {})
        return dict(profile) if isinstance(profile, dict) else {}

    @staticmethod
    def _bot_scope_clause(column: str, value: str) -> tuple[str, list[Any]]:
        """S13：bot 归属的统一口径 —— 有 bot_id 的行只归该 bot，'' 是旧数据。

        2.5.0 之前写下的行没有 bot_id（落成空串），那时也还没有多 bot 概念。
        把这些历史行当「公共可读」而不是「谁都读不到」，老库升级后才不会平白丢记忆；
        隔离本身不变：别的 bot 的行（bot_id 非空且不等于自己）一律读不到。

        返回 (SQL 片段, 参数)；value 为空时返回 ("", [])，调用方原样拼接即可。
        新增需要按 bot 过滤的查询一律走这里，不要再手写 OR bot_id='' 的字符串。
        """
        column_name = clean_text(column, 40)
        bot = clean_text(value, 120)
        # 列名只接受合法标识符：这里所有调用点传的都是字面量，但 helper 将来被
        # 别处复用时也不该变成拼 SQL 的口子。
        if not column_name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", column_name):
            return "", []
        if not bot:
            return "", []
        return f" AND ({column_name}=? OR {column_name}='')", [bot]

    async def person_snapshot(
        self,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        limit: int = 12,
        scope: str = "",
        group_id: str = "",
        hide_pending: bool = True,
        include_raw_events: bool = False,
        allow_group_public_in_private: bool = False,
    ) -> dict[str, Any]:
        """一个人在她这里留下了什么：身份卡 + 关于这个人的记忆（刻骨的排前面）。"""
        return await asyncio.to_thread(
            self._person_snapshot_sync,
            user_id,
            platform,
            bot_id,
            limit,
            scope,
            group_id,
            hide_pending,
            include_raw_events,
            allow_group_public_in_private,
        )

    @staticmethod
    def _person_snapshot_visibility_sql(
        scope: str,
        group_id: str,
        allow_group_public_in_private: bool = False,
        person_id: str = "",
    ) -> tuple[str, list[Any]]:
        # The rule lives in core/visibility.py now (visibility_prefilter_sql),
        # so the person card and VisibilityPolicy.is_visible cannot disagree.
        # L14 was exactly that disagreement: the private card ignored
        # allow_group_public_in_private and leaked other groups public rows.
        from .visibility import visibility_prefilter_sql

        return visibility_prefilter_sql(
            scope,
            group_id,
            allow_group_public_in_private=allow_group_public_in_private,
            person_id=person_id,
        )

    def _person_snapshot_sync(
        self,
        user_id: str,
        platform: str,
        bot_id: str,
        limit: int,
        scope: str = "",
        group_id: str = "",
        hide_pending: bool = True,
        include_raw_events: bool = False,
        allow_group_public_in_private: bool = False,
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        empty = {"identity": None, "memories": [], "total": 0, "imprint_count": 0}
        if not user_id:
            return empty
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        with self._lock:
            identity_sql = (
                "SELECT * FROM identities WHERE entity_kind='user' AND entity_id=?"
            )
            identity_params: list[Any] = [user_id]
            if platform:
                identity_sql += " AND platform=?"
                identity_params.append(platform)
            identity_sql += " ORDER BY confidence DESC, updated_at DESC LIMIT 1"
            identity_row = self._conn.execute(identity_sql, identity_params).fetchone()

            visibility_sql, visibility_params = self._person_snapshot_visibility_sql(
                scope, group_id, allow_group_public_in_private, user_id
            )
            # 和 VisibilityPolicy 同口径：归档的永远不进来；待复核的看 hide_pending_review；
            # 原始流水看 include_raw_events。否则「每轮无条件注入」的人卡会绕过这两个开关。
            where = (
                "subject_id=? AND lifecycle!='archived' "
                "AND COALESCE(validity_status, 'active') NOT IN "
                "('archived', 'deleted', 'superseded', 'quarantined') "
                f"AND ({visibility_sql})"
            )
            if hide_pending:
                where += " AND COALESCE(review_status, '') != 'pending'"
            if not include_raw_events:
                where += " AND COALESCE(lifecycle, '') != 'raw_event'"
            params: list[Any] = [user_id, *visibility_params]
            bot_clause, bot_params = self._bot_scope_clause("owner_bot_id", bot_id)
            if bot_clause:
                # 两个 bot 是两个人：谁的记忆归谁，绝不串；'' 是旧数据按公共可读。
                where += bot_clause
                params.extend(bot_params)
            rows = self._conn.execute(
                f"""
                SELECT id, content, memory_type, importance, durability, metadata, tags,
                       scope, occurred_at, created_at, subject_kind, subject_id
                FROM memories
                WHERE {where}
                ORDER BY CASE COALESCE(durability, 'normal')
                            WHEN 'pinned' THEN 3
                            WHEN 'durable' THEN 2
                            ELSE 1
                         END DESC,
                         importance DESC,
                         COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                LIMIT ?
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS total FROM memories WHERE {where}", params
            ).fetchone()
        memories = [dict(row) for row in rows]
        imprint_count = sum(
            1
            for row in memories
            if tier_of(row) == "imprint"
            or str(row.get("durability") or "") == "pinned"
        )
        return {
            "identity": dict(identity_row) if identity_row else None,
            "memories": memories,
            "total": int(total_row["total"] or 0) if total_row else 0,
            "imprint_count": imprint_count,
        }

    PERSON_WEIGHT_CACHE_SECONDS = 6 * 3600

    async def person_weight(
        self,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        max_age_seconds: int | None = None,
    ) -> dict[str, Any]:
        """这个人现在在她心里有多重（缓存过旧就重算）。"""
        return await asyncio.to_thread(
            self._person_weight_sync, user_id, platform, bot_id, max_age_seconds
        )

    def _person_weight_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        max_age_seconds: int | None = None,
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return self._empty_person_weight("")
        max_age = (
            self.PERSON_WEIGHT_CACHE_SECONDS
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM person_weights WHERE bot_id=? AND platform=? AND user_id=?",
                (bot_id, platform, user_id),
            ).fetchone()
        if row is not None:
            current = dict(row)
            if self._person_weight_is_fresh(current, max_age):
                return self._person_weight_to_dict(current)
        return self._refresh_person_weight_sync(user_id, platform, bot_id)

    async def person_weight_map(
        self, *, user_ids: list[str], platform: str = "", bot_id: str = ""
    ) -> dict[str, float]:
        """批量取分量（召回打分用；只读已有行，缺的按 0 算，不触发重算）。"""
        return await asyncio.to_thread(
            self._person_weight_map_sync, list(user_ids or []), platform, bot_id
        )

    def _person_weight_map_sync(
        self, user_ids: list[str], platform: str = "", bot_id: str = ""
    ) -> dict[str, float]:
        ids = [
            key
            for key in dict.fromkeys(
                clean_text(value, 120) for value in user_ids if clean_text(value, 120)
            )
        ][:400]
        if not ids:
            return {}
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        placeholders = ",".join("?" for _ in ids)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT user_id, bot_id, platform, weight
                FROM person_weights
                WHERE user_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
        result: dict[str, float] = {}
        for row in rows:
            if platform and clean_text(row["platform"], 40) not in {"", platform}:
                continue
            user_id = str(row["user_id"])
            row_bot = clean_text(row["bot_id"], 120)
            if row_bot not in {"", bot_id}:
                continue
            weight = float(row["weight"] or 0.0)
            # 同一个人的行可能分属不同 bot：优先当前 bot 的那一行。
            if user_id in result and row_bot != bot_id:
                continue
            result[user_id] = weight
        return result

    @staticmethod
    def _empty_person_weight(user_id: str) -> dict[str, Any]:
        return {
            "user_id": user_id,
            "weight": 0,
            "base": 0.0,
            "correction": 0,
            "band": "stranger",
            "band_label": BAND_LABELS["stranger"],
            "source": "auto",
            "confidence": 1.0,
            "components": {},
            "updated_at": "",
        }

    @staticmethod
    def _person_weight_is_fresh(row: dict[str, Any], max_age_seconds: int) -> bool:
        text = clean_text(row.get("updated_at"), 80)
        if not text:
            return False
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return False
        age = (datetime.now(timezone.utc) - moment.astimezone(timezone.utc)).total_seconds()
        return age <= max(0, int(max_age_seconds))

    @staticmethod
    def _person_weight_to_dict(row: dict[str, Any]) -> dict[str, Any]:
        components = json_loads(row.get("components"), {})
        if not isinstance(components, dict):
            components = {}
        band = clean_text(row.get("band"), 40) or band_of(row.get("weight"))
        return {
            "user_id": clean_text(row.get("user_id"), 120),
            "weight": clamp_weight(row.get("weight")),
            "base": round(float(row.get("base") or 0.0), 2),
            "correction": int(row.get("correction") or 0),
            "band": band,
            "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
            "source": clean_text(row.get("source"), 40) or "auto",
            "confidence": float(row.get("confidence") or 1.0),
            "components": components,
            "updated_at": clean_text(row.get("updated_at"), 80),
        }

    def _refresh_person_weight_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any]:
        """照记忆证据重算一遍。只写这一行，不碰记忆本身。"""
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return self._empty_person_weight("")
        stats = self._person_weight_stats_sync(user_id, platform, bot_id)
        computed = compute_person_weight(**stats)
        now = utc_now()
        with self._lock:
            existing = self._conn.execute(
                "SELECT correction, created_at FROM person_weights"
                " WHERE bot_id=? AND platform=? AND user_id=?",
                (bot_id, platform, user_id),
            ).fetchone()
            correction = int(existing["correction"] or 0) if existing else 0
            created_at = clean_text(existing["created_at"], 80) if existing else ""
            weight = self._person_weight_total(
                computed["weight"], correction, stats["memory_count"]
            )
            band = band_of(weight)
            self._conn.execute(
                """
                INSERT INTO person_weights (bot_id, platform, user_id, weight, base, correction,
                                            band, source, confidence, components, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, platform, user_id) DO UPDATE SET
                    weight=excluded.weight,
                    base=excluded.base,
                    correction=excluded.correction,
                    band=excluded.band,
                    source=excluded.source,
                    confidence=excluded.confidence,
                    components=excluded.components,
                    updated_at=excluded.updated_at
                """,
                (
                    bot_id,
                    platform,
                    user_id,
                    weight,
                    float(computed["weight"]),
                    correction,
                    band,
                    "user" if correction else "auto",
                    float(computed.get("confidence", 1.0) or 1.0),
                    json_dumps(computed.get("components", {})),
                    created_at or now,
                    now,
                ),
            )
            self._conn.commit()
        return {
            "user_id": user_id,
            "weight": weight,
            "base": float(computed["weight"]),
            "correction": correction,
            "band": band,
            "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
            "source": "user" if correction else "auto",
            "confidence": float(computed.get("confidence", 1.0) or 1.0),
            "components": computed.get("components", {}),
            "updated_at": now,
        }

    @staticmethod
    def _person_weight_total(base: Any, correction: Any, memory_count: Any) -> int:
        total = clamp_weight(float(base or 0) + float(correction or 0))
        try:
            has_memory = int(memory_count or 0) > 0
        except (TypeError, ValueError):
            has_memory = False
        return max(1, total) if has_memory else total

    def _person_weight_evidence_sync(
        self,
        where: str,
        params: list[Any],
        user_id: str,
    ) -> dict[str, Any]:
        """H2：把「这个人对她要紧吗」换成真实证据，而不是关键词计数。

        证据有两路：
          1) 这个人的记忆本身 —— 越新、越耐久（pinned/durable）、越重要或越带情绪，
             分量越重；取样上限 PERSON_WEIGHT_EVIDENCE_LIMIT 条，按时间倒序。
          2) 真实情绪事件 —— 从 emotion_events 里按 actor_ref/target_ref 的 id 精确匹配
             这个人，窗口 PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS 天。负面事件（hurt/
             boundary/external_negative/scar_touched 或 valence<0）会压低净证据，
             修复类事件（apology/comfort/praise/warm_memory/intimacy/play 等）会补回来。

        返回 score（0-1 净证据强度）与各路原始权重，供 compute_person_weight 用；
        拿不到任何证据时 score=0，行为退化成「只有承诺计数」的老口径。
        """
        positive = 0.0
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT content, importance, confidence, durability, memory_type,
                       occurred_at, created_at, metadata
                FROM memories
                WHERE {where}
                ORDER BY COALESCE(NULLIF(occurred_at, ''),
                                  NULLIF(created_at, ''), updated_at) DESC
                LIMIT ?
                """,
                [*params, PERSON_WEIGHT_EVIDENCE_LIMIT],
            ).fetchall()
            events: list[Any] = []
            if self._table_exists_sync("emotion_events"):
                events = self._conn.execute(
                    """
                    SELECT event_type, origin_kind, intensity, confidence, valence_hint,
                           occurred_at, created_at
                    FROM emotion_events
                    WHERE (json_valid(actor_ref) AND json_extract(actor_ref, '$.id') = ?)
                       OR (json_valid(target_ref) AND json_extract(target_ref, '$.id') = ?)
                    ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                    LIMIT ?
                    """,
                    (user_id, user_id, PERSON_WEIGHT_EVIDENCE_LIMIT),
                ).fetchall()
        for raw_row in rows:
            row = dict(raw_row)
            days = self._days_since(row.get("occurred_at") or row.get("created_at"))
            # 90 天减半，但留 0.05 的底：旧记忆会变淡，不会凭空消失。
            recency = 0.05 if days is None else max(0.05, min(1.0, 0.5 ** (days / 90.0)))
            durability = clean_text(row.get("durability"), 20) or "normal"
            if durability == "pinned":
                durable = 1.0
            elif durability == "durable":
                durable = 0.8
            else:
                durable = 0.45
            metadata = json_loads(row.get("metadata"), {})
            if not isinstance(metadata, dict):
                metadata = {}
            try:
                emotional = float(metadata.get("emotional_weight") or 0.0)
            except (TypeError, ValueError):
                emotional = 0.0
            emotional = max(0.0, min(1.0, emotional))
            try:
                importance = float(row.get("importance") or 0.0)
            except (TypeError, ValueError):
                importance = 0.0
            importance = max(0.0, min(1.0, importance))
            strength = max(importance, emotional * 0.8)
            positive += recency * durable * (0.4 + 0.6 * strength)
        positive_events = 0.0
        negative_events = 0.0
        positive_count = 0
        negative_count = 0
        for raw_event in events:
            event = dict(raw_event)
            days = self._days_since(event.get("occurred_at") or event.get("created_at"))
            if days is not None and days > PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS:
                continue
            recency = 0.05 if days is None else max(0.05, min(1.0, 0.5 ** (days / 120.0)))
            try:
                raw_intensity = abs(float(event.get("intensity") or 0.0))
            except (TypeError, ValueError):
                raw_intensity = 0.0
            # emotion_events.intensity 契约范围是 0..100（部分旧/测试写入为 0..1），统一归一到 0..1。
            norm_intensity = raw_intensity / 100.0 if raw_intensity > 1.0 else raw_intensity
            norm_intensity = max(0.0, min(1.0, norm_intensity))
            try:
                valence = float(event.get("valence_hint") or 0.0)
            except (TypeError, ValueError):
                valence = 0.0
            weight = recency * (0.4 + 0.6 * norm_intensity)
            event_type = clean_text(event.get("event_type"), 48).lower()
            origin_kind = clean_text(event.get("origin_kind"), 48).lower()
            # 被动记忆召回产生的伤痕/负向波动不代表当下冲突，不能反过来压低人物分量。
            if origin_kind == "memory_recall" and (
                event_type == "scar_touched"
                or event_type in PERSON_WEIGHT_NEGATIVE_EVENTS
                or valence <= -0.2
            ):
                continue
            if event_type in PERSON_WEIGHT_NEGATIVE_EVENTS or (
                valence <= -0.2 and event_type != "scar_touched"
            ):
                negative_events += weight
                negative_count += 1
            elif event_type in PERSON_WEIGHT_POSITIVE_EVENTS or valence >= 0.2:
                positive_events += weight
                positive_count += 1
        total_positive = positive + positive_events
        # 饱和归一：证据再多也不会超过 1，避免刷记忆条数就能刷满分量。
        positive_ratio = total_positive / (total_positive + 3.0) if total_positive > 0 else 0.0
        negative_ratio = negative_events / (negative_events + 2.0) if negative_events > 0 else 0.0
        # 负面最多压掉 85%：吵过会轻很多，但不会归零（留下过记忆就不会消失）。
        score = max(0.0, min(1.0, positive_ratio * (1.0 - 0.85 * negative_ratio)))
        return {
            "score": round(score, 4),
            "positive_weight": round(total_positive, 4),
            "negative_weight": round(negative_events, 4),
            "positive_events": positive_count,
            "negative_events": negative_count,
            "sampled_memories": len(rows),
        }

    def _person_weight_stats_sync(
        self,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any]:
        where = (
            "subject_kind='user' AND subject_id=? AND lifecycle!='archived' "
            "AND COALESCE(validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'quarantined')"
        )
        params: list[Any] = [user_id]
        if platform:
            where += " AND platform=?"
            params.append(platform)
        bot_clause, bot_params = self._bot_scope_clause("owner_bot_id", bot_id)
        if bot_clause:
            where += bot_clause
            params.extend(bot_params)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN durability='pinned' THEN 1 ELSE 0 END) AS imprint,
                       SUM(CASE WHEN durability='durable' THEN 1 ELSE 0 END) AS important,
                       COUNT(DISTINCT substr(COALESCE(NULLIF(occurred_at, ''),
                                                      NULLIF(created_at, ''), updated_at), 1, 10)) AS active_days,
                       MIN(COALESCE(NULLIF(occurred_at, ''),
                                    NULLIF(created_at, ''), updated_at)) AS first_at,
                       MAX(COALESCE(NULLIF(occurred_at, ''),
                                    NULLIF(created_at, ''), updated_at)) AS last_at,
                       SUM(
                           CASE
                               WHEN memory_type='relationship_claim' THEN 1
                               WHEN memory_type='assertion'
                                    AND json_valid(metadata)
                                    AND COALESCE(json_extract(metadata, '$.profile_state'), 'active') IN ('active', '')
                                    AND LOWER(COALESCE(json_extract(metadata, '$.profile_dimension'), '')) IN ('commitment', 'relation')
                                    AND LOWER(COALESCE(json_extract(metadata, '$.profile_polarity'), 'positive')) != 'negative'
                               THEN 1
                               ELSE 0
                           END
                       ) AS commitments
                FROM memories
                WHERE {where}
                """,
                params,
            ).fetchone()
        data = dict(row) if row else {}
        # H2：冲突与亲密都来自真实证据（记忆 + 情绪事件），不再用 content LIKE 猜。
        evidence = self._person_weight_evidence_sync(where, params, user_id)
        return {
            "memory_count": int(data.get("total") or 0),
            "imprint_count": int(data.get("imprint") or 0),
            "important_count": int(data.get("important") or 0),
            "active_days": int(data.get("active_days") or 0),
            "days_since_first": self._days_since(data.get("first_at")),
            "days_since_last": self._days_since(data.get("last_at")),
            "conflict_count": int(evidence.get("negative_events") or 0),
            "commitment_count": int(data.get("commitments") or 0),
            "evidence": evidence,
        }

    @staticmethod
    def _days_since(value: Any) -> float | None:
        text = clean_text(value, 80)
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None
        seconds = (datetime.now(timezone.utc) - moment.astimezone(timezone.utc)).total_seconds()
        return max(0.0, seconds / 86400.0)

    async def set_person_weight(
        self,
        *,
        user_id: str,
        weight: int | None = None,
        correction: int | None = None,
        platform: str = "",
        bot_id: str = "",
    ) -> dict[str, Any]:
        """她自己改口：用户说「我们没那么熟」时，把分量往下挪。"""
        return await asyncio.to_thread(
            self._set_person_weight_sync, user_id, weight, correction, platform, bot_id
        )

    def _set_person_weight_sync(
        self,
        user_id: str,
        weight: int | None,
        correction: int | None,
        platform: str,
        bot_id: str,
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return self._empty_person_weight("")
        with self._lock:
            known_keys = {
                (clean_text(row["bot_id"], 120), clean_text(row["platform"], 40))
                for row in self._conn.execute(
                    "SELECT bot_id, platform FROM person_weights WHERE user_id=?",
                    (user_id,),
                ).fetchall()
            }
        clicked_key = (bot_id, platform)
        if clicked_key in known_keys or not known_keys:
            current = self._refresh_person_weight_sync(user_id, platform, bot_id)
        else:
            # 什么都没指定就点开了这个人（合并卡打开的详情不带 bot/平台）：
            # 不为空 key 凭空加一行，按现有各行直接改。
            current = {"correction": 0, "components": {}}
        base = float(current.get("base") or 0.0)
        value = int(current.get("correction") or 0)
        target: int | None = None
        if weight is not None:
            target = clamp_weight(weight)
            value = target - int(round(base))
        elif correction is not None:
            value = int(correction)
        value = max(-100, min(100, int(round(value))))
        now = utc_now()
        # 分量是对「这个人」说的，不是对某一行说的：同一个人因为 bot / 平台不同
        # 会在 person_weights 里占好几行，而合并后的卡取各行里最大的那个分量。
        # 只写一行的话，用户把卡调低会被另一行顶回去，看起来像没生效，
        # 所以这里把同一个人的所有行写成同一个目标。
        with self._lock:
            rows = [
                dict(row)
                for row in self._conn.execute(
                    "SELECT bot_id, platform, base FROM person_weights WHERE user_id=?",
                    (user_id,),
                ).fetchall()
            ]
            applied: list[tuple[str, str, int, str]] = []
            for row in rows:
                row_bot = clean_text(row.get("bot_id"), 120)
                row_platform = clean_text(row.get("platform"), 40)
                row_base = float(row.get("base") or 0.0)
                row_correction = (
                    target - int(round(row_base)) if target is not None else value
                )
                row_correction = max(-100, min(100, int(round(row_correction))))
                row_weight = self._person_weight_total(
                    row_base, row_correction, 1 if row_base > 0 else 0
                )
                row_band = band_of(row_weight)
                applied.append((row_bot, row_platform, row_weight, row_band))
                self._conn.execute(
                    """
                    INSERT INTO person_weights (bot_id, platform, user_id, weight, base, correction,
                                                band, source, confidence, components, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?, ?)
                    ON CONFLICT(bot_id, platform, user_id) DO UPDATE SET
                        weight=excluded.weight,
                        correction=excluded.correction,
                        band=excluded.band,
                        source=excluded.source,
                        updated_at=excluded.updated_at
                    """,
                    (
                        row_bot,
                        row_platform,
                        user_id,
                        row_weight,
                        row_base,
                        row_correction,
                        row_band,
                        "user" if row_correction else "auto",
                        json_dumps(current.get("components", {})),
                        now,
                        now,
                    ),
                )
            self._conn.commit()
        # 点开的那一行可能不存在（合并卡的详情不带 bot/平台），这时按这个人
        # 最高的那一行回报，和面板上看到的分量一致。
        matched = [
            item for item in applied if item[0] == bot_id and item[1] == platform
        ]
        if matched:
            chosen = matched[0]
        elif applied:
            chosen = max(applied, key=lambda item: item[2])
        else:
            chosen = (bot_id, platform, 0, band_of(0))
        result = dict(current)
        result.update(
            {
                "weight": chosen[2],
                "correction": value,
                "band": chosen[3],
                "band_label": BAND_LABELS.get(chosen[3], BAND_LABELS["stranger"]),
                "source": "user" if value else "auto",
                "updated_at": now,
            }
        )
        return result

    async def refresh_person_weights(
        self,
        *,
        limit: int = 200,
        max_age_seconds: int | None = None,
    ) -> int:
        """把最近说过话的人的分量都刷一遍（维护任务用）。"""
        return await asyncio.to_thread(
            self._refresh_person_weights_sync, limit, max_age_seconds
        )

    def _refresh_person_weights_sync(self, limit: int, max_age_seconds: int | None) -> int:
        rows = self._person_weight_subject_rows_sync(limit)
        refreshed = 0
        for row in rows:
            user_id = clean_text(row.get("user_id"), 120)
            if not user_id:
                continue
            platform = clean_text(row.get("platform"), 40)
            bot_id = clean_text(row.get("bot_id"), 120)
            with self._lock:
                existing = self._conn.execute(
                    "SELECT * FROM person_weights WHERE bot_id=? AND platform=? AND user_id=?",
                    (bot_id, platform, user_id),
                ).fetchone()
            if existing is not None:
                fresh = self._person_weight_is_fresh(
                    dict(existing),
                    self.PERSON_WEIGHT_CACHE_SECONDS
                    if max_age_seconds is None
                    else max_age_seconds,
                )
                if fresh:
                    continue
            self._refresh_person_weight_sync(user_id, platform, bot_id)
            refreshed += 1
        return refreshed

    def _seed_person_weights_if_empty_sync(self, limit: int = 500) -> int:
        """分量表还是空的旧库：按已有记忆先把人算一遍（只做一次）。"""
        with self._lock:
            existing = self._conn.execute(
                "SELECT COUNT(*) AS total FROM person_weights"
            ).fetchone()
            if int((dict(existing) if existing else {}).get("total") or 0) > 0:
                return 0
            rows = self._conn.execute(
                "SELECT COUNT(*) AS total FROM memories WHERE subject_kind='user'"
            ).fetchone()
            if int((dict(rows) if rows else {}).get("total") or 0) <= 0:
                return 0
        return self._refresh_person_weights_sync(max(1, int(limit)), 0)

    def _person_weight_subject_rows_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT subject_id AS user_id, platform, owner_bot_id AS bot_id,
                       MAX(COALESCE(NULLIF(occurred_at, ''),
                                    NULLIF(created_at, ''), updated_at)) AS last_at
                FROM memories
                WHERE subject_kind='user' AND subject_id!='' AND lifecycle!='archived'
                  AND COALESCE(validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                GROUP BY subject_id, platform, owner_bot_id
                ORDER BY last_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 人物面板（page API 用）：她记得的人
    # ------------------------------------------------------------------
    ALL_BOTS_SENTINEL = "__all__"
    EMPTY_BOT_ID_SENTINEL = "__empty__"
    LEGACY_BOT_IDS = frozenset({"", "self"})

    @classmethod
    def _normalize_person_bot_filter(cls, bot_id: str) -> tuple[bool, str]:
        """解析人物面板的 bot_id 筛选值：返回 (是否按 bot 过滤, 目标 bot_id)。

        - "" 或 "__all__" -> (False, "")：不过滤，展示全部机器人合并视图（向后兼容旧调用）
        - "__empty__" -> (True, "")：明确只看 bot_id='' 的未归属历史记录
        - 其他非空字符串 -> (True, bot_id)：只看指定机器人
        """
        cleaned = clean_text(bot_id, 120)
        if not cleaned or cleaned == cls.ALL_BOTS_SENTINEL:
            return False, ""
        if cleaned == cls.EMPTY_BOT_ID_SENTINEL:
            return True, ""
        return True, cleaned

    async def list_person_cards(
        self,
        *,
        bot_id: str = "",
        query: str = "",
        limit: int = 24,
        offset: int = 0,
        sort: str = "weight",
    ) -> dict[str, Any]:
        """人物面板目录：一个人一张卡，带分量、称呼和最近记得的事。"""
        return await asyncio.to_thread(
            self._list_person_cards_sync, bot_id, query, limit, offset, sort
        )

    @staticmethod
    def _chunk_ids(values: list[str], size: int = 400) -> list[list[str]]:
        return [values[index : index + size] for index in range(0, len(values), size)]

    def _person_identity_rows_sync(
        self, conn: sqlite3.Connection, user_ids: list[str]
    ) -> dict[str, list[sqlite3.Row]]:
        identities: dict[str, list[sqlite3.Row]] = {}
        for chunk in self._chunk_ids(user_ids):
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                "SELECT platform, entity_id, display_name, aliases, profile FROM identities "
                f"WHERE entity_kind='user' AND entity_id IN ({placeholders}) "
                "ORDER BY updated_at DESC, platform",
                chunk,
            ):
                identities.setdefault(row["entity_id"], []).append(row)
        return identities

    @staticmethod
    def _person_panel_identity(rows: list[sqlite3.Row], platform: str) -> dict[str, Any]:
        if not rows:
            return {}
        named = next((row for row in rows if row["display_name"]), rows[0])
        scoped = None
        if platform:
            scoped = next((row for row in rows if row["platform"] == platform), None)
        identity = scoped if scoped is not None else named
        aliases = json_loads(identity["aliases"], [])
        if not aliases and not identity["display_name"]:
            aliases = json_loads(named["aliases"], [])
        if not isinstance(aliases, list):
            aliases = []
        profile = json_loads(identity["profile"], {})
        if not isinstance(profile, dict):
            profile = {}
        if scoped is None:
            # 合并卡从各平台取关系字段，优先用户填写的跨平台档案。空字符串是明确清空。
            candidates = []
            for row in rows:
                other = json_loads(row["profile"], {})
                if not isinstance(other, dict) or not any(
                    key in other for key in _PERSON_RELATION_FIELDS
                ):
                    continue
                priority = 0
                if other.get("relation_source") == RELATION_SOURCE_USER:
                    priority = 1 if row["platform"] else 2
                candidates.append((priority, other))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                relation: dict[str, Any] = {}
                for _, other in candidates:
                    for key in _PERSON_RELATION_FIELDS:
                        if key in other:
                            relation.setdefault(key, other[key])
                preferred = candidates[0][1]
                for key in ("relation_source", "relation_seen_at"):
                    profile.pop(key, None)
                    if key in preferred:
                        relation[key] = preferred[key]
                profile.update(relation)
        clean_display = sanitize_display_name(
            identity["display_name"] or named["display_name"], 80
        )
        if not clean_display:
            for row in rows:
                candidate = sanitize_display_name(row["display_name"], 80)
                if candidate:
                    clean_display = candidate
                    break
        clean_aliases = list(
            dict.fromkeys(
                cleaned
                for alias in aliases
                if (cleaned := sanitize_display_name(alias, 40))
            )
        )
        return {
            "platform": identity["platform"],
            "display_name": clean_display,
            "aliases": clean_aliases,
            "profile": profile,
        }

    async def set_person_panel_relation(
        self, *, user_id: str, platform: str, fields: dict[str, str]
    ) -> bool:
        """保存面板里明确提交的关系字段，保留同一身份行上的其他资料。"""
        return await asyncio.to_thread(
            self._set_person_panel_relation_sync, user_id, platform, fields
        )

    def _set_person_panel_relation_sync(
        self, user_id: str, platform: str, fields: dict[str, str]
    ) -> bool:
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        changes = {key: fields[key] for key in _PERSON_RELATION_FIELDS if key in fields}
        if not user_id or not changes:
            return False
        with self._lock, self._transaction_sync():
            row = self._conn.execute(
                "SELECT id, profile FROM identities "
                "WHERE entity_kind='user' AND entity_id=? AND platform=?",
                (user_id, platform),
            ).fetchone()
            profile = json_loads(row["profile"], {}) if row is not None else {}
            if not isinstance(profile, dict):
                profile = {}
            if row is None and platform:
                # 导入来源可能只有分量行。首次编辑时带上详情原先显示的关系字段。
                rows = self._person_identity_rows_sync(self._conn, [user_id]).get(user_id, [])
                fallback = self._person_panel_identity(rows, "").get("profile", {})
                profile = {key: fallback[key] for key in _PERSON_RELATION_FIELDS if key in fallback}
            if profile.get("relation_source") == RELATION_SOURCE_USER and all(
                profile.get(key) == value for key, value in changes.items()
            ):
                return False
            now = utc_now()
            profile.update(changes, relation_source=RELATION_SOURCE_USER, relation_seen_at=now)
            if row is None:
                self._upsert_identity_row_locked(
                    platform, EntityRef(kind="user", id=user_id), [], profile, 0.9
                )
            else:
                self._conn.execute(
                    "UPDATE identities SET profile=?, updated_at=? WHERE id=?",
                    (json_dumps(profile), now, row["id"]),
                )
            return True

    def _person_memory_stats_sync(
        self, user_ids: list[str]
    ) -> dict[tuple[str, str], dict[str, Any]]:
        stats: dict[tuple[str, str], dict[str, Any]] = {}
        with self._read_conn_sync() as conn:
            for chunk in self._chunk_ids(user_ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT subject_id AS user_id,
                           COALESCE(owner_bot_id, '') AS bot_id,
                           COUNT(*) AS memory_count,
                           SUM(CASE WHEN COALESCE(durability, 'normal') = 'pinned'
                                    THEN 1 ELSE 0 END) AS imprint_count,
                           MAX(COALESCE(NULLIF(occurred_at, ''),
                                        NULLIF(created_at, ''), updated_at)) AS last_at
                    FROM memories
                    WHERE subject_kind='user' AND lifecycle!='archived'
                      AND COALESCE(validity_status, 'active') NOT IN
                          ('archived', 'deleted', 'superseded', 'quarantined')
                      AND subject_id IN ({placeholders})
                    GROUP BY subject_id, COALESCE(owner_bot_id, '')
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    item = dict(row)
                    stats[
                        (
                            clean_text(item.get("bot_id"), 120),
                            clean_text(item.get("user_id"), 120),
                        )
                    ] = item
        return stats

    def _person_top_memories_sync(
        self, user_id: str, bot_id: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        where = (
            "subject_kind='user' AND subject_id=? AND lifecycle!='archived' "
            "AND COALESCE(validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'quarantined')"
        )
        params: list[Any] = [user_id]
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        if filter_by_bot:
            if target_bot_id == "":
                where += " AND COALESCE(owner_bot_id, '')=''"
            else:
                where += (
                    " AND (COALESCE(owner_bot_id, '')=? OR COALESCE(owner_bot_id, '')='')"
                )
                params.append(target_bot_id)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT id, content, memory_type, importance, durability, metadata,
                       tags, scope, occurred_at, created_at
                FROM memories
                WHERE {where}
                ORDER BY CASE COALESCE(durability, 'normal')
                             WHEN 'pinned' THEN 3
                             WHEN 'durable' THEN 2
                             ELSE 1
                         END DESC,
                         importance DESC,
                         COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        return [dict(row) for row in rows]

    def _person_top_memories_batch_sync(
        self,
        conn: sqlite3.Connection,
        user_ids: list[str],
        bot_id: str,
        limit: int = 3,
    ) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        if not user_ids:
            return grouped
        safe_limit = max(1, int(limit))
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        for chunk in self._chunk_ids(user_ids):
            placeholders = ",".join("?" for _ in chunk)
            where = (
                f"subject_kind='user' AND subject_id IN ({placeholders}) "
                "AND lifecycle!='archived' "
                "AND COALESCE(validity_status, 'active') NOT IN "
                "('archived', 'deleted', 'superseded', 'quarantined')"
            )
            params: list[Any] = list(chunk)
            if filter_by_bot:
                if target_bot_id == "":
                    where += " AND COALESCE(owner_bot_id, '')=''"
                else:
                    where += (
                        " AND (COALESCE(owner_bot_id, '')=? OR COALESCE(owner_bot_id, '')='')"
                    )
                    params.append(target_bot_id)
            rows = conn.execute(
                f"""
                WITH ranked AS (
                    SELECT subject_id, id, content, memory_type, importance, durability,
                           metadata, tags, scope, occurred_at, created_at,
                           ROW_NUMBER() OVER (
                               PARTITION BY subject_id
                               ORDER BY CASE COALESCE(durability, 'normal')
                                            WHEN 'pinned' THEN 3
                                            WHEN 'durable' THEN 2
                                            ELSE 1
                                        END DESC,
                                        importance DESC,
                                        COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                           ) AS rn
                    FROM memories
                    WHERE {where}
                )
                SELECT subject_id, id, content, memory_type, importance, durability,
                       metadata, tags, scope, occurred_at, created_at
                FROM ranked
                WHERE rn <= ?
                ORDER BY subject_id, rn
                """,
                params + [safe_limit],
            ).fetchall()
            for row in rows:
                item = dict(row)
                uid = clean_text(item.pop("subject_id", ""), 120)
                if uid:
                    grouped.setdefault(uid, []).append(item)
        return grouped

    def _list_person_cards_sync(
        self, bot_id: str, query: str, limit: int, offset: int, sort: str
    ) -> dict[str, Any]:
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        needle = clean_text(query, 120).casefold()
        try:
            limit = max(1, min(120, int(limit)))
        except (TypeError, ValueError):
            limit = 24
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        sort = clean_text(sort, 20) or "weight"
        with self._read_conn_sync() as conn:
            # 始终按全量 person_weights 统计下拉选项，避免选中单个 bot 后其余选项消失导致无法切回。
            bots: dict[str, int] = {}
            for bot_row in conn.execute(
                "SELECT bot_id, COUNT(DISTINCT user_id) AS people "
                "FROM person_weights WHERE TRIM(user_id) != '' GROUP BY bot_id"
            ).fetchall():
                bots[clean_text(bot_row["bot_id"], 120)] = int(bot_row["people"] or 0)
            bot_summary = [
                {"bot_id": key, "people": value}
                for key, value in sorted(bots.items(), key=lambda kv: (-kv[1], kv[0]))
            ]
            sql = (
                "SELECT bot_id, platform, user_id, weight, correction, band, source, "
                "updated_at FROM person_weights"
            )
            params: list[Any] = []
            if filter_by_bot:
                sql += " WHERE bot_id=?"
                params.append(target_bot_id)
            sql += " ORDER BY weight DESC, updated_at DESC LIMIT 4000"
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
            if not rows:
                return {"items": [], "total": 0, "bots": bot_summary, "state": "empty"}
            user_ids = sorted(
                {
                    clean_text(row.get("user_id"), 120)
                    for row in rows
                    if clean_text(row.get("user_id"), 120)
                }
            )
            identities = self._person_identity_rows_sync(conn, user_ids)
            stats: dict[tuple[str, str], dict[str, Any]] = {}
            for chunk in self._chunk_ids(user_ids):
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"""
                    SELECT subject_id AS user_id,
                           COALESCE(owner_bot_id, '') AS bot_id,
                           COUNT(*) AS memory_count,
                           SUM(CASE WHEN COALESCE(durability, 'normal') = 'pinned'
                                    THEN 1 ELSE 0 END) AS imprint_count,
                           MAX(COALESCE(NULLIF(occurred_at, ''),
                                        NULLIF(created_at, ''), updated_at)) AS last_at
                    FROM memories
                    WHERE subject_kind='user' AND lifecycle!='archived'
                      AND COALESCE(validity_status, 'active') NOT IN
                          ('archived', 'deleted', 'superseded', 'quarantined')
                      AND subject_id IN ({placeholders})
                    GROUP BY subject_id, COALESCE(owner_bot_id, '')
                    """,
                    chunk,
                ).fetchall():
                    item = dict(row)
                    stats[
                        (
                            clean_text(item.get("bot_id"), 120),
                            clean_text(item.get("user_id"), 120),
                        )
                    ] = item
            # 卡片是按人给的，所以「记得多少件事」也要按人合计：同一份记忆按
            # (bot_id, platform) 各占一个桶，只取其中一个会少算，和卡片下面列出的
            # 最近记忆对不上。按 bot 筛选时仍只看这个 bot 的桶，和筛选语义一致。
            person_stats: dict[str, dict[str, Any]] = {}
            if not filter_by_bot:
                for (_, stat_user), item in stats.items():
                    acc = person_stats.setdefault(
                        stat_user,
                        {"memory_count": 0, "imprint_count": 0, "last_at": ""},
                    )
                    acc["memory_count"] += int(item.get("memory_count") or 0)
                    acc["imprint_count"] += int(item.get("imprint_count") or 0)
                    stat_last = clean_text(item.get("last_at"), 40)
                    if stat_last > acc["last_at"]:
                        acc["last_at"] = stat_last
            groups: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                user_id = clean_text(row.get("user_id"), 120)
                if not user_id:
                    continue
                groups.setdefault(user_id, []).append(row)
            cards: list[dict[str, Any]] = []
            for user_id, group in groups.items():
                # 同一个人可能因为 bot / 平台不同被记成多行（空 bot_id、QQ、飞书、导入来源），
                # 面板按人只给一张卡：取分量最高的那行当主卡，其余只用来合并平台。
                row = max(group, key=lambda item: clamp_weight(item.get("weight")))
                row_bot = clean_text(row.get("bot_id"), 120)
                platforms: list[str] = []
                bot_ids: list[str] = []
                for item in group:
                    platform = clean_text(item.get("platform"), 40)
                    if platform and platform not in platforms:
                        platforms.append(platform)
                    item_bot = clean_text(item.get("bot_id"), 120)
                    if item_bot and item_bot not in bot_ids:
                        bot_ids.append(item_bot)
                # 与人物卡打开详情时的范围一致。
                identity_platform = (
                    platforms[0] if len(platforms) == 1 and len(bot_ids) <= 1 else ""
                )
                identity = self._person_panel_identity(
                    identities.get(user_id, []), identity_platform
                )
                profile = identity.get("profile", {})
                if filter_by_bot:
                    if target_bot_id == "":
                        stat = stats.get(("", user_id)) or {}
                    else:
                        stat = (
                            stats.get((row_bot, user_id))
                            or stats.get(("", user_id))
                            or {}
                        )
                else:
                    stat = person_stats.get(user_id) or {}
                display_name = clean_text(identity.get("display_name"), 80)
                address = clean_text(profile.get("relation_address"), 40)
                relation = clean_text(profile.get("relation_label"), 40)
                note = clean_text(profile.get("relation_note"), 80)
                weight = clamp_weight(row.get("weight"))
                band = clean_text(row.get("band"), 20) or band_of(weight)
                aliases = identity.get("aliases") or []
                haystack = " ".join(
                    value.casefold()
                    for value in (
                        display_name,
                        address,
                        relation,
                        note,
                        user_id,
                        " ".join(aliases),
                    )
                    if value
                )
                if needle and needle not in haystack:
                    continue
                memory_count = int(stat.get("memory_count") or 0)
                imprint_count = int(stat.get("imprint_count") or 0)
                last_at = clean_text(stat.get("last_at"), 40)
                days_since = self._days_since(last_at)
                cards.append(
                    {
                        "user_id": user_id,
                        "platform": platforms[0] if platforms else "",
                        "platforms": platforms,
                        "bot_id": row_bot,
                        "bot_ids": bot_ids,
                        "display_name": display_name or address or user_id,
                        "address": address,
                        "relation_label": relation,
                        "relation_note": note,
                        "aliases": aliases,
                        "weight": weight,
                        "band": band,
                        "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
                        "source": clean_text(row.get("source"), 20) or "auto",
                        "correction": int(row.get("correction") or 0),
                        "memory_count": memory_count,
                        "imprint_count": imprint_count,
                        "last_seen": last_at,
                        "days_since_last": round(days_since, 1) if days_since is not None else None,
                    }
                )
            if sort == "recent":
                cards.sort(key=lambda card: card.get("last_seen") or "", reverse=True)
            elif sort == "name":
                cards.sort(key=lambda card: (card.get("display_name") or "").casefold())
            elif sort == "memory":
                cards.sort(key=lambda card: card.get("memory_count") or 0, reverse=True)
            else:
                cards.sort(key=lambda card: card.get("weight") or 0, reverse=True)
            total = len(cards)
            page_items = cards[max(0, offset) :][:limit]
            # 批量一次拉取本页全部人物的 Top-3 记忆，彻底消除 24× N+1 查询往返。
            top_by_bot: dict[str, list[str]] = {}
            for card in page_items:
                if filter_by_bot:
                    scope_bot = (
                        self.EMPTY_BOT_ID_SENTINEL
                        if target_bot_id == ""
                        else card["bot_id"]
                    )
                else:
                    scope_bot = ""
                top_by_bot.setdefault(scope_bot, []).append(card["user_id"])
            top_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for scope_bot, uids in top_by_bot.items():
                batched = self._person_top_memories_batch_sync(conn, uids, scope_bot, 3)
                for uid, items in batched.items():
                    top_map[(scope_bot, uid)] = items
        for card in page_items:
            if filter_by_bot:
                scope_bot = (
                    self.EMPTY_BOT_ID_SENTINEL
                    if target_bot_id == ""
                    else card["bot_id"]
                )
            else:
                scope_bot = ""
            top_rows = top_map.get((scope_bot, card["user_id"]), ())
            card["top"] = [
                {
                    "id": clean_text(item.get("id"), 120),
                    "content": clean_text(item.get("content"), 400),
                    "memory_type": clean_text(item.get("memory_type"), 40),
                    "occurred_at": clean_text(
                        item.get("occurred_at") or item.get("created_at"), 40
                    ),
                    "tier": tier_of(item),
                }
                for item in top_rows
            ]
        return {
            "items": page_items,
            "total": total,
            "bots": bot_summary,
            "state": "ok",
        }

    async def merge_legacy_person_bots(
        self,
        *,
        target_bot_id: str,
        source_bot_ids: list[str] | tuple[str, ...] = ("", "self"),
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """将历史空 bot_id 或旧版 self 来源的人物分量与记忆安全合并到目标机器人。"""
        return await asyncio.to_thread(
            self._merge_legacy_person_bots_sync,
            target_bot_id,
            tuple(source_bot_ids),
            bool(dry_run),
        )

    def _merge_legacy_person_bots_sync(
        self,
        target_bot_id: str,
        source_bot_ids: tuple[str, ...],
        dry_run: bool,
    ) -> dict[str, Any]:
        target_bot = clean_text(target_bot_id, 120)
        if not target_bot or target_bot in self.LEGACY_BOT_IDS or target_bot in {
            self.ALL_BOTS_SENTINEL,
            self.EMPTY_BOT_ID_SENTINEL,
        }:
            raise ValueError("target_bot_id 必须是有效的真实机器人 ID")
        normalized_sources: list[str] = []
        for raw in source_bot_ids:
            cleaned = clean_text(raw, 120)
            if cleaned == self.EMPTY_BOT_ID_SENTINEL:
                cleaned = ""
            if cleaned not in self.LEGACY_BOT_IDS:
                raise ValueError("仅允许合并历史空来源('')或旧版默认来源('self')")
            if cleaned not in normalized_sources:
                normalized_sources.append(cleaned)
        if not normalized_sources:
            raise ValueError("source_bot_ids 不能为空")

        placeholders = ",".join("?" for _ in normalized_sources)
        now = utc_now()
        with self._lock, self._transaction_sync():
            legacy_rows = [
                dict(row)
                for row in self._conn.execute(
                    f"SELECT bot_id, platform, user_id, weight, base, correction, band, source "
                    f"FROM person_weights WHERE bot_id IN ({placeholders})",
                    normalized_sources,
                ).fetchall()
            ]
            existing_target_rows = {
                (clean_text(row["platform"], 40), clean_text(row["user_id"], 120)): dict(row)
                for row in self._conn.execute(
                    "SELECT platform, user_id, weight, base, correction, band, source "
                    "FROM person_weights WHERE bot_id=?",
                    (target_bot,),
                ).fetchall()
            }
            affected_memories = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM memories "
                    f"WHERE subject_kind='user' AND COALESCE(owner_bot_id, '') IN ({placeholders})",
                    normalized_sources,
                ).fetchone()[0]
                or 0
            )
            affected_people = len(
                {
                    clean_text(row.get("user_id"), 120)
                    for row in legacy_rows
                    if clean_text(row.get("user_id"), 120)
                }
            )
            will_merge_existing = 0
            will_move_new = 0
            seen_new_keys: set[tuple[str, str]] = set()
            for row in legacy_rows:
                key = (clean_text(row.get("platform"), 40), clean_text(row.get("user_id"), 120))
                if key in existing_target_rows or key in seen_new_keys:
                    will_merge_existing += 1
                else:
                    seen_new_keys.add(key)
                    will_move_new += 1

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "target_bot_id": target_bot,
                    "source_bot_ids": normalized_sources,
                    "affected_weight_rows": len(legacy_rows),
                    "affected_people": affected_people,
                    "affected_memories": affected_memories,
                    "will_move_new": will_move_new,
                    "will_merge_existing": will_merge_existing,
                }

            moved_weight_rows = 0
            merged_weight_rows = 0
            for row in legacy_rows:
                src_bot = clean_text(row.get("bot_id"), 120)
                platform = clean_text(row.get("platform"), 40)
                user_id = clean_text(row.get("user_id"), 120)
                key = (platform, user_id)
                existing = existing_target_rows.get(key)
                if existing is not None:
                    src_source = clean_text(row.get("source"), 20)
                    dst_source = clean_text(existing.get("source"), 20)
                    src_weight = clamp_weight(row.get("weight"))
                    dst_weight = clamp_weight(existing.get("weight"))
                    if (src_source == "user" and dst_source != "user") or (
                        dst_source != "user" and src_weight > dst_weight
                    ):
                        next_source = "user" if src_source == "user" else dst_source or "auto"
                        next_correction = int(row.get("correction") or 0)
                        next_band = band_of(src_weight)
                        self._conn.execute(
                            "UPDATE person_weights SET weight=?, correction=?, band=?, source=?, updated_at=? "
                            "WHERE bot_id=? AND platform=? AND user_id=?",
                            (
                                src_weight,
                                next_correction,
                                next_band,
                                next_source,
                                now,
                                target_bot,
                                platform,
                                user_id,
                            ),
                        )
                        existing["weight"] = src_weight
                        existing["correction"] = next_correction
                        existing["band"] = next_band
                        existing["source"] = next_source
                    self._conn.execute(
                        "DELETE FROM person_weights WHERE bot_id=? AND platform=? AND user_id=?",
                        (src_bot, platform, user_id),
                    )
                    merged_weight_rows += 1
                else:
                    self._conn.execute(
                        "UPDATE person_weights SET bot_id=?, updated_at=? "
                        "WHERE bot_id=? AND platform=? AND user_id=?",
                        (target_bot, now, src_bot, platform, user_id),
                    )
                    existing_target_rows[key] = dict(row)
                    moved_weight_rows += 1

            cur = self._conn.execute(
                "UPDATE memories SET owner_bot_id=?, updated_at=? "
                f"WHERE subject_kind='user' AND COALESCE(owner_bot_id, '') IN ({placeholders})",
                [target_bot, now, *normalized_sources],
            )
            updated_memories = int(cur.rowcount or 0)

        self.invalidate_registered_caches(reason="merge_legacy_person_bots")
        return {
            "ok": True,
            "dry_run": False,
            "target_bot_id": target_bot,
            "source_bot_ids": normalized_sources,
            "affected_people": affected_people,
            "moved_weight_rows": moved_weight_rows,
            "merged_weight_rows": merged_weight_rows,
            "updated_memories": updated_memories,
        }

    async def person_panel_detail(
        self,
        *,
        user_id: str,
        platform: str = "",
        bot_id: str = "",
        limit: int = 80,
    ) -> dict[str, Any]:
        """面板里点开一个人：身份档案 + 分量 + 记得的事。"""
        return await asyncio.to_thread(
            self._person_panel_detail_sync, user_id, platform, bot_id, limit
        )

    def _person_panel_detail_sync(
        self, user_id: str, platform: str, bot_id: str, limit: int
    ) -> dict[str, Any]:
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        try:
            limit = max(1, min(400, int(limit)))
        except (TypeError, ValueError):
            limit = 80
        if not user_id:
            return {"user_id": "", "state": "empty", "memories": []}
        with self._lock:
            identity_rows = self._person_identity_rows_sync(self._conn, [user_id])
            identity = self._person_panel_identity(identity_rows.get(user_id, []), platform)
            weight_sql = "SELECT * FROM person_weights WHERE user_id=?"
            weight_params: list[Any] = [user_id]
            if filter_by_bot:
                weight_sql += " AND bot_id=?"
                weight_params.append(target_bot_id)
            elif platform:
                weight_sql += " AND platform=?"
                weight_params.append(platform)
            weight_sql += " ORDER BY weight DESC LIMIT 1"
            weight_row = self._conn.execute(weight_sql, weight_params).fetchone()
            if weight_row is None and (filter_by_bot or platform):
                # 这个人是在别的 bot / 平台下被记过的：详情仍然要给出分量，
                # 否则合并卡点开会显示成 0。
                weight_row = self._conn.execute(
                    "SELECT * FROM person_weights WHERE user_id=?"
                    " ORDER BY weight DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
        weight_item = (
            self._person_weight_to_dict(dict(weight_row))
            if weight_row is not None
            else {}
        )
        where = (
            "subject_kind='user' AND subject_id=? AND lifecycle!='archived' "
            "AND COALESCE(validity_status, 'active') NOT IN ('archived', 'deleted')"
        )
        params: list[Any] = [user_id]
        if filter_by_bot:
            where += " AND COALESCE(owner_bot_id, '')=?"
            params.append(target_bot_id)
        elif platform:
            where += " AND platform=?"
            params.append(platform)
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) FROM memories WHERE {where}", params
            ).fetchone()[0]
            rows = self._conn.execute(
                f"""
                SELECT id, content, memory_type, subject_name, scope, visibility,
                       durability, validity_status, importance, metadata, tags,
                       occurred_at, created_at, owner_bot_id, source_plugin
                FROM memories WHERE {where}
                ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                LIMIT ?
                """,
                params + [limit],
            ).fetchall()
            type_rows = self._conn.execute(
                f"SELECT memory_type, COUNT(*) AS n FROM memories WHERE {where} "
                "GROUP BY memory_type",
                params,
            ).fetchall()
        memories: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            memories.append(
                {
                    "id": clean_text(item.get("id"), 120),
                    "content": clean_text(item.get("content"), 2000),
                    "memory_type": clean_text(item.get("memory_type"), 40),
                    "tier": tier_of(item),
                    "durability": clean_text(item.get("durability"), 20),
                    "validity_status": clean_text(item.get("validity_status"), 20),
                    "visibility": clean_text(item.get("visibility"), 20),
                    "scope": clean_text(item.get("scope"), 20),
                    "importance": item.get("importance") or 0,
                    "occurred_at": clean_text(
                        item.get("occurred_at") or item.get("created_at"), 40
                    ),
                    "source_plugin": clean_text(item.get("source_plugin"), 60),
                }
            )
        return {
            "user_id": user_id,
            "platform": clean_text(identity.get("platform"), 40) or platform,
            "bot_id": self.EMPTY_BOT_ID_SENTINEL
            if (filter_by_bot and target_bot_id == "")
            else target_bot_id,
            "display_name": identity.get("display_name") or user_id,
            "aliases": identity.get("aliases", []),
            "profile": identity.get("profile", {}),
            "weight": weight_item,
            "total": int(total or 0),
            "state": "ok" if (total or weight_item) else "empty",
            "type_counts": {
                clean_text(item["memory_type"], 40) or "unknown": int(item["n"])
                for item in (dict(row) for row in type_rows)
            },
            "memories": memories,
        }

    async def upsert_knowledge_node(
        self,
        *,
        node_type: str,
        label: str,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        confidence: float = 0.6,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self._upsert_knowledge_node_sync,
            node_type,
            label,
            scope,
            session_id,
            group_id,
            confidence,
            metadata or {},
        )

    def _upsert_knowledge_node_sync(
        self,
        node_type: str,
        label: str,
        scope: str,
        session_id: str,
        group_id: str,
        confidence: float,
        metadata: dict[str, Any],
    ) -> str:
        node_type = clean_text(node_type, 40)
        label = clean_text(redact_sensitive_text(label), 160)
        metadata = redact_sensitive_value(metadata)
        scope = clean_text(scope, 40)
        session_id = clean_text(session_id, 200)
        group_id = clean_text(group_id, 120)
        if not node_type or not label:
            return ""
        node_key = stable_fingerprint(node_type, label.lower())
        node_id = "kg_node_" + stable_fingerprint(node_type, node_key, scope, session_id)[:16]
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO knowledge_nodes(
                    id, node_type, node_key, label, scope, session_id, group_id,
                    confidence, metadata, created_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(node_type, node_key, scope, session_id) DO UPDATE SET
                    label=excluded.label,
                    group_id=CASE WHEN excluded.group_id!='' THEN excluded.group_id ELSE knowledge_nodes.group_id END,
                    confidence=max(knowledge_nodes.confidence, excluded.confidence),
                    metadata=excluded.metadata,
                    updated_at=excluded.updated_at
                """,
                (
                    node_id,
                    node_type,
                    node_key,
                    label,
                    scope,
                    session_id,
                    group_id,
                    max(0.0, min(1.0, float(confidence or 0.0))),
                    json_dumps(metadata),
                    now,
                    now,
                ),
            )
            row = self._conn.execute(
                """
                SELECT id FROM knowledge_nodes
                WHERE node_type=? AND node_key=? AND scope=? AND session_id=?
                """,
                (node_type, node_key, scope, session_id),
            ).fetchone()
            self._conn.commit()
        return str(row["id"] if row else node_id)

    async def upsert_knowledge_edge(
        self,
        *,
        source_node_id: str,
        target_node_id: str,
        relation_type: str,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        source_memory_id: str = "",
        evidence: str = "",
        confidence: float = 0.6,
        review_status: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self._upsert_knowledge_edge_sync,
            source_node_id,
            target_node_id,
            relation_type,
            scope,
            session_id,
            group_id,
            source_memory_id,
            evidence,
            confidence,
            review_status,
            metadata or {},
        )

    def _upsert_knowledge_edge_sync(
        self,
        source_node_id: str,
        target_node_id: str,
        relation_type: str,
        scope: str,
        session_id: str,
        group_id: str,
        source_memory_id: str,
        evidence: str,
        confidence: float,
        review_status: str,
        metadata: dict[str, Any],
    ) -> str:
        source_node_id = clean_text(source_node_id, 120)
        target_node_id = clean_text(target_node_id, 120)
        raw_relation = clean_text(relation_type, 60)
        relation_match = _DYNAMIC_ROUTES_TO_RE.match(raw_relation) if raw_relation else None
        relation_type = relation_match.group(1).lower() if relation_match else raw_relation
        source_memory_id = clean_text(source_memory_id, 120)
        evidence = redact_sensitive_text(evidence)
        metadata = redact_sensitive_value(dict(metadata) if isinstance(metadata, dict) else {})
        if relation_match and isinstance(metadata, dict) and not metadata.get("association_fingerprint"):
            metadata["association_fingerprint"] = relation_match.group(2).lower()
        if not source_node_id or not target_node_id or not relation_type:
            return ""
        edge_id = "kg_edge_" + stable_fingerprint(source_node_id, target_node_id, relation_type, source_memory_id)[:16]
        now = utc_now()
        with self._lock, self._transaction_sync():
            if relation_type in _CANONICAL_ROUTES_TO:
                previous = self._conn.execute(
                    "SELECT id, metadata FROM knowledge_edges WHERE source_node_id=? AND target_node_id=? "
                    "AND relation_type=? AND source_memory_id=?",
                    (source_node_id, target_node_id, relation_type, source_memory_id),
                ).fetchone()
                if previous:
                    edge_id = previous["id"]
                    previous_metadata = json_loads(previous["metadata"], {})
                    if isinstance(previous_metadata, dict):
                        _merge_association_tags(metadata, previous_metadata)
            self._conn.execute(
                """
                INSERT INTO knowledge_edges(
                    id, source_node_id, target_node_id, relation_type, scope, session_id,
                    group_id, source_memory_id, evidence, confidence, review_status,
                    metadata, created_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_node_id, target_node_id, relation_type, source_memory_id) DO UPDATE SET
                    evidence=excluded.evidence,
                    confidence=max(knowledge_edges.confidence, excluded.confidence),
                    review_status=excluded.review_status,
                    metadata=excluded.metadata,
                    updated_at=excluded.updated_at
                """,
                (
                    edge_id,
                    source_node_id,
                    target_node_id,
                    relation_type,
                    clean_text(scope, 40),
                    clean_text(session_id, 200),
                    clean_text(group_id, 120),
                    source_memory_id,
                    clean_text(evidence, 1000),
                    max(0.0, min(1.0, float(confidence or 0.0))),
                    clean_text(review_status, 40),
                    json_dumps(metadata),
                    now,
                    now,
                ),
            )
        return edge_id

    async def list_knowledge_edges(
        self,
        limit: int = 50,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        node: str = "",
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._list_knowledge_edges_sync,
            limit,
            scope,
            session_id,
            group_id,
            node,
        )

    def _list_knowledge_edges_sync(
        self,
        limit: int,
        scope: str,
        session_id: str,
        group_id: str,
        node: str,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if scope:
            where += " AND e.scope=?"
            params.append(clean_text(scope, 40))
        if session_id:
            where += " AND e.session_id=?"
            params.append(clean_text(session_id, 200))
        if group_id:
            where += " AND e.group_id=?"
            params.append(clean_text(group_id, 120))
        node = clean_text(node, 160)
        if node:
            where += " AND (s.label LIKE ? ESCAPE '\\' OR t.label LIKE ? ESCAPE '\\')"
            like = self._like_pattern(node)
            params.extend([like, like])
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    e.*,
                    s.node_type AS source_type,
                    s.label AS source_label,
                    t.node_type AS target_type,
                    t.label AS target_label
                FROM knowledge_edges e
                LEFT JOIN knowledge_nodes s ON s.id=e.source_node_id
                LEFT JOIN knowledge_nodes t ON t.id=e.target_node_id
                WHERE {where}
                ORDER BY e.updated_at DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["relation_type"] = normalize_knowledge_relation_type(item.get("relation_type"))
            results.append(item)
        return results

    async def query_knowledge_paths(
        self,
        terms: list[str],
        *,
        tag: str = "",
        node_type: str = "",
        memory_ids: list[str] | None = None,
        limit: int = 80,
        session_id: str = "",
        scope: str = "",
        group_id: str = "",
        user_id: str = "",
    ) -> list[dict[str, Any]]:
        """Return bounded one-hop graph paths for active memory reconstruction.

        This storage query intentionally does not decide visibility. Callers must
        resolve ``source_memory_id`` values to memories and apply the current ACL
        before exposing any returned evidence.
        """
        return await asyncio.to_thread(
            self._query_knowledge_paths_sync,
            terms,
            tag,
            node_type,
            memory_ids,
            limit,
            session_id,
            scope,
            group_id,
            user_id,
        )

    def _query_knowledge_paths_sync(
        self,
        terms: list[str],
        tag: str,
        node_type: str,
        memory_ids: list[str] | None,
        limit: int,
        session_id: str,
        scope: str,
        group_id: str,
        user_id: str,
    ) -> list[dict[str, Any]]:
        # Keep placeholder counts comfortably below SQLite's common variable
        # limit. Repeated tool calls provide traversal depth at the service layer.
        cleaned_terms: list[str] = []
        raw_terms = terms if isinstance(terms, list) else []
        for raw_term in raw_terms:
            term = clean_text(raw_term, 160).lower()
            if term and term not in cleaned_terms:
                cleaned_terms.append(term)
            if len(cleaned_terms) >= 32:
                break

        cleaned_memory_ids: list[str] = []
        raw_memory_ids = memory_ids if isinstance(memory_ids, list) else []
        for raw_memory_id in raw_memory_ids:
            memory_id = clean_text(raw_memory_id, 120)
            if memory_id and memory_id not in cleaned_memory_ids:
                cleaned_memory_ids.append(memory_id)
            if len(cleaned_memory_ids) >= 256:
                break

        tag = clean_text(tag, 80).lower()
        node_type = clean_text(node_type, 40).lower()
        session_id = clean_text(session_id, 200)
        scope = clean_text(scope, 40).lower()
        group_id = clean_text(group_id, 120)
        user_id = clean_text(user_id, 160)
        if not cleaned_terms and not tag and not node_type and not cleaned_memory_ids:
            return []

        def literal_like(value: str) -> str:
            escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            return f"%{escaped}%"

        clauses: list[str] = []
        params: list[Any] = []
        if cleaned_terms:
            term_clauses: list[str] = []
            for term in cleaned_terms:
                term_clauses.append(
                    "(lower(s.label) LIKE ? ESCAPE '\\' OR lower(t.label) LIKE ? ESCAPE '\\')"
                )
                pattern = literal_like(term)
                params.extend([pattern, pattern])
            clauses.append("(" + " OR ".join(term_clauses) + ")")
        if tag:
            tag_pattern = literal_like(tag)
            clauses.append(
                """
                (
                    lower(
                        CASE
                            WHEN json_valid(e.metadata)
                            THEN coalesce(CAST(json_extract(e.metadata, '$.associative_tag') AS TEXT), '')
                            ELSE ''
                        END
                    ) LIKE ? ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM json_each(
                            CASE WHEN json_valid(e.metadata) THEN e.metadata ELSE '{}' END,
                            '$.extra_associative_tags'
                        ) AS extra_tag
                        WHERE extra_tag.type = 'text' AND lower(extra_tag.value) LIKE ? ESCAPE '\\'
                    )
                    OR (lower(s.node_type)='tag' AND lower(s.label) LIKE ? ESCAPE '\\')
                    OR (lower(t.node_type)='tag' AND lower(t.label) LIKE ? ESCAPE '\\')
                )
                """
            )
            params.extend([tag_pattern, tag_pattern, tag_pattern, tag_pattern])
        if node_type:
            clauses.append("(lower(s.node_type)=? OR lower(t.node_type)=?)")
            params.extend([node_type, node_type])
        if cleaned_memory_ids:
            placeholders = ",".join("?" for _ in cleaned_memory_ids)
            clauses.append(f"e.source_memory_id IN ({placeholders})")
            params.extend(cleaned_memory_ids)

        try:
            bounded_limit = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            bounded_limit = 80

        # Prefer paths that are likely to survive the service-layer visibility
        # check. This keeps a dense, unrelated user's graph from consuming the
        # bounded scan budget before current-session evidence is considered.
        priority_cases: list[str] = []
        priority_params: list[Any] = []
        if session_id:
            priority_cases.append("WHEN e.session_id=? THEN 0")
            priority_params.append(session_id)
        if user_id:
            priority_cases.append("WHEN (m.subject_id=? OR m.object_id=?) THEN 1")
            priority_params.extend([user_id, user_id])
        if group_id:
            priority_cases.append("WHEN e.group_id=? THEN 2")
            priority_params.append(group_id)
        if scope:
            priority_cases.append("WHEN lower(e.scope)=? THEN 3")
            priority_params.append(scope)
        priority_order = (
            "CASE " + " ".join(priority_cases) + " ELSE 4 END, "
            if priority_cases
            else ""
        )
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    e.id AS edge_id,
                    e.source_memory_id,
                    e.source_node_id,
                    s.node_type AS source_type,
                    s.node_key AS source_key,
                    s.label AS source_label,
                    s.metadata AS source_metadata,
                    e.target_node_id,
                    t.node_type AS target_type,
                    t.node_key AS target_key,
                    t.label AS target_label,
                    t.metadata AS target_metadata,
                    e.relation_type,
                    e.evidence,
                    e.confidence,
                    e.review_status,
                    e.scope,
                    e.session_id,
                    e.group_id,
                    e.metadata AS edge_metadata,
                    e.created_at,
                    e.updated_at
                FROM knowledge_edges e
                JOIN knowledge_nodes s ON s.id=e.source_node_id
                JOIN knowledge_nodes t ON t.id=e.target_node_id
                LEFT JOIN memories m ON m.id=e.source_memory_id
                WHERE {' AND '.join(clauses)}
                ORDER BY {priority_order}e.confidence DESC, e.updated_at DESC, e.id ASC
                LIMIT ?
                """,
                params + priority_params + [bounded_limit],
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["relation_type"] = normalize_knowledge_relation_type(item.get("relation_type"))
            for key in ("source_metadata", "target_metadata", "edge_metadata"):
                parsed = json_loads(item.get(key), {})
                item[key] = parsed if isinstance(parsed, dict) else {}
            results.append(item)
        return results

    async def normalize_dynamic_knowledge_relations(
        self,
        *,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, int]:
        """Migrate legacy ``routes_to_{fact,topic,memory}_<hex>`` edges to canonical relation names."""
        return await asyncio.to_thread(
            self._normalize_dynamic_knowledge_relations_sync,
            batch_size,
            max_rows,
        )

    def _normalize_dynamic_knowledge_relations_sync(
        self,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, int]:
        safe_batch = max(16, min(2000, int(batch_size or 500)))
        if max_rows is None:
            unlimited = True
            limit_rows = 0
        else:
            parsed = int(max_rows)
            unlimited = parsed < 0
            limit_rows = max(0, parsed)
        scanned = 0
        normalized = 0
        merged = 0
        skipped = 0
        if not unlimited and limit_rows == 0:
            return {"scanned": 0, "normalized": 0, "merged": 0, "skipped": 0}
        last_rowid = 0
        while unlimited or scanned < limit_rows:
            take = safe_batch if unlimited else min(safe_batch, limit_rows - scanned)
            if take <= 0:
                break
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rid, id, source_node_id, target_node_id, relation_type,
                           source_memory_id, confidence, evidence, metadata, updated_at
                    FROM knowledge_edges
                    WHERE rowid > ?
                      AND (
                          relation_type LIKE 'routes!_to!_fact!_%' ESCAPE '!'
                          OR relation_type LIKE 'routes!_to!_topic!_%' ESCAPE '!'
                          OR relation_type LIKE 'routes!_to!_memory!_%' ESCAPE '!'
                      )
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rowid, take),
                ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["_rid"])
            scanned += len(rows)
            pending: list[tuple[Any, str, str]] = []
            for row in rows:
                raw_rel = clean_text(row["relation_type"], 60)
                match = _DYNAMIC_ROUTES_TO_RE.match(raw_rel) if raw_rel else None
                if not match:
                    skipped += 1
                    continue
                pending.append((row, match.group(1).lower(), match.group(2).lower()))
            if pending:
                with self._lock, self._transaction_sync():
                    for row, canonical_rel, suffix in pending:
                        edge_id = clean_text(row["id"], 120)
                        row = self._conn.execute(
                            "SELECT * FROM knowledge_edges WHERE id=? AND relation_type=?",
                            (edge_id, row["relation_type"]),
                        ).fetchone()
                        if row is None:
                            skipped += 1
                            continue
                        src = clean_text(row["source_node_id"], 120)
                        dst = clean_text(row["target_node_id"], 120)
                        mem_id = clean_text(row["source_memory_id"], 120)
                        existing = self._conn.execute(
                            """
                            SELECT id, confidence, metadata
                            FROM knowledge_edges
                            WHERE source_node_id=? AND target_node_id=?
                              AND relation_type=? AND source_memory_id=? AND id!=?
                            LIMIT 1
                            """,
                            (src, dst, canonical_rel, mem_id, edge_id),
                        ).fetchone()
                        if existing is not None:
                            keep_meta = json_loads(existing["metadata"], {})
                            if not isinstance(keep_meta, dict):
                                keep_meta = {}
                            old_meta = json_loads(row["metadata"], {})
                            if not isinstance(old_meta, dict):
                                old_meta = {}
                            _merge_association_tags(keep_meta, old_meta)
                            merged_conf = max(
                                float(existing["confidence"] or 0.0),
                                float(row["confidence"] or 0.0),
                            )
                            self._conn.execute(
                                "UPDATE knowledge_edges SET confidence=?, metadata=?, updated_at=? WHERE id=?",
                                (merged_conf, json_dumps(keep_meta), utc_now(), existing["id"]),
                            )
                            self._conn.execute("DELETE FROM knowledge_edges WHERE id=?", (edge_id,))
                            merged += 1
                        else:
                            meta = json_loads(row["metadata"], {})
                            if not isinstance(meta, dict):
                                meta = {}
                            if not meta.get("association_fingerprint"):
                                meta["association_fingerprint"] = suffix
                            self._conn.execute(
                                "UPDATE knowledge_edges SET relation_type=?, metadata=? WHERE id=?",
                                (canonical_rel, json_dumps(meta), edge_id),
                            )
                            normalized += 1
            if len(rows) < take:
                break
            time.sleep(0)
        return {
            "scanned": scanned,
            "normalized": normalized,
            "merged": merged,
            "skipped": skipped,
        }

    async def prune_archived_knowledge_edges(
        self,
        *,
        max_edges: int = 2000,
        prune_orphan_nodes: bool = True,
    ) -> dict[str, int]:
        """Remove cold knowledge edges referencing archived or deleted memories, plus orphaned nodes."""
        return await asyncio.to_thread(
            self._prune_archived_knowledge_edges_sync,
            max_edges,
            prune_orphan_nodes,
        )

    def _prune_archived_knowledge_edges_sync(
        self,
        max_edges: int = 2000,
        prune_orphan_nodes: bool = True,
    ) -> dict[str, int]:
        safe_limit = max(0, int(max_edges or 0))
        if safe_limit == 0:
            return {"deleted_edges": 0, "deleted_nodes": 0}
        with self._lock, self._transaction_sync():
            rows = self._conn.execute(
                """
                SELECT e.id, e.source_node_id, e.target_node_id
                FROM knowledge_edges e
                LEFT JOIN memories m ON m.id = e.source_memory_id
                WHERE e.source_memory_id != ''
                  AND (m.id IS NULL OR m.lifecycle = 'archived')
                ORDER BY e.updated_at ASC, e.id ASC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            if not rows:
                return {"deleted_edges": 0, "deleted_nodes": 0}
            edge_ids = [clean_text(r["id"], 120) for r in rows if clean_text(r["id"], 120)]
            candidate_nodes: set[str] = set()
            for r in rows:
                for nid in (r["source_node_id"], r["target_node_id"]):
                    cleaned = clean_text(nid, 120)
                    if cleaned:
                        candidate_nodes.add(cleaned)
            deleted_edges = 0
            for chunk in _chunk_sequence(edge_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                deleted_edges += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_edges WHERE id IN ({placeholders})",
                        chunk,
                    ).rowcount or 0
                )
            deleted_nodes = (
                self._delete_orphan_knowledge_nodes_sync(candidate_nodes)
                if prune_orphan_nodes and candidate_nodes
                else 0
            )
        return {"deleted_edges": deleted_edges, "deleted_nodes": deleted_nodes}

    async def related_knowledge_terms(
        self,
        terms: list[str],
        *,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        limit: int = 12,
    ) -> list[str]:
        return await asyncio.to_thread(
            self._related_knowledge_terms_sync,
            terms,
            scope,
            session_id,
            group_id,
            limit,
        )

    def _related_knowledge_terms_sync(
        self,
        terms: list[str],
        scope: str,
        session_id: str,
        group_id: str,
        limit: int,
    ) -> list[str]:
        cleaned_terms = [clean_text(term, 80).lower() for term in terms if clean_text(term, 80)]
        if not cleaned_terms:
            return []
        params: list[Any] = []
        scope = clean_text(scope, 40)
        session_id = clean_text(session_id, 200)
        group_id = clean_text(group_id, 120)
        scope_filter = ""
        if scope:
            scope_filter += " AND (n.scope='' OR n.scope=?)"
            params.append(scope)
        if session_id:
            scope_filter += " AND (n.session_id='' OR n.session_id=?)"
            params.append(session_id)
        if group_id:
            scope_filter += " AND (n.group_id='' OR n.group_id=?)"
            params.append(group_id)
        safe_limit = max(1, int(limit))
        trgm_query = ""
        like_terms = cleaned_terms
        if self._knowledge_trgm_enabled:
            # Trigram substring match equals LIKE '%term%' for terms with
            # >=3 alphanumeric characters. Terms containing punctuation or <3
            # chars (e.g. 2-char CJK words) stay on a separate UNION branch so
            # ``OR LIKE`` never disables the trigram virtual table scan.
            long_terms = [term for term in cleaned_terms if len(term) >= 3 and term.isalnum()]
            like_terms = [term for term in cleaned_terms if term not in long_terms]
            if long_terms:
                trgm_query = " OR ".join(self._quote_fts_term(term) for term in long_terms)
        branches: list[str] = []
        branch_params: list[Any] = []
        if trgm_query:
            branches.append(
                f"""
                SELECT id, label, updated_at FROM (
                    SELECT n.id, n.label, n.updated_at
                    FROM knowledge_nodes n
                    WHERE n.rowid IN (
                        SELECT rowid FROM knowledge_label_trgm WHERE knowledge_label_trgm MATCH ?
                    ) {scope_filter}
                    ORDER BY n.updated_at DESC
                    LIMIT ?
                )
                """
            )
            branch_params.extend([trgm_query, *params, safe_limit])
        if like_terms:
            like_sql = " OR ".join(["lower(n.label) LIKE ? ESCAPE '\\'" for _ in like_terms])
            branches.append(
                f"""
                SELECT id, label, updated_at FROM (
                    SELECT n.id, n.label, n.updated_at
                    FROM knowledge_nodes n
                    WHERE ({like_sql}) {scope_filter}
                    ORDER BY n.updated_at DESC
                    LIMIT ?
                )
                """
            )
            branch_params.extend(self._like_pattern(term) for term in like_terms)
            branch_params.extend([*params, safe_limit])
        if not branches:
            return []
        with self._read_conn_sync() as conn:
            if len(branches) == 1:
                matched = conn.execute(branches[0], branch_params).fetchall()
            else:
                union_sql = " UNION ".join(branches)
                matched = conn.execute(
                    f"""
                    SELECT id, label
                    FROM ({union_sql})
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    [*branch_params, safe_limit],
                ).fetchall()
            matched_ids = [str(row["id"]) for row in matched]
            labels = [clean_text(row["label"], 80) for row in matched]
            if not matched_ids:
                return labels[:limit]
            placeholders = ",".join("?" for _ in matched_ids)
            edge_cap = max(8, int(limit) * 4)
            related = conn.execute(
                f"""
                WITH neighbor_edges AS (
                    SELECT target_node_id AS node_id, updated_at
                    FROM knowledge_edges
                    WHERE source_node_id IN ({placeholders})
                    UNION ALL
                    SELECT source_node_id AS node_id, updated_at
                    FROM knowledge_edges
                    WHERE target_node_id IN ({placeholders})
                ),
                top_neighbors AS (
                    SELECT node_id, MAX(updated_at) AS latest_at
                    FROM neighbor_edges
                    GROUP BY node_id
                    ORDER BY latest_at DESC
                    LIMIT ?
                )
                SELECT n.label
                FROM top_neighbors tn
                JOIN knowledge_nodes n ON n.id = tn.node_id
                ORDER BY tn.latest_at DESC
                LIMIT ?
                """,
                matched_ids + matched_ids + [edge_cap, max(1, int(limit))],
            ).fetchall()
        for row in related:
            label = clean_text(row["label"], 80)
            if label and label.lower() not in cleaned_terms and label not in labels:
                labels.append(label)
            if len(labels) >= limit:
                break
        return labels[:limit]

    async def add_timeline_event(
        self,
        *,
        event_type: str,
        session_id: str,
        scope: str,
        subject_id: str,
        object_id: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        occurred_at: str = "",
        summarized_at: str = "",
    ) -> str:
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._add_timeline_event_sync,
            event_type,
            session_id,
            scope,
            subject_id,
            object_id,
            content,
            metadata or {},
            occurred_at,
            summarized_at,
        )

    _TIMELINE_DISPLAY_BACKFILL_KEYS = (
        "sender_name",
        "participant_user_id",
        "participant_user_name",
        "source_group_id",
        "source_group_name",
        "reply_chain",
    )

    @staticmethod
    def _sanitize_timeline_metadata_dict(metadata: Any) -> dict[str, Any]:
        """Sanitize bloated Group object dumps in timeline metadata without touching ownership fields."""
        if not isinstance(metadata, dict):
            return {}
        cleaned = dict(metadata)
        for key in ("source_group_name", "group_name"):
            if key not in cleaned:
                continue
            val = cleaned.get(key)
            if isinstance(val, str):
                if is_bloated_group_name_dump(val):
                    fixed = sanitize_group_name(val)
                    if fixed:
                        cleaned[key] = fixed
                    else:
                        cleaned.pop(key, None)
            elif val is not None and not isinstance(val, (int, float, bool)):
                fixed = sanitize_group_name(val)
                if fixed:
                    cleaned[key] = fixed
                else:
                    cleaned.pop(key, None)
        return cleaned

    def _backfill_timeline_display_metadata_in_tx(
        self,
        row_id: str,
        raw_existing_meta: Any,
        incoming_metadata: dict[str, Any],
    ) -> bool:
        """Fill missing display metadata on a deduplicated timeline row without touching capture fields."""
        if not row_id or not isinstance(incoming_metadata, dict):
            return False
        incoming_clean = self._sanitize_timeline_metadata_dict(incoming_metadata)
        existing_meta = (
            dict(raw_existing_meta)
            if isinstance(raw_existing_meta, dict)
            else json_loads(raw_existing_meta, {})
        )
        if not isinstance(existing_meta, dict):
            existing_meta = {}
        changed = False
        for key in self._TIMELINE_DISPLAY_BACKFILL_KEYS:
            incoming_val = incoming_clean.get(key)
            if incoming_val in ("", None, [], {}):
                continue
            if existing_meta.get(key) in ("", None, [], {}):
                existing_meta[key] = incoming_val
                changed = True
        if not changed:
            return False
        self._conn.execute(
            "UPDATE timeline SET metadata=? WHERE id=?",
            (json_dumps(redact_sensitive_value(existing_meta)), row_id),
        )
        return True

    async def backfill_timeline_display_metadata(
        self,
        row_id: str,
        incoming_metadata: dict[str, Any],
    ) -> bool:
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._backfill_timeline_display_metadata_sync,
            clean_text(row_id, 160),
            incoming_metadata or {},
        )

    def _backfill_timeline_display_metadata_sync(
        self,
        row_id: str,
        incoming_metadata: dict[str, Any],
    ) -> bool:
        if not row_id or not isinstance(incoming_metadata, dict):
            return False
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT metadata FROM timeline WHERE id=?",
                    (row_id,),
                ).fetchone()
                if not row:
                    return False
                return self._backfill_timeline_display_metadata_in_tx(
                    row_id, row["metadata"], incoming_metadata,
                )

    def _add_timeline_event_sync(
        self,
        event_type: str,
        session_id: str,
        scope: str,
        subject_id: str,
        object_id: str,
        content: str,
        metadata: dict[str, Any],
        occurred_at: str,
        summarized_at: str = "",
    ) -> str:
        now = utc_now()
        content = redact_sensitive_text(clean_text(content, 4000))
        metadata = redact_sensitive_value(self._sanitize_timeline_metadata_dict(metadata))
        # 归属从 metadata 推导：service 写事件时统一塞了 owner_bot_id，
        # 这里落成独立列，供查询按 bot 过滤（缺省 '' 表示旧数据/公共）。
        owner_bot_id = clean_text(metadata.get("owner_bot_id"), 120)
        row_id = new_id("tl")
        event_type = clean_text(event_type, 80)
        session_id = clean_text(session_id, 200)
        subject_id = clean_text(subject_id, 120)
        object_id_clean = clean_text(object_id, 120)
        message_id = clean_text(metadata.get("message_id"), 120)
        platform_key = clean_text(metadata.get("platform"), 80).lower()
        persona_key = clean_text(metadata.get("persona_id"), 96)
        dedupe_key = (
            stable_fingerprint("timeline", event_type, platform_key, session_id, subject_id, message_id)
            if message_id
            else ""
        )
        with self._lock:
            with self._transaction_sync():
                from .message_sources import suppressed
                if suppressed(self._conn, source_id=row_id, event_type=event_type, scope=clean_text(scope, 40),
                              session_id=session_id, subject_id=subject_id, object_id=object_id_clean,
                              message_id=message_id, metadata=metadata):
                    return ""
                if message_id:
                    match_clauses = [
                        "event_type=?",
                        "session_id=?",
                        "subject_id=?",
                        "message_id=?",
                    ]
                    match_params: list[Any] = [event_type, session_id, subject_id, message_id]
                    if object_id_clean:
                        match_clauses.append("object_id=?")
                        match_params.append(object_id_clean)
                    if owner_bot_id:
                        match_clauses.append("(bot_id='' OR bot_id=?)")
                        match_params.append(owner_bot_id)
                    if platform_key:
                        match_clauses.append(
                            "LOWER(COALESCE(CASE WHEN json_valid(metadata) "
                            "THEN json_extract(metadata, '$.platform') ELSE '' END, '')) IN ('', ?)"
                        )
                        match_params.append(platform_key)
                    if persona_key and persona_key != "legacy":
                        match_clauses.append(
                            "COALESCE(CASE WHEN json_valid(metadata) "
                            "THEN json_extract(metadata, '$.persona_id') ELSE '' END, '') IN ('', 'legacy', ?)"
                        )
                        match_params.append(persona_key)
                    existing_msg = self._conn.execute(
                        f"SELECT id, metadata FROM timeline WHERE {' AND '.join(match_clauses)} LIMIT 1",
                        match_params,
                    ).fetchone()
                    if existing_msg:
                        existing_id = clean_text(existing_msg["id"], 120)
                        self._backfill_timeline_display_metadata_in_tx(
                            existing_id, existing_msg["metadata"], metadata,
                        )
                        return existing_id
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO timeline(
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, metadata, message_id, dedupe_key,
                        occurred_at, created_at, summarized_at,
                        retention_class, import_batch_id, source_sequence, bot_id
                    )
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        row_id,
                        event_type,
                        session_id,
                        clean_text(scope, 40),
                        subject_id,
                        clean_text(object_id, 120),
                        clean_text(content, 4000),
                        json_dumps(metadata),
                        message_id,
                        dedupe_key,
                        occurred_at or now,
                        now,
                        clean_text(summarized_at, 160),
                        clean_text(metadata.get("retention_class"), 40) or "normal",
                        clean_text(metadata.get("import_batch_id"), 120),
                        max(0, int(metadata.get("source_sequence") or 0)),
                        owner_bot_id,
                    ),
                )
                if cur.rowcount == 0 and dedupe_key:
                    existing = self._conn.execute(
                        "SELECT id FROM timeline WHERE dedupe_key=?",
                        (dedupe_key,),
                    ).fetchone()
                    if existing:
                        return clean_text(existing["id"], 120)
                # A governance tombstone can suppress an insert. Never return
                # the uncommitted random ID as a successful capture receipt.
                if cur.rowcount == 0:
                    return ""
        return row_id

    async def add_historical_timeline_events(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        inserted, _ = await asyncio.to_thread(self._add_historical_timeline_events_sync, rows)
        return inserted

    async def add_historical_timeline_events_with_status(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[dict[str, str], set[str]]:
        return await asyncio.to_thread(self._add_historical_timeline_events_sync, rows)

    def _add_historical_timeline_events_sync(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[dict[str, str], set[str]]:
        now = utc_now()
        inserted: dict[str, str] = {}
        newly_inserted: set[str] = set()
        with self._lock:
            with self._transaction_sync():
                for raw in rows:
                    if not isinstance(raw, dict):
                        continue
                    event_type = clean_text(raw.get("event_type"), 80)
                    session_id = clean_text(raw.get("session_id"), 200)
                    subject_id = clean_text(raw.get("subject_id"), 120)
                    message_id = clean_text(raw.get("message_id"), 120)
                    if not event_type or not session_id or not subject_id or not message_id:
                        continue
                    dedupe_key = stable_fingerprint("timeline", event_type, session_id, subject_id, message_id)
                    row_id = clean_text(raw.get("id"), 120) or new_id("tl")
                    metadata = (
                        self._sanitize_timeline_metadata_dict(raw.get("metadata"))
                        if isinstance(raw.get("metadata"), dict)
                        else {}
                    )
                    owner_bot_id = clean_text(metadata.get("owner_bot_id"), 120)
                    from .message_sources import suppressed
                    if suppressed(self._conn, source_id=row_id, event_type=event_type,
                                  scope=clean_text(raw.get("scope"), 40), session_id=session_id, subject_id=subject_id,
                                  object_id=clean_text(raw.get("object_id"), 120), message_id=message_id,
                                  metadata=redact_sensitive_value(metadata)):
                        continue
                    cursor = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO timeline(
                            id, event_type, session_id, scope, subject_id, object_id,
                            content, metadata, message_id, dedupe_key,
                            occurred_at, created_at, summarized_at,
                            retention_class, import_batch_id, source_sequence, bot_id
                        )
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?, '',?,?,?,?)
                        """,
                        (
                            row_id,
                            event_type,
                            session_id,
                            clean_text(raw.get("scope"), 40),
                            subject_id,
                            clean_text(raw.get("object_id"), 120),
                            clean_text(redact_sensitive_text(raw.get("content")), 4000),
                            json_dumps(redact_sensitive_value(metadata)),
                            message_id,
                            dedupe_key,
                            clean_text(raw.get("occurred_at"), 80) or now,
                            now,
                            clean_text(raw.get("retention_class"), 40) or "historical_archive",
                            clean_text(raw.get("import_batch_id"), 120),
                            max(0, int(raw.get("source_sequence") or 0)),
                            owner_bot_id,
                        ),
                    )
                    if cursor.rowcount > 0:
                        newly_inserted.add(message_id)
                    existing = self._conn.execute(
                        "SELECT id FROM timeline WHERE dedupe_key=?",
                        (dedupe_key,),
                    ).fetchone()
                    if existing:
                        inserted[message_id] = clean_text(existing["id"], 120)
        return inserted, newly_inserted

    async def upsert_chat_import_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._upsert_chat_import_batch_sync, payload)

    def _upsert_chat_import_batch_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        batch_id = clean_text(payload.get("id"), 120)
        if not batch_id:
            raise ValueError("chat import batch id is required")
        now = utc_now()
        json_fields = {"speaker_map", "options", "stats"}
        payload = redact_sensitive_value(payload)
        values: dict[str, Any] = {
            "id": batch_id,
            "upload_id": clean_text(payload.get("upload_id"), 120),
            "source_name": clean_text(payload.get("source_name"), 240),
            "source_hash": clean_text(payload.get("source_hash"), 120),
            "state": clean_text(payload.get("state"), 40) or "prepared",
            "session_id": clean_text(payload.get("session_id"), 200),
            "scope": clean_text(payload.get("scope"), 40) or "private",
            "platform": clean_text(payload.get("platform"), 40),
            "user_id": clean_text(payload.get("user_id"), 120),
            "user_name": clean_text(payload.get("user_name"), 120),
            "bot_id": clean_text(payload.get("bot_id"), 120),
            "bot_name": clean_text(payload.get("bot_name"), 120),
            "speaker_map": payload.get("speaker_map") if isinstance(payload.get("speaker_map"), dict) else {},
            "options": payload.get("options") if isinstance(payload.get("options"), dict) else {},
            "stats": payload.get("stats") if isinstance(payload.get("stats"), dict) else {},
            "checkpoint_segment": max(0, int(payload.get("checkpoint_segment") or 0)),
            "total_segments": max(0, int(payload.get("total_segments") or 0)),
            "completed_segments": max(0, int(payload.get("completed_segments") or 0)),
            "summary_memory_count": max(0, int(payload.get("summary_memory_count") or 0)),
            "important_event_count": max(0, int(payload.get("important_event_count") or 0)),
            "relationship_observation_count": max(0, int(payload.get("relationship_observation_count") or 0)),
            "backup_path": clean_text(payload.get("backup_path"), 2000),
            "error": clean_text(redact_sensitive_text(payload.get("error")), 1000),
            "created_at": clean_text(payload.get("created_at"), 80) or now,
            "updated_at": now,
        }
        columns = list(values)
        db_values = [json_dumps(values[name]) if name in json_fields else values[name] for name in columns]
        updates = ",".join(f"{name}=excluded.{name}" for name in columns if name not in {"id", "created_at"})
        with self._lock:
            with self._transaction_sync():
                self._conn.execute(
                    f"INSERT INTO chat_import_batches({','.join(columns)}) VALUES({','.join('?' for _ in columns)}) "
                    f"ON CONFLICT(id) DO UPDATE SET {updates}",
                    db_values,
                )
        return self._get_chat_import_batch_sync(batch_id) or {}

    async def get_chat_import_batch(self, batch_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._get_chat_import_batch_sync, batch_id)

    def _get_chat_import_batch_sync(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chat_import_batches WHERE id=?",
                (clean_text(batch_id, 120),),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        for key in ("speaker_map", "options", "stats"):
            result[key] = json_loads(result.get(key), {})
        return result

    async def list_chat_import_batches(self, limit: int | None = 20) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_chat_import_batches_sync, limit)

    def _list_chat_import_batches_sync(self, limit: int | None) -> list[dict[str, Any]]:
        with self._lock:
            if limit is None:
                rows = self._conn.execute(
                    "SELECT * FROM chat_import_batches ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM chat_import_batches ORDER BY updated_at DESC LIMIT ?",
                    (max(1, min(1000, int(limit or 20))),),
                ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for key in ("speaker_map", "options", "stats"):
                item[key] = json_loads(item.get(key), {})
            results.append(item)
        return results

    async def update_chat_import_batch(self, batch_id: str, **changes: Any) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._update_chat_import_batch_sync, batch_id, changes)

    def _update_chat_import_batch_sync(self, batch_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "state", "checkpoint_segment", "total_segments", "completed_segments",
            "summary_memory_count", "important_event_count", "relationship_observation_count",
            "stats", "options", "speaker_map", "backup_path", "error",
        }
        json_fields = {"stats", "options", "speaker_map"}
        selected = redact_sensitive_value(
            {key: value for key, value in changes.items() if key in allowed}
        )
        if not selected:
            return self._get_chat_import_batch_sync(batch_id)
        selected["updated_at"] = utc_now()
        clauses = ",".join(f"{key}=?" for key in selected)
        params = [json_dumps(value) if key in json_fields else value for key, value in selected.items()]
        params.append(clean_text(batch_id, 120))
        with self._lock:
            with self._transaction_sync():
                self._conn.execute(f"UPDATE chat_import_batches SET {clauses} WHERE id=?", params)
        return self._get_chat_import_batch_sync(batch_id)

    async def replace_chat_import_segments(self, batch_id: str, segments: list[dict[str, Any]]) -> int:
        return await asyncio.to_thread(self._replace_chat_import_segments_sync, batch_id, segments)

    def _replace_chat_import_segments_sync(self, batch_id: str, segments: list[dict[str, Any]]) -> int:
        batch_id = clean_text(batch_id, 120)
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                self._conn.execute("DELETE FROM chat_import_segments WHERE batch_id=?", (batch_id,))
                for raw in segments:
                    self._conn.execute(
                        """
                        INSERT INTO chat_import_segments(
                            id,batch_id,segment_index,start_at,end_at,local_date,message_ids,
                            transcript,char_count,turn_count,status,attempts,result,
                            summary_memory_id,error,created_at,updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            clean_text(raw.get("id"), 120), batch_id, max(0, int(raw.get("segment_index") or 0)),
                            clean_text(raw.get("start_at"), 80), clean_text(raw.get("end_at"), 80),
                            clean_text(raw.get("local_date"), 20), json_dumps(raw.get("message_ids") or []),
                            redact_sensitive_text(raw.get("transcript")), max(0, int(raw.get("char_count") or 0)),
                            max(0, int(raw.get("turn_count") or 0)), clean_text(raw.get("status"), 30) or "pending",
                            max(0, int(raw.get("attempts") or 0)), json_dumps(redact_sensitive_value(raw.get("result") or {})),
                            clean_text(raw.get("summary_memory_id"), 120),
                            clean_text(redact_sensitive_text(raw.get("error")), 1000), now, now,
                        ),
                    )
        return len(segments)

    async def chat_import_segments(self, batch_id: str, *, statuses: set[str] | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._chat_import_segments_sync, batch_id, statuses)

    def _chat_import_segments_sync(self, batch_id: str, statuses: set[str] | None) -> list[dict[str, Any]]:
        params: list[Any] = [clean_text(batch_id, 120)]
        where = "batch_id=?"
        normalized = sorted({clean_text(item, 30) for item in (statuses or set()) if clean_text(item, 30)})
        if normalized:
            where += f" AND status IN ({','.join('?' for _ in normalized)})"
            params.extend(normalized)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM chat_import_segments WHERE {where} ORDER BY segment_index ASC",
                params,
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["message_ids"] = json_loads(item.get("message_ids"), [])
            item["result"] = json_loads(item.get("result"), {})
            results.append(item)
        return results

    async def update_chat_import_segment(self, segment_id: str, **changes: Any) -> bool:
        return await asyncio.to_thread(self._update_chat_import_segment_sync, segment_id, changes)

    def _update_chat_import_segment_sync(self, segment_id: str, changes: dict[str, Any]) -> bool:
        allowed = {"status", "attempts", "result", "summary_memory_id", "error"}
        selected = redact_sensitive_value(
            {key: value for key, value in changes.items() if key in allowed}
        )
        if not selected:
            return False
        selected["updated_at"] = utc_now()
        clauses = ",".join(f"{key}=?" for key in selected)
        params = [json_dumps(value) if key == "result" else value for key, value in selected.items()]
        params.append(clean_text(segment_id, 120))
        with self._lock:
            cur = self._conn.execute(f"UPDATE chat_import_segments SET {clauses} WHERE id=?", params)
            self._conn.commit()
        return cur.rowcount > 0

    async def rollback_chat_import_batch(self, batch_id: str) -> dict[str, int]:
        return await asyncio.to_thread(self._rollback_chat_import_batch_sync, batch_id)

    async def chat_import_memory_counts(self, batch_id: str) -> dict[str, int]:
        return await asyncio.to_thread(self._chat_import_memory_counts_sync, batch_id)

    def _chat_import_memory_counts_sync(self, batch_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT memory_type, COUNT(*) AS count FROM memories WHERE import_batch_id=? GROUP BY memory_type",
                (clean_text(batch_id, 120),),
            ).fetchall()
        result = {clean_text(row["memory_type"], 80): int(row["count"] or 0) for row in rows}
        result["total"] = sum(result.values())
        return result

    async def chat_import_rebind_target_exists(
        self,
        *,
        batch_id: str,
        session_id: str,
        user_id: str,
        bot_id: str,
    ) -> bool:
        return await asyncio.to_thread(
            self._private_memory_context_exists_sync,
            session_id,
            user_id,
            bot_id,
            batch_id,
        )

    async def private_memory_context_exists(
        self,
        *,
        session_id: str,
        user_id: str,
        bot_id: str,
        exclude_import_batch_id: str = "",
    ) -> bool:
        return await asyncio.to_thread(
            self._private_memory_context_exists_sync,
            session_id,
            user_id,
            bot_id,
            exclude_import_batch_id,
        )

    def _private_memory_context_exists_sync(
        self,
        session_id: str,
        user_id: str,
        bot_id: str,
        exclude_import_batch_id: str = "",
    ) -> bool:
        return self._private_memory_context_row_sync(
            session_id,
            user_id,
            bot_id,
            exclude_import_batch_id,
        ) is not None

    def _private_memory_context_row_sync(
        self,
        session_id: str,
        user_id: str,
        bot_id: str,
        exclude_import_batch_id: str = "",
    ) -> sqlite3.Row | None:
        session_id = clean_text(session_id, 200)
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        exclude_import_batch_id = clean_text(exclude_import_batch_id, 120)
        if not session_id or not user_id or not bot_id:
            return None
        exclude_clause = ""
        params: list[Any] = [session_id]
        if exclude_import_batch_id:
            exclude_clause = "AND COALESCE(import_batch_id, '')!=?"
            params.append(exclude_import_batch_id)
        params.extend([user_id, user_id, bot_id, bot_id, bot_id])
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE scope='private' AND session_id=?
                  {exclude_clause}
                  AND (
                    (subject_kind='user' AND subject_id=?)
                    OR (object_kind='user' AND object_id=?)
                  )
                  AND (
                    (subject_kind='bot' AND subject_id=?)
                    OR (object_kind='bot' AND object_id=?)
                    OR CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), '')
                        ELSE ''
                       END=?
                  )
                ORDER BY
                  CASE WHEN COALESCE(import_batch_id, '')='' THEN 0 ELSE 1 END,
                  {_memory_time_sql()} DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        return row

    async def rebind_chat_import_batch(
        self,
        *,
        batch_id: str,
        session_id: str,
        platform: str,
        user_id: str,
        user_name: str = "",
        bot_id: str,
        bot_name: str = "",
        backup_path: str = "",
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._rebind_chat_import_batch_sync,
            batch_id,
            session_id,
            platform,
            user_id,
            user_name,
            bot_id,
            bot_name,
            backup_path,
        )

    def _rebind_chat_import_batch_sync(
        self,
        batch_id: str,
        session_id: str,
        platform: str,
        user_id: str,
        user_name: str,
        bot_id: str,
        bot_name: str,
        backup_path: str,
    ) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        session_id = clean_text(session_id, 200)
        platform = clean_text(platform, 40)
        user_id = clean_text(user_id, 120)
        user_name = clean_text(user_name, 120)
        bot_id = clean_text(bot_id, 120)
        bot_name = clean_text(bot_name, 120)
        backup_path = clean_text(backup_path, 2000)
        if not batch_id or not session_id or not platform or not user_id or not bot_id:
            raise ValueError("批次、用户、会话、Bot 和平台均不能为空")
        if user_id == bot_id:
            raise ValueError("目标用户 ID 和 Bot ID 不能相同")
        parsed_scope, parsed_target = parse_scope_from_session(session_id)
        if parsed_scope != "private" or clean_text(parsed_target, 120) != user_id:
            raise ValueError("目标用户 ID 与私聊会话不一致")
        session_platform = clean_text(session_id.split(":", 1)[0], 40) if ":" in session_id else ""
        if session_platform and session_platform.casefold() != platform.casefold():
            raise ValueError("目标平台与私聊会话不一致")

        counts = {
            "memories": 0,
            "timeline": 0,
            "embeddings_removed": 0,
            "relationships": 0,
            "relationships_merged": 0,
            "knowledge_edges_removed": 0,
            "knowledge_nodes_removed": 0,
            "batch": 0,
        }
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                batch_row = self._conn.execute(
                    "SELECT * FROM chat_import_batches WHERE id=?",
                    (batch_id,),
                ).fetchone()
                if batch_row is None:
                    raise ValueError("导入批次不存在")
                state = clean_text(batch_row["state"], 40)
                if state not in {"completed", "completed_with_warnings"}:
                    raise ValueError("仅已完成的导入批次可以修正归属")
                if clean_text(batch_row["scope"], 40) != "private":
                    raise ValueError("仅私聊历史导入支持修正归属")
                old_session_id = clean_text(batch_row["session_id"], 200)
                old_user_id = clean_text(batch_row["user_id"], 120)
                old_bot_id = clean_text(batch_row["bot_id"], 120)
                if (old_session_id, old_user_id, old_bot_id) == (session_id, user_id, bot_id):
                    raise ValueError("当前批次已经属于所选私聊，无需重复修正")
                target_context = self._private_memory_context_row_sync(
                    session_id,
                    user_id,
                    bot_id,
                    batch_id,
                )
                if target_context is None:
                    raise ValueError("目标私聊上下文不存在，或用户、Bot 与所选会话不一致")

                old_target = {
                    "session_id": old_session_id,
                    "platform": clean_text(batch_row["platform"], 40),
                    "user_id": old_user_id,
                    "user_name": clean_text(batch_row["user_name"], 120),
                    "bot_id": old_bot_id,
                    "bot_name": clean_text(batch_row["bot_name"], 120),
                }
                matched_user_name = ""
                matched_bot_name = ""
                for prefix in ("subject", "object"):
                    kind = clean_text(target_context[f"{prefix}_kind"], 40)
                    entity_id = clean_text(target_context[f"{prefix}_id"], 120)
                    name = clean_text(target_context[f"{prefix}_name"], 120)
                    if kind == "user" and entity_id == user_id:
                        matched_user_name = name or matched_user_name
                    elif kind == "bot" and entity_id == bot_id:
                        matched_bot_name = name or matched_bot_name
                new_target = {
                    "session_id": session_id,
                    "platform": platform,
                    "user_id": user_id,
                    "user_name": user_name or matched_user_name or old_target["user_name"],
                    "bot_id": bot_id,
                    "bot_name": bot_name or matched_bot_name or old_target["bot_name"],
                }

                speaker_map = json_loads(batch_row["speaker_map"], {})
                if not isinstance(speaker_map, dict):
                    speaker_map = {}
                roles_by_id: dict[str, set[str]] = {}
                roles_by_name: dict[str, set[str]] = {}

                def identity_forms(value: Any) -> set[str]:
                    text = clean_text(value, 160).casefold()
                    if not text:
                        return set()
                    forms = {text}
                    forms.update(
                        clean_text(inner, 160).casefold()
                        for inner in re.findall(r"[（(\[【]([^）)\]】]+)[）)\]】]", text)
                    )
                    forms.add(re.sub(r"[（(\[【][^）)\]】]*[）)\]】]", "", text).strip())
                    forms.update(
                        part.strip()
                        for part in re.split(r"[\s/|,，、;；:：]+", text)
                        if part.strip()
                    )
                    return {item for item in forms if item}

                for mapped_role, mapped_id, mapped_name in (
                    ("user", old_target["user_id"], old_target["user_name"]),
                    ("bot", old_target["bot_id"], old_target["bot_name"]),
                ):
                    if mapped_id:
                        roles_by_id.setdefault(mapped_id, set()).add(mapped_role)
                    for form in identity_forms(mapped_name):
                        roles_by_name.setdefault(form, set()).add(mapped_role)

                for speaker, mapping in speaker_map.items():
                    if not isinstance(mapping, dict):
                        continue
                    mapped_role = clean_text(mapping.get("role"), 20)
                    if mapped_role not in {"user", "bot"}:
                        continue
                    for mapped_id in (
                        mapping.get("source_entity_id"),
                        mapping.get("entity_id"),
                    ):
                        normalized_id = clean_text(mapped_id, 120)
                        if normalized_id:
                            roles_by_id.setdefault(normalized_id, set()).add(mapped_role)
                    for mapped_name in (speaker, mapping.get("display_name")):
                        for form in identity_forms(mapped_name):
                            roles_by_name.setdefault(form, set()).add(mapped_role)

                def binding_metadata(raw: Any) -> dict[str, Any]:
                    metadata = json_loads(raw, {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    original = metadata.get("original_import_target")
                    if not isinstance(original, dict):
                        metadata["original_import_target"] = dict(old_target)
                    metadata["current_import_target"] = dict(new_target)
                    metadata["identity_rebound_at"] = now
                    return metadata

                memory_rows = self._conn.execute(
                    "SELECT * FROM memories WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                timeline_rows = self._conn.execute(
                    "SELECT * FROM timeline WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                if not memory_rows and not timeline_rows:
                    raise ValueError("该导入批次没有可修正的记忆或历史消息")
                memory_ids = [clean_text(row["id"], 120) for row in memory_rows]

                def rebound_entity(row: sqlite3.Row, prefix: str) -> tuple[str, str, str, str]:
                    kind = clean_text(row[f"{prefix}_kind"], 40)
                    entity_id = clean_text(row[f"{prefix}_id"], 120)
                    name = clean_text(row[f"{prefix}_name"], 80)
                    role_key = f"{prefix}_role"
                    role = clean_text(row[role_key], 80) if role_key in row.keys() else ""
                    if kind == "user" or (old_target["user_id"] and entity_id == old_target["user_id"]):
                        return kind or "user", user_id, new_target["user_name"] or name, role
                    if kind == "bot" or (old_target["bot_id"] and entity_id == old_target["bot_id"]):
                        return kind or "bot", bot_id, new_target["bot_name"] or name, role
                    inferred_roles = set(roles_by_id.get(entity_id, set()))
                    row_metadata = json_loads(row["metadata"], {}) if "metadata" in row.keys() else {}
                    if not isinstance(row_metadata, dict):
                        row_metadata = {}
                    fallback_name = row_metadata.get("actor" if prefix == "subject" else "object")
                    for candidate_name in (name, fallback_name):
                        for form in identity_forms(candidate_name):
                            inferred_roles.update(roles_by_name.get(form, set()))
                    if len(inferred_roles) == 1:
                        inferred_role = next(iter(inferred_roles))
                        if inferred_role == "user":
                            return "user", user_id, new_target["user_name"] or name, role
                        return "bot", bot_id, new_target["bot_name"] or name, role
                    return kind, entity_id, name, role

                for row in memory_rows:
                    subject = rebound_entity(row, "subject")
                    object_ref = rebound_entity(row, "object")
                    metadata = binding_metadata(row["metadata"])
                    metadata["owner_bot_id"] = bot_id
                    atom = self._memory_atom_record_for_row(
                        row,
                        subject_kind=subject[0],
                        subject_id=subject[1],
                        subject_name=subject[2],
                        subject_role=subject[3],
                        object_kind=object_ref[0],
                        object_id=object_ref[1],
                        object_name=object_ref[2],
                        object_role=object_ref[3],
                        scope="private",
                        session_id=session_id,
                        platform=platform,
                        group_id="",
                        metadata=json_dumps(metadata),
                        owner_bot_id=bot_id,
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET subject_kind=?, subject_id=?, subject_name=?, subject_role=?,
                            object_kind=?, object_id=?, object_name=?, object_role=?,
                            scope='private', session_id=?, platform=?, group_id='',
                            metadata=?, owner_bot_id=?, canonical_key=?,
                            content_fingerprint=?, updated_at=?
                        WHERE id=? AND import_batch_id=?
                        """,
                        (
                            *subject,
                            *object_ref,
                            session_id,
                            platform,
                            json_dumps(metadata),
                            atom.owner_bot_id,
                            atom.canonical_key,
                            atom.content_fingerprint,
                            now,
                            row["id"],
                            batch_id,
                        ),
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed)
                    counts["memories"] += 1

                if memory_ids:
                    relationship_rows: list[Any] = []
                    for chunk in _chunk_sequence(memory_ids, SQLITE_IN_CHUNK_SIZE):
                        placeholders = ",".join("?" for _ in chunk)
                        relationship_rows.extend(
                            self._conn.execute(
                                f"SELECT * FROM relationship_edges WHERE source_memory_id IN ({placeholders})",
                                chunk,
                            ).fetchall()
                        )
                    for row in relationship_rows:
                        subject = rebound_entity(row, "subject")
                        object_ref = rebound_entity(row, "object")
                        collision = self._conn.execute(
                            """
                            SELECT id FROM relationship_edges
                            WHERE subject_kind=? AND subject_id=? AND object_kind=? AND object_id=?
                              AND relation_type=? AND scope='private' AND session_id=? AND id!=?
                            LIMIT 1
                            """,
                            (
                                subject[0], subject[1], object_ref[0], object_ref[1],
                                row["relation_type"], session_id, row["id"],
                            ),
                        ).fetchone()
                        if collision:
                            self._conn.execute("DELETE FROM relationship_edges WHERE id=?", (row["id"],))
                            counts["relationships_merged"] += 1
                            continue
                        metadata = binding_metadata(row["metadata"])
                        metadata["owner_bot_id"] = bot_id
                        metadata["participant_user_id"] = user_id
                        self._conn.execute(
                            """
                            UPDATE relationship_edges
                            SET subject_kind=?, subject_id=?, subject_name=?,
                                object_kind=?, object_id=?, object_name=?,
                                scope='private', session_id=?, group_id='', metadata=?, updated_at=?
                            WHERE id=? AND source_memory_id=?
                            """,
                            (
                                subject[0], subject[1], subject[2],
                                object_ref[0], object_ref[1], object_ref[2],
                                session_id, json_dumps(metadata), now,
                                row["id"], row["source_memory_id"],
                            ),
                        )
                        counts["relationships"] += 1

                    node_ids: set[str] = set()
                    edges_removed = 0
                    for chunk in _chunk_sequence(memory_ids, SQLITE_IN_CHUNK_SIZE):
                        placeholders = ",".join("?" for _ in chunk)
                        knowledge_rows = self._conn.execute(
                            f"""
                            SELECT id, source_node_id, target_node_id
                            FROM knowledge_edges
                            WHERE source_memory_id IN ({placeholders})
                            """,
                            chunk,
                        ).fetchall()
                        for row in knowledge_rows:
                            for node_id in (row["source_node_id"], row["target_node_id"]):
                                cleaned = clean_text(node_id, 120)
                                if cleaned:
                                    node_ids.add(cleaned)
                        edges_removed += int(
                            self._conn.execute(
                                f"DELETE FROM knowledge_edges WHERE source_memory_id IN ({placeholders})",
                                chunk,
                            ).rowcount or 0
                        )
                    counts["knowledge_edges_removed"] = edges_removed
                    if node_ids:
                        counts["knowledge_nodes_removed"] += self._delete_orphan_knowledge_nodes_sync(node_ids)

                for row in timeline_rows:
                    subject_id = clean_text(row["subject_id"], 120)
                    object_id = clean_text(row["object_id"], 120)
                    event_type = clean_text(row["event_type"], 40)
                    if event_type == "bot_response":
                        subject_id, object_id = bot_id, user_id
                    elif event_type == "user_message":
                        subject_id, object_id = user_id, bot_id
                    else:
                        if old_target["user_id"] and subject_id == old_target["user_id"]:
                            subject_id = user_id
                        elif old_target["bot_id"] and subject_id == old_target["bot_id"]:
                            subject_id = bot_id
                        if old_target["user_id"] and object_id == old_target["user_id"]:
                            object_id = user_id
                        elif old_target["bot_id"] and object_id == old_target["bot_id"]:
                            object_id = bot_id
                    metadata = binding_metadata(row["metadata"])
                    metadata["owner_bot_id"] = bot_id
                    metadata["participant_user_id"] = user_id
                    metadata["platform"] = platform
                    self._conn.execute(
                        """
                        UPDATE timeline
                        SET session_id=?, scope='private', subject_id=?, object_id=?, metadata=?
                        WHERE id=? AND import_batch_id=?
                        """,
                        (
                            session_id,
                            subject_id,
                            object_id,
                            json_dumps(metadata),
                            row["id"],
                            batch_id,
                        ),
                    )
                    counts["timeline"] += 1

                for mapping in speaker_map.values():
                    if not isinstance(mapping, dict):
                        continue
                    mapping.setdefault("source_entity_id", clean_text(mapping.get("entity_id"), 120))
                    role = clean_text(mapping.get("role"), 20)
                    if role == "user":
                        mapping["entity_id"] = user_id
                    elif role == "bot":
                        mapping["entity_id"] = bot_id

                stats = json_loads(batch_row["stats"], {})
                if not isinstance(stats, dict):
                    stats = {}
                rebind_entry = {
                    "at": now,
                    "from": old_target,
                    "to": new_target,
                    "backup_path": backup_path,
                }
                history = stats.get("identity_rebind_history")
                if not isinstance(history, list):
                    history = []
                stats["identity_rebind_history"] = [*history, rebind_entry][-12:]
                stats["identity_rebind"] = rebind_entry
                identity_links = stats.get("identity_links")
                if not isinstance(identity_links, dict):
                    identity_links = {}
                try:
                    identity_links_version = int(identity_links.get("version") or 0)
                except (TypeError, ValueError):
                    identity_links_version = 0
                identity_links.update(
                    {
                        "version": max(2, identity_links_version),
                        "target_user_id": user_id,
                        "canonical_session_id": session_id,
                    }
                )
                stats["identity_links"] = identity_links

                batch_cur = self._conn.execute(
                    """
                    UPDATE chat_import_batches
                    SET session_id=?, scope='private', platform=?, user_id=?, user_name=?,
                        bot_id=?, bot_name=?, speaker_map=?, stats=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        session_id,
                        platform,
                        user_id,
                        new_target["user_name"],
                        bot_id,
                        new_target["bot_name"],
                        json_dumps(speaker_map),
                        json_dumps(stats),
                        now,
                        batch_id,
                    ),
                )
                counts["batch"] = int(batch_cur.rowcount or 0)
            self._embedding_candidate_cache.clear()
            self._embedding_candidate_cache_revision = ""
        return counts

    async def repair_chat_import_identity_links(
        self,
        *,
        batch_id: str,
        session_id: str,
        entity_links: dict[str, dict[str, dict[str, str]]] | None = None,
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._repair_chat_import_identity_links_sync,
            batch_id,
            session_id,
            entity_links or {},
        )

    def _repair_chat_import_identity_links_sync(
        self,
        batch_id: str,
        session_id: str,
        entity_links: dict[str, dict[str, dict[str, str]]],
    ) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        session_id = clean_text(session_id, 200)
        if not batch_id or not session_id:
            return {"memories": 0, "entities": 0, "timeline": 0, "batch": 0}
        repaired_memories = 0
        repaired_entities = 0
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    "SELECT * FROM memories WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                for row in rows:
                    link = entity_links.get(clean_text(row["id"], 120), {})

                    def resolved(prefix: str) -> tuple[str, str, str, str]:
                        current = (
                            clean_text(row[f"{prefix}_kind"], 40),
                            clean_text(row[f"{prefix}_id"], 120),
                            clean_text(row[f"{prefix}_name"], 80),
                            clean_text(row[f"{prefix}_role"], 80),
                        )
                        candidate = link.get(prefix) if isinstance(link.get(prefix), dict) else {}
                        candidate_id = clean_text(candidate.get("id"), 120)
                        if not candidate_id:
                            return current
                        return (
                            clean_text(candidate.get("kind"), 40) or current[0],
                            candidate_id,
                            clean_text(candidate.get("name"), 80) or current[2],
                            clean_text(candidate.get("role"), 80) or current[3],
                        )

                    subject = resolved("subject")
                    object_ref = resolved("object")
                    entity_changed = (
                        subject != (
                            clean_text(row["subject_kind"], 40), clean_text(row["subject_id"], 120),
                            clean_text(row["subject_name"], 80), clean_text(row["subject_role"], 80),
                        )
                        or object_ref != (
                            clean_text(row["object_kind"], 40), clean_text(row["object_id"], 120),
                            clean_text(row["object_name"], 80), clean_text(row["object_role"], 80),
                        )
                    )
                    session_changed = clean_text(row["session_id"], 200) != session_id
                    if not entity_changed and not session_changed:
                        continue
                    atom = self._memory_atom_record_for_row(
                        row,
                        subject_kind=subject[0],
                        subject_id=subject[1],
                        subject_name=subject[2],
                        subject_role=subject[3],
                        object_kind=object_ref[0],
                        object_id=object_ref[1],
                        object_name=object_ref[2],
                        object_role=object_ref[3],
                        session_id=session_id,
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET subject_kind=?, subject_id=?, subject_name=?, subject_role=?,
                            object_kind=?, object_id=?, object_name=?, object_role=?,
                            session_id=?, canonical_key=?, content_fingerprint=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            *subject,
                            *object_ref,
                            session_id,
                            atom.canonical_key,
                            atom.content_fingerprint,
                            now,
                            row["id"],
                        ),
                    )
                    repaired_memories += 1
                    repaired_entities += int(entity_changed)
                timeline_cur = self._conn.execute(
                    "UPDATE timeline SET session_id=? WHERE import_batch_id=? AND session_id!=?",
                    (session_id, batch_id, session_id),
                )
                batch_cur = self._conn.execute(
                    "UPDATE chat_import_batches SET session_id=?, updated_at=? WHERE id=? AND session_id!=?",
                    (session_id, now, batch_id, session_id),
                )
        return {
            "memories": repaired_memories,
            "entities": repaired_entities,
            "timeline": int(timeline_cur.rowcount or 0),
            "batch": int(batch_cur.rowcount or 0),
        }

    async def neutralize_chat_import_summary_perspective(self, batch_id: str) -> dict[str, int]:
        return await asyncio.to_thread(self._neutralize_chat_import_summary_perspective_sync, batch_id)

    def _neutralize_chat_import_summary_perspective_sync(self, batch_id: str) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        if not batch_id:
            return {"memories": 0, "embeddings_removed": 0}
        updated = 0
        embeddings_removed = 0
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE import_batch_id=? AND memory_type='conversation_summary'
                    """,
                    (batch_id,),
                ).fetchall()
                for row in rows:
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    try:
                        detail_version = int(metadata.get("detail_schema_version") or 0)
                    except (TypeError, ValueError):
                        detail_version = 0
                    if (
                        clean_text(metadata.get("summary_perspective"), 40) == "neutral_third_person"
                        and detail_version >= 1
                    ):
                        continue
                    canonical = clean_text(metadata.get("canonical_summary"), 1600)
                    current = clean_text(row["content"], 4000)
                    if not canonical or canonical == current:
                        continue
                    metadata.setdefault("legacy_perspective_summary", current)
                    metadata["summary_perspective"] = "neutral_third_person"
                    atom = self._memory_atom_record_for_row(
                        row,
                        reset_semantic_keys=True,
                        content=canonical,
                        metadata=json_dumps(metadata),
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET content=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            canonical,
                            json_dumps(metadata),
                            atom.canonical_key,
                            atom.content_fingerprint,
                            now,
                            row["id"],
                        ),
                    )
                    embeddings_removed += int(
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?",
                            (row["id"],),
                        ).rowcount or 0
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM memories WHERE id=?",
                        (row["id"],),
                    ).fetchone()
                    self._upsert_memory_fts_row(refreshed)
                    updated += 1
        return {"memories": updated, "embeddings_removed": embeddings_removed}

    async def update_chat_import_summary_detail(
        self,
        *,
        memory_id: str,
        detailed_summary: str,
        canonical_summary: str,
        detail_schema_version: int,
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._update_chat_import_summary_detail_sync,
            memory_id,
            detailed_summary,
            canonical_summary,
            detail_schema_version,
        )

    def _update_chat_import_summary_detail_sync(
        self,
        memory_id: str,
        detailed_summary: str,
        canonical_summary: str,
        detail_schema_version: int,
    ) -> dict[str, int]:
        memory_id = clean_text(memory_id, 120)
        detailed_summary = clean_text(detailed_summary, 2200)
        canonical_summary = clean_text(canonical_summary, 800)
        if not memory_id or not detailed_summary:
            return {"memories": 0, "embeddings_removed": 0}
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE id=? AND source_plugin='historical_chat_import'
                      AND memory_type='conversation_summary'
                    """,
                    (memory_id,),
                ).fetchone()
                if not row:
                    return {"memories": 0, "embeddings_removed": 0}
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                current = clean_text(row["content"], 4000)
                canonical_summary = canonical_summary or clean_text(metadata.get("canonical_summary"), 800) or current
                if current != detailed_summary:
                    metadata.setdefault("legacy_brief_summary", current)
                metadata["canonical_summary"] = canonical_summary
                metadata["summary_perspective"] = "neutral_third_person"
                metadata["detail_schema_version"] = max(1, int(detail_schema_version or 1))
                atom = self._memory_atom_record_for_row(
                    row,
                    reset_semantic_keys=True,
                    content=detailed_summary,
                    metadata=json_dumps(metadata),
                )
                self._conn.execute(
                    """
                    UPDATE memories
                    SET content=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        detailed_summary,
                        json_dumps(metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        memory_id,
                    ),
                )
                removed = int(
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (memory_id,),
                    ).rowcount or 0
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
        return {"memories": 1, "embeddings_removed": removed}

    async def update_chat_import_daily_digest(
        self,
        *,
        batch_id: str,
        date: str,
        detailed_summary: str,
        segment_ids: list[str],
        source_message_ids: list[str],
        detail_schema_version: int,
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._update_chat_import_daily_digest_sync,
            batch_id,
            date,
            detailed_summary,
            segment_ids,
            source_message_ids,
            detail_schema_version,
        )

    def _update_chat_import_daily_digest_sync(
        self,
        batch_id: str,
        date: str,
        detailed_summary: str,
        segment_ids: list[str],
        source_message_ids: list[str],
        detail_schema_version: int,
    ) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        date = clean_text(date, 20)
        detailed_summary = clean_text(detailed_summary, 2200)
        if not batch_id or not date or not detailed_summary:
            return {"memories": 0, "embeddings_removed": 0}
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE import_batch_id=? AND memory_type='daily_digest'
                      AND json_valid(metadata) AND json_extract(metadata, '$.date')=?
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (batch_id, date),
                ).fetchone()
                if not row:
                    return {"memories": 0, "embeddings_removed": 0}
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                current = clean_text(row["content"], 4000)
                if current != detailed_summary:
                    metadata.setdefault("legacy_brief_summary", current)
                metadata["segment_ids"] = [clean_text(item, 120) for item in segment_ids if clean_text(item, 120)][:32]
                metadata["source_message_ids"] = [
                    clean_text(item, 120) for item in source_message_ids if clean_text(item, 120)
                ][:64]
                metadata["summary_perspective"] = "neutral_third_person"
                metadata["detail_schema_version"] = max(1, int(detail_schema_version or 1))
                atom = self._memory_atom_record_for_row(
                    row,
                    reset_semantic_keys=True,
                    content=detailed_summary,
                    evidence="；".join(metadata["source_message_ids"]),
                    metadata=json_dumps(metadata),
                )
                evidence = "；".join(metadata["source_message_ids"])
                self._conn.execute(
                    """
                    UPDATE memories
                    SET content=?, evidence=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        detailed_summary,
                        evidence,
                        json_dumps(metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        row["id"],
                    ),
                )
                removed = int(
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?",
                        (row["id"],),
                    ).rowcount or 0
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                self._upsert_memory_fts_row(refreshed)
        return {"memories": 1, "embeddings_removed": removed}

    async def list_chat_import_memories(self, batch_id: str) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_chat_import_memories_sync,
            batch_id,
        )

    def _list_chat_import_memories_sync(self, batch_id: str) -> list[MemoryRecord]:
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE import_batch_id=? AND lifecycle!='archived'
                ORDER BY importance DESC, {_memory_time_sql()} ASC
                """,
                (clean_text(batch_id, 120),),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def list_chat_import_memories_missing_embeddings(
        self,
        batch_id: str,
        provider_id: str,
        *,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_chat_import_memories_missing_embeddings_sync,
            batch_id,
            provider_id,
            include_pending,
        )

    def _list_chat_import_memories_missing_embeddings_sync(
        self,
        batch_id: str,
        provider_id: str,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        where = "m.import_batch_id=? AND m.lifecycle!='archived'"
        if not include_pending:
            where += " AND m.review_status!='pending'"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT m.* FROM memories m
                LEFT JOIN memory_embeddings e
                  ON e.memory_id=m.id AND e.provider_id=?
                WHERE {where} AND (e.memory_id IS NULL OR e.text_hash='')
                ORDER BY m.importance DESC, {_memory_time_sql('m')} ASC
                """,
                (clean_text(provider_id, 160), clean_text(batch_id, 120)),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    def _rollback_chat_import_batch_sync(self, batch_id: str) -> dict[str, int]:
        batch_id = clean_text(batch_id, 120)
        deleted = {"memories": 0, "timeline": 0, "segments": 0}
        with self._lock:
            with self._transaction_sync():
                memory_rows = self._conn.execute(
                    "SELECT id FROM memories WHERE import_batch_id=?",
                    (batch_id,),
                ).fetchall()
                memory_ids = [clean_text(row["id"], 120) for row in memory_rows]
                for memory_id in memory_ids:
                    self._conn.execute("DELETE FROM review_queue WHERE memory_id=?", (memory_id,))
                    self._conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                    self._conn.execute("DELETE FROM relationship_edges WHERE source_memory_id=?", (memory_id,))
                    self._conn.execute("DELETE FROM knowledge_edges WHERE source_memory_id=?", (memory_id,))
                    self._delete_memory_fts_row(memory_id)
                    deleted["memories"] += int(
                        self._conn.execute("DELETE FROM memories WHERE id=?", (memory_id,)).rowcount or 0
                    )
                timeline_rows = self._conn.execute(
                    "SELECT id FROM timeline WHERE import_batch_id=?", (batch_id,)
                ).fetchall()
                deleted["memories"] += self._delete_memories_referencing_timeline_ids_sync(
                    [row["id"] for row in timeline_rows]
                )
                deleted["timeline"] = int(
                    self._conn.execute("DELETE FROM timeline WHERE import_batch_id=?", (batch_id,)).rowcount or 0
                )
                deleted["segments"] = int(
                    self._conn.execute("DELETE FROM chat_import_segments WHERE batch_id=?", (batch_id,)).rowcount or 0
                )
                self._conn.execute(
                    """
                    UPDATE chat_import_batches
                    SET state='rolled_back', checkpoint_segment=0, completed_segments=0,
                        summary_memory_count=0, important_event_count=0,
                        relationship_observation_count=0, error='', updated_at=?
                    WHERE id=?
                    """,
                    (utc_now(), batch_id),
                )
        return deleted

    async def recent_timeline(
        self,
        limit: int = 10,
        scope: str = "",
        session_id: str = "",
        entity_id: str = "",
        *,
        offset: int = 0,
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._guard_operation_sync,
            self._recent_timeline_sync,
            limit,
            scope,
            session_id,
            entity_id,
            offset,
            bot_id,
        )

    def _recent_timeline_sync(
        self,
        limit: int,
        scope: str,
        session_id: str,
        entity_id: str,
        offset: int,
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        safe_offset = max(0, int(offset))
        owner_bot = clean_text(bot_id, 120)
        conn, lock = self._timeline_read_connection()
        if scope and session_id and entity_id:
            return self._recent_timeline_entity_split_sync(
                safe_limit, scope, session_id, entity_id, safe_offset, conn, lock, owner_bot
            )
        params: list[Any] = []
        where = "1=1"
        if scope:
            where += " AND scope=?"
            params.append(scope)
        if session_id:
            where += " AND session_id=?"
            params.append(session_id)
        if entity_id:
            where += " AND (subject_id=? OR object_id=?)"
            params.extend([entity_id, entity_id])
        bot_clause, bot_params = self._bot_scope_clause("bot_id", owner_bot)
        if bot_clause:
            # 有 bot_id 的行只归该 bot；'' 的历史行按公共数据继续可读。
            where += bot_clause
            params.extend(bot_params)
        event_time_sql = _timeline_time_sql()
        with lock:
            rows = conn.execute(
                f"""
                SELECT * FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params + [safe_limit, safe_offset],
            ).fetchall()
        return [dict(row) for row in rows]

    def _recent_timeline_entity_split_sync(
        self,
        limit: int,
        scope: str,
        session_id: str,
        entity_id: str,
        offset: int,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        """Read the subject/object branches through dedicated indexes and merge.

        ``(subject_id=? OR object_id=?)`` forces a scan plus temp B-tree on
        large sessions. Two index-driven branch reads keep the same rows and
        ordering: any row in the merged top-(offset+limit) must be in its own
        branch's top-(offset+limit), so bounded branch reads are exact.
        """
        branch_size = limit + offset
        merged: dict[str, dict[str, Any]] = {}
        event_time_sql = _timeline_time_sql()
        bot_clause, bot_params = self._bot_scope_clause("bot_id", bot_id)
        with lock:
            for column in ("subject_id", "object_id"):
                rows = conn.execute(
                    f"""
                    SELECT * FROM timeline
                    WHERE scope=? AND session_id=? AND {column}=?{bot_clause}
                    ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (scope, session_id, entity_id, *bot_params, branch_size),
                ).fetchall()
                for row in rows:
                    merged.setdefault(str(row["id"]), dict(row))
        ordered = sorted(
            merged.values(),
            key=_timeline_order_key,
            reverse=True,
        )
        return ordered[offset : offset + limit]

    async def recent_cross_window_timeline(
        self,
        *,
        source_scope: str,
        current_session_id: str,
        since_at: str,
        limit: int = 48,
        bot_id: str = "",
        subject_id: str = "",
        include_bot_responses: bool = True,
        excluded_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._recent_cross_window_timeline_sync,
            source_scope,
            current_session_id,
            since_at,
            limit,
            bot_id,
            subject_id,
            include_bot_responses,
            excluded_group_ids,
        )

    def _recent_cross_window_timeline_sync(
        self,
        source_scope: str,
        current_session_id: str,
        since_at: str,
        limit: int,
        bot_id: str = "",
        subject_id: str = "",
        include_bot_responses: bool = True,
        excluded_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        scope = clean_text(source_scope, 40)
        session_id = clean_text(current_session_id, 200)
        cutoff = clean_text(since_at, 80)
        owner_bot = clean_text(bot_id, 120)
        target_subject = clean_text(subject_id, 120)
        if scope not in {"private", "group"} or not session_id or not cutoff:
            return []
        event_time_sql = _timeline_time_sql()
        bot_clause, bot_params = self._bot_scope_clause("bot_id", owner_bot)
        params: list[Any] = [scope, session_id, cutoff]
        if not include_bot_responses:
            event_filter = "AND event_type = 'user_message'"
            if target_subject:
                event_filter += " AND subject_id = ?"
                params.append(target_subject)
        elif target_subject:
            participant_expr = (
                "COALESCE(CASE WHEN json_valid(metadata) "
                "THEN json_extract(metadata, '$.participant_user_id') ELSE '' END, '')"
            )
            if owner_bot:
                event_filter = (
                    "AND ("
                    "(event_type = 'user_message' AND subject_id = ?) "
                    "OR (event_type = 'bot_response' AND subject_id IN (?, 'self') "
                    f"AND (object_id = ? OR {participant_expr} = ?))"
                    ")"
                )
                params.extend([target_subject, owner_bot, target_subject, target_subject])
            else:
                event_filter = (
                    "AND ("
                    "(event_type = 'user_message' AND subject_id = ?) "
                    f"OR (event_type = 'bot_response' AND (object_id = ? OR {participant_expr} = ?))"
                    ")"
                )
                params.extend([target_subject, target_subject, target_subject])
        else:
            event_filter = "AND event_type IN ('user_message', 'bot_response')"
        excluded_clause = ""
        if scope == "group" and excluded_group_ids:
            excluded = sorted({clean_text(g, 120) for g in excluded_group_ids if clean_text(g, 120)})
            if excluded:
                marks = ",".join("?" for _ in excluded)
                excluded_clause = f" AND object_id NOT IN ({marks})"
                params.extend(excluded)
        params.extend(bot_params)
        params.append(max(1, min(240, int(limit or 48))))
        conn, lock = self._timeline_read_connection()
        with lock:
            rows = conn.execute(
                f"""
                SELECT * FROM timeline
                WHERE scope=?
                  AND session_id!=?
                  AND {event_time_sql} >= julianday(?)
                  {event_filter}{excluded_clause}{bot_clause}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    async def timeline_window(
        self,
        *,
        start_at: str,
        end_at: str,
        limit: int = 30,
        scope: str = "",
        session_id: str = "",
        entity_id: str = "",
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._timeline_window_sync,
            start_at,
            end_at,
            limit,
            scope,
            session_id,
            entity_id,
            bot_id,
        )

    def _timeline_window_sync(
        self,
        start_at: str,
        end_at: str,
        limit: int,
        scope: str,
        session_id: str,
        entity_id: str,
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        params: list[Any] = [clean_text(start_at, 80), clean_text(end_at, 80)]
        event_time_sql = _timeline_time_sql()
        where = f"{event_time_sql} >= julianday(?) AND {event_time_sql} < julianday(?)"
        if scope:
            where += " AND scope=?"
            params.append(clean_text(scope, 40))
        if session_id:
            where += " AND session_id=?"
            params.append(clean_text(session_id, 200))
        if entity_id:
            where += " AND (subject_id=? OR object_id=?)"
            params.extend([clean_text(entity_id, 120), clean_text(entity_id, 120)])
        owner_bot = clean_text(bot_id, 120)
        bot_clause, bot_params = self._bot_scope_clause("bot_id", owner_bot)
        if bot_clause:
            where += bot_clause
            params.extend(bot_params)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def authorized_group_self_timeline_window(
        self,
        *,
        start_at: str,
        end_at: str,
        user_id: str,
        limit: int = 12,
        bot_id: str = "",
        platform: str = "",
        persona_id: str = "",
        allow_all_groups: bool = False,
        allowed_group_ids: tuple[str, ...] = (),
        denied_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._authorized_group_self_timeline_window_sync,
            start_at,
            end_at,
            user_id,
            limit,
            bot_id,
            platform,
            persona_id,
            allow_all_groups,
            allowed_group_ids,
            denied_group_ids,
        )

    def _authorized_group_self_timeline_window_sync(
        self,
        start_at: str,
        end_at: str,
        user_id: str,
        limit: int,
        bot_id: str = "",
        platform: str = "",
        persona_id: str = "",
        allow_all_groups: bool = False,
        allowed_group_ids: tuple[str, ...] = (),
        denied_group_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        sender = clean_text(user_id, 120)
        if not sender:
            return []
        denied = sorted({clean_text(g, 120) for g in denied_group_ids if clean_text(g, 120)})
        allowed = sorted(
            {clean_text(g, 120) for g in allowed_group_ids if clean_text(g, 120)} - set(denied)
        )
        if not allow_all_groups and not allowed:
            return []
        event_time_sql = _timeline_time_sql()
        meta_expr = "CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END"
        participant_expr = f"COALESCE(json_extract({meta_expr}, '$.participant_user_id'), '')"
        platform_expr = f"LOWER(COALESCE(json_extract({meta_expr}, '$.platform'), ''))"
        owner_bot_expr = f"COALESCE(json_extract({meta_expr}, '$.owner_bot_id'), '')"
        meta_bot_expr = f"COALESCE(json_extract({meta_expr}, '$.bot_id'), '')"
        persona_expr = f"COALESCE(json_extract({meta_expr}, '$.persona_id'), '')"
        clauses = [
            f"{event_time_sql} >= julianday(?)",
            f"{event_time_sql} < julianday(?)",
            "scope='group'",
            "event_type='user_message'",
            "subject_id=?",
            f"{participant_expr} IN ('', ?)",
            f"{persona_expr} IN ('', 'legacy', ?)",
            "object_id!=''",
        ]
        params: list[Any] = [
            clean_text(start_at, 80),
            clean_text(end_at, 80),
            sender,
            sender,
            clean_text(persona_id, 96),
        ]
        if allow_all_groups:
            if denied:
                marks = ",".join("?" for _ in denied)
                clauses.append(f"object_id NOT IN ({marks})")
                params.extend(denied)
        else:
            marks = ",".join("?" for _ in allowed)
            clauses.append(f"object_id IN ({marks})")
            params.extend(allowed)
        plat = clean_text(platform, 80).lower()
        if plat:
            clauses.append(f"{platform_expr} IN ('', ?)")
            params.append(plat)
        owner_bot = clean_text(bot_id, 120)
        if owner_bot:
            clauses.append(f"{owner_bot_expr} IN ('', ?)")
            clauses.append(f"{meta_bot_expr} IN ('', ?)")
            params.extend([owner_bot, owner_bot])
        bot_clause, bot_params = self._bot_scope_clause("bot_id", owner_bot)
        where = " AND ".join(clauses) + bot_clause
        params.extend(bot_params)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def source_revision(self) -> str:
        return await self._run_recoverable_database_operation(self._source_revision_sync)

    async def query_progress_revisions(self) -> tuple[str, str]:
        """One bounded metadata read for progress authorization/version checks."""
        return await self._run_recoverable_database_operation(self._query_progress_revisions_sync)

    def _query_progress_revisions_sync(self) -> tuple[str, str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT s.revision, m.revision FROM source_query_revision s "
                "CROSS JOIN retrieval_revision m WHERE s.singleton=1 AND m.singleton=1"
            ).fetchone()
        if row is None:
            raise SourceQueryError("source_index_unavailable")
        return str(row[0]), str(row[1])

    def _source_revision_sync(self) -> str:
        with self._lock:
            row = self._conn.execute("SELECT revision FROM source_query_revision WHERE singleton=1").fetchone()
            if row is None:
                raise SourceQueryError("source_index_unavailable")
            return str(row[0])

    async def query_source_page(
        self, ctx: Any, query: SourceQuery, *, limit: int,
        boundary: list[Any] | None = None, expected_revision: str | None = None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._query_source_page_sync, ctx, query, limit, boundary, expected_revision, group_policy,
        )

    def _query_source_page_sync(
        self, ctx: Any, query: SourceQuery, limit: int,
        boundary: list[Any] | None, expected_revision: str | None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        partition, owner_params = source_partition(ctx, group_policy=group_policy)
        limit = max(1, min(int(limit), 12))
        conn, lock = self._read_connection_for_bundle()
        with lock:
            cutoff = time.monotonic() + 2.0
            conn.set_progress_handler(lambda: int(time.monotonic() > cutoff), 2000)
            try:
                conn.execute("BEGIN")
                revision_row = conn.execute("SELECT revision FROM source_query_revision WHERE singleton=1").fetchone()
                revision = str(revision_row[0]) if revision_row else ""
                if not revision or (expected_revision is not None and expected_revision != revision):
                    raise SourceQueryError("cursor_invalid")
                clauses = [partition]
                if query.action != "read":
                    clauses.append("julianday(t.occurred_at) IS NOT NULL")
                params: list[Any] = list(owner_params)
                if query.start_at:
                    clauses.append("julianday(t.occurred_at)>=julianday(?)")
                    params.append(query.start_at)
                if query.end_at:
                    clauses.append("julianday(t.occurred_at)<julianday(?)")
                    params.append(query.end_at)
                path = "time_range"
                if query.terms:
                    path = "partition_substring"
                    if self._source_fts_enabled and all(len(term) >= 3 for term in query.terms):
                        clauses.append("t.rowid IN (SELECT rowid FROM timeline_source_fts WHERE timeline_source_fts MATCH ?)")
                        params.append(" OR ".join('"' + term.replace('"', '""') + '"' for term in query.terms))
                        path = "fts5_trigram"
                    clauses.append("(" + " OR ".join("instr(lower(t.content),lower(?))>0" for _ in query.terms) + ")")
                    params.extend(query.terms)
                where = " AND ".join(clauses)
                order_columns = "julianday(t.occurred_at),t.created_at,t.id"
                projection = "t.*,julianday(t.occurred_at) AS source_sort_time"
                read_count = 0

                def key(row: dict[str, Any]) -> list[Any]:
                    return [row["source_sort_time"], row["created_at"], row["id"]]

                def select(
                    edge: list[Any] | None,
                    *,
                    ascending: bool,
                    count: int,
                    session_filter: str = "",
                ) -> tuple[list[dict[str, Any]], bool]:
                    nonlocal read_count
                    edge_clause = ""
                    edge_params: list[Any] = []
                    if session_filter:
                        edge_clause += " AND t.session_id=?"
                        edge_params.append(session_filter)
                    if edge:
                        edge_clause += f" AND ({order_columns}) {'>' if ascending else '<'} (?,?,?)"
                        if query.action == "context":
                            # The inclusive scalar bound enables the time index; the tuple remains exact.
                            edge_clause = (
                                (f" AND t.session_id=?" if session_filter else "")
                                + f" AND julianday(t.occurred_at) {'>=' if ascending else '<='} ?"
                                + f" AND ({order_columns}) {'>' if ascending else '<'} (?,?,?)"
                            )
                            edge_params = ([session_filter] if session_filter else []) + [edge[0]]
                    sort = "ASC" if ascending else "DESC"
                    order = ",".join(column + " " + sort for column in order_columns.split(","))
                    found = [dict(row) for row in conn.execute(
                        f"SELECT {projection} FROM timeline t WHERE {where}{edge_clause} ORDER BY {order} LIMIT ?",
                        params + edge_params + (list(edge) if edge else []) + [count + 1],
                    ).fetchall()]
                    read_count += len(found)
                    return found[:count], len(found) > count

                continuations: dict[str, list[Any]] = {}
                if query.action in {"context", "read"}:
                    path = "source_" + query.action
                    anchor = conn.execute(
                        f"SELECT {projection} FROM timeline t WHERE {where} AND t.id=?",
                        params + [query.source_ref[len("timeline:"):]],
                    ).fetchone()
                    if anchor is None:
                        raise SourceQueryError("source_unavailable")
                    read_count += 1
                    anchor_dict = dict(anchor)
                    anchor_key = key(anchor_dict)
                    context_session = (
                        clean_text(anchor_dict.get("session_id"), 200)
                        if isinstance(group_policy, dict) and group_policy.get("enabled")
                        else ""
                    )
                    if query.action == "read":
                        rows = [anchor_dict]
                    elif query.direction == "around":
                        before_count = (limit - 1) // 2
                        after_count = limit - 1 - before_count
                        before, more_before = select(
                            anchor_key, ascending=False, count=before_count, session_filter=context_session,
                        )
                        after, more_after = select(
                            anchor_key, ascending=True, count=after_count, session_filter=context_session,
                        )
                        rows = [*reversed(before), anchor_dict, *after]
                        if more_before:
                            continuations["before"] = key(before[-1]) if before else anchor_key
                        if more_after:
                            continuations["after"] = key(after[-1]) if after else anchor_key
                    else:
                        ascending = query.direction == "after"
                        rows, more = select(
                            boundary or anchor_key,
                            ascending=ascending,
                            count=limit,
                            session_filter=context_session,
                        )
                        if more and rows:
                            continuations[query.direction] = key(rows[-1])
                        if not ascending:
                            rows.reverse()
                else:
                    rows, more = select(boundary, ascending=False, count=limit)
                    if more and rows:
                        continuations["next"] = key(rows[-1])
                return {"rows": rows, "revision": revision, "continuations": continuations, "path": path, "read_count": read_count}
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise SourceQueryError("source_query_timeout") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()

    async def query_source_range_batch(
        self, ctx: Any, *, start_at: str, end_at: str, limit: int,
        boundary: list[Any] | None = None, expected_revision: str | None = None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._query_source_range_batch_sync, ctx, start_at, end_at, limit, boundary, expected_revision, group_policy,
        )

    def _query_source_range_batch_sync(
        self, ctx: Any, start_at: str, end_at: str, limit: int,
        boundary: list[Any] | None, expected_revision: str | None,
        group_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        partition, params = source_partition(ctx, group_policy=group_policy)
        limit = max(1, min(256, int(limit)))
        conn, lock = self._read_connection_for_bundle()
        with lock:
            cutoff = time.monotonic() + 2.0
            conn.set_progress_handler(lambda: int(time.monotonic() > cutoff), 2000)
            try:
                conn.execute("BEGIN")
                revision_row = conn.execute("SELECT revision FROM source_query_revision WHERE singleton=1").fetchone()
                revision = str(revision_row[0]) if revision_row else ""
                if not revision or (expected_revision is not None and expected_revision != revision):
                    raise SourceQueryError("cursor_invalid")
                where = partition + " AND julianday(t.occurred_at)>=julianday(?) AND julianday(t.occurred_at)<julianday(?)"
                params.extend([start_at, end_at])
                if boundary is not None:
                    # The cursor identifies the next unread row, including a partially delivered body.
                    where += " AND julianday(t.occurred_at)>=? AND (julianday(t.occurred_at),t.created_at,t.id)>=(?,?,?)"
                    params.extend([boundary[0], *boundary])
                projection = (
                    "t.id,t.event_type,t.scope,t.session_id,t.subject_id,t.object_id,t.occurred_at,t.created_at,"
                    "CASE WHEN length(t.content)<=262144 THEN t.content ELSE NULL END AS content,"
                    "CASE WHEN length(t.metadata)<=65536 THEN t.metadata ELSE NULL END AS metadata,"
                    "length(t.content) AS source_content_chars,length(t.metadata) AS source_metadata_chars,"
                    "julianday(t.occurred_at) AS source_sort_time"
                )
                rows = [dict(row) for row in conn.execute(
                    f"SELECT {projection} FROM timeline t WHERE {where} "
                    "ORDER BY julianday(t.occurred_at),t.created_at,t.id LIMIT ?", params + [limit + 1],
                ).fetchall()]
                lookahead = rows[limit] if len(rows) > limit else None
                return {"rows": rows[:limit], "revision": revision, "read_count": len(rows),
                        "eof": lookahead is None, "next_boundary": (
                            [lookahead["source_sort_time"], lookahead["created_at"], lookahead["id"]]
                            if lookahead is not None else None
                        )}
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise SourceQueryError("source_query_timeout") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()

    async def get_timeline_by_ids(self, event_ids: list[str]) -> dict[str, dict[str, Any]]:
        return await self._run_recoverable_database_operation(self._get_timeline_by_ids_sync, event_ids)

    def _get_timeline_by_ids_sync(self, event_ids: list[str]) -> dict[str, dict[str, Any]]:
        ids = list(
            dict.fromkeys(
                clean_text(event_id, 160)
                for event_id in event_ids
                if clean_text(event_id, 160)
            )
        )
        if not ids:
            return {}
        rows: list[Any] = []
        with self._read_conn_sync() as conn:
            for index in range(0, len(ids), 500):
                chunk = ids[index:index + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"SELECT * FROM timeline WHERE id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
        return {clean_text(row["id"], 160): dict(row) for row in rows}

    async def unsummarized_timeline_window(
        self,
        *,
        session_id: str,
        scope: str = "",
        limit: int = 40,
        after_timeline_id: str = "",
        exclude_assigned: bool = False,
        bot_id: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._unsummarized_timeline_window_sync,
            session_id,
            scope,
            limit,
            after_timeline_id,
            exclude_assigned,
            bot_id,
        )

    def _unsummarized_timeline_window_sync(
        self,
        session_id: str,
        scope: str,
        limit: int,
        after_timeline_id: str = "",
        exclude_assigned: bool = False,
        bot_id: str = "",
    ) -> dict[str, Any]:
        params: list[Any] = [clean_text(session_id, 200)]
        where = "session_id=? AND summarized_at=''"
        if exclude_assigned:
            where += " AND NOT EXISTS (SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)"
        if scope:
            where += " AND scope=?"
            params.append(clean_text(scope, 40))
        owner_bot = clean_text(bot_id, 120)
        bot_clause, bot_params = self._bot_scope_clause("bot_id", owner_bot)
        if bot_clause:
            # 摘要任务也必须按 bot 取事件，否则会把别人的会话总结进自己的记忆。
            where += bot_clause
            params.extend(bot_params)
        event_time_sql = _timeline_time_sql()
        with self._read_conn_sync() as conn:
            cursor = None
            if clean_text(after_timeline_id, 160):
                cursor = conn.execute(
                    "SELECT occurred_at, created_at, id FROM timeline WHERE id=? AND session_id=?"
                    + bot_clause,
                    (clean_text(after_timeline_id, 160), clean_text(session_id, 200), owner_bot)
                    if owner_bot
                    else (clean_text(after_timeline_id, 160), clean_text(session_id, 200)),
                ).fetchone()
            if cursor:
                where += (
                    f" AND ({event_time_sql}, created_at, id) > "
                    "(COALESCE(julianday(NULLIF(?, '')), julianday(NULLIF(?, '')), 0), ?, ?)"
                )
                params.extend(
                    [
                        clean_text(cursor["occurred_at"], 80),
                        clean_text(cursor["created_at"], 80),
                        clean_text(cursor["created_at"], 80),
                        clean_text(cursor["id"], 160),
                    ]
                )
            total = conn.execute(
                f"SELECT COUNT(*) FROM timeline WHERE {where}",
                params,
            ).fetchone()[0]
            first = conn.execute(
                f"""
                SELECT occurred_at
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} ASC, created_at ASC, id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT *
                FROM timeline
                WHERE {where}
                ORDER BY {event_time_sql} ASC, created_at ASC, id ASC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        return {
            "total": int(total or 0),
            "first_occurred_at": first["occurred_at"] if first else "",
            "rows": [dict(row) for row in rows],
        }

    async def mark_timeline_summarized(self, event_ids: list[str]) -> int:
        return await asyncio.to_thread(self._mark_timeline_summarized_sync, event_ids)

    def _mark_timeline_summarized_sync(self, event_ids: list[str], _commit: bool = True) -> int:
        ids = [clean_text(event_id, 120) for event_id in event_ids if clean_text(event_id, 120)]
        if not ids:
            return 0
        now = utc_now()
        updated = 0
        with self._lock:
            for chunk in _chunk_sequence(ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"UPDATE timeline SET summarized_at=? WHERE id IN ({placeholders})",
                    [now] + chunk,
                )
                updated += int(cur.rowcount or 0)
            # _commit=False 用于批量导入：由外层事务统一提交，避免逐次 fsync。
            if _commit:
                self._conn.commit()
        return updated

    async def get_summary_failure(self, session_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._get_summary_failure_sync, session_id)

    def _get_summary_failure_sync(self, session_id: str) -> dict[str, Any] | None:
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT * FROM summary_failures WHERE session_id=?",
                (clean_text(session_id, 200),),
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["metadata"] = json_loads(item.get("metadata"), {})
        return item

    async def record_summary_failure(
        self,
        *,
        session_id: str,
        scope: str,
        start_timeline_id: str,
        end_timeline_id: str,
        error: str,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        return await asyncio.to_thread(
            self._record_summary_failure_sync,
            session_id,
            scope,
            start_timeline_id,
            end_timeline_id,
            error,
            metadata or {},
        )

    def _record_summary_failure_sync(
        self,
        session_id: str,
        scope: str,
        start_timeline_id: str,
        end_timeline_id: str,
        error: str,
        metadata: dict[str, Any],
    ) -> int:
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO summary_failures(
                    session_id, scope, start_timeline_id, end_timeline_id,
                    retry_count, last_error, metadata, created_at, updated_at
                )
                VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    scope=excluded.scope,
                    start_timeline_id=excluded.start_timeline_id,
                    end_timeline_id=excluded.end_timeline_id,
                    retry_count=summary_failures.retry_count + 1,
                    last_error=excluded.last_error,
                    metadata=excluded.metadata,
                    updated_at=excluded.updated_at
                """,
                (
                    clean_text(session_id, 200),
                    clean_text(scope, 40),
                    clean_text(start_timeline_id, 120),
                    clean_text(end_timeline_id, 120),
                    clean_text(redact_sensitive_text(error), 1000),
                    json_dumps(redact_sensitive_value(metadata)),
                    now,
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT retry_count FROM summary_failures WHERE session_id=?",
                (clean_text(session_id, 200),),
            ).fetchone()
            self._conn.commit()
        return int(row["retry_count"] if row else 1)

    async def clear_summary_failure(self, session_id: str) -> bool:
        return await asyncio.to_thread(self._clear_summary_failure_sync, session_id)

    async def mark_summary_failure_dead_letter(self, session_id: str, max_retries: int) -> bool:
        return await asyncio.to_thread(
            self._mark_summary_failure_dead_letter_sync,
            session_id,
            max_retries,
        )

    async def mark_summary_failure_cooldown(
        self,
        session_id: str,
        max_retries: int,
        cooldown_seconds: int,
        state: str = "transient_cooldown",
    ) -> bool:
        return await asyncio.to_thread(
            self._mark_summary_failure_state_sync,
            session_id,
            clean_text(state, 40) or "transient_cooldown",
            {
                "max_retries": max(1, int(max_retries or 1)),
                "cooldown_seconds": max(0, int(cooldown_seconds or 0)),
                "cooldown_at": utc_now(),
            },
        )

    def _mark_summary_failure_dead_letter_sync(self, session_id: str, max_retries: int) -> bool:
        return self._mark_summary_failure_state_sync(
            session_id,
            "dead_letter",
            {
                "max_retries": max(1, int(max_retries or 1)),
                "dead_letter_at": utc_now(),
            },
        )

    def _mark_summary_failure_state_sync(
        self,
        session_id: str,
        state: str,
        extra_metadata: dict[str, Any],
    ) -> bool:
        session_id = clean_text(session_id, 200)
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT metadata FROM summary_failures WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if not row:
                    return False
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata.update(extra_metadata or {})
                metadata["state"] = clean_text(state, 40)
                cur = self._conn.execute(
                    "UPDATE summary_failures SET metadata=?, updated_at=? WHERE session_id=?",
                    (json_dumps(metadata), utc_now(), session_id),
                )
                return cur.rowcount > 0

    def _clear_summary_failure_sync(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM summary_failures WHERE session_id=?",
                (clean_text(session_id, 200),),
            )
            self._conn.commit()
        return int(cur.rowcount or 0) > 0

    async def create_cross_window_thread(
        self,
        *,
        from_session: str,
        to_session: str,
        topic: str,
        content: str,
        visibility: str = "shareable",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self._create_cross_window_thread_sync,
            from_session,
            to_session,
            topic,
            content,
            visibility,
            metadata or {},
        )

    def _create_cross_window_thread_sync(
        self,
        from_session: str,
        to_session: str,
        topic: str,
        content: str,
        visibility: str,
        metadata: dict[str, Any],
    ) -> str:
        now = utc_now()
        row_id = new_id("thread")
        topic = redact_sensitive_text(topic)
        content = redact_sensitive_text(content)
        metadata = redact_sensitive_value(metadata)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cross_window_threads(
                    id, status, from_session, to_session, topic, content,
                    visibility, metadata, created_at, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row_id,
                    "open",
                    clean_text(from_session, 200),
                    clean_text(to_session, 200),
                    clean_text(topic, 200),
                    clean_text(content, 4000),
                    clean_text(visibility, 40),
                    json_dumps(metadata),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return row_id

    async def list_cross_window_threads(
        self,
        status: str = "open",
        limit: int = 20,
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_cross_window_threads_sync, status, limit, session_id)

    def _list_cross_window_threads_sync(
        self,
        status: str,
        limit: int,
        session_id: str,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if status and status != "all":
            where += " AND status=?"
            params.append(status)
        if session_id:
            where += " AND (from_session=? OR to_session=?)"
            params.extend([session_id, session_id])
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM cross_window_threads
                WHERE {where}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        return [dict(row) for row in rows]

    async def update_cross_window_thread_status(self, thread_id: str, status: str) -> bool:
        return await asyncio.to_thread(self._update_cross_window_thread_status_sync, thread_id, status)

    def _update_cross_window_thread_status_sync(self, thread_id: str, status: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE cross_window_threads SET status=?, updated_at=? WHERE id=?",
                (clean_text(status, 40), utc_now(), clean_text(thread_id, 120)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def add_injection_log(
        self,
        *,
        session_id: str,
        scope: str,
        query: str,
        selected_memory_ids: list[str],
        blocked_reasons: list[dict[str, Any]],
        injection_chars: int,
        retrieval_info: dict[str, Any] | None = None,
        user_id: str = "",
        bot_id: str = "",
    ) -> str:
        return await asyncio.to_thread(
            self._add_injection_log_sync,
            session_id,
            scope,
            query,
            selected_memory_ids,
            blocked_reasons,
            injection_chars,
            retrieval_info,
            user_id,
            bot_id,
        )

    @staticmethod
    def _compact_blocked_reasons(blocked_reasons: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """Persist compact ID + reason summaries instead of 30 full rejected memory bodies."""
        compact: list[dict[str, Any]] = []
        for item in (blocked_reasons or [])[:30]:
            if isinstance(item, dict):
                mem_id = clean_text(item.get("id"), 120)
                reason = clean_text(item.get("reason"), 120)
                entry: dict[str, Any] = {"id": mem_id, "reason": reason}
                if not mem_id:
                    note = clean_text(item.get("content"), 60)
                    if note:
                        entry["content"] = note
                compact.append(entry)
            else:
                reason = clean_text(item, 120)
                if reason:
                    compact.append({"id": "", "reason": reason})
        return compact

    def _add_injection_log_sync(
        self,
        session_id: str,
        scope: str,
        query: str,
        selected_memory_ids: list[str],
        blocked_reasons: list[dict[str, Any]],
        injection_chars: int,
        retrieval_info: dict[str, Any] | None = None,
        user_id: str = "",
        bot_id: str = "",
    ) -> str:
        row_id = new_id("inj")
        compact_blocked = self._compact_blocked_reasons(blocked_reasons)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO injection_logs(
                    id, session_id, user_id, bot_id, scope, query,
                    selected_memory_ids, blocked_reasons, retrieval_info, injection_chars, created_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row_id,
                    clean_text(session_id, 200),
                    clean_text(user_id, 120),
                    clean_text(bot_id, 120),
                    clean_text(scope, 40),
                    clean_text(redact_sensitive_text(query), 1000),
                    json_dumps(selected_memory_ids),
                    json_dumps(redact_sensitive_value(compact_blocked)),
                    json_dumps(redact_sensitive_value(retrieval_info or {})),
                    max(0, int(injection_chars or 0)),
                    utc_now(),
                ),
            )
            self._conn.commit()
        return row_id

    async def recent_injection_logs(
        self,
        limit: int = 10,
        scope: str = "",
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._recent_injection_logs_sync, limit, scope, session_id)

    def _recent_injection_logs_sync(self, limit: int, scope: str, session_id: str) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if scope:
            where += " AND scope=?"
            params.append(scope)
        if session_id:
            where += " AND session_id=?"
            params.append(session_id)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM injection_logs
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["selected_memory_ids"] = json_loads(item.get("selected_memory_ids"), [])
            item["blocked_reasons"] = json_loads(item.get("blocked_reasons"), [])
            item["retrieval_info"] = json_loads(item.get("retrieval_info"), {})
            result.append(item)
        return result

    async def list_candidate_memories(self, limit: int = 500, include_pending: bool = False) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(self._list_candidate_memories_sync, limit, include_pending)

    def _list_candidate_memories_sync(self, limit: int, include_pending: bool) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._materialized_candidate_rows(conn, limit, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    def _materialized_candidate_rows(
        self,
        conn: sqlite3.Connection,
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        # Bot Personal archive references (including legacy rows identified by
        # their display text) are served by a dedicated bridge and are not
        # ordinary memory documents.
        where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        # 已经作废的记忆不该再进候选池：superseded / expired / quarantined / deleted
        # 要么已经被推翻，要么还在隔离区，被当成事实注入就是错的。
        where += (
            " AND COALESCE(validity_status, 'active') NOT IN "
            "('archived', 'deleted', 'superseded', 'expired', 'quarantined')"
        )
        params: list[Any] = []
        if not include_pending:
            where += " AND review_status != 'pending'"
        budget = max(1, int(limit))
        # 老实现只取「重要度最高的 N 条」：7724 条记忆时就有七成永远进不了候选池，
        # 十万条时是九成八。现在把预算对半分：一半给最重要的，一半给最近的，
        # 让「很久以前但刻骨」和「刚发生、重要度还不高」都进得来。
        important_half = max(1, budget // 2)
        recent_half = max(1, budget - important_half)
        rows = conn.execute(
            f"""
            SELECT * FROM (
                SELECT * FROM memories WHERE {where}
                ORDER BY importance DESC, {_memory_time_sql()} DESC
                LIMIT ?
            )
            UNION ALL
            SELECT * FROM (
                SELECT * FROM memories WHERE {where}
                ORDER BY {_memory_time_sql()} DESC
                LIMIT ?
            )
            """,
            params + [important_half] + params + [recent_half],
        ).fetchall()
        seen: set[str] = set()
        merged: list[Any] = []
        for row in rows:
            row_id = str(row["id"])
            if row_id in seen:
                continue
            seen.add(row_id)
            merged.append(row)
        return merged

    async def list_core_memories(self, limit: int = 200) -> list[MemoryRecord]:
        """Read active core blocks without routing them through similarity search."""
        return await self._run_recoverable_database_operation(
            self._list_core_memories_sync,
            limit,
        )

    def _list_core_memories_sync(self, limit: int) -> list[MemoryRecord]:
        now = utc_now()
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM memories
                WHERE memory_type='core_memory'
                  AND lifecycle!='archived'
                  AND review_status!='pending'
                  AND validity_status='active'
                  AND (valid_from='' OR julianday(valid_from) IS NULL OR julianday(valid_from)<=julianday(?))
                  AND (valid_to='' OR julianday(valid_to) IS NULL OR julianday(valid_to)>=julianday(?))
                ORDER BY
                    CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.core_priority') AS INTEGER), 50)
                        ELSE 50
                    END DESC,
                    updated_at DESC,
                    id ASC
                LIMIT ?
                """,
                (now, now, max(1, min(1000, int(limit or 200)))),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def save_core_memory(
        self,
        record: MemoryRecord,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._save_core_memory_sync,
            record,
            expected_revision,
        )

    def _save_core_memory_sync(
        self,
        record: MemoryRecord,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        """Atomically create or replace one labeled core-memory block."""
        record.memory_type = "core_memory"
        record.ensure_defaults()
        with self._lock:
            with self._transaction_sync():
                current = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?",
                    (record.id,),
                ).fetchone()
                current_revision = 0
                if current is not None:
                    if clean_text(current["memory_type"], 80) != "core_memory":
                        return {"ok": False, "code": "memory_type_conflict"}
                    current_metadata = json_loads(current["metadata"], {})
                    if isinstance(current_metadata, dict):
                        try:
                            current_revision = max(0, int(current_metadata.get("core_revision") or 0))
                        except (TypeError, ValueError):
                            current_revision = 0
                    record.created_at = clean_text(current["created_at"], 80) or record.created_at
                if expected_revision is not None and int(expected_revision) != current_revision:
                    return {
                        "ok": False,
                        "code": "revision_conflict",
                        "current_revision": current_revision,
                    }

                metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
                next_revision = current_revision + 1
                metadata["core_revision"] = next_revision
                metadata["core_memory"] = True
                record.metadata = metadata
                record.updated_at = utc_now()
                record.canonical_key = ""
                record.content_fingerprint = ""
                data = record.to_db()
                columns = ", ".join(data.keys())
                placeholders = ", ".join(f":{key}" for key in data.keys())
                updates = ", ".join(
                    f"{key}=excluded.{key}" for key in data.keys() if key != "id"
                )
                self._conn.execute(
                    f"INSERT INTO memories ({columns}) VALUES ({placeholders}) "
                    f"ON CONFLICT(id) DO UPDATE SET {updates}",
                    data,
                )
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?",
                    (record.id,),
                ).fetchone()
                self._upsert_memory_fts_row(row)
        return {"ok": True, "id": record.id, "revision": next_revision}

    async def delete_automatic_core_memory(self, memory_id: str, *, expected_revision: int) -> dict[str, Any]:
        """Remove an empty automatic projection only if it has not been edited."""
        return await self._run_recoverable_database_operation(
            self._delete_automatic_core_memory_sync, memory_id, expected_revision,
        )

    def _delete_automatic_core_memory_sync(self, memory_id: str, expected_revision: int) -> dict[str, Any]:
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT memory_type, source_plugin, metadata FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return {"ok": False, "code": "not_found"}
                metadata = json_loads(row["metadata"], {})
                revision = int(metadata.get("core_revision") or 0) if isinstance(metadata, dict) else 0
                if (
                    row["memory_type"] != "core_memory"
                    or row["source_plugin"] != "memory_companion_core_auto"
                    or revision != expected_revision
                ):
                    return {"ok": False, "code": "revision_conflict"}
                self._delete_memory_cascade_sync([memory_id])
                return {"ok": True}

    async def list_schedule_context_memories(
        self,
        *,
        session_id: str = "",
        user_id: str = "",
        bot_id: str = "",
        limit: int = 36,
        strict_session_only: bool = False,
    ) -> list[MemoryRecord]:
        """Read a small schedule-focused snapshot without waiting on the shared writer lock."""
        return await asyncio.to_thread(
            self._list_schedule_context_memories_sync,
            session_id,
            user_id,
            bot_id,
            limit,
            strict_session_only,
        )

    def _list_schedule_context_memories_sync(
        self,
        session_id: str,
        user_id: str,
        bot_id: str,
        limit: int,
        strict_session_only: bool,
    ) -> list[MemoryRecord]:
        session_id = clean_text(session_id, 200)
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        if not self.db_path.is_file():
            return []
        bot_types = (
            "schedule_fragment",
            "persona_life",
            "self_action",
            "proactive_message",
            "reading_memory",
            "creative_work",
            "search_action",
            "image_action",
            "qzone_action",
            "companion_note",
        )
        profile_types = (
            "user_profile",
            "user_preference",
            "relationship_claim",
        )
        bot_placeholders = ",".join("?" for _ in bot_types)
        profile_placeholders = ",".join("?" for _ in profile_types)
        owner_bot_expr = (
            "CASE "
            "WHEN owner_bot_id!='' THEN owner_bot_id "
            "WHEN metadata LIKE '%\"owner_bot_id\"%' AND json_valid(metadata) "
            "THEN COALESCE(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), '') "
            "ELSE '' END"
        )
        clauses = [
            f"""
            (
                visibility='bot_self'
                AND memory_type IN ({bot_placeholders})
                AND (
                    scope!='private'
                    OR session_id=''
                    OR session_id=?
                    OR (? != '' AND (subject_id=? OR object_id=?))
                )
                AND ({owner_bot_expr}) IN ('', 'self', ?)
                AND (subject_kind!='bot' OR subject_id IN ('', 'self', ?))
                AND (object_kind!='bot' OR object_id IN ('', 'self', ?))
            )
            """
        ]
        params: list[Any] = [
            *bot_types,
            session_id,
            user_id,
            user_id,
            user_id,
            bot_id,
            bot_id,
            bot_id,
        ]
        if user_id:
            clauses.append(
                f"""
                (
                    scope='private'
                    AND visibility IN ('private_pair', 'shareable')
                    AND memory_type IN ({profile_placeholders})
                    AND (session_id=? OR subject_id=? OR object_id=?)
                    AND ({owner_bot_expr}) IN ('', 'self', ?)
                    AND (subject_kind!='bot' OR subject_id IN ('', 'self', ?))
                    AND (object_kind!='bot' OR object_id IN ('', 'self', ?))
                )
                """
            )
            params.extend([*profile_types, session_id, user_id, user_id, bot_id, bot_id, bot_id])
        # This is the dedicated Companion schedule context path; Bot Personal
        # records remain available here and are not part of ordinary recall.
        where = "lifecycle!='archived' AND review_status!='pending' AND (" + " OR ".join(clauses) + ")"
        if strict_session_only:
            if not session_id:
                return []
            where += " AND session_id=?"
            params.append(session_id)
        type_count = max(1, len(bot_types) + (len(profile_types) if user_id else 0))
        per_type_limit = max(2, min(12, (max(1, int(limit or 36)) + type_count - 1) // type_count))
        with self._read_conn_sync() as connection:
            rows = connection.execute(
                f"""
                WITH ranked AS (
                    SELECT
                        memories.*,
                        ROW_NUMBER() OVER (
                            PARTITION BY memory_type
                            ORDER BY
                                {_memory_time_sql(include_updated=True)} DESC,
                                importance DESC
                        ) AS fast_type_rank
                    FROM memories
                    WHERE {where}
                )
                SELECT *
                FROM ranked
                WHERE fast_type_rank<=?
                ORDER BY
                    {_memory_time_sql(include_updated=True)} DESC,
                    importance DESC
                """,
                [*params, per_type_limit],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows[:120]]

    async def list_current_window_candidate_memories(
        self,
        *,
        scope: str,
        session_id: str = "",
        user_id: str = "",
        group_id: str = "",
        limit: int = 600,
        include_pending: bool = False,
        subject_person_id: str = "",
        identity_assurance: str = "",
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_current_window_candidate_memories_sync,
            scope,
            session_id,
            user_id,
            group_id,
            limit,
            include_pending,
            subject_person_id,
            identity_assurance,
        )

    def _list_current_window_candidate_memories_sync(
        self,
        scope: str,
        session_id: str,
        user_id: str,
        group_id: str,
        limit: int,
        include_pending: bool,
        subject_person_id: str = "",
        identity_assurance: str = "",
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._current_window_candidate_rows(
                conn, scope, session_id, user_id, group_id, limit, include_pending,
                subject_person_id, identity_assurance,
            )
        return [self._cached_from_row_light(row) for row in rows]

    def _current_window_candidate_rows(
        self,
        conn: sqlite3.Connection,
        scope: str,
        session_id: str,
        user_id: str,
        group_id: str,
        limit: int,
        include_pending: bool,
        subject_person_id: str = "",
        identity_assurance: str = "",
    ) -> list[Any]:
        scope = clean_text(scope, 40).lower()
        session_id = clean_text(session_id, 200)
        user_id = clean_text(user_id, 120)
        group_id = clean_text(group_id, 120)
        subject_person_id, identity_assurance = normalize_explicit_person_binding(
            subject_person_id,
            identity_assurance,
        )
        branches: list[tuple[str, list[Any]]] = []
        if session_id:
            branches.append(("session_id=?", [session_id]))
        if scope == "group" and group_id:
            branches.append(("scope='group' AND group_id=?", [group_id]))
        elif scope == "private" and user_id:
            branches.append(("scope='private' AND subject_id=?", [user_id]))
            branches.append(("scope='private' AND object_id=?", [user_id]))
            branches.append(("scope='private' AND session_id=?", [f"together_companion:{user_id}"]))
            if subject_person_id:
                branches.append(
                    (
                        "scope='private' AND visibility='private_pair' "
                        "AND subject_person_id=? AND identity_assurance='explicit_linked'",
                        [subject_person_id],
                    )
                )
        if not branches:
            return []
        bounded_limit = max(1, int(limit or 1))
        base_where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        if not include_pending:
            base_where += " AND review_status != 'pending'"
        time_sql = _memory_time_sql(include_updated=True)
        order_by = f"importance DESC, {time_sql} DESC"
        order_params: list[Any] = []
        if subject_person_id:
            order_by = (
                "CASE WHEN subject_person_id=? AND identity_assurance='explicit_linked' "
                "THEN 0 ELSE 1 END, " + order_by
            )
            order_params.append(subject_person_id)

        by_id: dict[str, Any] = {}
        non_empty_branches: list[list[Any]] = []
        for branch_where, branch_params in branches:
            rows = conn.execute(
                f"""
                SELECT *, ({time_sql}) AS _cw_sort_time
                FROM memories
                WHERE {base_where} AND {branch_where}
                ORDER BY {order_by}
                LIMIT ?
                """,
                [*branch_params, *order_params, bounded_limit],
            ).fetchall()
            if not rows:
                continue
            non_empty_branches.append(rows)
            for row in rows:
                row_id = str(row["id"])
                if row_id not in by_id:
                    by_id[row_id] = row
        if not by_id:
            return []
        if len(non_empty_branches) == 1:
            return non_empty_branches[0][:bounded_limit]
        merged = list(by_id.values())
        merged.sort(
            key=lambda row: (
                0
                if (
                    subject_person_id
                    and row["subject_person_id"] == subject_person_id
                    and row["identity_assurance"] == "explicit_linked"
                )
                else 1,
                -float(row["importance"] if row["importance"] is not None else 0.0),
                -float(row["_cw_sort_time"] if row["_cw_sort_time"] is not None else 0.0),
            )
        )
        return merged[:bounded_limit]

    async def list_time_window_candidate_memories(
        self,
        start_at: str,
        end_at: str,
        limit: int = 1200,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_time_window_candidate_memories_sync,
            start_at,
            end_at,
            limit,
            include_pending,
        )

    def _list_time_window_candidate_memories_sync(
        self,
        start_at: str,
        end_at: str,
        limit: int,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._lock:
            rows = self._time_window_candidate_rows(self._conn, start_at, end_at, limit, include_pending)
        return [MemoryRecord.from_row(row) for row in rows]

    def _time_window_candidate_rows(
        self,
        conn: sqlite3.Connection,
        start_at: str,
        end_at: str,
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        start = clean_text(start_at, 80)
        end = clean_text(end_at, 80)
        if not start or not end:
            return []
        where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        time_sql = _memory_time_sql(include_updated=False)
        params: list[Any] = [start, end]
        if not include_pending:
            where += " AND review_status != 'pending'"
        return conn.execute(
            f"""
            SELECT *
            FROM memories
            WHERE {where}
              AND {time_sql} >= julianday(?)
              AND {time_sql} < julianday(?)
            ORDER BY
                {time_sql} DESC,
                importance DESC
            LIMIT ?
            """,
            params + [max(1, int(limit or 1))],
        ).fetchall()

    async def list_authorized_target_identities(
        self,
        *,
        private_user_ids: list[str] | tuple[str, ...] = (),
        allowed_group_ids: list[str] | tuple[str, ...] = (),
        allow_all_groups: bool = False,
        denied_group_ids: list[str] | tuple[str, ...] = (),
        include_group_users: bool = False,
        bot_id: str = "",
        platform: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Load identity metadata ONLY for ACL-authorized private/group user IDs."""
        return await asyncio.to_thread(
            self._list_authorized_target_identities_sync,
            tuple(private_user_ids or ()),
            tuple(allowed_group_ids or ()),
            bool(allow_all_groups),
            tuple(denied_group_ids or ()),
            bool(include_group_users),
            clean_text(bot_id, 120),
            clean_text(platform, 80),
            max(1, min(1000, int(limit or 500))),
        )

    def _list_authorized_target_identities_sync(
        self,
        private_user_ids: tuple[str, ...],
        allowed_group_ids: tuple[str, ...],
        allow_all_groups: bool,
        denied_group_ids: tuple[str, ...],
        include_group_users: bool,
        bot_id: str,
        platform: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        from .visibility import _platform_family

        caller_family = _platform_family(platform)

        def _platform_compatible(raw_platform: Any) -> bool:
            if not caller_family:
                return True
            row_family = _platform_family(clean_text(raw_platform, 80))
            return not row_family or row_family == caller_family

        private_set = {
            uid
            for raw in private_user_ids
            if (uid := clean_text(raw, 160)) and uid != "self"
        }
        allowed_groups = [gid for raw in allowed_group_ids if (gid := clean_text(raw, 160))]
        denied_groups = [gid for raw in denied_group_ids if (gid := clean_text(raw, 160))]
        group_users: set[str] = set()
        private_matching_users: set[str] = set()
        subject_names_by_uid: dict[str, list[str]] = {}

        with self._read_conn_sync() as conn:
            # 1) Pull subject_name fallback from authorized private memories (scoped by bot + platform family)
            if private_set:
                for chunk in self._chunk_ids(sorted(private_set)):
                    marks = ",".join("?" for _ in chunk)
                    p_clauses = [
                        "lifecycle != 'archived'",
                        "subject_kind = 'user'",
                        f"subject_id IN ({marks})",
                        "(scope = 'private' OR visibility = 'private_pair')",
                    ]
                    p_params: list[Any] = list(chunk)
                    if bot_id and bot_id != "self":
                        p_clauses.append("(COALESCE(owner_bot_id, '') IN ('', 'self', ?))")
                        p_params.append(bot_id)
                    rows = conn.execute(
                        f"""
                        SELECT subject_id, subject_name, platform
                        FROM memories
                        WHERE {' AND '.join(p_clauses)}
                        GROUP BY subject_id, subject_name, platform
                        """,
                        p_params,
                    ).fetchall()
                    for row in rows:
                        if not _platform_compatible(row["platform"]):
                            continue
                        uid = clean_text(row["subject_id"], 160)
                        if not uid:
                            continue
                        private_matching_users.add(uid)
                        sname = clean_text(row["subject_name"], 80)
                        if sname:
                            bucket = subject_names_by_uid.setdefault(uid, [])
                            if sname not in bucket:
                                bucket.append(sname)

            # 2) Pull user IDs visible inside authorized group_public memories only (scoped by bot + platform family)
            if include_group_users and (allow_all_groups or allowed_groups):
                clauses = [
                    "lifecycle != 'archived'",
                    self._recallable_memory_sql(),
                    "subject_kind = 'user'",
                    "subject_id != ''",
                    "subject_id != 'self'",
                    "(scope = 'group' OR visibility = 'group_public')",
                ]
                params: list[Any] = []
                if bot_id and bot_id != "self":
                    clauses.append("(COALESCE(owner_bot_id, '') IN ('', 'self', ?))")
                    params.append(bot_id)
                if not allow_all_groups:
                    marks = ",".join("?" for _ in allowed_groups)
                    clauses.append(f"group_id IN ({marks})")
                    params.extend(allowed_groups)
                if denied_groups:
                    marks = ",".join("?" for _ in denied_groups)
                    clauses.append(f"group_id NOT IN ({marks})")
                    params.extend(denied_groups)
                rows = conn.execute(
                    f"""
                    SELECT subject_id, subject_name, platform
                    FROM memories
                    WHERE {' AND '.join(clauses)}
                    GROUP BY subject_id, subject_name, platform
                    LIMIT ?
                    """,
                    params + [limit * 4],
                ).fetchall()
                for row in rows:
                    if not _platform_compatible(row["platform"]):
                        continue
                    uid = clean_text(row["subject_id"], 160)
                    if not uid:
                        continue
                    group_users.add(uid)
                    sname = clean_text(row["subject_name"], 80)
                    if sname:
                        bucket = subject_names_by_uid.setdefault(uid, [])
                        if sname not in bucket:
                            bucket.append(sname)

            authorized_uids = sorted(private_set | group_users)[:limit]
            if not authorized_uids:
                return []
            identity_rows = self._person_identity_rows_sync(conn, authorized_uids)

        results: list[dict[str, Any]] = []
        for uid in authorized_uids:
            raw_rows = identity_rows.get(uid, [])
            compatible_rows = [row for row in raw_rows if _platform_compatible(row["platform"])]
            # If the user has stored identity rows ONLY on conflicting platforms and no
            # platform-compatible memories, do not leak their cross-platform identity.
            if (
                caller_family
                and raw_rows
                and not compatible_rows
                and uid not in group_users
                and uid not in private_matching_users
            ):
                continue
            ident = self._person_panel_identity(compatible_rows, platform)
            profile = ident.get("profile") if isinstance(ident.get("profile"), dict) else {}
            results.append(
                {
                    "user_id": uid,
                    "display_name": clean_text(ident.get("display_name"), 80),
                    "relation_address": clean_text(profile.get("relation_address"), 60),
                    "aliases": list(ident.get("aliases") or ()),
                    "subject_names": subject_names_by_uid.get(uid, []),
                    "has_private": uid in private_set,
                    "has_group": uid in group_users,
                }
            )
        return results

    async def count_unsummarized_private_timeline(
        self,
        *,
        user_id: str,
        start_at: str,
        end_at: str,
        bot_id: str = "",
        platform: str = "",
    ) -> int:
        """Count unsummarized private timeline events for an authorized user (count only, zero content)."""
        return await asyncio.to_thread(
            self._count_unsummarized_private_timeline_sync,
            clean_text(user_id, 160),
            clean_text(start_at, 80),
            clean_text(end_at, 80),
            clean_text(bot_id, 120),
            clean_text(platform, 80),
        )

    def _count_unsummarized_private_timeline_sync(
        self,
        user_id: str,
        start_at: str,
        end_at: str,
        bot_id: str,
        platform: str = "",
    ) -> int:
        if not user_id or not start_at or not end_at:
            return 0
        from .visibility import _platform_family

        caller_family = _platform_family(platform)
        time_expr = "julianday(COALESCE(NULLIF(occurred_at, ''), created_at))"
        clauses = [
            "scope = 'private'",
            "COALESCE(summarized_at, '') = ''",
            "event_type IN ('user_message', 'bot_response')",
            "(object_id = ? OR subject_id = ?)",
            f"{time_expr} >= julianday(?)",
            f"{time_expr} < julianday(?)",
        ]
        params: list[Any] = [user_id, user_id, start_at, end_at]
        if bot_id and bot_id != "self":
            meta = "CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END"
            clauses.append(
                f"(COALESCE(bot_id, '') IN ('', 'self', ?) "
                f"AND COALESCE(json_extract({meta}, '$.owner_bot_id'), '') IN ('', 'self', ?))"
            )
            params.extend([bot_id, bot_id])
        with self._read_conn_sync() as conn:
            if not caller_family:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM timeline WHERE {' AND '.join(clauses)}",
                    params,
                ).fetchone()
                return int(row[0] or 0) if row else 0
            # Select ONLY structural routing fields (session_id, metadata) — never read content.
            rows = conn.execute(
                f"SELECT session_id, metadata FROM timeline WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
        matched = 0
        for row in rows:
            meta_dict = json_loads(row["metadata"], {})
            row_platform = (
                clean_text(meta_dict.get("platform"), 80)
                if isinstance(meta_dict, dict)
                else ""
            )
            if not row_platform:
                sid = clean_text(row["session_id"], 200)
                if ":" in sid:
                    row_platform = clean_text(sid.split(":", 1)[0], 80)
            row_family = _platform_family(row_platform)
            if not row_family or row_family == caller_family:
                matched += 1
        return matched

    def _target_person_candidate_rows(
        self,
        conn: sqlite3.Connection,
        target_filter: dict[str, Any] | None,
        include_pending: bool,
    ) -> list[Any]:
        if not isinstance(target_filter, dict):
            return []
        user_id = clean_text(target_filter.get("user_id"), 160)
        if not user_id:
            return []
        allow_private = bool(target_filter.get("allow_private", True))
        allow_group = bool(target_filter.get("allow_group", True))
        if not allow_private and not allow_group:
            return []
        bounded_limit = max(1, min(1200, int(target_filter.get("limit", 600) or 600)))
        base_where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        if not include_pending:
            base_where += " AND review_status != 'pending'"
        scope_clauses: list[str] = []
        if allow_private:
            scope_clauses.append("(scope = 'private' OR visibility = 'private_pair')")
        if allow_group:
            scope_clauses.append("(scope = 'group' OR visibility = 'group_public')")
        scope_sql = "(" + " OR ".join(scope_clauses) + ")"
        time_sql = _memory_time_sql(include_updated=True)

        escaped_uid = user_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        match_clauses = [
            "subject_id = ?",
            "object_id = ?",
            "session_id LIKE ? ESCAPE '\\'",
        ]
        params: list[Any] = [user_id, user_id, f"%:{escaped_uid}"]
        display_name = clean_text(target_filter.get("display_name"), 80)
        if allow_group and len(display_name) >= 2:
            escaped_name = display_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            match_clauses.append(
                "(memory_type = 'conversation_summary' AND (scope = 'group' OR visibility = 'group_public') "
                "AND content LIKE ? ESCAPE '\\')"
            )
            params.append(f"%{escaped_name}%")
        return conn.execute(
            f"""
            SELECT *
            FROM memories
            WHERE {base_where}
              AND {scope_sql}
              AND ({' OR '.join(match_clauses)})
            ORDER BY importance DESC, {time_sql} DESC
            LIMIT ?
            """,
            params + [bounded_limit],
        ).fetchall()

    async def list_target_person_candidate_memories(
        self,
        target_filter: dict[str, Any] | None,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await asyncio.to_thread(
            self._list_target_person_candidate_memories_sync,
            target_filter,
            include_pending,
        )

    def _list_target_person_candidate_memories_sync(
        self,
        target_filter: dict[str, Any] | None,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._target_person_candidate_rows(conn, target_filter, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    async def list_retrieval_candidate_bundle(
        self,
        *,
        materialize_limit: int,
        current_window: dict[str, Any] | None,
        fts_terms: list[str],
        fts_limit: int,
        keyword_terms: list[str],
        keyword_limit: int,
        keyword_fallback_min_fts: int,
        time_window: tuple[str, str, int] | None,
        include_pending: bool = False,
        target_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Load all retrieval candidate sources in one read-only pass.

        Replaces four separate ``asyncio.gather`` store calls (each of which
        re-acquired the single write connection lock) with a single threaded
        pass over a dedicated read-only connection. Under WAL this reader runs
        concurrently with writes, so candidate loading no longer serializes
        behind the main lock. Keyword-fallback semantics are preserved: the
        keyword scan only runs when FTS produced too few candidates.

        Corresponds to optimization_plan.md §6.1/§6.2.
        """
        return await asyncio.to_thread(
            self._list_retrieval_candidate_bundle_sync,
            materialize_limit,
            current_window or {},
            fts_terms,
            fts_limit,
            keyword_terms,
            keyword_limit,
            keyword_fallback_min_fts,
            time_window,
            include_pending,
            target_filter,
        )

    def _cached_from_row_light(
        self,
        row: Any,
        *,
        revision: str = "",
        copy: bool = True,
    ) -> MemoryRecord:
        """Parse a stored row via ``MemoryRecord.from_row_light`` with incremental memoization.

        Candidate-bundle and vector-scan reads repeatedly deserialize thousands of
        unchanged rows whose large ``metadata`` JSON dominates ``parse_ms``.
        Entries are retained across ``retrieval_revision`` increments and verified
        per row against ``(updated_at, raw_metadata, raw_tags)`` (plus scalar
        non-counter columns when the revision changed or is empty).  Read-only
        hot paths may pass ``copy=False`` when they never mutate ``metadata`` or
        ``tags``; callers using the default ``copy=True`` receive shallow copies
        so mutations never pollute the cache.
        """
        row_id = str(row_value(row, "id", "") or "")
        if not row_id:
            return MemoryRecord.from_row_light(row)

        updated_at = row_value(row, "updated_at", "")
        raw_metadata = row_value(row, "metadata", "{}")
        raw_tags = row_value(row, "tags", "[]")
        metadata_digest = _text_fingerprint(raw_metadata)
        tags_digest = _text_fingerprint(raw_tags)
        rev = str(revision or "")

        lock = getattr(self, "_record_light_cache_lock", None)
        if lock is None:
            lock = self.__dict__.setdefault("_record_light_cache_lock", threading.Lock())

        with lock:
            cache = self.__dict__.get("_record_light_cache")
            if cache is None:
                cache = {}
                self._record_light_cache = cache
            entry = cache.get(row_id)
            if (
                entry is not None
                and entry.updated_at == updated_at
                and entry.metadata_digest == metadata_digest
                and entry.tags_digest == tags_digest
            ):
                template_record = entry.template
                if (rev and entry.revision == rev) or _row_scalar_fields_match(row, template_record):
                    if rev and entry.revision != rev:
                        entry.revision = rev
                    reinforcement = float(row_value(row, "reinforcement_score", 0.0) or 0.0)
                    injection_count = int(row_value(row, "injection_count", 0) or 0)
                    last_injected_at = row_value(row, "last_injected_at", "")
                    last_accessed_at = row_value(row, "last_accessed_at", "")
                    access_count = int(row_value(row, "access_count", 0) or 0)
                    if not copy:
                        if (
                            reinforcement == template_record.reinforcement_score
                            and injection_count == template_record.injection_count
                            and last_injected_at == template_record.last_injected_at
                            and last_accessed_at == template_record.last_accessed_at
                            and access_count == template_record.access_count
                        ):
                            return template_record
                        return replace(
                            template_record,
                            reinforcement_score=reinforcement,
                            injection_count=injection_count,
                            last_injected_at=last_injected_at,
                            last_accessed_at=last_accessed_at,
                            access_count=access_count,
                        )
                    return replace(
                        template_record,
                        reinforcement_score=reinforcement,
                        injection_count=injection_count,
                        last_injected_at=last_injected_at,
                        last_accessed_at=last_accessed_at,
                        access_count=access_count,
                        metadata=dict(template_record.metadata),
                        tags=list(template_record.tags),
                    )

        rec = MemoryRecord.from_row_light(row)
        template = replace(rec, metadata=dict(rec.metadata), tags=list(rec.tags)) if copy else rec
        with lock:
            cache = self.__dict__.get("_record_light_cache")
            if cache is not None:
                if row_id not in cache and len(cache) >= _RECORD_LIGHT_CACHE_MAX_ENTRIES:
                    cache.pop(next(iter(cache)))
                cache[row_id] = _RecordLightCacheEntry(
                    updated_at,
                    metadata_digest,
                    tags_digest,
                    template,
                    rev,
                )
        return rec

    def _cached_embedding_text_hash(
        self,
        memory: MemoryRecord,
        *,
        max_chars: int = 1200,
        revision: str = "",
    ) -> str:
        """Return ``memory_embedding_text_hash`` memoized on the immutable row cache entry."""
        try:
            limit = max(200, int(max_chars or 1200))
        except (TypeError, ValueError):
            limit = 1200

        row_id = memory.id
        if not row_id:
            return memory_embedding_text_hash(memory, max_chars=limit)

        lock = getattr(self, "_record_light_cache_lock", None)
        cache = self.__dict__.get("_record_light_cache")
        rev = str(revision or "")

        def _entry_matches(entry: _RecordLightCacheEntry) -> bool:
            template = entry.template
            if template is memory:
                return True
            return bool(
                rev
                and entry.revision == rev
                and template.updated_at == memory.updated_at
                and template.content == memory.content
                and template.evidence == memory.evidence
                and template.memory_type == memory.memory_type
                and template.scope == memory.scope
                and template.visibility == memory.visibility
                and (template.tags is memory.tags or template.tags == memory.tags)
                and (template.metadata is memory.metadata or template.metadata == memory.metadata)
            )

        if lock is not None and cache is not None:
            with lock:
                entry = cache.get(row_id)
                if entry is not None and _entry_matches(entry) and entry.embedding_hashes is not None:
                    cached_hash = entry.embedding_hashes.get(limit)
                    if cached_hash is not None:
                        return cached_hash

        digest = memory_embedding_text_hash(memory, max_chars=limit)
        if lock is not None and cache is not None:
            with lock:
                entry = cache.get(row_id)
                if entry is not None and _entry_matches(entry):
                    if entry.embedding_hashes is None:
                        entry.embedding_hashes = {}
                    entry.embedding_hashes[limit] = digest
        return digest

    def _list_retrieval_candidate_bundle_sync(
        self,
        materialize_limit: int,
        current_window: dict[str, Any],
        fts_terms: list[str],
        fts_limit: int,
        keyword_terms: list[str],
        keyword_limit: int,
        keyword_fallback_min_fts: int,
        time_window: tuple[str, str, int] | None,
        include_pending: bool,
        target_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bundle_started = time.perf_counter()
        with self._read_conn_sync() as conn:
            lock_acquired_at = time.perf_counter()
            try:
                rev_row = conn.execute(
                    "SELECT revision FROM retrieval_revision WHERE singleton=1"
                ).fetchone()
                bundle_revision = str(int(rev_row["revision"] or 0)) if rev_row else ""
            except sqlite3.OperationalError:
                bundle_revision = ""
            ranked_rows = self._materialized_candidate_rows(conn, materialize_limit, include_pending)
            current_window_rows = self._current_window_candidate_rows(
                conn,
                clean_text(current_window.get("scope", ""), 40),
                clean_text(current_window.get("session_id", ""), 200),
                clean_text(current_window.get("user_id", ""), 120),
                clean_text(current_window.get("group_id", ""), 120),
                int(current_window.get("limit", 0) or 0),
                include_pending,
                clean_text(current_window.get("subject_person_id", ""), 80),
                clean_text(current_window.get("identity_assurance", ""), 40),
            )
            fts_rows = self._fts_candidate_rows(conn, fts_terms, fts_limit, include_pending)
            keyword_fallback_used = len(fts_rows) < max(0, int(keyword_fallback_min_fts or 0))
            keyword_rows = (
                self._keyword_candidate_rows(conn, keyword_terms, keyword_limit, include_pending)
                if keyword_fallback_used
                else []
            )
            time_rows: list[Any] = []
            if time_window is not None:
                start_at, end_at, tw_limit = time_window
                time_rows = self._time_window_candidate_rows(conn, start_at, end_at, tw_limit, include_pending)
            target_rows = (
                self._target_person_candidate_rows(conn, target_filter, include_pending)
                if target_filter
                else []
            )
            queries_done_at = time.perf_counter()
        parsed = {
            "ranked_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in ranked_rows
            ],
            "current_window_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in current_window_rows
            ],
            "fts_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in fts_rows
            ],
            "keyword_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in keyword_rows
            ],
            "keyword_fallback_used": keyword_fallback_used,
            "time_window_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in time_rows
            ],
            "target_person_candidates": [
                self._cached_from_row_light(row, revision=bundle_revision) for row in target_rows
            ],
        }
        parsed["_timing"] = {
            "lock_wait_ms": int((lock_acquired_at - bundle_started) * 1000),
            "queries_ms": int((queries_done_at - lock_acquired_at) * 1000),
            "parse_ms": int((time.perf_counter() - queries_done_at) * 1000),
            "inner_total_ms": int((time.perf_counter() - bundle_started) * 1000),
        }
        return parsed

    async def list_fts_candidate_memories(
        self,
        terms: list[str],
        limit: int = 800,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_fts_candidate_memories_sync,
            terms,
            limit,
            include_pending,
        )

    def _list_fts_candidate_memories_sync(
        self,
        terms: list[str],
        limit: int,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._fts_candidate_rows(conn, terms, limit, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    def _fts_candidate_rows(
        self,
        conn: sqlite3.Connection,
        terms: list[str],
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        if not self._fts_enabled:
            return []
        query = self._fts_match_query(terms)
        if not query:
            return []
        where = f"m.lifecycle != 'archived' AND {self._recallable_memory_sql('m')}"
        params: list[Any] = [query]
        if not include_pending:
            where += " AND m.review_status != 'pending'"
        join_clause = (
            "JOIN memories m ON m.rowid = memory_fts.rowid"
            if self._fts_uses_rowid
            else "JOIN memories m ON m.id = memory_fts.memory_id"
        )
        try:
            return conn.execute(
                f"""
                WITH matched AS (
                    SELECT m.rowid AS _rid,
                           bm25(memory_fts) AS _rank,
                           m.importance AS _imp,
                           {_memory_time_sql('m')} AS _ts
                    FROM memory_fts
                    {join_clause}
                    WHERE memory_fts MATCH ?
                      AND {where}
                    ORDER BY _rank, _imp DESC, _ts DESC
                    LIMIT ?
                )
                SELECT m.*
                FROM matched
                JOIN memories m ON m.rowid = matched._rid
                ORDER BY matched._rank, matched._imp DESC, matched._ts DESC
                """,
                params + [max(1, int(limit or 1))],
            ).fetchall()
        except sqlite3.Error:
            return []

    def _fts_match_query(self, terms: list[str]) -> str:
        variants: list[str] = []
        for term in terms or []:
            text = clean_text(term, 80).lower()
            if not text:
                continue
            for variant in self._fts_term_variants(text):
                if variant and variant not in variants:
                    variants.append(variant)
            if len(variants) >= 48:
                break
        return " OR ".join(self._quote_fts_term(term) for term in variants[:48])

    @staticmethod
    def _fts_term_variants(term: str) -> list[str]:
        variants = [term]
        compact = re.sub(r"\s+", "", term)
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", compact):
            variants.extend(compact[index : index + 2] for index in range(0, len(compact) - 1))
        return variants

    @staticmethod
    def _quote_fts_term(term: str) -> str:
        return '"' + clean_text(term, 80).replace('"', '""') + '"'

    async def list_keyword_candidate_memories(
        self,
        terms: list[str],
        limit: int = 800,
        include_pending: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_keyword_candidate_memories_sync,
            terms,
            limit,
            include_pending,
        )

    def _list_keyword_candidate_memories_sync(
        self,
        terms: list[str],
        limit: int,
        include_pending: bool,
    ) -> list[MemoryRecord]:
        with self._read_conn_sync() as conn:
            rows = self._keyword_candidate_rows(conn, terms, limit, include_pending)
        return [self._cached_from_row_light(row) for row in rows]

    def _keyword_candidate_rows(
        self,
        conn: sqlite3.Connection,
        terms: list[str],
        limit: int,
        include_pending: bool,
    ) -> list[Any]:
        cleaned_terms = []
        for term in terms or []:
            text = clean_text(term, 80).lower()
            if text and text not in cleaned_terms:
                cleaned_terms.append(text)
            if len(cleaned_terms) >= 12:
                break
        if not cleaned_terms:
            return []

        where = f"lifecycle != 'archived' AND {self._recallable_memory_sql()}"
        params: list[Any] = []
        if not include_pending:
            where += " AND review_status != 'pending'"

        # Deliberately exclude multi-KB ``metadata`` JSON from LIKE fallback scans:
        # searchable metadata fields are already indexed in ``memory_fts``, and
        # running LIKE across 40+ MiB of overflow metadata pages stalls low-IOPS disks.
        columns = [
            "content",
            "subject_name",
            "object_name",
            "tags",
            "evidence",
            "subject_id",
            "object_id",
            "session_id",
            "group_id",
        ]
        likes = [self._like_pattern(term) for term in cleaned_terms]
        col_clauses: list[str] = []
        for column in columns:
            col_clauses.append(
                "(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for _ in likes) + ")"
            )
            params.extend(likes)
        where += " AND (" + " OR ".join(col_clauses) + ")"

        return conn.execute(
            f"""
            WITH matched AS (
                SELECT rowid AS _rid,
                       CASE WHEN session_id != '' THEN 0 ELSE 1 END AS _s,
                       importance AS _imp,
                       occurred_at AS _occ,
                       created_at AS _cre
                FROM memories
                WHERE {where}
                ORDER BY _s, _imp DESC, _occ DESC, _cre DESC
                LIMIT ?
            )
            SELECT m.*
            FROM matched
            JOIN memories m ON m.rowid = matched._rid
            ORDER BY matched._s, matched._imp DESC, matched._occ DESC, matched._cre DESC
            """,
            params + [max(1, int(limit or 1))],
        ).fetchall()

    @staticmethod
    def _like_pattern(term: str) -> str:
        escaped = clean_text(term, 120).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    async def recent_memories(self, limit: int = 10, include_pending: bool = True) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(self._recent_memories_sync, limit, include_pending)

    def _recent_memories_sync(self, limit: int, include_pending: bool) -> list[MemoryRecord]:
        where = self._recallable_memory_sql()
        if not include_pending:
            where += " AND review_status != 'pending'"
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def list_memories(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        include_pending: bool = True,
        query: str = "",
        memory_type: str = "",
        scope: str = "",
        visibility: str = "",
        review_status: str = "",
        lifecycle: str = "",
        session_id: str = "",
        group_id: str = "",
        entity_id: str = "",
        memory_types: list[str] | tuple[str, ...] | None = None,
        lifecycle_values: list[str] | tuple[str, ...] | None = None,
        visibility_values: list[str] | tuple[str, ...] | None = None,
        source_plugin_exclude: str = "",
        source_plugin_excludes: list[str] | tuple[str, ...] | None = None,
        owner_bot_id: str = "",
        owner_bot_strict: bool = False,
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_memories_sync,
            limit,
            offset,
            include_pending,
            query,
            memory_type,
            scope,
            visibility,
            review_status,
            lifecycle,
            session_id,
            group_id,
            entity_id,
            memory_types,
            lifecycle_values,
            visibility_values,
            source_plugin_exclude,
            source_plugin_excludes,
            owner_bot_id,
            owner_bot_strict,
        )

    def _list_memories_sync(
        self,
        limit: int,
        offset: int,
        include_pending: bool,
        query: str,
        memory_type: str,
        scope: str,
        visibility: str,
        review_status: str,
        lifecycle: str,
        session_id: str,
        group_id: str,
        entity_id: str,
        memory_types: list[str] | tuple[str, ...] | None,
        lifecycle_values: list[str] | tuple[str, ...] | None,
        visibility_values: list[str] | tuple[str, ...] | None,
        source_plugin_exclude: str,
        source_plugin_excludes: list[str] | tuple[str, ...] | None = None,
        owner_bot_id: str = "",
        owner_bot_strict: bool = False,
    ) -> list[MemoryRecord]:
        params: list[Any] = []
        where = "1=1"
        owner_bot = clean_text(owner_bot_id, 120)
        if owner_bot_strict:
            # 面板按 Bot 分块查看时要精确匹配：空串代表 2.5.0 之前的旧数据，
            # 不能像召回那样把旧数据混进别的 Bot 的列表里。
            bot_clause, bot_params = " AND owner_bot_id=?", [owner_bot]
        else:
            bot_clause, bot_params = self._bot_scope_clause("owner_bot_id", owner_bot)
        if bot_clause:
            # 有 bot_id 的行只归该 bot；'' 是旧数据，继续按公共兜底可读。
            where += bot_clause
            params.extend(bot_params)
        if not include_pending:
            where += " AND review_status != 'pending'"
        if query:
            like = self._like_pattern(query)
            where += (
                " AND (id LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR evidence LIKE ? ESCAPE '\\' OR subject_id LIKE ? ESCAPE '\\'"
                " OR subject_name LIKE ? ESCAPE '\\' OR object_id LIKE ? ESCAPE '\\' OR object_name LIKE ? ESCAPE '\\'"
                " OR session_id LIKE ? ESCAPE '\\' OR group_id LIKE ? ESCAPE '\\')"
            )
            params.extend([like] * 9)
        requested_types = [clean_text(value, 80) for value in (memory_types or ()) if clean_text(value, 80)]
        if requested_types:
            marks = ",".join("?" for _ in requested_types)
            where += f" AND memory_type IN ({marks})"
            params.extend(requested_types)
        elif memory_type:
            where += " AND memory_type=?"
            params.append(clean_text(memory_type, 80))
        if scope:
            where += " AND scope=?"
            params.append(clean_text(scope, 40))
        requested_visibilities = [clean_text(value, 40) for value in (visibility_values or ()) if clean_text(value, 40)]
        if requested_visibilities:
            marks = ",".join("?" for _ in requested_visibilities)
            where += f" AND visibility IN ({marks})"
            params.extend(requested_visibilities)
        elif visibility:
            where += " AND visibility=?"
            params.append(clean_text(visibility, 40))
        excluded_plugins: list[str] = []
        if source_plugin_exclude:
            excluded_plugins.append(clean_text(source_plugin_exclude, 120))
        for item in source_plugin_excludes or ():
            cleaned = clean_text(item, 120)
            if cleaned and cleaned not in excluded_plugins:
                excluded_plugins.append(cleaned)
        if len(excluded_plugins) == 1:
            where += " AND source_plugin != ?"
            params.append(excluded_plugins[0])
        elif len(excluded_plugins) > 1:
            marks = ",".join("?" for _ in excluded_plugins)
            where += f" AND source_plugin NOT IN ({marks})"
            params.extend(excluded_plugins)
        if review_status:
            where += " AND review_status=?"
            params.append(clean_text(review_status, 40))
        requested_lifecycles = [clean_text(value, 40) for value in (lifecycle_values or ()) if clean_text(value, 40)]
        if requested_lifecycles:
            marks = ",".join("?" for _ in requested_lifecycles)
            where += f" AND lifecycle IN ({marks})"
            params.extend(requested_lifecycles)
        elif lifecycle:
            where += " AND lifecycle=?"
            params.append(clean_text(lifecycle, 40))
        if session_id:
            where += " AND session_id=?"
            params.append(clean_text(session_id, 200))
        if group_id:
            where += " AND group_id=?"
            params.append(clean_text(group_id, 120))
        if entity_id:
            entity = clean_text(entity_id, 120)
            where += " AND (subject_id=? OR object_id=? OR group_id=? OR session_id LIKE ? ESCAPE '\\')"
            params.extend([entity, entity, entity, self._like_pattern(entity)])
        # 列表/面板最热的纯读路径：走硬件自适应只读连接池，
        # 既保持单请求复用 _read_conn 热缓存，又支持并发突发多路并行、零写锁阻塞，
        # 同时在主连接存在未提交事务时自动回读主连接保证读己之写。
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {where}
                ORDER BY {_memory_time_sql()} DESC, created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params + [max(1, int(limit)), max(0, int(offset))],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def list_memories_by_validity(
        self,
        *,
        validity_statuses: list[str] | tuple[str, ...] | None = None,
        valid_at: str = "",
        owner_bot_id: str = "",
        platform: str = "",
        scope: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> list[MemoryRecord]:
        """Read a bounded Memory Atom set using reusable validity-time rules."""

        return await self._run_recoverable_database_operation(
            self._list_memories_by_validity_sync,
            validity_statuses,
            valid_at,
            owner_bot_id,
            platform,
            scope,
            limit,
            offset,
        )

    def _list_memories_by_validity_sync(
        self,
        validity_statuses: list[str] | tuple[str, ...] | None,
        valid_at: str,
        owner_bot_id: str,
        platform: str,
        scope: str,
        limit: int,
        offset: int,
    ) -> list[MemoryRecord]:
        statuses = [
            clean_text(value, 24).lower()
            for value in (validity_statuses or ["active"])
            if clean_text(value, 24).lower() in VALIDITY_STATUSES
        ]
        at = clean_text(valid_at, 80) or utc_now()
        validity_where, params = validity_where_clause(statuses=statuses, valid_at=at)
        where = [validity_where]
        owner = clean_text(owner_bot_id, 120)
        platform_value = clean_text(platform, 80)
        scope_value = clean_text(scope, 40)
        if owner:
            where.append("owner_bot_id=?")
            params.append(owner)
        if platform_value:
            where.append("platform=?")
            params.append(platform_value)
        if scope_value:
            where.append("scope=?")
            params.append(scope_value)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE {' AND '.join(where)}
                ORDER BY salience DESC, importance DESC,
                         {_memory_time_sql(include_valid_from=True)} DESC
                LIMIT ? OFFSET ?
                """,
                [*params, max(1, int(limit or 1)), max(0, int(offset or 0))],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def read_authorized_linked_memories(self, authorization, *, limit=8):
        """Exact native sessions + bot + persona; one predicate for rows/counts.

        The caller must validate the host lease before and after this await.
        No aliases, identity rewriting, group expansion or fallback search.
        """
        return await self._run_recoverable_database_operation(
            self._read_authorized_linked_memories_sync, authorization, limit)

    async def read_authorized_linked_memories_by_ids(
        self,
        authorization,
        memory_ids,
        *,
        include_core_limit: int = 0,
    ):
        """Filter candidate memory IDs and optional core blocks under the exact linked-read predicate."""
        return await self._run_recoverable_database_operation(
            self._read_authorized_linked_memories_by_ids_sync,
            authorization,
            list(memory_ids or ()),
            include_core_limit,
        )

    @staticmethod
    def _authorized_linked_where(authorization) -> tuple[str, list[Any], list[dict[str, Any]]]:
        members = authorization.get("members", [])
        persona = authorization.get("persona_id")
        reader = authorization.get("reader_user_id")
        if (authorization.get("schema") != "companion.linked-memory-read.v1"
                or not isinstance(persona, str) or not persona or not reader
                or not isinstance(members, list) or not 1 <= len(members) <= 16):
            raise ValueError("invalid authorized memory scope")
        from .linked_memory_scope import member_predicate
        clauses, params = [], []
        for member in members:
            session = member["session_id"]
            scope, target = parse_scope_from_session(session)
            if (scope != "private" or not target or not member["native_account_id"]
                    or not member["bot_id"] or not member["account_id"]
                    or not session.startswith(member["platform"] + ":")):
                raise ValueError("incomplete native private route")
            clause, values = member_predicate(member, persona, reader)
            clauses.append(clause)
            params.extend(values)
        validity, validity_params = validity_where_clause(valid_at=utc_now())
        where = ("m.scope='private' AND m.visibility IN ('private_pair','shareable') "
                 "AND m.review_status!='pending' AND m.lifecycle='stable_memory' "
                 "AND (m.memory_type!='core_memory' OR NOT json_valid(m.metadata) "
                 "OR json_type(m.metadata,'$.core_enabled') IS NULL "
                 "OR json_type(m.metadata,'$.core_enabled')='true') "
                 "AND (" + " OR ".join(clauses) + ") AND " + validity)
        params.extend(validity_params)
        return where, params, members

    @staticmethod
    def _authorized_linked_provenance(
        records: list[MemoryRecord],
        members: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        provenance: dict[str, dict[str, Any]] = {}
        for record in records:
            member = next(m for m in members if m["session_id"] == record.session_id)
            identity = member.get("memory_identity", {})
            provenance[record.id] = {
                "user_id": member["native_account_id"],
                "owner_bot_id": identity.get("owner_bot_id", member["account_id"]),
                "original_owner_bot_id": record.owner_bot_id,
            }
        return provenance

    def _read_authorized_linked_memories_sync(self, authorization, limit):
        where, params, members = self._authorized_linked_where(authorization)
        safe_limit = max(0, min(20, int(limit)))
        with self._lock:
            revision = self._memory_revision_sync()
            source_revision = self._source_revision_sync()
            rows = self._conn.execute("SELECT m.* FROM memories m WHERE " + where +
                " ORDER BY m.occurred_at DESC, m.created_at DESC, m.id DESC LIMIT ?", [*params, safe_limit]).fetchall()
            counts = self._conn.execute("SELECT m.memory_type,COUNT(*) AS n FROM memories m WHERE " +
                where + " GROUP BY m.memory_type", params).fetchall()
            if (self._memory_revision_sync() != revision or self._source_revision_sync() != source_revision):
                raise RuntimeError("memory_summary_snapshot_changed")
        records = [MemoryRecord.from_row(row) for row in rows]
        provenance = self._authorized_linked_provenance(records, members)
        return {"records": records, "provenance": provenance,
                "type_counts": {row["memory_type"]: int(row["n"]) for row in counts},
                "memory_revision": int(revision), "source_revision": source_revision}

    def _read_authorized_linked_memories_by_ids_sync(
        self,
        authorization,
        memory_ids: list[str],
        include_core_limit: int,
    ) -> dict[str, Any]:
        where, params, members = self._authorized_linked_where(authorization)
        ordered_ids = list(dict.fromkeys(clean_text(item, 120) for item in memory_ids if clean_text(item, 120)))[:64]
        safe_core_limit = max(0, min(8, int(include_core_limit or 0)))
        with self._lock:
            revision = self._memory_revision_sync()
            source_revision = self._source_revision_sync()
            matched_rows = []
            if ordered_ids:
                marks = ",".join("?" for _ in ordered_ids)
                matched_rows = self._conn.execute(
                    f"SELECT m.* FROM memories m WHERE {where} AND m.id IN ({marks})",
                    [*params, *ordered_ids],
                ).fetchall()
            core_rows = []
            if safe_core_limit > 0:
                core_rows = self._conn.execute(
                    f"""
                    SELECT m.* FROM memories m
                    WHERE {where} AND m.memory_type='core_memory'
                    ORDER BY
                        CASE
                            WHEN json_valid(m.metadata)
                            THEN COALESCE(CAST(json_extract(m.metadata, '$.core_priority') AS INTEGER), 50)
                            ELSE 50
                        END DESC,
                        m.updated_at DESC,
                        m.id ASC
                    LIMIT ?
                    """,
                    [*params, safe_core_limit],
                ).fetchall()
            if (self._memory_revision_sync() != revision or self._source_revision_sync() != source_revision):
                raise RuntimeError("memory_summary_snapshot_changed")
        matched_by_id = {row["id"]: MemoryRecord.from_row(row) for row in matched_rows}
        matched_records = [matched_by_id[mid] for mid in ordered_ids if mid in matched_by_id]
        core_records = [MemoryRecord.from_row(row) for row in core_rows]
        provenance = self._authorized_linked_provenance([*core_records, *matched_records], members)
        return {
            "records": matched_records,
            "core_records": core_records,
            "provenance": provenance,
            "memory_revision": int(revision),
            "source_revision": source_revision,
        }

    async def read_user_memory_summary_records(
        self,
        user_id: str,
        *,
        session_id: str = "",
        limit: int = 8,
    ) -> dict[str, Any]:
        """Read a bounded exact-identity private-memory set for a bridge DTO.

        This is deliberately not a general search: it accepts no display name,
        has no cross-window expansion, and never reads group rows. A supplied
        session must itself resolve to the same private user identity.
        """

        return await self._run_recoverable_database_operation(
            self._read_user_memory_summary_records_sync,
            user_id,
            session_id,
            limit,
        )

    def _read_user_memory_summary_records_sync(
        self,
        user_id: str,
        session_id: str,
        limit: int,
    ) -> dict[str, Any]:
        identity = clean_text(user_id, 120)
        requested_session = clean_text(session_id, 200)
        empty = {"records": [], "total": 0, "type_counts": {}}
        if not identity:
            return empty
        if requested_session:
            scope, target_id = parse_scope_from_session(requested_session)
            if scope != "private" or clean_text(target_id, 120) != identity:
                return empty

        try:
            safe_limit = max(1, min(12, int(limit or 8)))
        except (TypeError, ValueError, OverflowError):
            safe_limit = 8
        session_filters = [
            "%:friendmessage:" + self._escape_like_suffix(identity),
            "%:privatemessage:" + self._escape_like_suffix(identity),
            "%:friend:" + self._escape_like_suffix(identity),
            "%:private:" + self._escape_like_suffix(identity),
        ]
        identity_clause = " OR ".join(
            ["subject_id=?", "object_id=?", *("LOWER(session_id) LIKE ? ESCAPE '\\'" for _ in session_filters)]
        )
        params: list[Any] = [identity, identity, *session_filters]
        session_clause = ""
        if requested_session:
            session_clause = " AND session_id=?"
            params.append(requested_session)
        validity_clause, validity_params = validity_where_clause(valid_at=utc_now())
        params.extend(validity_params)
        where = (
            "scope='private' AND review_status!='pending' "
            "AND visibility IN ('private_pair', 'shareable') "
            f"AND ({identity_clause}){session_clause} "
            f"AND lifecycle!='archived' AND {validity_clause}"
        )
        with self._lock:
            revision = int(self._memory_revision_sync())
            rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {where}
                ORDER BY {_memory_time_sql()} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                [*params, safe_limit],
            ).fetchall()
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS count FROM memories WHERE {where}",
                params,
            ).fetchone()
            type_rows = self._conn.execute(
                f"SELECT memory_type, COUNT(*) AS count FROM memories WHERE {where} GROUP BY memory_type",
                params,
            ).fetchall()
            # Other MemoryStore instances may write through another connection.
            # Do not pair old rows with a newer revision from a later read.
            if int(self._memory_revision_sync()) != revision:
                raise RuntimeError("memory_summary_snapshot_changed")

        records: list[MemoryRecord] = []
        for row in rows:
            record = MemoryRecord.from_row(row)
            parsed_scope, parsed_target = parse_scope_from_session(clean_text(record.session_id, 200))
            direct_identity = identity in {clean_text(record.subject.id, 120), clean_text(record.object.id, 120)}
            session_identity = parsed_scope == "private" and clean_text(parsed_target, 120) == identity
            if requested_session and record.session_id != requested_session:
                continue
            if direct_identity or session_identity:
                records.append(record)
        type_counts = {
            clean_text(row["memory_type"], 80): max(0, int(row["count"] or 0))
            for row in type_rows
            if clean_text(row["memory_type"], 80)
        }
        return {
            "records": records,
            "total": max(0, int(total_row["count"] or 0)) if total_row else 0,
            "type_counts": type_counts,
            "memory_revision": revision,
        }

    @staticmethod
    def _escape_like_suffix(value: str) -> str:
        return clean_text(value, 120).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def list_memory_buckets(
        self,
        limit: int | None = 160,
        *,
        include_raw_events: bool = False,
        include_archive: bool = False,
    ) -> list[dict[str, Any]]:
        """Aggregate navigation buckets over recallable memories.

        ``include_archive=False`` (the default) reads the
        ``recallable_memories`` view, so storage-only ``bot_personal_bridge``
        archive rows can never surface as ordinary private/group windows.
        Callers that need the archive rows themselves (permission topology --
        an admin has to be able to grant access to a window whose only rows are
        archived) opt in explicitly.  Import targets deliberately do not: a
        ``bot_personal:<digest>`` row is an internal synthetic session, not a
        chat a user can import memories into.
        """
        return await asyncio.to_thread(
            self._list_memory_buckets_sync,
            limit,
            include_raw_events,
            include_archive,
        )

    async def preferred_private_session_id(self, user_id: str, bot_id: str = "") -> str:
        return await asyncio.to_thread(self._preferred_private_session_id_sync, user_id, bot_id)

    def _preferred_private_session_id_sync(self, user_id: str, bot_id: str = "") -> str:
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return ""
        bot_clause = ""
        params: list[Any] = [user_id, user_id, self._like_pattern(user_id)]
        if bot_id:
            bot_clause = """
                  AND (
                    (subject_kind='bot' AND subject_id=?)
                    OR (object_kind='bot' AND object_id=?)
                    OR CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), '')
                        ELSE ''
                       END=?
                  )
            """
            params.extend([bot_id, bot_id, bot_id])
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    session_id,
                    SUM(CASE WHEN COALESCE(import_batch_id, '')='' THEN 1 ELSE 0 END) AS native_count,
                    COUNT(*) AS total_count,
                    MAX({_memory_time_sql()}) AS latest_at
                FROM memories
                WHERE scope='private' AND session_id!=''
                  AND (subject_id=? OR object_id=? OR session_id LIKE ? ESCAPE '\\')
                  {bot_clause}
                GROUP BY session_id
                ORDER BY native_count DESC, total_count DESC, latest_at DESC
                LIMIT 64
                """,
                params,
            ).fetchall()
        for row in rows:
            parsed_scope, parsed_target = parse_scope_from_session(clean_text(row["session_id"], 200))
            if parsed_scope == "private" and clean_text(parsed_target, 120) == user_id:
                return clean_text(row["session_id"], 200)
        return ""

    @staticmethod
    def _clone_bucket_items(items: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
        sliced = items[: max(1, int(limit))] if limit is not None else items
        cloned: list[dict[str, Any]] = []
        for bucket in sliced:
            copy_bucket = dict(bucket)
            contexts = bucket.get("sample_contexts")
            if isinstance(contexts, list):
                copy_bucket["sample_contexts"] = [dict(ctx) for ctx in contexts]
            cloned.append(copy_bucket)
        return cloned

    @staticmethod
    def _buckets_cache_watermark_sync(conn: sqlite3.Connection) -> str:
        """Read trigger-backed monotonic revisions covering memories and bucket names."""
        try:
            rev_row = conn.execute(
                "SELECT revision FROM retrieval_revision WHERE singleton=1"
            ).fetchone()
            meta_row = conn.execute(
                "SELECT revision FROM buckets_meta_revision WHERE singleton=1"
            ).fetchone()
        except sqlite3.OperationalError:
            return ""
        if rev_row is None or meta_row is None:
            return ""
        return f"{int(rev_row[0] or 0)}:{int(meta_row[0] or 0)}"

    def _list_memory_buckets_sync(
        self,
        limit: int | None,
        include_raw_events: bool = False,
        include_archive: bool = False,
    ) -> list[dict[str, Any]]:
        source = "memories" if include_archive else self.RECALLABLE_MEMORY_VIEW
        sep = "\x1f"
        with self._read_conn_sync() as conn:
            cache_key: tuple[str, bool, bool] | None = None
            in_uncommitted = (not self._read_only) and conn is self._conn and self._conn.in_transaction
            started_snapshot = False
            if not in_uncommitted and not conn.in_transaction:
                conn.execute("BEGIN")
                started_snapshot = True
            try:
                if started_snapshot:
                    watermark = self._buckets_cache_watermark_sync(conn)
                    if watermark:
                        cache_key = (watermark, bool(include_raw_events), bool(include_archive))
                        with self._buckets_cache_lock:
                            cached_buckets = self._buckets_cache.get(cache_key)
                        if cached_buckets is not None:
                            return self._clone_bucket_items(cached_buckets, limit)
                rows = conn.execute(
                    f"""
                    WITH normalized AS (
                        SELECT
                            scope,
                            CASE
                                WHEN scope='group' THEN
                                    CASE
                                        WHEN group_id!='' THEN group_id
                                        WHEN object_kind='group' AND object_id!='' THEN object_id
                                        ELSE session_id
                                    END
                                ELSE
                                    CASE
                                        WHEN subject_kind='user' AND subject_id!='' AND subject_id!='self' THEN subject_id
                                        WHEN object_kind='user' AND object_id!='' AND object_id!='self' THEN object_id
                                        ELSE session_id
                                    END
                            END AS target_id,
                            CASE
                                WHEN scope='group' THEN
                                    CASE
                                        WHEN object_kind='group' AND object_name!='' THEN object_name
                                        ELSE ''
                                    END
                                ELSE
                                    CASE
                                        WHEN subject_kind='user' AND subject_id!='' AND subject_id!='self' THEN subject_name
                                        WHEN object_kind='user' AND object_id!='' AND object_id!='self' THEN object_name
                                        ELSE ''
                                    END
                            END AS target_name,
                            session_id AS sample_session_id,
                            group_id AS sample_group_id,
                            CASE
                                WHEN owner_bot_id NOT IN ('', 'self') THEN owner_bot_id
                                WHEN instr(metadata, '"owner_bot_id"') > 0 AND json_valid(metadata) THEN
                                    COALESCE(
                                        NULLIF(NULLIF(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), ''), 'self'),
                                        CASE
                                            WHEN subject_kind='bot' AND subject_id NOT IN ('', 'self') THEN subject_id
                                            WHEN object_kind='bot' AND object_id NOT IN ('', 'self') THEN object_id
                                            ELSE ''
                                        END
                                    )
                                WHEN subject_kind='bot' AND subject_id NOT IN ('', 'self') THEN subject_id
                                WHEN object_kind='bot' AND object_id NOT IN ('', 'self') THEN object_id
                                ELSE ''
                            END AS sample_bot_id,
                            lifecycle,
                            CASE
                                WHEN lifecycle!='archived'
                                     AND visibility!='internal'
                                     AND (?=1 OR lifecycle!='raw_event')
                                THEN 1
                                ELSE 0
                            END AS is_searchable,
                            CASE
                                WHEN source_plugin='bot_personal_bridge'
                                     OR lower(content) LIKE 'bot personal archive reference [%]'
                                THEN 1
                                ELSE 0
                            END AS is_bot_personal_archive,
                            occurred_at,
                            {_memory_time_sql()} AS sort_time
                        FROM {source}
                        WHERE +scope IN ('private', 'group')
                          AND review_status!='pending'
                    )
                    SELECT
                        scope,
                        target_id,
                        sample_bot_id,
                        COUNT(*) AS memory_count,
                        SUM(CASE WHEN lifecycle='archived' THEN 1 ELSE 0 END) AS archived_count,
                        SUM(is_searchable) AS searchable_count,
                        SUM(is_bot_personal_archive) AS bot_personal_count,
                        MAX(CASE WHEN is_searchable=1 THEN sort_time ELSE 0 END) AS active_latest_sort,
                        MAX(sort_time) AS latest_sort,
                        MAX(
                            printf('%d' || char(31) || '%020.6f' || char(31) || '%s' || char(31) || '%s' || char(31) || '%s',
                                   is_searchable, sort_time, sample_session_id, sample_group_id, occurred_at)
                        ) AS sample_pack,
                        MAX(
                            CASE WHEN target_name!='' THEN
                                printf('%020.6f' || char(31) || '%s' || char(31) || '%s' || char(31) || '%s',
                                       sort_time, sample_session_id, occurred_at, target_name)
                            ELSE '' END
                        ) AS name_pack,
                        MAX(
                            printf('%020.6f' || char(31) || '%s' || char(31) || '%s',
                                   sort_time, sample_session_id, occurred_at)
                        ) AS latest_pack
                    FROM normalized
                    WHERE target_id!=''
                    GROUP BY scope, target_id, sample_bot_id
                    ORDER BY
                        scope ASC,
                        CASE WHEN MAX(is_searchable)>0 THEN 0 ELSE 1 END ASC,
                        MAX(CASE WHEN is_searchable=1 THEN sort_time ELSE 0 END) DESC,
                        MAX(sort_time) DESC
                    """,
                    (1 if include_raw_events else 0,),
                ).fetchall()
                merged: dict[tuple[str, str], dict[str, Any]] = {}
                for raw in rows:
                    bucket = dict(raw)
                    sample_pack = str(bucket.pop("sample_pack", "") or "")
                    s_parts = sample_pack.split(sep, 4) if sample_pack else []
                    s_searchable = s_parts[0] == "1" if len(s_parts) >= 1 else False
                    bucket["sample_session_id"] = s_parts[2] if len(s_parts) >= 3 else ""
                    bucket["sample_group_id"] = s_parts[3] if len(s_parts) >= 4 else ""
                    bucket["active_latest_at"] = (s_parts[4] if len(s_parts) >= 5 else "") if s_searchable else ""

                    name_pack = str(bucket.pop("name_pack", "") or "")
                    if name_pack:
                        n_parts = name_pack.split(sep, 3)
                        try:
                            bucket["name_latest_sort"] = float(n_parts[0])
                        except (TypeError, ValueError):
                            bucket["name_latest_sort"] = 0.0
                        bucket["name_latest_at"] = n_parts[2] if len(n_parts) >= 3 else ""
                        bucket["target_name"] = n_parts[3] if len(n_parts) >= 4 else ""
                    else:
                        bucket["name_latest_sort"] = 0.0
                        bucket["name_latest_at"] = ""
                        bucket["target_name"] = ""

                    latest_pack = str(bucket.pop("latest_pack", "") or "")
                    l_parts = latest_pack.split(sep, 2) if latest_pack else []
                    bucket["latest_at"] = l_parts[2] if len(l_parts) >= 3 else ""

                    scope = clean_text(bucket.get("scope"), 40)
                    target_id = clean_text(bucket.get("target_id"), 200)
                    parsed_scope, parsed_target = parse_scope_from_session(target_id)
                    if parsed_scope == scope and clean_text(parsed_target, 120):
                        target_id = clean_text(parsed_target, 120)
                    key = (scope, target_id)
                    sample_context = {
                        "bot_id": clean_text(bucket.get("sample_bot_id"), 120),
                        "session_id": clean_text(bucket.get("sample_session_id"), 200),
                        "group_id": clean_text(bucket.get("sample_group_id"), 120),
                        "memory_count": int(bucket.get("memory_count") or 0),
                        "archived_count": int(bucket.get("archived_count") or 0),
                        "searchable_count": int(bucket.get("searchable_count") or 0),
                        "active_latest_at": clean_text(bucket.get("active_latest_at"), 80),
                        "latest_at": clean_text(bucket.get("latest_at"), 80),
                        "active_latest_sort": float(bucket.get("active_latest_sort") or 0),
                        "latest_sort": float(bucket.get("latest_sort") or 0),
                    }
                    candidate_priority = (
                        bool(sample_context["active_latest_at"]),
                        sample_context["active_latest_sort"] or sample_context["latest_sort"],
                    )
                    current = merged.get(key)
                    if current is None:
                        bucket["target_id"] = target_id
                        bucket["sample_contexts"] = [sample_context]
                        bucket["_sample_has_active"] = candidate_priority[0]
                        bucket["_sample_latest_sort"] = candidate_priority[1]
                        bucket["_name_latest_at"] = clean_text(bucket.get("name_latest_at"), 80)
                        bucket["_name_latest_sort"] = float(bucket.get("name_latest_sort") or 0)
                        merged[key] = bucket
                        continue
                    current["memory_count"] = int(current.get("memory_count") or 0) + int(bucket.get("memory_count") or 0)
                    current["archived_count"] = int(current.get("archived_count") or 0) + int(bucket.get("archived_count") or 0)
                    current["searchable_count"] = int(current.get("searchable_count") or 0) + int(bucket.get("searchable_count") or 0)
                    current["bot_personal_count"] = int(current.get("bot_personal_count") or 0) + int(bucket.get("bot_personal_count") or 0)
                    if sample_context["active_latest_sort"] > float(current.get("active_latest_sort") or 0):
                        current["active_latest_at"] = sample_context["active_latest_at"]
                        current["active_latest_sort"] = sample_context["active_latest_sort"]
                    if sample_context["latest_sort"] > float(current.get("latest_sort") or 0):
                        current["latest_at"] = sample_context["latest_at"]
                        current["latest_sort"] = sample_context["latest_sort"]
                    current_priority = (
                        bool(current.get("_sample_has_active")),
                        float(current.get("_sample_latest_sort") or 0),
                    )
                    if candidate_priority > current_priority:
                        current["sample_session_id"] = bucket.get("sample_session_id")
                        current["sample_group_id"] = bucket.get("sample_group_id")
                        current["sample_bot_id"] = bucket.get("sample_bot_id")
                        current["_sample_has_active"] = candidate_priority[0]
                        current["_sample_latest_sort"] = candidate_priority[1]
                    contexts = current.setdefault("sample_contexts", [])
                    existing_context = next(
                        (
                            item
                            for item in contexts
                            if clean_text(item.get("bot_id"), 120) == sample_context["bot_id"]
                        ),
                        None,
                    )
                    if existing_context is None:
                        contexts.append(sample_context)
                    else:
                        existing_priority = (
                            bool(clean_text(existing_context.get("active_latest_at"), 80)),
                            float(existing_context.get("active_latest_sort") or 0)
                            or float(existing_context.get("latest_sort") or 0),
                        )
                        existing_context["memory_count"] = int(existing_context.get("memory_count") or 0) + sample_context["memory_count"]
                        existing_context["archived_count"] = int(existing_context.get("archived_count") or 0) + sample_context["archived_count"]
                        existing_context["searchable_count"] = int(existing_context.get("searchable_count") or 0) + sample_context["searchable_count"]
                        if sample_context["active_latest_sort"] > float(existing_context.get("active_latest_sort") or 0):
                            existing_context["active_latest_at"] = sample_context["active_latest_at"]
                            existing_context["active_latest_sort"] = sample_context["active_latest_sort"]
                        if sample_context["latest_sort"] > float(existing_context.get("latest_sort") or 0):
                            existing_context["latest_at"] = sample_context["latest_at"]
                            existing_context["latest_sort"] = sample_context["latest_sort"]
                        if candidate_priority > existing_priority:
                            existing_context["session_id"] = sample_context["session_id"]
                            existing_context["group_id"] = sample_context["group_id"]
                    candidate_name = clean_text(bucket.get("target_name"), 120)
                    candidate_name_at = clean_text(bucket.get("name_latest_at"), 80)
                    candidate_name_sort = float(bucket.get("name_latest_sort") or 0)
                    current_name = clean_text(current.get("target_name"), 120)
                    current_name_at = clean_text(current.get("_name_latest_at"), 80)
                    current_name_sort = float(current.get("_name_latest_sort") or 0)
                    if (
                        candidate_name
                        and candidate_name not in {target_id, clean_text(bucket.get("sample_session_id"), 200)}
                        and (not current_name or candidate_name_sort > current_name_sort)
                    ):
                        current["target_name"] = candidate_name
                        current["_name_latest_at"] = candidate_name_at
                        current["_name_latest_sort"] = candidate_name_sort
                buckets = list(merged.values())
                for bucket in buckets:
                    contexts = bucket.get("sample_contexts") or []
                    contexts.sort(
                        key=lambda item: (
                            bool(clean_text(item.get("active_latest_at"), 80)),
                            float(item.get("active_latest_sort") or 0)
                            or float(item.get("latest_sort") or 0),
                        ),
                        reverse=True,
                    )
                    bucket.pop("_sample_has_active", None)
                    bucket.pop("_sample_latest_sort", None)
                    bucket.pop("_name_latest_at", None)
                    bucket.pop("_name_latest_sort", None)
                    bucket.pop("name_latest_at", None)
                    bucket.pop("name_latest_sort", None)
                buckets.sort(
                    key=lambda item: (
                        bool(int(item.get("searchable_count") or 0)),
                        float(item.get("active_latest_sort") or 0)
                        or float(item.get("latest_sort") or 0),
                        clean_text(item.get("scope"), 40),
                        clean_text(item.get("target_id"), 160),
                    ),
                    reverse=True,
                )
                resolved_names = self._resolve_bucket_target_names_batch_sync(conn, buckets)
                known_user_names: dict[str, str] = {}
                for bucket in buckets:
                    bucket.pop("active_latest_at", None)
                    bucket.pop("active_latest_sort", None)
                    bucket.pop("latest_sort", None)
                    for context in bucket.get("sample_contexts") or []:
                        context.pop("active_latest_at", None)
                        context.pop("active_latest_sort", None)
                        context.pop("latest_sort", None)
                    b_scope = clean_text(bucket.get("scope"), 40)
                    b_tid = clean_text(bucket.get("target_id"), 160)
                    b_fb = self._clean_window_display_name(bucket.get("target_name"))
                    resolved = (
                        b_fb
                        if (b_fb and b_fb != b_tid)
                        else resolved_names.get((b_scope, b_tid), b_fb)
                    )
                    bucket["target_name"] = resolved
                    if b_scope == "private" and b_tid and resolved and resolved != b_tid:
                        known_user_names[b_tid] = resolved
                for bucket in buckets:
                    b_scope = clean_text(bucket.get("scope"), 40)
                    b_tid = clean_text(bucket.get("target_id"), 160)
                    b_sess = clean_text(bucket.get("sample_session_id"), 200)
                    mem_cnt = int(bucket.get("memory_count") or 0)
                    bp_cnt = int(bucket.pop("bot_personal_count", 0) or 0)
                    bot_personal_only = mem_cnt > 0 and bp_cnt >= mem_cnt
                    bucket["is_bot_personal_only"] = bot_personal_only
                    bucket["target_kind"] = self._bucket_target_kind(b_scope, b_tid, b_sess)
                    category, is_system = self.classify_window_category(
                        b_scope,
                        b_tid,
                        b_sess,
                        bot_personal_only=bot_personal_only,
                    )
                    bucket["window_category"] = category
                    bucket["is_system"] = is_system
                    bucket["display_name"] = self.friendly_window_display_name(
                        b_scope,
                        b_tid,
                        target_name=clean_text(bucket.get("target_name"), 120),
                        label=clean_text(bucket.get("label"), 120),
                        window_category=category,
                        known_user_names=known_user_names,
                    )
                if cache_key is not None:
                    with self._buckets_cache_lock:
                        if len(self._buckets_cache) >= 8:
                            self._buckets_cache.clear()
                        self._buckets_cache[cache_key] = buckets
                    return self._clone_bucket_items(buckets, limit)
                return buckets[: max(1, int(limit))] if limit is not None else buckets
            finally:
                if started_snapshot:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass

    def _resolve_bucket_target_names_batch_sync(
        self,
        conn: sqlite3.Connection,
        buckets: list[dict[str, Any]],
    ) -> dict[tuple[str, str], str]:
        """Batch-resolve missing bucket display names via identities & relationship_edges."""
        need_groups: list[str] = []
        need_users: list[str] = []
        for bucket in buckets:
            scope = clean_text(bucket.get("scope"), 40)
            target_id = clean_text(bucket.get("target_id"), 160)
            fallback = self._clean_window_display_name(bucket.get("target_name"))
            if not target_id or (fallback and fallback != target_id):
                continue
            if scope == "group":
                need_groups.append(target_id)
            elif scope == "private":
                need_users.append(target_id)
        resolved: dict[tuple[str, str], str] = {}
        for scope_name, entity_kind, id_list in (
            ("group", "group", sorted(set(need_groups))),
            ("private", "user", sorted(set(need_users))),
        ):
            if not id_list:
                continue
            for chunk in self._chunk_ids(id_list):
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT entity_id, display_name
                    FROM identities
                    WHERE entity_kind=? AND entity_id IN ({marks}) AND display_name!=''
                    ORDER BY confidence DESC, updated_at DESC
                    """,
                    [entity_kind, *chunk],
                ).fetchall()
                for row in rows:
                    tid = clean_text(row["entity_id"], 160)
                    if (scope_name, tid) in resolved:
                        continue
                    name = self._clean_window_display_name(row["display_name"])
                    if name:
                        resolved[(scope_name, tid)] = name
            remaining = [tid for tid in id_list if (scope_name, tid) not in resolved]
            if not remaining:
                continue
            for chunk in self._chunk_ids(remaining):
                marks = ",".join("?" for _ in chunk)
                if scope_name == "group":
                    rows = conn.execute(
                        f"""
                        SELECT object_id AS tid, object_name AS name
                        FROM relationship_edges
                        WHERE object_kind='group' AND object_id IN ({marks}) AND object_name!=''
                        ORDER BY confidence DESC, updated_at DESC
                        """,
                        chunk,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT tid, name FROM (
                            SELECT subject_id AS tid, subject_name AS name, confidence, updated_at
                            FROM relationship_edges
                            WHERE subject_kind='user' AND subject_id IN ({marks}) AND subject_name!=''
                            UNION ALL
                            SELECT object_id AS tid, object_name AS name, confidence, updated_at
                            FROM relationship_edges
                            WHERE object_kind='user' AND object_id IN ({marks}) AND object_name!=''
                        )
                        ORDER BY confidence DESC, updated_at DESC
                        """,
                        [*chunk, *chunk],
                    ).fetchall()
                for row in rows:
                    tid = clean_text(row["tid"], 160)
                    if (scope_name, tid) in resolved:
                        continue
                    name = self._clean_window_display_name(row["name"])
                    if name:
                        resolved[(scope_name, tid)] = name
        return resolved

    @staticmethod
    def _bucket_target_kind(scope: str, target_id: str, session_id: str = "") -> str:
        if scope == "group":
            return "group"
        if scope != "private":
            return "unknown"
        target_id = clean_text(target_id, 160)
        target_lower = target_id.lower()
        session_lower = clean_text(session_id, 200).lower()
        if target_id.isdigit():
            return "qq"
        if "live2d" in session_lower:
            return "legacy_live2d"
        if target_lower.startswith("bot_personal:") or session_lower.startswith("bot_personal:"):
            return "bot_personal_archive"
        if target_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:")):
            return "internal"
        if "webchat!" in target_lower or session_lower.startswith("webchat:"):
            return "webchat"
        if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", target_id):
            return "legacy_session"
        return "private_session"

    @staticmethod
    def classify_window_category(
        scope: str,
        target_id: str,
        session_id: str = "",
        *,
        bot_personal_only: bool = False,
    ) -> tuple[str, bool]:
        """Classify a memory bucket into a user-facing window category and system flag.

        Returns ``(window_category, is_system)`` where ``window_category`` is one of:
        ``group``, ``private``, ``bot_personal_archive``, ``companion_bridge``,
        ``webchat_ephemeral``.
        """
        scope_clean = clean_text(scope, 40).lower()
        if scope_clean == "group":
            return "group", False
        tid = clean_text(target_id, 160)
        tid_lower = tid.lower()
        sess_lower = clean_text(session_id, 200).lower()
        if bot_personal_only or tid_lower.startswith("bot_personal:") or sess_lower.startswith("bot_personal:"):
            return "bot_personal_archive", True
        if (
            tid_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:"))
            or sess_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:"))
            or "live2d" in sess_lower
        ):
            return "companion_bridge", True
        if (
            "webchat!" in tid_lower
            or sess_lower.startswith("webchat:")
            or bool(re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", tid))
        ):
            return "webchat_ephemeral", True
        return "private", False

    @classmethod
    def friendly_window_display_name(
        cls,
        scope: str,
        target_id: str,
        *,
        target_name: str = "",
        label: str = "",
        window_category: str = "",
        known_user_names: dict[str, str] | None = None,
    ) -> str:
        """Build a clean, human-readable title for any real or synthetic window."""
        tid = clean_text(target_id, 160)
        names = known_user_names or {}
        for candidate in (label, target_name):
            cleaned = cls._clean_window_display_name(candidate)
            if cleaned and cleaned != tid:
                return cleaned
        category = clean_text(window_category, 40) or cls.classify_window_category(scope, tid)[0]
        if category == "bot_personal_archive":
            digest = tid.split(":", 1)[1] if ":" in tid else tid
            short = digest[:4] if len(digest) >= 4 else digest
            return f"Bot 自我日程归档 #{short}" if short else "Bot 自我日程归档"
        if category == "companion_bridge":
            lower = tid.lower()
            if lower.startswith("private_companion_v2:proactive:"):
                uid = tid.split(":", 2)[2].strip()
                owner_name = names.get(uid) or uid
                return f"主动陪伴通道 · {owner_name}" if owner_name else "主动陪伴通道"
            if lower.startswith("together_companion:"):
                uid = tid.split(":", 1)[1].strip()
                owner_name = names.get(uid) or uid
                return f"共同陪伴通道 · {owner_name}" if owner_name else "共同陪伴通道"
            if lower.startswith(("private_companion:", "private_companion_v2:")):
                tail = tid.split(":", 1)[1].strip()
                return f"陪伴联动通道 · {tail}" if tail else "陪伴联动通道"
            return f"外部联动通道 · {tid[:12]}" if tid else "外部联动通道"
        if category == "webchat_ephemeral":
            if "webchat!" in tid.lower():
                parts = tid.split("!")
                user_part = parts[1].strip() if len(parts) >= 2 else ""
                sess_part = parts[2].strip()[:6] if len(parts) >= 3 else ""
                if user_part and sess_part:
                    return f"网页对话 · {user_part} ({sess_part})"
                if user_part:
                    return f"网页对话 · {user_part}"
            return f"网页临时会话 · {tid[:8]}" if tid else "网页临时会话"
        return tid or "未命名窗口"

    def _resolve_bucket_target_name_sync(self, scope: str, target_id: str, fallback: str = "") -> str:
        fallback = self._clean_window_display_name(fallback)
        target_id = clean_text(target_id, 160)
        if fallback and fallback != target_id:
            return fallback
        if not target_id:
            return fallback

        entity_kind = "group" if scope == "group" else "user"
        row = self._conn.execute(
            """
            SELECT display_name FROM identities
            WHERE entity_kind=? AND entity_id=? AND display_name!=''
            ORDER BY confidence DESC, updated_at DESC
            LIMIT 1
            """,
            (entity_kind, target_id),
        ).fetchone()
        if row:
            name = self._clean_window_display_name(row["display_name"])
            if name:
                return name

        if scope == "group":
            row = self._conn.execute(
                """
                SELECT object_name AS name FROM relationship_edges
                WHERE object_kind='group' AND object_id=? AND object_name!=''
                ORDER BY confidence DESC, updated_at DESC
                LIMIT 1
                """,
                (target_id,),
            ).fetchone()
            if row:
                name = self._clean_window_display_name(row["name"])
                if name:
                    return name
        elif scope == "private":
            row = self._conn.execute(
                """
                SELECT name FROM (
                    SELECT subject_name AS name, confidence, updated_at FROM relationship_edges
                    WHERE subject_kind='user' AND subject_id=? AND subject_name!=''
                    UNION ALL
                    SELECT object_name AS name, confidence, updated_at FROM relationship_edges
                    WHERE object_kind='user' AND object_id=? AND object_name!=''
                )
                ORDER BY confidence DESC, updated_at DESC
                LIMIT 1
                """,
                (target_id, target_id),
            ).fetchone()
            if row:
                name = self._clean_window_display_name(row["name"])
                if name:
                    return name
        return fallback

    @staticmethod
    def _clean_window_display_name(value: Any) -> str:
        return clean_group_display_name(value)

    @staticmethod
    def _looks_like_dirty_group_repr(value: Any) -> bool:
        text = clean_text(value, 200)
        if not text:
            return False
        if re.match(r"^Group\s*ID\s*[:：]", text, re.IGNORECASE):
            return True
        if re.match(r"^\d{4,}\s+(?:Group\s*)?Name\s*[:：]", text, re.IGNORECASE):
            return True
        return bool(
            re.search(
                r"\s+(?:Avatar|Owner\s*ID|Admin\s*IDs?|Member\s*Count|Max\s*Member\s*Count)\s*[:：]",
                text,
                re.IGNORECASE,
            )
        )

    async def repair_dirty_group_names(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Preview or atomically clean legacy stringified Group reprs across storage tables."""
        return await asyncio.to_thread(self._repair_dirty_group_names_sync, dry_run)

    def _repair_dirty_group_names_sync(self, dry_run: bool = True) -> dict[str, Any]:
        like_clause = "(%s LIKE 'Group ID:%%' OR %s LIKE '%%Name:%%' OR %s LIKE '%%Avatar:%%')"
        samples: list[dict[str, str]] = []
        seen_samples: set[tuple[str, str]] = set()
        table_specs = (
            ("identities", "id", "display_name", "entity_kind='group'"),
            ("memories", "id", "object_name", "object_kind='group'"),
            ("relationship_edges", "id", "object_name", "object_kind='group'"),
        )
        plans: dict[str, list[tuple[str, str]]] = {t: [] for t, _, _, _ in table_specs}
        with self._lock:
            for table, pk_col, name_col, kind_filter in table_specs:
                cond = like_clause % (name_col, name_col, name_col)
                rows = self._conn.execute(
                    f"SELECT {pk_col} AS pk, {name_col} AS raw_name FROM {table} "
                    f"WHERE {kind_filter} AND {name_col}!='' AND {cond}"
                ).fetchall()
                for row in rows:
                    raw_name = str(row["raw_name"] or "")
                    if not self._looks_like_dirty_group_repr(raw_name):
                        continue
                    cleaned = self._clean_window_display_name(raw_name)
                    if not cleaned or cleaned == raw_name:
                        continue
                    plans[table].append((cleaned, str(row["pk"])))
                    pair_key = (raw_name, cleaned)
                    if pair_key not in seen_samples and len(samples) < 20:
                        seen_samples.add(pair_key)
                        samples.append({"before": raw_name, "after": cleaned, "table": table})

            counts = {table: len(items) for table, items in plans.items()}
            total = sum(counts.values())
            if dry_run or total == 0:
                return {
                    "dry_run": bool(dry_run),
                    "applied": False,
                    "total_candidates": total,
                    "by_table": counts,
                    "samples": samples,
                }

            now = utc_now()
            with self._transaction_sync():
                for table, pk_col, name_col, _ in table_specs:
                    updates = plans[table]
                    if not updates:
                        continue
                    self._conn.executemany(
                        f"UPDATE {table} SET {name_col}=?, updated_at=? WHERE {pk_col}=?",
                        [(cleaned, now, pk) for cleaned, pk in updates],
                    )
            with self._buckets_cache_lock:
                self._buckets_cache.clear()
        return {
            "dry_run": False,
            "applied": True,
            "total_candidates": total,
            "updated_total": total,
            "by_table": counts,
            "samples": samples,
        }

    async def list_acl_rules(
        self,
        *,
        owner_scope: str = "",
        owner_id: str = "",
        reader_scope: str = "",
        reader_id: str = "",
        effect: str = "",
        enabled_only: bool = True,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._list_acl_rules_sync,
            owner_scope,
            owner_id,
            reader_scope,
            reader_id,
            effect,
            enabled_only,
        )

    def _list_acl_rules_sync(
        self,
        owner_scope: str,
        owner_id: str,
        reader_scope: str,
        reader_id: str,
        effect: str,
        enabled_only: bool,
    ) -> list[dict[str, Any]]:
        where = "1=1"
        params: list[Any] = []
        if enabled_only:
            where += " AND enabled=1"
        if owner_scope:
            where += " AND owner_scope=?"
            params.append(clean_text(owner_scope, 40))
        if owner_id:
            where += " AND owner_id=?"
            params.append(clean_text(owner_id, 160))
        if reader_scope:
            where += " AND reader_scope=?"
            params.append(clean_text(reader_scope, 40))
        if reader_id:
            where += " AND reader_id=?"
            params.append(clean_text(reader_id, 160))
        if effect:
            where += " AND effect=?"
            params.append(self._normalize_acl_effect(effect))
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memory_acl_rules
                WHERE {where}
                ORDER BY updated_at DESC, created_at DESC
                """,
                params,
            ).fetchall()
        return [self._acl_rule_from_row(row) for row in rows]

    async def upsert_acl_rule(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        reader_scope: str,
        reader_id: str,
        effect: str = "allow",
        enabled: bool = True,
        note: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._upsert_acl_rule_sync,
            owner_scope,
            owner_id,
            reader_scope,
            reader_id,
            effect,
            enabled,
            note,
        )

    def _upsert_acl_rule_sync(
        self,
        owner_scope: str,
        owner_id: str,
        reader_scope: str,
        reader_id: str,
        effect: str,
        enabled: bool,
        note: str,
        _commit: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        owner_scope = clean_text(owner_scope, 40)
        owner_id = clean_text(owner_id, 160)
        reader_scope = clean_text(reader_scope, 40)
        reader_id = clean_text(reader_id, 160)
        effect = self._normalize_acl_effect(effect)
        data = {
            "id": new_id("acl"),
            "owner_scope": owner_scope,
            "owner_id": owner_id,
            "reader_scope": reader_scope,
            "reader_id": reader_id,
            "effect": effect,
            "enabled": 1 if enabled else 0,
            "note": clean_text(note, 300),
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO memory_acl_rules(
                    id, owner_scope, owner_id, reader_scope, reader_id, effect, enabled, note, created_at, updated_at
                )
                VALUES(:id, :owner_scope, :owner_id, :reader_scope, :reader_id, :effect, :enabled, :note, :created_at, :updated_at)
                ON CONFLICT(owner_scope, owner_id, reader_scope, reader_id) DO UPDATE SET
                    effect=excluded.effect,
                    enabled=excluded.enabled,
                    note=excluded.note,
                    updated_at=excluded.updated_at
                """,
                data,
            )
            row = self._conn.execute(
                """
                SELECT * FROM memory_acl_rules
                WHERE owner_scope=? AND owner_id=? AND reader_scope=? AND reader_id=?
                """,
                (owner_scope, owner_id, reader_scope, reader_id),
            ).fetchone()
            if _commit:
                self._conn.commit()
        return self._acl_rule_from_row(row) if row else data

    async def delete_acl_rule(self, rule_id: str) -> bool:
        return await asyncio.to_thread(self._delete_acl_rule_sync, rule_id)

    def _delete_acl_rule_sync(self, rule_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM memory_acl_rules WHERE id=?",
                (clean_text(rule_id, 120),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _acl_rule_from_row(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["enabled"] = bool(item.get("enabled"))
        item["effect"] = item.get("effect") or "allow"
        return item

    async def get_acl_policy(self, window_scope: str, window_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_acl_policy_sync, window_scope, window_id)

    def _get_acl_policy_sync(self, window_scope: str, window_id: str) -> dict[str, Any]:
        window_scope = clean_text(window_scope, 40)
        window_id = clean_text(window_id, 160)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memory_acl_policies WHERE window_scope=? AND window_id=?",
                (window_scope, window_id),
            ).fetchone()
        if not row:
            return self._default_acl_policy(window_scope, window_id)
        return self._acl_policy_from_row(row)

    async def list_acl_policies(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_acl_policies_sync)

    def _list_acl_policies_sync(self) -> list[dict[str, Any]]:
        with self._read_conn_sync() as conn:
            rows = conn.execute("SELECT * FROM memory_acl_policies").fetchall()
        return [self._acl_policy_from_row(row) for row in rows]

    async def upsert_acl_policy(
        self,
        *,
        window_scope: str,
        window_id: str,
        read_mode: str = "",
        share_mode: str = "",
        capture_enabled: Any = _ACL_UNSET,
        recall_enabled: Any = _ACL_UNSET,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._upsert_acl_policy_sync,
            window_scope,
            window_id,
            read_mode,
            share_mode,
            capture_enabled,
            recall_enabled,
        )

    def _upsert_acl_policy_sync(
        self,
        window_scope: str,
        window_id: str,
        read_mode: str,
        share_mode: str,
        capture_enabled: Any = _ACL_UNSET,
        recall_enabled: Any = _ACL_UNSET,
        _commit: bool = True,
    ) -> dict[str, Any]:
        window_scope = clean_text(window_scope, 40)
        window_id = clean_text(window_id, 160)
        current = self._get_acl_policy_sync(window_scope, window_id)
        read_mode = self._normalize_acl_mode(read_mode or current.get("read_mode"))
        share_mode = self._normalize_acl_mode(share_mode or current.get("share_mode"))
        next_capture = (
            current.get("capture_enabled")
            if capture_enabled is _ACL_UNSET
            else self._normalize_acl_feature_override(capture_enabled)
        )
        next_recall = (
            current.get("recall_enabled")
            if recall_enabled is _ACL_UNSET
            else self._normalize_acl_feature_override(recall_enabled)
        )
        now = utc_now()
        data = {
            "id": current.get("id") or new_id("acl_policy"),
            "window_scope": window_scope,
            "window_id": window_id,
            "read_mode": read_mode,
            "share_mode": share_mode,
            "capture_enabled": next_capture,
            "recall_enabled": next_recall,
            "created_at": current.get("created_at") or now,
            "updated_at": now,
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO memory_acl_policies(
                    id, window_scope, window_id, read_mode, share_mode,
                    capture_enabled, recall_enabled, created_at, updated_at
                )
                VALUES(:id, :window_scope, :window_id, :read_mode, :share_mode,
                       :capture_enabled, :recall_enabled, :created_at, :updated_at)
                ON CONFLICT(window_scope, window_id) DO UPDATE SET
                    read_mode=excluded.read_mode,
                    share_mode=excluded.share_mode,
                    capture_enabled=excluded.capture_enabled,
                    recall_enabled=excluded.recall_enabled,
                    updated_at=excluded.updated_at
                """,
                data,
            )
            row = self._conn.execute(
                "SELECT * FROM memory_acl_policies WHERE window_scope=? AND window_id=?",
                (window_scope, window_id),
            ).fetchone()
            if _commit:
                self._conn.commit()
                # Only a committed row may become the in-process authority; the
                # transactional branch is staged until its writer commits.
                self._publish_acl_projection_sync(
                    (window_scope, window_id),
                    (next_capture, next_recall),
                )
            else:
                self._stage_acl_projection_sync(
                    (window_scope, window_id),
                    (next_capture, next_recall),
                )
        return self._acl_policy_from_row(row) if row else data

    async def delete_acl_policy(self, window_scope: str, window_id: str) -> bool:
        return await asyncio.to_thread(self._delete_acl_policy_sync, window_scope, window_id)

    def _delete_acl_policy_sync(
        self,
        window_scope: str,
        window_id: str,
        *,
        _commit: bool = True,
    ) -> bool:
        window_scope = clean_text(window_scope, 40)
        window_id = clean_text(window_id, 160)
        if not window_scope or not window_id:
            return False
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM memory_acl_policies WHERE window_scope=? AND window_id=?",
                (window_scope, window_id),
            )
            deleted = cur.rowcount > 0
            if _commit:
                self._conn.commit()
                self._drop_acl_projection_sync((window_scope, window_id))
            else:
                self._stage_acl_projection_sync((window_scope, window_id), None)
        return deleted

    async def apply_acl_batch(
        self,
        *,
        upsert_rules: list[dict[str, Any]] | None = None,
        delete_rule_ids: list[str] | None = None,
        upsert_policies: list[dict[str, Any]] | None = None,
        delete_policies: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically apply a batch of ACL rule/policy mutations in one transaction."""
        return await asyncio.to_thread(
            self._apply_acl_batch_sync,
            upsert_rules or [],
            delete_rule_ids or [],
            upsert_policies or [],
            delete_policies or [],
        )

    def _apply_acl_batch_sync(
        self,
        upsert_rules: list[dict[str, Any]],
        delete_rule_ids: list[str],
        upsert_policies: list[dict[str, Any]],
        delete_policies: list[dict[str, Any]],
    ) -> dict[str, Any]:
        upserted_rules: list[dict[str, Any]] = []
        deleted_rule_count = 0
        upserted_policies: list[dict[str, Any]] = []
        deleted_policy_count = 0
        with self._lock:
            with self._transaction_sync():
                for rid in delete_rule_ids:
                    clean_id = clean_text(rid, 120)
                    if not clean_id:
                        continue
                    cur = self._conn.execute("DELETE FROM memory_acl_rules WHERE id=?", (clean_id,))
                    deleted_rule_count += int(cur.rowcount or 0)
                for item in upsert_rules:
                    rule = self._upsert_acl_rule_sync(
                        clean_text(item.get("owner_scope"), 40),
                        clean_text(item.get("owner_id"), 160),
                        clean_text(item.get("reader_scope"), 40),
                        clean_text(item.get("reader_id"), 160),
                        clean_text(item.get("effect"), 20) or "allow",
                        bool(item.get("enabled", True)),
                        clean_text(item.get("note"), 300),
                        _commit=False,
                    )
                    upserted_rules.append(rule)
                for item in delete_policies:
                    ws = clean_text(item.get("window_scope") or item.get("scope"), 40)
                    wid = clean_text(item.get("window_id") or item.get("id"), 160)
                    if self._delete_acl_policy_sync(ws, wid, _commit=False):
                        deleted_policy_count += 1
                for item in upsert_policies:
                    ws = clean_text(item.get("window_scope") or item.get("scope"), 40)
                    wid = clean_text(item.get("window_id") or item.get("id"), 160)
                    cap = item["capture_enabled"] if "capture_enabled" in item else _ACL_UNSET
                    rec = item["recall_enabled"] if "recall_enabled" in item else _ACL_UNSET
                    pol = self._upsert_acl_policy_sync(
                        ws,
                        wid,
                        clean_text(item.get("read_mode"), 20),
                        clean_text(item.get("share_mode"), 20),
                        capture_enabled=cap,
                        recall_enabled=rec,
                        _commit=False,
                    )
                    upserted_policies.append(pol)
        return {
            "upserted_rules": upserted_rules,
            "deleted_rule_count": deleted_rule_count,
            "upserted_policies": upserted_policies,
            "deleted_policy_count": deleted_policy_count,
        }

    @staticmethod
    def _default_acl_policy(window_scope: str, window_id: str) -> dict[str, Any]:
        default_mode = "blacklist" if clean_text(window_scope, 40) == "group" else "whitelist"
        return {
            "id": "",
            "window_scope": window_scope,
            "window_id": window_id,
            "read_mode": default_mode,
            "share_mode": default_mode,
            "capture_enabled": None,
            "recall_enabled": None,
            "created_at": "",
            "updated_at": "",
        }

    @classmethod
    def _acl_policy_from_row(cls, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["read_mode"] = cls._normalize_acl_mode(item.get("read_mode"))
        item["share_mode"] = cls._normalize_acl_mode(item.get("share_mode"))
        for key in ("capture_enabled", "recall_enabled"):
            value = item.get(key)
            item[key] = None if value is None else bool(value)
        return item

    @staticmethod
    def _normalize_acl_feature_override(value: Any) -> bool | None:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
        return bool(value)

    def get_scope_feature_override_sync(self, scope: str, window_id: str) -> dict[str, bool | None]:
        """Return the window override from the in-process ACL projection.

        Synchronous callers (capture, recall and topology checks) run on the
        event loop thread, so this must stay free of SQL I/O and of the store
        write lock.  The projection is loaded once at startup, republished by
        the write path after its commit, and reconciled in the background, so
        a missing entry means the window genuinely has no stored policy.
        """
        scope = clean_text(scope, 40)
        window_id = clean_text(window_id, 160)
        if scope not in {"private", "group"} or not window_id:
            return {"capture_enabled": None, "recall_enabled": None}
        cached = self._acl_feature_override_cache.get((scope, window_id))
        if cached is None:
            return {"capture_enabled": None, "recall_enabled": None}
        capture_enabled, recall_enabled = cached
        return {
            "capture_enabled": capture_enabled,
            "recall_enabled": recall_enabled,
        }

    @staticmethod
    def _normalize_acl_effect(effect: Any) -> str:
        return "deny" if clean_text(effect, 20).lower() in {"deny", "block", "blacklist"} else "allow"

    @staticmethod
    def _normalize_acl_mode(mode: Any) -> str:
        return "blacklist" if clean_text(mode, 20).lower() in {"blacklist", "deny", "block"} else "whitelist"

    async def get_memory(self, memory_id: str) -> MemoryRecord | None:
        return await self._run_recoverable_database_operation(self._get_memory_sync, memory_id)

    def _get_memory_sync(self, memory_id: str) -> MemoryRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return MemoryRecord.from_row(row) if row else None

    async def get_memories_by_ids(self, memory_ids: list[str]) -> dict[str, MemoryRecord]:
        return await self._run_recoverable_database_operation(self._get_memories_by_ids_sync, memory_ids)

    def _get_memories_by_ids_sync(self, memory_ids: list[str]) -> dict[str, MemoryRecord]:
        ids = [clean_text(mid, 120) for mid in memory_ids if clean_text(mid, 120)]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        return {row["id"]: MemoryRecord.from_row(row) for row in rows}

    async def update_memory_owner_bot(self, memory_id: str, owner_bot_id: str) -> bool:
        """Update the Memory Atom owner and its mirrored metadata field."""
        return await self._run_recoverable_database_operation(
            self._update_memory_owner_bot_sync,
            memory_id,
            owner_bot_id,
        )

    def _update_memory_owner_bot_sync(self, memory_id: str, owner_bot_id: str) -> bool:
        memory_id = clean_text(memory_id, 120)
        owner_bot_id = clean_text(owner_bot_id, 120)
        if not memory_id or not owner_bot_id or owner_bot_id.casefold() in {"self", "bot", "bot_self"}:
            return False
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                if not row:
                    return False
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["owner_bot_id"] = owner_bot_id
                atom = self._memory_atom_record_for_row(
                    row,
                    metadata=json_dumps(metadata),
                    owner_bot_id=owner_bot_id,
                )
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET owner_bot_id=?, metadata=?, canonical_key=?, content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        owner_bot_id,
                        json_dumps(metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        memory_id,
                    ),
                )
                refreshed = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                self._upsert_memory_fts_row(refreshed)
                return cur.rowcount > 0

    async def correct_user_memory(self, ctx, *, action="correct", memory_id="", expected_version="",
                                  correction_id="", content="", profile_value="", profile_polarity="", trace_id=""):
        return await self._run_recoverable_database_operation(
            self._correct_user_memory_sync, ctx, action, memory_id, expected_version,
            correction_id, content, profile_value, profile_polarity, trace_id,
        )

    def _correct_user_memory_sync(self, ctx, action, memory_id, expected_version,
                                 correction_id, content, profile_value, profile_polarity, trace_id):
        if action not in {"correct", "lookup"} or not correction_id or len(correction_id) > 120:
            raise MemoryRevisionError("invalid_correction_request")
        scope_ref = correction_scope(ctx)
        request_hash = digest([memory_id, expected_version, content, profile_value, profile_polarity, ctx.message_id, ctx.message_text])
        with self._lock, self._transaction_sync():
            existing = self._conn.execute(
                "SELECT * FROM memory_correction_receipts WHERE scope_ref=? AND correction_id=?",
                (scope_ref, correction_id),
            ).fetchone()
            if existing:
                if action != "lookup" and existing["request_hash"] != request_hash:
                    raise MemoryRevisionError("idempotency_conflict")
                return {**json_loads(existing["receipt"], {}), "deduplicated": True}
            if action == "lookup":
                return {"ok": False, "reason_code": "correction_receipt_missing"}
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            old = MemoryRecord.from_row(row) if row else None
            if old is None or not correction_owner(ctx, old):
                raise MemoryRevisionError("memory_not_owned")
            if memory_ref(old)["version"] != expected_version or not current_memory(old):
                raise MemoryRevisionError("memory_revision_conflict")
            correction_ref = "correction:" + digest([scope_ref, correction_id])
            replacement = revised_memory(
                old, ctx, content=content, profile_value=profile_value,
                profile_polarity=profile_polarity,
                correction_ref=correction_ref, new_id="mem_" + digest([scope_ref, correction_id])[:32],
            )
            old_ref = memory_ref(old)
            old.validity_status, old.lifecycle, old.updated_at = "superseded", "archived", utc_now()
            old.metadata = {**old.metadata, "superseded_by": replacement.id, "correction_ref": correction_ref}
            if old.memory_type in self.PROFILE_MEMORY_TYPES:
                old.metadata.update(profile_state="superseded", profile_status="superseded")
            self._write_memory_record_sync(old)
            if self._profile_single_value_domain_conflict_sync(replacement):
                raise MemoryRevisionError("profile_revision_conflict")
            self._write_memory_record_sync(replacement)
            receipt = {
                "ok": True, "status": "succeeded", "effect_state": "committed", "deduplicated": False,
                "correction_id": correction_id, "correction_ref": correction_ref, "trace_id": trace_id,
                "old_ref": old_ref, "new_ref": memory_ref(replacement), "committed_at": replacement.created_at,
                "source_message_id": ctx.message_id,
            }
            self._conn.execute(
                "INSERT INTO memory_correction_receipts(scope_ref, correction_id, request_hash, receipt) VALUES(?,?,?,?)",
                (scope_ref, correction_id, request_hash, json_dumps(receipt)),
            )
            return receipt

    async def update_memory_payload(
        self,
        memory_id: str,
        *,
        memory_type: str | None = None,
        content: str | None = None,
        evidence: str | None = None,
        importance: Any | None = None,
        confidence: Any | None = None,
        visibility: str | None = None,
        sayability: str | None = None,
        lifecycle: str | None = None,
        review_status: str | None = None,
        metadata: dict[str, Any] | None = None,
        validity_status: str | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        salience: Any | None = None,
        durability: str | None = None,
        sensitivity: str | None = None,
    ) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_memory_payload_sync,
            memory_id,
            memory_type,
            content,
            evidence,
            importance,
            confidence,
            visibility,
            lifecycle,
            review_status,
            metadata,
            validity_status,
            valid_from,
            valid_to,
            salience,
            durability,
            sensitivity,
            sayability,
        )

    def _update_memory_payload_sync(
        self,
        memory_id: str,
        memory_type: str | None,
        content: str | None,
        evidence: str | None,
        importance: Any | None,
        confidence: Any | None,
        visibility: str | None,
        lifecycle: str | None,
        review_status: str | None,
        metadata: dict[str, Any] | None,
        validity_status: str | None,
        valid_from: str | None,
        valid_to: str | None,
        salience: Any | None,
        durability: str | None,
        sensitivity: str | None,
        sayability: str | None = None,
    ) -> bool:
        memory_id = clean_text(memory_id, 120)
        with self._lock:
            with self._transaction_sync():
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                if not row:
                    return False
                next_type = clean_text(memory_type if memory_type is not None else row["memory_type"], 80) or row["memory_type"]
                next_content = clean_text(
                    redact_sensitive_text(content if content is not None else row["content"]),
                    4000,
                )
                next_evidence = clean_text(
                    redact_sensitive_text(evidence if evidence is not None else row["evidence"]),
                    4000,
                )
                next_visibility = clean_text(visibility if visibility is not None else row["visibility"], 40) or row["visibility"]
                raw_sayability = clean_text(
                    sayability if sayability is not None else row["sayability"],
                    40,
                ).lower()
                next_sayability = raw_sayability if raw_sayability in {"direct", "indirect"} else (clean_text(row["sayability"], 40) or "indirect")
                next_lifecycle = clean_text(lifecycle if lifecycle is not None else row["lifecycle"], 40) or row["lifecycle"]
                next_review_status = clean_text(
                    review_status if review_status is not None else row["review_status"],
                    40,
                ) or row["review_status"]
                next_metadata = metadata if isinstance(metadata, dict) else json_loads(row["metadata"], {})
                if not isinstance(next_metadata, dict):
                    next_metadata = {}
                next_metadata = redact_sensitive_value(next_metadata)
                prospective = MemoryRecord.from_row(row)
                prospective.memory_type = next_type
                prospective.visibility = next_visibility
                prospective.lifecycle = next_lifecycle
                prospective.review_status = next_review_status
                prospective.metadata = dict(next_metadata)
                current = MemoryRecord.from_row(row)
                if (
                    self._profile_single_value_invariant_signature(current)
                    != self._profile_single_value_invariant_signature(prospective)
                    and self._profile_single_value_domain_conflict_sync(prospective)
                ):
                    return False
                try:
                    next_importance = max(0.0, min(1.0, float(importance if importance is not None else row["importance"])))
                except Exception:
                    next_importance = float(row["importance"] or 0.3)
                try:
                    next_confidence = max(0.0, min(1.0, float(confidence if confidence is not None else row["confidence"])))
                except Exception:
                    next_confidence = float(row["confidence"] or 0.5)
                current_validity = normalize_validity_status(row["validity_status"])
                if validity_status is None:
                    next_validity = current_validity
                    if lifecycle is not None and next_lifecycle == "archived":
                        next_validity = "archived"
                    elif lifecycle is not None and current_validity == "archived" and next_lifecycle != "archived":
                        next_validity = "active"
                else:
                    requested_validity = clean_text(validity_status, 24).lower()
                    next_validity = normalize_validity_status(requested_validity, current_validity)
                if next_lifecycle == "archived" or next_validity == "archived":
                    next_lifecycle = "archived"
                    next_validity = "archived"
                next_valid_from = clean_text(
                    valid_from if valid_from is not None else row["valid_from"],
                    80,
                )
                next_valid_to = clean_text(
                    valid_to if valid_to is not None else row["valid_to"],
                    80,
                )
                next_salience = clamp_score(
                    salience if salience is not None else row["salience"],
                    float(row["salience"] or next_importance),
                )
                requested_durability = clean_text(
                    durability if durability is not None else row["durability"],
                    24,
                ).lower()
                next_durability = normalize_durability(
                    requested_durability,
                    clean_text(row["durability"], 24) if row["durability"] in DURABILITY_LEVELS else "normal",
                )
                requested_sensitivity = clean_text(
                    sensitivity if sensitivity is not None else row["sensitivity"],
                    24,
                ).lower()
                next_sensitivity = normalize_sensitivity(
                    requested_sensitivity,
                    clean_text(row["sensitivity"], 24) if row["sensitivity"] in SENSITIVITY_LEVELS else "private",
                )
                atom = self._memory_atom_record_for_row(
                    row,
                    reset_semantic_keys=memory_type is not None or content is not None,
                    memory_type=next_type,
                    content=next_content,
                    evidence=next_evidence,
                    visibility=next_visibility,
                    lifecycle=next_lifecycle,
                    review_status=next_review_status,
                    metadata=json_dumps(next_metadata),
                    importance=next_importance,
                    confidence=next_confidence,
                )
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET memory_type=?,
                        content=?,
                        evidence=?,
                        importance=?,
                        confidence=?,
                        visibility=?,
                        sayability=?,
                        lifecycle=?,
                        validity_status=?,
                        valid_from=?,
                        valid_to=?,
                        salience=?,
                        durability=?,
                        sensitivity=?,
                        review_status=?,
                        metadata=?,
                        canonical_key=?,
                        content_fingerprint=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        next_type,
                        next_content,
                        next_evidence,
                        next_importance,
                        next_confidence,
                        next_visibility,
                        next_sayability,
                        next_lifecycle,
                        next_validity,
                        next_valid_from,
                        next_valid_to,
                        next_salience,
                        next_durability,
                        next_sensitivity,
                        next_review_status,
                        json_dumps(next_metadata),
                        atom.canonical_key,
                        atom.content_fingerprint,
                        utc_now(),
                        memory_id,
                    ),
                )
                row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
                self._upsert_memory_fts_row(row)
                return cur.rowcount > 0

    async def update_memory_reaction_feedback(
        self,
        memory_id: str,
        *,
        reaction: str,
        evidence: str,
        source_id: str = "",
        mention_delta: float = 0.0,
        confidence_delta: float = 0.0,
        emotional_delta: float = 0.0,
    ) -> bool:
        return await asyncio.to_thread(
            self._update_memory_reaction_feedback_sync,
            memory_id,
            reaction,
            evidence,
            source_id,
            mention_delta,
            confidence_delta,
            emotional_delta,
        )

    def _update_memory_reaction_feedback_sync(
        self,
        memory_id: str,
        reaction: str,
        evidence: str,
        source_id: str,
        mention_delta: float,
        confidence_delta: float,
        emotional_delta: float,
    ) -> bool:
        memory_id = clean_text(memory_id, 120)
        reaction = clean_text(reaction, 60)
        evidence = clean_text(redact_sensitive_text(evidence), 500)
        with self._lock:
            row = self._conn.execute("SELECT metadata, confidence FROM memories WHERE id=?", (memory_id,)).fetchone()
            if not row:
                return False
            metadata = json_loads(row["metadata"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            feedback = metadata.get("mention_feedback")
            if not isinstance(feedback, dict):
                feedback = {}
            source_id = clean_text(source_id, 120)
            applied_sources = feedback.get("applied_sources")
            if not isinstance(applied_sources, list):
                applied_sources = []
            if source_id and source_id in applied_sources:
                return False
            if source_id:
                applied_sources.append(source_id)
                feedback["applied_sources"] = applied_sources[-12:]
            count_key = f"{reaction}_count"
            try:
                feedback[count_key] = int(feedback.get(count_key) or 0) + 1
            except Exception:
                feedback[count_key] = 1
            now = utc_now()
            feedback["last_reaction"] = reaction
            feedback["last_reaction_at"] = now
            if evidence:
                feedback["last_evidence"] = evidence
            metadata["mention_feedback"] = feedback
            try:
                mentionability = float(metadata.get("mentionability_score", 0.5) or 0.5)
            except Exception:
                mentionability = 0.5
            mentionability = max(0.0, min(1.0, mentionability + float(mention_delta or 0.0)))
            metadata["mentionability_score"] = round(mentionability, 3)
            if reaction in {"awkward", "denied"} and mentionability <= 0.35:
                metadata["mention_policy"] = "avoid_unless_asked"
            elif reaction in {"accepted", "comforted", "touched", "nostalgic"} and mentionability >= 0.62:
                metadata["mention_policy"] = "soft_echo"
            if reaction == "corrected" and evidence:
                metadata["user_correction"] = {
                    "text": evidence,
                    "created_at": now,
                }
                metadata["mention_policy"] = "avoid_unless_asked"
            try:
                confidence = max(0.0, min(1.0, float(row["confidence"] or 0.5) + float(confidence_delta or 0.0)))
            except Exception:
                confidence = float(row["confidence"] or 0.5)
            if emotional_delta:
                try:
                    emotional = float(metadata.get("emotional_weight") or 0.0)
                except Exception:
                    emotional = 0.0
                metadata["emotional_weight"] = round(max(0.0, min(1.0, emotional + float(emotional_delta or 0.0))), 3)
            cur = self._conn.execute(
                """
                UPDATE memories
                SET metadata=?,
                    confidence=?,
                    updated_at=?
                WHERE id=?
                """,
                (json_dumps(metadata), confidence, now, memory_id),
            )
            row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            self._upsert_memory_fts_row(row)
            self._conn.commit()
            return cur.rowcount > 0

    async def delete_memory(self, memory_id: str, *, purge_sources: bool = False) -> bool:
        return await self._run_recoverable_database_operation(
            self._delete_memory_sync, memory_id, purge_sources=purge_sources
        )

    async def delete_memory_report(
        self, memory_id: str, *, purge_sources: bool = True
    ) -> dict[str, int]:
        """删除一条记忆并返回各表清理明细（面板/命令用它说明「删干净了」）。"""
        memory_id = clean_text(memory_id, 120)
        if not memory_id:
            return {}
        return await asyncio.to_thread(
            self._delete_memory_report_sync, memory_id, purge_sources
        )

    def _delete_memory_report_sync(
        self, memory_id: str, purge_sources: bool = True
    ) -> dict[str, int]:
        with self._lock:
            with self._transaction_sync():
                exists = self._conn.execute(
                    "SELECT 1 FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if exists is None:
                    return {}
                return self._delete_memory_cascade_sync(
                    [memory_id], purge_sources=purge_sources
                )

    async def erase_person_data(
        self, *, user_id: str, platform: str = "", bot_id: str = ""
    ) -> dict[str, Any]:
        """按人擦除（被遗忘权）：记忆、原话、人卡、分量、情绪、画像、注入日志一起清。"""
        result = await asyncio.to_thread(
            self._erase_person_data_sync, user_id, platform, bot_id
        )
        self.invalidate_registered_caches(reason="erase_person_data")
        return result

    @staticmethod
    def _timeline_ids_in_metadata(value: Any) -> set[str]:
        refs: set[str] = set()
        if isinstance(value, dict):
            for item in value.values():
                refs.update(MemoryStore._timeline_ids_in_metadata(item))
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                refs.update(MemoryStore._timeline_ids_in_metadata(item))
        elif isinstance(value, str):
            ref = value.strip()
            if ref.startswith("timeline:"):
                ref = ref[len("timeline:"):]
            if ref.startswith("tl_") and len(ref) <= 160:
                refs.add(ref)
        return refs

    def _timeline_reference_memories_sync(
        self, event_ids: set[str]
    ) -> list[tuple[str, dict[str, Any]]]:
        if not event_ids:
            return []
        matches: list[tuple[str, dict[str, Any]]] = []
        # S5：先在 SQL 侧把「metadata 里根本没有 tl_ 引用」的行滤掉，只对可能的行
        # 做 json 解析。老库/只读快照没有生成列时退回全表，行为不变。
        if self._memory_timeline_ref_available_sync():
            query = "SELECT id, metadata FROM memories WHERE has_timeline_ref = 1"
        else:
            query = "SELECT id, metadata FROM memories"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        for row in rows:
            metadata = json_loads(row["metadata"], {})
            if not isinstance(metadata, dict):
                continue
            if event_ids.intersection(self._timeline_ids_in_metadata(metadata)):
                matches.append((clean_text(row["id"], 120), metadata))
        return matches

    def _mark_timeline_sources_expired_sync(self, event_ids: list[str]) -> int:
        targets = {
            clean_text(value, 160)
            for value in event_ids
            if clean_text(value, 160).startswith("tl_")
        }
        if not targets:
            return 0
        changed = 0
        now = utc_now()
        with self._lock:
            for memory_id, metadata in self._timeline_reference_memories_sync(targets):
                previous = metadata.get("source_expired_event_ids")
                expired = [
                    clean_text(value, 160)
                    for value in previous
                    if clean_text(value, 160)
                ] if isinstance(previous, list) else []
                matching = targets.intersection(self._timeline_ids_in_metadata(metadata))
                merged = list(dict.fromkeys([*expired, *sorted(matching)]))
                if merged == expired:
                    continue
                metadata["source_expired_event_ids"] = merged
                self._conn.execute(
                    "UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                    (json_dumps(metadata), now, memory_id),
                )
                changed += 1
        return changed

    def _delete_memories_referencing_timeline_ids_sync(self, event_ids: list[str]) -> int:
        targets = {
            clean_text(value, 160)
            for value in event_ids
            if clean_text(value, 160).startswith("tl_")
        }
        if not targets:
            return 0
        with self._lock:
            memory_ids = [
                memory_id
                for memory_id, _metadata in self._timeline_reference_memories_sync(targets)
            ]
            for memory_id in memory_ids:
                self._conn.execute("DELETE FROM review_queue WHERE memory_id=?", (memory_id,))
                self._conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                self._conn.execute("DELETE FROM relationship_edges WHERE source_memory_id=?", (memory_id,))
                self._conn.execute("DELETE FROM knowledge_edges WHERE source_memory_id=?", (memory_id,))
                self._delete_memory_fts_row(memory_id)
                self._conn.execute("DELETE FROM memories WHERE id=?", (memory_id,))
        return len(memory_ids)

    def _table_exists_sync(self, table: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)
        ).fetchone()
        return row is not None

    def _delete_orphan_knowledge_nodes_sync(
        self,
        candidate_node_ids: list[str] | set[str] | tuple[str, ...],
    ) -> int:
        """Delete candidate knowledge_nodes with zero remaining incident edges in bounded batches."""
        unique_ids = list(
            dict.fromkeys(
                clean_text(node_id, 120)
                for node_id in candidate_node_ids
                if clean_text(node_id, 120)
            )
        )
        if not unique_ids:
            return 0
        removed = 0
        for chunk in _chunk_sequence(unique_ids, SQLITE_IN_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            used_ids = {
                str(row[0])
                for row in self._conn.execute(
                    f"""
                    SELECT source_node_id AS node_id FROM knowledge_edges WHERE source_node_id IN ({placeholders})
                    UNION
                    SELECT target_node_id AS node_id FROM knowledge_edges WHERE target_node_id IN ({placeholders})
                    """,
                    [*chunk, *chunk],
                ).fetchall()
            }
            orphan_ids = [node_id for node_id in chunk if node_id not in used_ids]
            if orphan_ids:
                del_placeholders = ",".join("?" for _ in orphan_ids)
                removed += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_nodes WHERE id IN ({del_placeholders})",
                        orphan_ids,
                    ).rowcount or 0
                )
        return removed

    def _scrub_knowledge_nodes_for_memories_sync(self, memory_ids: list[str]) -> dict[str, int]:
        """P0-2：记忆删掉后，它在知识图谱里投影出的节点/边不能留下。

        memory 节点的 label 就是记忆正文，person/topic/fact/cue 节点的 label 来自
        这条记忆的抽取结果；只删边不删节点，等于把内容换个表继续留着。
        被别的记忆共用的节点只在没有任何边再指向它时才删。
        """
        ids = [clean_text(value, 120) for value in memory_ids if clean_text(value, 120)]
        counts = {"knowledge_edges": 0, "knowledge_nodes": 0}
        if not ids:
            return counts
        id_set = set(ids)
        candidates: set[str] = set()
        owned_nodes: set[str] = set()
        for chunk in _chunk_sequence(ids, 400):
            placeholders = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT source_node_id, target_node_id FROM knowledge_edges "
                f"WHERE source_memory_id IN ({placeholders})",
                chunk,
            ).fetchall():
                for node_id in (row["source_node_id"], row["target_node_id"]):
                    node_id = clean_text(node_id, 120)
                    if node_id:
                        candidates.add(node_id)
            for row in self._conn.execute(
                f"""
                SELECT id, json_extract(metadata, '$.memory_id') AS memory_id,
                       json_extract(metadata, '$.source_memory_id') AS source_memory_id
                FROM knowledge_nodes
                WHERE json_valid(metadata)
                  AND (json_extract(metadata, '$.memory_id') IN ({placeholders})
                       OR json_extract(metadata, '$.source_memory_id') IN ({placeholders}))
                """,
                [*chunk, *chunk],
            ).fetchall():
                node_id = clean_text(row["id"], 120)
                if not node_id:
                    continue
                if clean_text(row["memory_id"], 120) in id_set:
                    owned_nodes.add(node_id)
                else:
                    candidates.add(node_id)
            counts["knowledge_edges"] += int(
                self._conn.execute(
                    f"DELETE FROM knowledge_edges WHERE source_memory_id IN ({placeholders})",
                    chunk,
                ).rowcount or 0
            )
        if owned_nodes:
            for chunk in _chunk_sequence(sorted(owned_nodes), SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                counts["knowledge_edges"] += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_edges WHERE source_node_id IN ({placeholders}) OR target_node_id IN ({placeholders})",
                        [*chunk, *chunk],
                    ).rowcount or 0
                )
                counts["knowledge_nodes"] += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_nodes WHERE id IN ({placeholders})",
                        chunk,
                    ).rowcount or 0
                )
        remaining_candidates = candidates - owned_nodes
        if remaining_candidates:
            counts["knowledge_nodes"] += self._delete_orphan_knowledge_nodes_sync(remaining_candidates)
        return counts

    def _scrub_person_knowledge_nodes_sync(self, user_id: str, platform: str = "") -> dict[str, int]:
        """P0-2：知识图谱里以这个人为标签的节点也要一起消失。

        节点本身不存 user_id，只能靠 label 认人：先用 identities 里登记过的显示名
        和别名收齐候选标签，再按 label 精确匹配，避免误删同名的人。
        """
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        counts = {"knowledge_edges": 0, "knowledge_nodes": 0}
        if not user_id:
            return counts
        labels: set[str] = {user_id}
        if self._table_exists_sync("identities"):
            where = "entity_kind='user' AND entity_id=?"
            params: list[Any] = [user_id]
            if platform:
                where += " AND platform=?"
                params.append(platform)
            for row in self._conn.execute(
                f"SELECT display_name, aliases FROM identities WHERE {where}", params
            ).fetchall():
                display_name = clean_text(row["display_name"], 160)
                if display_name:
                    labels.add(display_name)
                raw_aliases = json_loads(row["aliases"], [])
                if isinstance(raw_aliases, list):
                    for alias in raw_aliases[:20]:
                        alias = clean_text(alias, 160)
                        if alias:
                            labels.add(alias)
        labels = {label for label in labels if len(label) >= 2}
        if not labels or not self._table_exists_sync("knowledge_nodes"):
            return counts
        node_ids: set[str] = set()
        for label in labels:
            for row in self._conn.execute(
                "SELECT id FROM knowledge_nodes "
                "WHERE node_type IN ('person', 'bot', 'user', 'window') "
                "AND lower(label)=lower(?)",
                (label,),
            ).fetchall():
                node_ids.add(clean_text(row["id"], 120))
            for row in self._conn.execute(
                "SELECT id FROM knowledge_nodes WHERE node_type='window' "
                "AND lower(label) LIKE lower(?)",
                (f"%{label}%",),
            ).fetchall():
                node_ids.add(clean_text(row["id"], 120))
        for node_id in node_ids:
            if not node_id:
                continue
            counts["knowledge_edges"] += int(
                self._conn.execute(
                    "DELETE FROM knowledge_edges WHERE source_node_id=? OR target_node_id=?",
                    (node_id, node_id),
                ).rowcount or 0
            )
            counts["knowledge_nodes"] += int(
                self._conn.execute("DELETE FROM knowledge_nodes WHERE id=?", (node_id,)).rowcount or 0
            )
        return counts

    def _scrub_correction_receipts_sync(self, user_id: str, memory_ids: list[str]) -> int:
        """P0-2：纠正回执里带着 old_ref/new_ref（记忆 id），擦除后不能留。"""
        if not self._table_exists_sync("memory_correction_receipts"):
            return 0
        patterns = [clean_text(user_id, 120)]
        patterns.extend(clean_text(value, 120) for value in memory_ids)
        patterns = [value for value in dict.fromkeys(patterns) if len(value) >= 3]
        if not patterns:
            return 0
        conditions = " OR ".join("scope_ref LIKE ? OR receipt LIKE ?" for _ in patterns)
        params: list[Any] = []
        for value in patterns:
            params.extend([f"%{value}%", f"%{value}%"])
        return int(
            self._conn.execute(
                f"DELETE FROM memory_correction_receipts WHERE {conditions}", params
            ).rowcount or 0
        )

    def _scrub_memory_from_injection_logs_sync(self, memory_id: str) -> int:
        """把已删除的记忆从注入日志的选中清单里摘掉；日志本身保留，审计记录不被伪造。"""
        if not self._table_exists_sync("injection_logs"):
            return 0
        changed = 0
        rows = self._conn.execute(
            "SELECT id, selected_memory_ids FROM injection_logs WHERE selected_memory_ids LIKE ?",
            (f"%{memory_id}%",),
        ).fetchall()
        for row in rows:
            raw = json_loads(row["selected_memory_ids"], [])
            if not isinstance(raw, list):
                continue
            kept = [item for item in raw if clean_text(item, 120) != memory_id]
            if len(kept) == len(raw):
                continue
            self._conn.execute(
                "UPDATE injection_logs SET selected_memory_ids=? WHERE id=?",
                (json_dumps(kept), row["id"]),
            )
            changed += 1
        return changed

    def _delete_memory_cascade_sync(
        self, memory_ids: list[str], *, purge_sources: bool = False
    ) -> dict[str, int]:
        """把一条记忆在所有表里的残留一起清掉。

        P0-2：旧版只删 6 张表，timeline / injection_logs / portraits / person_weights
        等还留着同一件事的痕迹，等于「删了但没被遗忘」。这里按引用关系逐表清理：
        embeddings / fts / review_queue / 关系边 / 知识边 / 生活源监听 / 导入段引用 /
        摘要批次引用 / 注入日志选中清单。purge_sources=True 时再清正文来源（timeline），
        但只清「没有别的记忆还在引用、且没被摘要批次占用」的事件，避免摘要队列断链。
        """
        deleted: dict[str, int] = {}
        ids = [clean_text(value, 120) for value in memory_ids if clean_text(value, 120)]
        if not ids:
            return deleted
        timeline_ids: set[str] = set()
        for chunk_start in range(0, len(ids), 400):
            chunk = ids[chunk_start:chunk_start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT id, metadata FROM memories WHERE id IN ({placeholders})", chunk
            ).fetchall():
                metadata = json_loads(row["metadata"], {})
                if isinstance(metadata, dict):
                    timeline_ids.update(self._timeline_ids_in_metadata(metadata))
        self._delete_many_by_ids("review_queue", "memory_id", ids, deleted)
        self._delete_many_by_ids("memory_embeddings", "memory_id", ids, deleted)
        self._delete_many_by_ids("relationship_edges", "source_memory_id", ids, deleted)
        for table, count in self._scrub_knowledge_nodes_for_memories_sync(ids).items():
            deleted[table] = deleted.get(table, 0) + count
        if self._table_exists_sync("life_source_watches"):
            self._delete_many_by_ids("life_source_watches", "memory_id", ids, deleted)
        if self._table_exists_sync("chat_import_segments"):
            for chunk_start in range(0, len(ids), 400):
                chunk = ids[chunk_start:chunk_start + 400]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE chat_import_segments SET summary_memory_id='' "
                    f"WHERE summary_memory_id IN ({placeholders})",
                    chunk,
                )
        if self._table_exists_sync("summary_batches"):
            for chunk_start in range(0, len(ids), 400):
                chunk = ids[chunk_start:chunk_start + 400]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE summary_batches SET memory_id='' WHERE memory_id IN ({placeholders})",
                    chunk,
                )
        for memory_id in ids:
            self._delete_memory_fts_row(memory_id)
            self._scrub_memory_from_injection_logs_sync(memory_id)
        if purge_sources and timeline_ids:
            skipped = 0
            for timeline_id in sorted(timeline_ids):
                if self._table_exists_sync("summary_batch_events"):
                    busy = self._conn.execute(
                        "SELECT 1 FROM summary_batch_events WHERE event_id=? LIMIT 1",
                        (timeline_id,),
                    ).fetchone()
                    if busy is not None:
                        skipped += 1
                        continue
                if self._timeline_reference_memories_sync({timeline_id}):
                    skipped += 1
                    continue
                self._delete_many_by_ids("timeline", "id", [timeline_id], deleted)
            deleted["timeline_skipped"] = deleted.get("timeline_skipped", 0) + skipped
        self._delete_many_by_ids("memories", "id", ids, deleted)
        return deleted

    def _delete_memory_sync(self, memory_id: str, *, purge_sources: bool = False) -> bool:
        memory_id = clean_text(memory_id, 120)
        if not memory_id:
            return False
        with self._lock:
            with self._transaction_sync():
                exists = self._conn.execute(
                    "SELECT 1 FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if exists is None:
                    return False
                self._delete_memory_cascade_sync([memory_id], purge_sources=purge_sources)
                return True

    def _erase_person_data_sync(
        self, user_id: str, platform: str = "", bot_id: str = ""
    ) -> dict[str, Any]:
        """按人擦除：把某个人在这台 bot 上的全部痕迹清掉（被遗忘权）。"""
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        bot_id = clean_text(bot_id, 120)
        filter_by_bot, target_bot_id = self._normalize_person_bot_filter(bot_id)
        if not user_id:
            return {"ok": False, "code": "user_required", "deleted": {}}
        deleted: dict[str, int] = {}
        with self._lock:
            with self._transaction_sync():
                clauses = [
                    "(subject_kind='user' AND subject_id=?) OR (object_kind='user' AND object_id=?)"
                ]
                params: list[Any] = [user_id, user_id]
                if platform:
                    clauses.append("platform=?")
                    params.append(platform)
                if filter_by_bot:
                    clauses.append("COALESCE(owner_bot_id, '')=?")
                    params.append(target_bot_id)
                memory_where = " AND ".join(f"({clause})" for clause in clauses)
                memory_ids = [
                    row["id"]
                    for row in self._conn.execute(
                        f"SELECT id FROM memories WHERE {memory_where}", params
                    ).fetchall()
                ]
                deleted.update(
                    self._delete_memory_cascade_sync(memory_ids, purge_sources=True)
                )
                if not filter_by_bot:
                    for table, count in self._scrub_person_knowledge_nodes_sync(
                        user_id, platform
                    ).items():
                        deleted[table] = deleted.get(table, 0) + count
                receipts_removed = self._scrub_correction_receipts_sync(
                    user_id, memory_ids
                )
                if receipts_removed:
                    deleted["memory_correction_receipts"] = (
                        deleted.get("memory_correction_receipts", 0) + receipts_removed
                    )
                timeline_where = "(subject_id=? OR object_id=?)"
                timeline_params: list[Any] = [user_id, user_id]
                if filter_by_bot:
                    timeline_where += " AND COALESCE(bot_id, '')=?"
                    timeline_params.append(target_bot_id)
                timeline_ids = [
                    row["id"]
                    for row in self._conn.execute(
                        f"SELECT id FROM timeline WHERE {timeline_where}", timeline_params
                    ).fetchall()
                ]
                for chunk_start in range(0, len(timeline_ids), 400):
                    chunk = timeline_ids[chunk_start:chunk_start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    if self._table_exists_sync("summary_batch_events"):
                        self._conn.execute(
                            f"DELETE FROM summary_batch_events WHERE event_id IN ({placeholders})",
                            chunk,
                        )
                self._delete_many_by_ids("timeline", "id", timeline_ids, deleted)
                deleted["identities"] = 0
                if not filter_by_bot:
                    identity_params: list[Any] = [user_id]
                    identity_where = "entity_kind='user' AND entity_id=?"
                    if platform:
                        identity_where += " AND platform=?"
                        identity_params.append(platform)
                    deleted["identities"] = self._delete_where(
                        "identities", identity_where, identity_params
                    )
                weight_params: list[Any] = [user_id]
                weight_where = "user_id=?"
                if platform:
                    weight_where += " AND platform=?"
                    weight_params.append(platform)
                if filter_by_bot:
                    weight_where += " AND COALESCE(bot_id, '')=?"
                    weight_params.append(target_bot_id)
                deleted["person_weights"] = self._delete_where(
                    "person_weights", weight_where, weight_params
                )
                if not filter_by_bot and self._table_exists_sync("message_source_tombstones"):
                    deleted["message_source_tombstones"] = self._delete_where(
                        "message_source_tombstones", "subject_id=?", [user_id]
                    )
                if not filter_by_bot and self._table_exists_sync("chat_import_batches"):
                    deleted["chat_import_batches"] = self._delete_where(
                        "chat_import_batches", "user_id=?", [user_id]
                    )
                if not filter_by_bot and self._table_exists_sync("emotion_events"):
                    event_rows = self._conn.execute(
                        "SELECT event_id FROM emotion_events "
                        "WHERE actor_ref LIKE ? OR target_ref LIKE ? OR quoted_target_ref LIKE ?",
                        (f"%{user_id}%", f"%{user_id}%", f"%{user_id}%"),
                    ).fetchall()
                    event_ids = [row["event_id"] for row in event_rows]
                    if event_ids:
                        self._delete_many_by_ids(
                            "emotion_event_deliveries", "event_id", event_ids, deleted
                        )
                        self._delete_many_by_ids(
                            "emotion_events", "event_id", event_ids, deleted
                        )
                portrait_tables = (
                    "portrait_people",
                    "portrait_facts",
                    "portrait_evidence",
                    "portrait_daily_runs",
                    "portrait_learning_queue",
                    "portrait_suppressions",
                    "portrait_scope_capabilities",
                )
                candidate_ids = {
                    user_id,
                    f"{platform}:{user_id}" if platform else user_id,
                    f"user:{platform}:{user_id}" if platform else user_id,
                }
                if not filter_by_bot:
                    for table in portrait_tables:
                        if not self._table_exists_sync(table):
                            continue
                        placeholders = ",".join("?" for _ in candidate_ids)
                        cur = self._conn.execute(
                            f"DELETE FROM {table} WHERE person_id IN ({placeholders})",
                            list(candidate_ids),
                        )
                        deleted[table] = deleted.get(table, 0) + int(cur.rowcount or 0)
                if not filter_by_bot and self._table_exists_sync("injection_logs"):
                    # P0-2：只按 session_id LIKE 会漏掉（也会误伤）别人——
                    # 先按 user_id 精确删；老数据没有 user_id（''）时再退回 session 匹配。
                    columns = {
                        row["name"]
                        for row in self._conn.execute(
                            "PRAGMA table_info(injection_logs)"
                        ).fetchall()
                    }
                    if "user_id" in columns:
                        cur = self._conn.execute(
                            "DELETE FROM injection_logs "
                            "WHERE (user_id<>'' AND user_id=?) OR session_id LIKE ?",
                            (user_id, f"%{user_id}%"),
                        )
                    else:  # pragma: no cover - 老库没有迁移列时的兜底
                        cur = self._conn.execute(
                            "DELETE FROM injection_logs WHERE session_id LIKE ?",
                            (f"%{user_id}%",),
                        )
                    deleted["injection_logs"] = deleted.get("injection_logs", 0) + int(
                        cur.rowcount or 0
                    )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        reported_bot_id = ""
        if filter_by_bot:
            reported_bot_id = target_bot_id or self.EMPTY_BOT_ID_SENTINEL
        return {
            "ok": True,
            "user_id": user_id,
            "platform": platform,
            "bot_id": reported_bot_id,
            "deleted": deleted,
        }

    async def update_review_status(self, memory_id: str, status: str) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_review_status_sync, memory_id, status
        )

    def _update_review_status_sync(self, memory_id: str, status: str) -> bool:
        memory_id = clean_text(memory_id, 120)
        now = utc_now()
        review_status = (
            "auto"
            if clean_text(status, 24).lower() in {"approve", "approved", "auto"}
            else "rejected"
        )
        lifecycle = "archived" if review_status == "rejected" else "stable_memory"
        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return False

                record = MemoryRecord.from_row(row)
                metadata = (
                    dict(record.metadata) if isinstance(record.metadata, dict) else {}
                )
                extractor = clean_text(metadata.get("extractor"), 40).lower()
                dimension = clean_text(
                    metadata.get("profile_dimension"), 80
                ).lower()
                is_rule_profile = bool(
                    record.memory_type in self.PROFILE_MEMORY_TYPES
                    and extractor in self.PROFILE_RULE_EXTRACTORS
                )
                if not is_rule_profile:
                    self._conn.execute(
                        "UPDATE memories SET review_status=?, lifecycle=?, validity_status=?, updated_at=? WHERE id=?",
                        (
                            review_status,
                            lifecycle,
                            "archived" if lifecycle == "archived" else "active",
                            now,
                            memory_id,
                        ),
                    )
                    self._conn.execute(
                        "UPDATE review_queue SET status=?, updated_at=? WHERE memory_id=?",
                        (review_status, now, memory_id),
                    )
                    return True

                if review_status == "rejected":
                    metadata["profile_state"] = "rejected"
                    metadata["profile_status"] = "rejected"
                    metadata["profile_archive_reason"] = "manual_rejected"
                    metadata["profile_status_updated_at"] = now
                    metadata["quality_gate_passed"] = False
                    record.metadata = metadata
                    record.lifecycle = "archived"
                    record.validity_status = "archived"
                    record.review_status = "rejected"
                    record.updated_at = now
                    self._write_memory_record_sync(record)
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?", (record.id,)
                    )
                    self._conn.execute(
                        "UPDATE review_queue SET status='rejected', updated_at=? WHERE memory_id=?",
                        (now, record.id),
                    )
                    self._embedding_candidate_cache.clear()
                    self._embedding_candidate_cache_revision = ""
                    return True

                profile_value = clean_text(metadata.get("profile_value"), 240)
                normalized_value = normalize_profile_value(
                    metadata.get("normalized_value")
                )
                if (
                    not dimension
                    or not profile_value
                    or not normalized_value
                    or normalize_profile_value(profile_value) != normalized_value
                ):
                    return False

                domain_rows = self._profile_domain_rows_sync(record)
                try:
                    quality_score = float(
                        metadata.get("extraction_quality_score") or 0.0
                    )
                except (TypeError, ValueError):
                    quality_score = 0.0
                if not math.isfinite(quality_score):
                    quality_score = 0.0
                metadata["profile_state"] = "active"
                metadata["profile_status"] = "active"
                metadata["extraction_quality"] = "confirmed"
                metadata["extraction_quality_score"] = round(
                    max(0.95, min(1.0, quality_score)), 4
                )
                metadata["evidence_strength"] = "user_confirmed"
                metadata["quality_gate_passed"] = True
                metadata["required_evidence_count"] = 1
                metadata["profile_confirmation_source"] = "manual_review"
                metadata["profile_status_updated_at"] = now
                metadata["profile_cardinality"] = (
                    "single"
                    if dimension in self.PROFILE_SINGLE_VALUE_DIMENSIONS
                    else clean_text(metadata.get("profile_cardinality"), 20).lower()
                    or "multi"
                )
                record.metadata = metadata
                record.confidence = max(float(record.confidence or 0.0), 0.95)
                record.lifecycle = "stable_memory"
                record.validity_status = "active"
                record.review_status = "auto"
                record.updated_at = now
                self._write_memory_record_sync(record)

                cardinality = metadata["profile_cardinality"]
                if cardinality == "single":
                    for domain_row in domain_rows:
                        other = MemoryRecord.from_row(domain_row)
                        if other.id == record.id or self._profile_state(other) != "active":
                            continue
                        other_metadata = (
                            dict(other.metadata)
                            if isinstance(other.metadata, dict)
                            else {}
                        )
                        if (
                            clean_text(
                                other_metadata.get("profile_dimension"), 80
                            ).lower()
                            != dimension
                        ):
                            continue
                        other_metadata["profile_state"] = "superseded"
                        other_metadata["profile_status"] = "superseded"
                        other_metadata["profile_superseded_by"] = record.id
                        other_metadata["profile_status_updated_at"] = now
                        other.metadata = other_metadata
                        other.lifecycle = "archived"
                        other.validity_status = "superseded"
                        other.review_status = "auto"
                        other.supersedes_id = record.id
                        other.updated_at = now
                        self._write_memory_record_sync(other)
                        self._conn.execute(
                            "DELETE FROM memory_embeddings WHERE memory_id=?",
                            (other.id,),
                        )
                        self._conn.execute(
                            "UPDATE review_queue SET status='superseded', updated_at=? WHERE memory_id=?",
                            (now, other.id),
                        )

                self._conn.execute(
                    "UPDATE review_queue SET status='auto', updated_at=? WHERE memory_id=?",
                    (now, record.id),
                )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
                return True

    async def approve_livingmemory_imports(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._approve_livingmemory_imports_sync)

    def _approve_livingmemory_imports_sync(self) -> dict[str, Any]:
        now = utc_now()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id
                FROM memories
                WHERE source_plugin='livingmemory' AND review_status='pending'
                """
            ).fetchall()
            ids = [row["id"] for row in rows]
            if not ids:
                return {"updated": 0, "review_queue_updated": 0}
            placeholders = ",".join("?" for _ in ids)
            memory_cur = self._conn.execute(
                f"""
                UPDATE memories
                SET review_status='auto',
                    lifecycle='stable_memory',
                    updated_at=?
                WHERE id IN ({placeholders})
                """,
                [now] + ids,
            )
            queue_cur = self._conn.execute(
                f"""
                UPDATE review_queue
                SET status='auto',
                    updated_at=?
                WHERE memory_id IN ({placeholders}) AND status='pending'
                """,
                [now] + ids,
            )
            self._conn.commit()
        return {
            "updated": int(memory_cur.rowcount or 0),
            "review_queue_updated": int(queue_cur.rowcount or 0),
        }

    async def list_livingmemory_content_repair_candidates(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_livingmemory_content_repair_candidates_sync)

    def _list_livingmemory_content_repair_candidates_sync(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, content, evidence, metadata
                FROM memories
                WHERE source_plugin='livingmemory'
                """
            ).fetchall()
        candidates = []
        for row in rows:
            content = clean_text(row["content"], 80)
            if content.isdigit():
                candidates.append(dict(row))
        return candidates

    async def update_livingmemory_import_payload(self, memory_id: str, payload: dict[str, Any]) -> bool:
        return await asyncio.to_thread(self._update_livingmemory_import_payload_sync, memory_id, payload)

    def _update_livingmemory_import_payload_sync(self, memory_id: str, payload: dict[str, Any]) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE memories
                SET content=?,
                    evidence=?,
                    metadata=?,
                    scope=?,
                    session_id=?,
                    group_id=?,
                    visibility=?,
                    object_kind=?,
                    object_id=?,
                    object_role=?,
                    occurred_at=COALESCE(NULLIF(?, ''), occurred_at),
                    content_fingerprint='',
                    updated_at=?
                WHERE id=? AND source_plugin='livingmemory'
                """,
                (
                    clean_text(redact_sensitive_text(payload.get("content")), 4000),
                    clean_text(redact_sensitive_text(payload.get("evidence")), 4000),
                    json_dumps(redact_sensitive_value(payload.get("metadata") or {})),
                    clean_text(payload.get("scope"), 40),
                    clean_text(payload.get("session_id"), 200),
                    clean_text(payload.get("group_id"), 120),
                    clean_text(payload.get("visibility"), 40),
                    clean_text(payload.get("object_kind"), 40),
                    clean_text(payload.get("object_id"), 120),
                    clean_text(payload.get("object_role"), 80),
                    clean_text(payload.get("occurred_at"), 80),
                    utc_now(),
                    clean_text(memory_id, 120),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def update_memory_visibility(self, memory_id: str, visibility: str) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_memory_visibility_sync, memory_id, visibility
        )

    def _update_memory_visibility_sync(self, memory_id: str, visibility: str) -> bool:
        memory_id = clean_text(memory_id, 120)
        visibility = clean_text(visibility, 40)
        now = utc_now()
        with self._lock:  # noqa: SIM117
            with self._transaction_sync():
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None:
                    return False
                record = MemoryRecord.from_row(row)
                target = deepcopy(record)
                target.visibility = visibility
                if self._profile_single_value_domain_conflict_sync(target):
                    return False
                cur = self._conn.execute(
                    "UPDATE memories SET visibility=?, updated_at=? WHERE id=?",
                    (visibility, now, memory_id),
                )
                if cur.rowcount:
                    self._embedding_candidate_cache.clear()
                    self._embedding_candidate_cache_revision = ""
                return cur.rowcount > 0

    async def update_memory_lifecycle(self, memory_id: str, lifecycle: str) -> bool:
        return await self._run_recoverable_database_operation(
            self._update_memory_lifecycle_sync, memory_id, lifecycle
        )

    def _update_memory_lifecycle_sync(self, memory_id: str, lifecycle: str) -> bool:
        lifecycle = clean_text(lifecycle, 40)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memories SET lifecycle=?, validity_status=?, updated_at=? WHERE id=?",
                (
                    lifecycle,
                    "archived" if lifecycle == "archived" else "active",
                    utc_now(),
                    clean_text(memory_id, 120),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def maintenance_repair(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._maintenance_repair_sync)

    def _maintenance_repair_sync(self) -> dict[str, Any]:
        with self._lock, self._transaction_sync():
            manual_fixed = self._normalize_legacy_manual_visibility_sync()
            internal_bot_self_fixed = self._normalize_internal_bot_self_scopes_sync()
            utterance_fixed_cur = self._conn.execute(
                """
                UPDATE memories
                SET reality_level='observed_utterance', updated_at=?
                WHERE memory_type='conversation_event' AND reality_level='real_user_fact'
                """,
                (utc_now(),),
            )
            utterance_fixed = int(utterance_fixed_cur.rowcount or 0)

        fingerprint_fixed = 0
        batch_size = max(1, int(self.MAINTENANCE_REPAIR_BATCH_SIZE))
        with self._lock:
            marker = self._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='maintenance_fingerprint_repair_version'"
            ).fetchone()
        full_fingerprint_audit = (
            marker is None
            or clean_text(marker["value"], 40) != self.MAINTENANCE_FINGERPRINT_REPAIR_VERSION
        )
        last_rowid = 0
        while True:
            with self._lock, self._transaction_sync():
                fingerprint_filter = "" if full_fingerprint_audit else (
                    " AND (content_fingerprint='' OR COALESCE(merged_count, 0)<1)"
                )
                rows = self._conn.execute(
                    "SELECT rowid AS _repair_rowid, * FROM memories "
                    f"WHERE rowid>?{fingerprint_filter} ORDER BY rowid LIMIT ?",
                    (last_rowid, batch_size),
                ).fetchall()
                for row in rows:
                    record = MemoryRecord.from_row(row)
                    old_fingerprint = record.content_fingerprint
                    record.content_fingerprint = ""
                    record.ensure_defaults()
                    if record.content_fingerprint != old_fingerprint or int(row["merged_count"] or 0) < 1:
                        self._conn.execute(
                            "UPDATE memories SET content_fingerprint=?, merged_count=max(merged_count, 1), updated_at=? WHERE id=?",
                            (record.content_fingerprint, utc_now(), record.id),
                        )
                        fingerprint_fixed += 1
                if rows:
                    last_rowid = int(rows[-1]["_repair_rowid"])
            if len(rows) < batch_size:
                break
            time.sleep(0)

        with self._lock, self._transaction_sync():
            duplicates = self._conn.execute(
                """
                SELECT content_fingerprint, COUNT(*) AS count
                FROM memories
                WHERE content_fingerprint!='' AND lifecycle!='archived'
                GROUP BY content_fingerprint
                HAVING count > 1
                """
            ).fetchall()
            merged = 0
            for dup in duplicates:
                rows = self._conn.execute(
                    """
                    SELECT rowid AS _dup_rowid, id, importance, confidence, merged_count, created_at
                    FROM memories
                    WHERE content_fingerprint=? AND lifecycle!='archived'
                    ORDER BY merged_count DESC, importance DESC, created_at ASC
                    """,
                    (dup["content_fingerprint"],),
                ).fetchall()
                keep = rows[0]
                for row in rows[1:]:
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived', validity_status='archived', supersedes_id=?, updated_at=?
                        WHERE id=?
                        """,
                        (keep["id"], utc_now(), row["id"]),
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET importance=max(importance, ?),
                            confidence=max(confidence, ?),
                            merged_count=COALESCE(merged_count, 1) + COALESCE(?, 1),
                            updated_at=?
                        WHERE id=?
                        """,
                        (
                            row["importance"],
                            row["confidence"],
                            row["merged_count"],
                            utc_now(),
                            keep["id"],
                        ),
                    )
                    if self._fts_enabled:
                        self._delete_memory_fts_row(row["id"], rowid=int(row["_dup_rowid"]))
                    merged += 1
            if full_fingerprint_audit:
                self._conn.execute(
                    """
                    INSERT INTO schema_metadata(key,value,updated_at)
                    VALUES('maintenance_fingerprint_repair_version',?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (self.MAINTENANCE_FINGERPRINT_REPAIR_VERSION, utc_now()),
                )
            # Fingerprint fixes do not affect FTS text, and archived duplicates
            # are removed from the index above. Rebuild only if the searchable
            # row count still differs from the index.
            fts_rebuild_needed = False
            if self._fts_enabled:
                recallable_count = int(
                    self._conn.execute(
                        f"SELECT COUNT(*) FROM memories WHERE {self._recallable_memory_sql()}"
                    ).fetchone()[0]
                    or 0
                )
                fts_count = int(self._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0] or 0)
                fts_rebuild_needed = recallable_count != fts_count
            fts_rebuilt = self._rebuild_memory_fts_sync() if self._fts_enabled and fts_rebuild_needed else 0
        return {
            "manual_visibility_fixed": manual_fixed,
            "internal_bot_self_scope_fixed": internal_bot_self_fixed,
            "utterance_reality_fixed": utterance_fixed,
            "fingerprint_fixed": fingerprint_fixed,
            "duplicates_archived": merged,
            "fts_rebuilt": fts_rebuilt,
        }

    async def list_decay_candidate_pool(self, limit: int = 2000) -> list[MemoryRecord]:
        return await asyncio.to_thread(self._list_decay_candidate_pool_sync, limit)

    def _list_decay_candidate_pool_sync(self, limit: int) -> list[MemoryRecord]:
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE (lifecycle='stable_memory' AND review_status!='pending')
                   OR (lifecycle='short_term_candidate' AND review_status='pending')
                ORDER BY
                    {_memory_time_sql()} ASC,
                    created_at ASC
                LIMIT ?
                """,
                (max(1, int(limit or 1)),),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def archive_raw_events_older_than(
        self, cutoff_at: str, limit: int = 1000, *, protect_imprint: bool = True
    ) -> int:
        return await asyncio.to_thread(
            self._archive_raw_events_older_than_sync, cutoff_at, limit, protect_imprint
        )

    def _archive_raw_events_older_than_sync(
        self, cutoff_at: str, limit: int, protect_imprint: bool = True
    ) -> int:
        cutoff_at = clean_text(cutoff_at, 80)
        if not cutoff_at:
            return 0
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT id, metadata, tags, durability
                    FROM memories
                    WHERE lifecycle='raw_event'
                      AND COALESCE(durability, 'normal') NOT IN ('pinned', 'durable')
                      AND COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0) < julianday(?)
                    ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0) ASC
                    LIMIT ?
                    """,
                    (cutoff_at, max(1, int(limit or 1))),
                ).fetchall()
                archived = 0
                for row in rows:
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    tags = json_loads(row["tags"], [])
                    if protect_imprint and is_protected_from_retention(
                        durability=row["durability"],
                        tags=tags if isinstance(tags, list) else [],
                        metadata=metadata,
                    ):
                        # 刻骨的、要紧的、她指定要留的，到这里就绕开。
                        continue
                    metadata["retention_archived"] = {
                        "reason": "raw_event_retention",
                        "cutoff_at": cutoff_at,
                        "archived_at": now,
                    }
                    cur = self._conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived',
                            validity_status='archived',
                            metadata=?,
                            updated_at=?
                        WHERE id=? AND lifecycle='raw_event'
                        """,
                        (json_dumps(metadata), now, row["id"]),
                    )
                    archived += int(cur.rowcount or 0)
        return archived

    async def archive_expired_pending_candidates(self, cutoff_at: str, limit: int = 1000) -> int:
        return await asyncio.to_thread(self._archive_expired_pending_candidates_sync, cutoff_at, limit)

    def _archive_expired_pending_candidates_sync(self, cutoff_at: str, limit: int) -> int:
        cutoff_at = clean_text(cutoff_at, 80)
        if not cutoff_at:
            return 0
        now = utc_now()
        with self._lock, self._transaction_sync():
            rows = self._conn.execute(
                """
                SELECT id, metadata, tags, durability
                FROM memories
                WHERE lifecycle='short_term_candidate'
                  AND review_status='pending'
                  AND COALESCE(julianday(NULLIF(valid_to, '')), julianday(NULLIF(created_at, '')), 0) < julianday(?)
                ORDER BY COALESCE(julianday(NULLIF(valid_to, '')), julianday(NULLIF(created_at, '')), 0) ASC
                LIMIT ?
                """,
                (cutoff_at, max(1, int(limit or 1))),
            ).fetchall()
            archived = 0
            for row in rows:
                tags = json_loads(row["tags"], [])
                tags = {clean_text(tag, 80).casefold() for tag in tags} if isinstance(tags, list) else set()
                if row["durability"] == "pinned" or tags & {"manual", "protected", "keep", "no_decay"}:
                    continue
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["pending_review_archived"] = {
                    "reason": "review_retention_expired",
                    "cutoff_at": cutoff_at,
                    "archived_at": now,
                }
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET lifecycle='archived', validity_status='archived', review_status='expired',
                        metadata=?, updated_at=?
                    WHERE id=? AND lifecycle='short_term_candidate' AND review_status='pending'
                    """,
                    (json_dumps(metadata), now, row["id"]),
                )
                if cur.rowcount:
                    self._conn.execute(
                        "UPDATE review_queue SET status='expired', updated_at=? WHERE memory_id=? AND status='pending'",
                        (now, row["id"]),
                    )
                    archived += 1
        return archived

    async def prune_retained_rows(
        self,
        *,
        summarized_timeline_cutoff: str = "",
        unsummarized_timeline_cutoff: str = "",
        injection_log_cutoff: str = "",
        limit: int = 2000,
        summary_batch_cutoff: str = "",
        tombstone_cutoff: str = "",
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._prune_retained_rows_sync,
            summarized_timeline_cutoff,
            unsummarized_timeline_cutoff,
            injection_log_cutoff,
            limit,
            summary_batch_cutoff,
            tombstone_cutoff,
        )

    async def unsummarized_timeline_backlog(self) -> dict[str, Any]:
        """Report how much raw history never became a memory, and how old it is."""
        def read():
            with self._lock:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS total,
                           MIN(COALESCE(NULLIF(occurred_at, ''), created_at)) AS oldest
                    FROM timeline
                    WHERE summarized_at=''
                    """
                ).fetchone()
                frozen = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM timeline t
                    JOIN summary_batch_events e ON e.event_id=t.id
                    JOIN summary_batches b ON b.id=e.batch_id
                    WHERE t.summarized_at='' AND b.state='quarantined'
                    """
                ).fetchone()
            return {
                "unsummarized_events": int((row["total"] if row else 0) or 0),
                "oldest_unsummarized_at": clean_text(row["oldest"] if row else "", 80),
                "quarantined_frozen_events": int((frozen[0] if frozen else 0) or 0),
            }

        return await asyncio.to_thread(read)

    async def list_summary_backlog_sessions(self, *, limit: int = 5) -> list[dict[str, Any]]:
        """Sessions whose raw timeline never became memory, oldest backlog first.

        Synthetic companion push/journal channels and non-conversational mirror
        event types are excluded so the background backlog drain never attempts
        to summarize standalone proactive/journal artifacts as chat sessions.
        """

        def read():
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT session_id,
                           COALESCE(MAX(scope), '') AS scope,
                           COALESCE(MAX(bot_id), '') AS bot_id,
                           COUNT(*) AS pending_events,
                           MIN(COALESCE(NULLIF(occurred_at, ''), created_at)) AS oldest
                    FROM timeline
                    WHERE summarized_at=''
                      AND scope IN ('private', 'group')
                      AND lower(session_id) NOT LIKE 'private_companion:%'
                      AND lower(session_id) NOT LIKE 'private_companion_v2:%'
                      AND lower(session_id) NOT LIKE 'together_companion:%'
                      AND lower(COALESCE(event_type, '')) NOT IN (
                          'proactive_message',
                          'persona_life',
                          'qzone_action',
                          'schedule_fragment'
                      )
                      AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)
                    GROUP BY session_id
                    ORDER BY oldest
                    LIMIT ?
                    """,
                    (max(1, int(limit or 1)),),
                ).fetchall()
                return [dict(row) for row in rows]

        return await asyncio.to_thread(read)

    async def resolve_identity_display_name(
        self,
        entity_kind: str,
        entity_id: str,
        *,
        platform: str = "",
    ) -> str:
        """Resolve an unambiguous, non-placeholder display name from ``identities``."""
        kind = clean_text(entity_kind, 40).lower()
        eid = clean_text(entity_id, 120)
        plat = clean_text(platform, 80)
        if not kind or not eid:
            return ""
        invalid_names = {
            "",
            "unknown",
            "none",
            "null",
            "n/a",
            "用户",
            "某用户",
            "某人",
            "未知",
            "bot",
            "self",
        }

        def read() -> str:
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT display_name, platform, confidence, updated_at
                    FROM identities
                    WHERE entity_kind=? AND entity_id=? AND trim(display_name)!=''
                    ORDER BY (CASE WHEN ? != '' AND lower(platform)=lower(?) THEN 1 ELSE 0 END) DESC,
                             confidence DESC,
                             updated_at DESC
                    LIMIT 8
                    """,
                    (kind, eid, plat, plat),
                ).fetchall()
                for row in rows:
                    candidate = clean_text(row["display_name"], 80)
                    if not candidate or candidate == eid or candidate.casefold() in invalid_names:
                        continue
                    if "回应了你的消息" in candidate or "撤回了一条消息" in candidate:
                        continue
                    return candidate
                return ""

        return await asyncio.to_thread(read)

    async def repair_synthetic_proactive_unknown_records(
        self,
        *,
        action: str = "preview",
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        """Preview, apply, or revert lossless repair of synthetic proactive/unknown memories."""
        from .proactive_identity_repair import plan_or_apply_repair_sync, revert_repair_sync

        mode = clean_text(action, 32).lower()
        if not mode:
            mode = "preview" if (dry_run is True or dry_run is None) else "apply"
        elif dry_run is not None and mode != "revert":
            mode = "preview" if dry_run else "apply"

        if mode == "preview":
            return await asyncio.to_thread(plan_or_apply_repair_sync, self, dry_run=True)
        if mode == "apply":
            return await asyncio.to_thread(
                plan_or_apply_repair_sync, self, dry_run=False, mark_completed=True
            )
        if mode == "revert":
            return await asyncio.to_thread(revert_repair_sync, self)
        raise ValueError("action must be preview, apply, or revert")

    def _prune_retained_rows_sync(
        self,
        summarized_timeline_cutoff: str,
        unsummarized_timeline_cutoff: str,
        injection_log_cutoff: str,
        limit: int,
        summary_batch_cutoff: str = "",
        tombstone_cutoff: str = "",
    ) -> dict[str, int]:
        summarized_timeline_cutoff = clean_text(summarized_timeline_cutoff, 80)
        unsummarized_timeline_cutoff = clean_text(unsummarized_timeline_cutoff, 80)
        injection_log_cutoff = clean_text(injection_log_cutoff, 80)
        summary_batch_cutoff = clean_text(summary_batch_cutoff, 80)
        tombstone_cutoff = clean_text(tombstone_cutoff, 80)
        safe_limit = max(1, int(limit or 1))
        deleted = {
            "timeline": 0,
            "injection_logs": 0,
        }
        if summary_batch_cutoff:
            deleted["summary_batches"] = 0
            deleted["summary_batch_events"] = 0
        if tombstone_cutoff:
            deleted["tombstones"] = 0
        with self._lock:
            with self._transaction_sync():
                expired_timeline_ids: list[str] = []
                if summarized_timeline_cutoff:
                    rows = self._conn.execute(
                        """
                        SELECT id
                        FROM timeline
                        WHERE summarized_at!=''
                          AND retention_class!='historical_archive'
                          AND COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) < julianday(?)
                        ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) ASC
                        LIMIT ?
                        """,
                        (summarized_timeline_cutoff, safe_limit),
                    ).fetchall()
                    ids = [row["id"] for row in rows]
                    if ids:
                        self._mark_timeline_sources_expired_sync(ids)
                        result: dict[str, int] = {}
                        self._delete_many_by_ids("timeline", "id", ids, result)
                        deleted["timeline"] = result.get("timeline", 0)
                        expired_timeline_ids.extend(ids)
                if unsummarized_timeline_cutoff:
                    rows = self._conn.execute(
                        """
                        SELECT id
                        FROM timeline
                        WHERE summarized_at=''
                          AND retention_class!='historical_archive'
                          AND COALESCE(NULLIF(occurred_at, ''), created_at) < ?
                          AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)
                        ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
                        LIMIT ?
                        """,
                        (unsummarized_timeline_cutoff, safe_limit),
                    ).fetchall()
                    ids = [row["id"] for row in rows]
                    if ids:
                        result: dict[str, int] = {}
                        self._delete_many_by_ids("timeline", "id", ids, result)
                        deleted["timeline"] = deleted.get("timeline", 0) + result.get("timeline", 0)
                        expired_timeline_ids.extend(ids)
                for chunk in _chunk_sequence(expired_timeline_ids, SQLITE_IN_CHUNK_SIZE):
                    placeholders = ",".join("?" for _ in chunk)
                    self._conn.execute(
                        "INSERT OR IGNORE INTO message_retention_tombstones(source_id) "
                        f"SELECT source_id FROM message_source_tombstones WHERE source_id IN ({placeholders})",
                        chunk,
                    )
                if injection_log_cutoff:
                    rows = self._conn.execute(
                        """
                        SELECT id
                        FROM injection_logs
                        WHERE created_at < ?
                        ORDER BY created_at ASC
                        LIMIT ?
                        """,
                        (injection_log_cutoff, safe_limit),
                    ).fetchall()
                    ids = [row["id"] for row in rows]
                    if ids:
                        result = {}
                        self._delete_many_by_ids("injection_logs", "id", ids, result)
                        deleted["injection_logs"] = result.get("injection_logs", 0)
                if summary_batch_cutoff and self._table_exists_sync("summary_batches"):
                    batch_rows = self._conn.execute(
                        """
                        SELECT b.id
                        FROM summary_batches b
                        WHERE b.state IN ('completed', 'no_memory')
                          AND COALESCE(NULLIF(b.updated_at, ''), b.created_at) < ?
                          AND NOT EXISTS (
                              SELECT 1 FROM summary_batch_events e
                              JOIN timeline t ON t.id = e.event_id
                              WHERE e.batch_id = b.id AND t.summarized_at = ''
                          )
                        ORDER BY COALESCE(NULLIF(b.updated_at, ''), b.created_at) ASC
                        LIMIT ?
                        """,
                        (summary_batch_cutoff, safe_limit),
                    ).fetchall()
                    batch_ids = [clean_text(row["id"], 160) for row in batch_rows if clean_text(row["id"], 160)]
                    if batch_ids:
                        for chunk in _chunk_sequence(batch_ids, SQLITE_IN_CHUNK_SIZE):
                            placeholders = ",".join("?" for _ in chunk)
                            deleted["summary_batch_events"] += int(
                                self._conn.execute(
                                    f"DELETE FROM summary_batch_events WHERE batch_id IN ({placeholders})",
                                    chunk,
                                ).rowcount or 0
                            )
                            self._conn.execute(
                                f"DELETE FROM summary_batch_calls WHERE batch_id IN ({placeholders})",
                                chunk,
                            )
                            deleted["summary_batches"] += int(
                                self._conn.execute(
                                    f"DELETE FROM summary_batches WHERE id IN ({placeholders})",
                                    chunk,
                                ).rowcount or 0
                            )
                if tombstone_cutoff:
                    tomb_rows = self._conn.execute(
                        """
                        SELECT t.source_id
                        FROM message_source_tombstones t
                        JOIN message_retention_tombstones r ON r.source_id = t.source_id
                        WHERE t.deleted_at < ?
                          AND NOT EXISTS (SELECT 1 FROM life_message_withdrawals w WHERE w.source_id = t.source_id)
                          AND NOT EXISTS (SELECT 1 FROM life_message_source_watches w WHERE w.source_id = t.source_id)
                        ORDER BY t.deleted_at ASC, t.source_id ASC
                        LIMIT ?
                        """,
                        (tombstone_cutoff, safe_limit),
                    ).fetchall()
                    self._delete_many_by_ids(
                        "message_source_tombstones", "source_id", [row[0] for row in tomb_rows], deleted
                    )
                    deleted["tombstones"] = deleted.pop("message_source_tombstones", 0)
                try:
                    self._conn.execute(
                        """
                        DELETE FROM vector_corpus_changes
                        WHERE seq <= (
                            SELECT COALESCE(MAX(seq), 0) - 8192
                            FROM vector_corpus_changes
                        )
                        """
                    )
                except sqlite3.OperationalError:
                    pass
        return deleted

    async def archive_stale_pending_memories(self, cutoff_at: str, limit: int = 500) -> int:
        """冷归档没人审的候选（P0-5：真正的工作丢给线程，别冻住事件循环）。"""
        return await asyncio.to_thread(
            self._archive_stale_pending_memories_sync, cutoff_at, limit
        )

    def _archive_stale_pending_memories_sync(self, cutoff_at: str, limit: int = 500) -> int:
        """Cold-archive review candidates nobody looked at within the window.

        A pending candidate is excluded from every recall query and, before this,
        from the decay pool as well, so a batch that could not be validated used
        to hang in ``short_term_candidate``/``pending`` forever. Archiving keeps
        it recoverable while letting the review queue drain.
        """
        cutoff_at = clean_text(cutoff_at, 80)
        if not cutoff_at:
            return 0
        safe_limit = max(1, int(limit or 1))
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT id
                    FROM memories
                    WHERE review_status='pending'
                      AND lifecycle='short_term_candidate'
                      AND COALESCE(NULLIF(occurred_at, ''), created_at) < ?
                    ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
                    LIMIT ?
                    """,
                    (cutoff_at, safe_limit),
                ).fetchall()
                if not rows:
                    return 0
                ids = [row["id"] for row in rows]
                now = utc_now()
                archived = 0
                for memory_id in ids:
                    metadata_row = self._conn.execute(
                        "SELECT metadata FROM memories WHERE id=?", (memory_id,)
                    ).fetchone()
                    metadata = json_loads(metadata_row["metadata"], {}) if metadata_row else {}
                    metadata = metadata if isinstance(metadata, dict) else {}
                    metadata["pending_review_expired"] = {
                        "archived_at": now,
                        "cutoff": cutoff_at,
                    }
                    cur = self._conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived',
                            validity_status='archived',
                            metadata=?,
                            updated_at=?
                        WHERE id=? AND lifecycle!='archived'
                        """,
                        (json_dumps(metadata), now, memory_id),
                    )
                    archived += int(cur.rowcount or 0)
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,)
                    )
                    self._conn.execute(
                        "UPDATE review_queue SET status='superseded', updated_at=? "
                        "WHERE memory_id=? AND status='pending'",
                        (now, memory_id),
                    )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        return archived

    async def archive_memories(
        self,
        memory_ids: list[str],
        *,
        reason: str,
        supersedes_id: str = "",
    ) -> int:
        return await asyncio.to_thread(
            self._archive_memories_sync,
            memory_ids,
            reason,
            supersedes_id,
        )

    def _archive_memories_sync(self, memory_ids: list[str], reason: str, supersedes_id: str) -> int:
        ids = [clean_text(memory_id, 120) for memory_id in memory_ids if clean_text(memory_id, 120)]
        if not ids:
            return 0
        now = utc_now()
        reason = clean_text(reason, 120)
        supersedes_id = clean_text(supersedes_id, 120)
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT id, metadata FROM memories WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
            archived = 0
            for row in rows:
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["decay_archived"] = {
                    "reason": reason,
                    "supersedes_id": supersedes_id,
                    "archived_at": now,
                }
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET lifecycle='archived',
                        validity_status='archived',
                        supersedes_id=?,
                        metadata=?,
                        updated_at=?
                    WHERE id=? AND lifecycle!='archived'
                    """,
                    (supersedes_id, json_dumps(metadata), now, row["id"]),
                )
                archived += int(cur.rowcount or 0)
            self._conn.commit()
        return archived

    async def list_review_queue(self, limit: int = 20) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_review_queue_sync, limit)

    def _list_review_queue_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                """
                SELECT
                    rq.id,
                    rq.memory_id,
                    rq.reason,
                    rq.status,
                    rq.created_at,
                    m.memory_type,
                    m.subject_id,
                    m.subject_name,
                    m.object_id,
                    m.object_name,
                    m.scope,
                    m.session_id,
                    m.group_id,
                    m.visibility,
                    m.sayability,
                    m.reality_level,
                    m.lifecycle,
                    m.content,
                    m.evidence,
                    m.confidence,
                    m.importance,
                    m.tags,
                    m.metadata,
                    m.source_plugin,
                    m.import_batch_id,
                    m.occurred_at
                FROM review_queue rq
                LEFT JOIN memories m ON m.id = rq.memory_id
                WHERE rq.status = 'pending'
                ORDER BY rq.created_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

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
        values = [float(item) for item in vector if isinstance(item, (int, float))]
        if not memory_id or not provider_id or not text_hash or not values:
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
        from .vector_search import search_embeddings_sync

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
            from .vector_search import search_embeddings_sync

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
        from .vector_search import prewarm_vector_corpus_sync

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

    async def fade_memories(self, updates: list[dict[str, Any]]) -> int:
        """把一批记忆「淡化」一档：只降 salience、记下淡到第几步，不删行。"""

        return await asyncio.to_thread(self._fade_memories_sync, updates)

    def _fade_memories_sync(self, updates: list[dict[str, Any]]) -> int:
        items: list[dict[str, Any]] = []
        for item in updates or []:
            if not isinstance(item, dict):
                continue
            memory_id = clean_text(item.get("id"), 120)
            if not memory_id:
                continue
            items.append(item)
        if not items:
            return 0
        timestamp = utc_now()
        with self._lock:
            with self._transaction_sync():
                for item in items:
                    memory_id = clean_text(item.get("id"), 120)
                    row = self._conn.execute(
                        "SELECT importance, salience, metadata FROM memories WHERE id=?",
                        (memory_id,),
                    ).fetchone()
                    if not row:
                        continue
                    try:
                        salience = float(item.get("salience"))
                    except (TypeError, ValueError):
                        salience = 0.0
                    salience = max(0.0, min(1.0, salience))
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    metadata["fade_level"] = max(0, int(item.get("fade_level") or 0))
                    metadata["faded_at"] = timestamp
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET salience=?, metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (salience, json_dumps(metadata), timestamp, memory_id),
                    )
            self._conn.commit()
        return len(items)

    DEFAULT_ACCESS_REINFORCEMENT_STEP = 0.01
    _COUNTER_BATCH_CHUNK_SIZE = 500
    _HEAT_DECAY_LAST_AT_KEY = "reinforcement_heat_last_decayed_at"
    _HEAT_DECAY_CURSOR_KEY = "reinforcement_heat_decay_cursor"
    _HEAT_DECAY_CYCLE_START_KEY = "reinforcement_heat_decay_cycle_started_at"

    @staticmethod
    def _parse_utc_timestamp(value: Any) -> datetime | None:
        text = clean_text(value, 96)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    async def mark_accessed(
        self,
        memory_ids: list[str],
        when: str = "",
        *,
        reinforcement_delta: float = DEFAULT_ACCESS_REINFORCEMENT_STEP,
    ) -> int:
        """Record active tool recall / deep read and increment reinforcement cleanly."""
        return await asyncio.to_thread(
            self._mark_accessed_sync,
            memory_ids,
            when,
            reinforcement_delta=reinforcement_delta,
        )

    def _mark_accessed_sync(
        self,
        memory_ids: list[str],
        when: str = "",
        *,
        reinforcement_delta: float = DEFAULT_ACCESS_REINFORCEMENT_STEP,
    ) -> int:
        ids = list(
            dict.fromkeys(
                clean_text(memory_id, 120)
                for memory_id in (memory_ids or [])
                if clean_text(memory_id, 120)
            )
        )
        if not ids:
            return 0
        try:
            delta = float(reinforcement_delta)
        except (TypeError, ValueError):
            delta = self.DEFAULT_ACCESS_REINFORCEMENT_STEP
        if not math.isfinite(delta):
            delta = self.DEFAULT_ACCESS_REINFORCEMENT_STEP
        delta = max(0.0, min(1.0, delta))
        timestamp = clean_text(when, 80) or utc_now()
        updated = 0
        with self._lock:
            with self._transaction_sync():
                for start in range(0, len(ids), self._COUNTER_BATCH_CHUNK_SIZE):
                    chunk = ids[start : start + self._COUNTER_BATCH_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = self._conn.execute(
                        f"""
                        UPDATE memories
                        SET access_count = access_count + 1,
                            last_accessed_at = ?,
                            reinforcement_score = min(1.0, reinforcement_score + ?)
                        WHERE id IN ({placeholders})
                        """,
                        [timestamp, delta, *chunk],
                    )
                    updated += max(0, int(cur.rowcount or 0))
        return updated

    async def mark_injected(self, memory_ids: list[str], when: str = "") -> int:
        """Record passive injection telemetry without inflating active recall reinforcement.

        Updates only ``injection_count`` and ``last_injected_at`` for memories
        that reached the final injected prompt context.  ``access_count``,
        ``last_accessed_at``, and ``reinforcement_score`` remain reserved for
        genuine active tool recalls / deep reads (``mark_accessed``).
        """
        return await asyncio.to_thread(self._mark_injected_sync, memory_ids, when)

    def _mark_injected_sync(self, memory_ids: list[str], when: str = "") -> int:
        ids = list(
            dict.fromkeys(
                clean_text(memory_id, 120)
                for memory_id in memory_ids or []
                if clean_text(memory_id, 120)
            )
        )
        if not ids:
            return 0
        timestamp = clean_text(when, 80) or utc_now()
        updated = 0
        with self._lock:
            with self._transaction_sync():
                for start in range(0, len(ids), self._COUNTER_BATCH_CHUNK_SIZE):
                    chunk = ids[start : start + self._COUNTER_BATCH_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = self._conn.execute(
                        f"""
                        UPDATE memories
                        SET injection_count = injection_count + 1,
                            last_injected_at = ?
                        WHERE id IN ({placeholders})
                        """,
                        [timestamp, *chunk],
                    )
                    updated += max(0, int(cur.rowcount or 0))
        return updated

    async def decay_reinforcement_heat(
        self,
        *,
        half_life_days: float = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
        min_interval_hours: float = 24.0,
        floor_zero_epsilon: float = REINFORCEMENT_HEAT_ZERO_EPSILON,
        max_rows: int = 5000,
        now: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Apply bounded, timestamp-guarded half-life decay to active reinforcement heat."""
        return await self._run_recoverable_database_operation(
            self._decay_reinforcement_heat_sync,
            half_life_days=half_life_days,
            min_interval_hours=min_interval_hours,
            floor_zero_epsilon=floor_zero_epsilon,
            max_rows=max_rows,
            now=now,
            force=force,
        )

    def _schema_meta_get_sync(self, key: str) -> str:
        row = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?",
            (key,),
        ).fetchone()
        return clean_text(row["value"], 160) if row is not None else ""

    def _schema_meta_set_sync(self, key: str, value: str, now_iso: str) -> None:
        self._conn.execute(
            """
            INSERT INTO schema_metadata(key, value, updated_at)
            VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, now_iso),
        )

    def _decay_reinforcement_heat_sync(
        self,
        *,
        half_life_days: float = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
        min_interval_hours: float = 24.0,
        floor_zero_epsilon: float = REINFORCEMENT_HEAT_ZERO_EPSILON,
        max_rows: int = 5000,
        now: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        try:
            hl_days = float(half_life_days)
        except (TypeError, ValueError):
            hl_days = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS
        if not math.isfinite(hl_days) or hl_days < 1.0:
            hl_days = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS

        try:
            min_hours = float(min_interval_hours)
        except (TypeError, ValueError):
            min_hours = 24.0
        if not math.isfinite(min_hours) or min_hours < 0.0:
            min_hours = 24.0

        try:
            epsilon = float(floor_zero_epsilon)
        except (TypeError, ValueError):
            epsilon = REINFORCEMENT_HEAT_ZERO_EPSILON
        if not math.isfinite(epsilon) or epsilon < 0.0:
            epsilon = REINFORCEMENT_HEAT_ZERO_EPSILON
        epsilon = min(0.1, epsilon)

        try:
            limit_rows = max(1, int(max_rows))
        except (TypeError, ValueError):
            limit_rows = 5000

        current_dt = self._parse_utc_timestamp(now) or datetime.now(timezone.utc)
        now_iso = current_dt.isoformat(timespec="seconds")

        with self._lock:
            with self._transaction_sync():
                last_decayed_raw = self._schema_meta_get_sync(self._HEAT_DECAY_LAST_AT_KEY)
                cursor_id = self._schema_meta_get_sync(self._HEAT_DECAY_CURSOR_KEY)
                cycle_started_raw = self._schema_meta_get_sync(self._HEAT_DECAY_CYCLE_START_KEY)
                last_decayed_dt = self._parse_utc_timestamp(last_decayed_raw)
                cycle_started_dt = self._parse_utc_timestamp(cycle_started_raw)

                if not cursor_id and last_decayed_dt is not None:
                    elapsed_hours = (current_dt - last_decayed_dt).total_seconds() / 3600.0
                    if elapsed_hours < 0.0:
                        return {
                            "ok": True,
                            "skipped": "clock_skew",
                            "scanned": 0,
                            "updated": 0,
                            "zeroed": 0,
                            "truncated": False,
                            "half_life_days": hl_days,
                            "min_interval_hours": min_hours,
                            "last_decayed_at": last_decayed_raw,
                        }
                    if not force and elapsed_hours < min_hours:
                        return {
                            "ok": True,
                            "skipped": "interval_not_elapsed",
                            "scanned": 0,
                            "updated": 0,
                            "zeroed": 0,
                            "truncated": False,
                            "half_life_days": hl_days,
                            "min_interval_hours": min_hours,
                            "last_decayed_at": last_decayed_raw,
                        }

                cycle_now_dt = cycle_started_dt if (cursor_id and cycle_started_dt is not None) else current_dt
                cycle_now_iso = cycle_now_dt.isoformat(timespec="seconds")
                cycle_elapsed_days: float | None = None
                if last_decayed_dt is not None:
                    cycle_elapsed_days = max(
                        0.0,
                        (cycle_now_dt - last_decayed_dt).total_seconds() / 86400.0,
                    )

                rows = self._conn.execute(
                    """
                    SELECT id, reinforcement_score, last_accessed_at, occurred_at, created_at
                    FROM memories
                    WHERE lifecycle != 'archived'
                      AND reinforcement_score > 0
                      AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (cursor_id, limit_rows + 1),
                ).fetchall()
                has_more = len(rows) > limit_rows
                page = rows[:limit_rows]

                updates: list[tuple[float, str]] = []
                zeroed = 0
                for row in page:
                    row_id = clean_text(row["id"], 120)
                    if not row_id:
                        continue
                    try:
                        old_score = float(row["reinforcement_score"] or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(old_score) or old_score <= 0.0:
                        continue
                    ref_dt = (
                        self._parse_utc_timestamp(row["last_accessed_at"])
                        or self._parse_utc_timestamp(row["occurred_at"])
                        or self._parse_utc_timestamp(row["created_at"])
                    )
                    if ref_dt is not None:
                        idle_days = max(0.0, (cycle_now_dt - ref_dt).total_seconds() / 86400.0)
                    else:
                        idle_days = cycle_elapsed_days if cycle_elapsed_days is not None else hl_days

                    # Freshly recalled memories stay warm until at least min_interval_hours idle.
                    if not force and idle_days * 24.0 < min_hours:
                        continue
                    if cycle_elapsed_days is not None:
                        effective_days = min(cycle_elapsed_days, idle_days)
                    else:
                        effective_days = min(hl_days * 2.0, idle_days)
                    if effective_days <= 0.0:
                        continue
                    new_score = compute_decayed_reinforcement(
                        old_score,
                        elapsed_days=effective_days,
                        half_life_days=hl_days,
                        zero_epsilon=epsilon,
                    )
                    if abs(new_score - old_score) >= 1e-7 or (old_score > 0.0 and new_score == 0.0):
                        updates.append((new_score, row_id))
                        if new_score == 0.0:
                            zeroed += 1

                for start in range(0, len(updates), self._COUNTER_BATCH_CHUNK_SIZE):
                    chunk = updates[start : start + self._COUNTER_BATCH_CHUNK_SIZE]
                    self._conn.executemany(
                        "UPDATE memories SET reinforcement_score = ? WHERE id = ?",
                        chunk,
                    )

                if has_more and page:
                    next_cursor = clean_text(page[-1]["id"], 120)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CURSOR_KEY, next_cursor, now_iso)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CYCLE_START_KEY, cycle_now_iso, now_iso)
                else:
                    self._schema_meta_set_sync(self._HEAT_DECAY_LAST_AT_KEY, cycle_now_iso, now_iso)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CURSOR_KEY, "", now_iso)
                    self._schema_meta_set_sync(self._HEAT_DECAY_CYCLE_START_KEY, "", now_iso)

        return {
            "ok": True,
            "skipped": "",
            "scanned": len(page),
            "updated": len(updates),
            "zeroed": zeroed,
            "truncated": has_more,
            "half_life_days": hl_days,
            "min_interval_hours": min_hours,
            "decayed_at": cycle_now_iso,
        }

    async def stats(self) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(self._stats_sync)

    async def memory_revision(self) -> str:
        return await self._run_recoverable_database_operation(self._memory_revision_sync)

    def _memory_revision_sync(self) -> str:
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT revision FROM retrieval_revision WHERE singleton=1"
            ).fetchone()
        if not row:
            return "0"
        return str(int(row["revision"] or 0))

    async def acl_revision(self) -> str:
        return await self._run_recoverable_database_operation(self._acl_revision_sync)

    def _acl_revision_sync(self) -> str:
        with self._read_conn_sync() as conn:
            try:
                row = conn.execute(
                    "SELECT revision FROM acl_revision WHERE singleton=1"
                ).fetchone()
            except sqlite3.OperationalError:
                row = conn.execute(
                    "SELECT revision FROM retrieval_revision WHERE singleton=1"
                ).fetchone()
        if not row:
            return "0"
        return str(int(row["revision"] or 0))

    async def knowledge_revision(self) -> str:
        return await self._run_recoverable_database_operation(self._knowledge_revision_sync)

    def _knowledge_revision_sync(self) -> str:
        with self._read_conn_sync() as conn:
            try:
                row = conn.execute(
                    "SELECT revision FROM knowledge_revision WHERE singleton=1"
                ).fetchone()
            except sqlite3.OperationalError:
                return "0"
        if not row:
            return "0"
        return str(int(row["revision"] or 0))

    async def resolve_search_window_context(
        self,
        *,
        scope: str = "",
        session_id: str = "",
        user_id: str = "",
        group_id: str = "",
        bot_id: str = "",
    ) -> dict[str, str]:
        """Resolve dominant active owner_bot_id and persona_id for a panel search window."""
        return await self._run_recoverable_database_operation(
            self._resolve_search_window_context_sync,
            clean_text(scope, 40).lower(),
            clean_text(session_id, 200),
            clean_text(user_id, 120),
            clean_text(group_id, 120),
            clean_text(bot_id, 120),
        )

    def _resolve_search_window_context_sync(
        self,
        scope: str,
        session_id: str,
        user_id: str,
        group_id: str,
        bot_id: str,
    ) -> dict[str, str]:
        generic_bot_labels = {
            "",
            "self",
            "qq",
            "qqbot",
            "aiocqhttp",
            "onebot",
            "onebot_qq",
            "napcat",
            "go-cqhttp",
            "webchat",
            "telegram",
            "discord",
            "wechat",
        }

        def _specific_owner(raw_bot: Any, raw_platform: Any) -> str:
            candidate = clean_text(raw_bot, 120)
            plat = clean_text(raw_platform, 80)
            if not candidate or candidate.casefold() in generic_bot_labels:
                return ""
            if plat and candidate.casefold() == plat.casefold():
                return ""
            return candidate

        def _pick_dominant(stats: dict[str, tuple[int, str]]) -> str:
            if not stats:
                return ""
            return max(stats.items(), key=lambda item: (item[1][0], item[1][1], item[0]))[0]

        window_clauses: list[str] = ["lifecycle != 'archived'"]
        window_params: list[Any] = []
        or_parts: list[str] = []
        if session_id:
            or_parts.append("session_id = ?")
            window_params.append(session_id)
        if scope == "private" and user_id:
            or_parts.append("(scope = 'private' AND (subject_id = ? OR object_id = ?))")
            window_params.extend([user_id, user_id])
        elif scope == "group" and group_id:
            or_parts.append("((scope = 'group' OR visibility = 'group_public') AND group_id = ?)")
            window_params.append(group_id)
        if or_parts:
            window_clauses.append("(" + " OR ".join(or_parts) + ")")

        window_rows: list[Any] = []
        with self._read_conn_sync() as conn:
            if or_parts:
                window_rows = conn.execute(
                    f"""
                    SELECT owner_bot_id, platform, metadata,
                           COALESCE(NULLIF(occurred_at, ''), created_at) AS ts
                    FROM memories
                    WHERE {' AND '.join(window_clauses)}
                    ORDER BY ts DESC
                    LIMIT 400
                    """,
                    window_params,
                ).fetchall()

            bot_stats: dict[str, tuple[int, str]] = {}
            parsed_rows: list[tuple[str, str, str]] = []
            for row in window_rows:
                meta = json_loads(row["metadata"], {})
                meta_dict = meta if isinstance(meta, dict) else {}
                row_bot = _specific_owner(row["owner_bot_id"], row["platform"]) or _specific_owner(
                    meta_dict.get("owner_bot_id"), row["platform"]
                )
                row_persona = clean_text(meta_dict.get("persona_id"), 96)
                if row_persona == "legacy":
                    row_persona = ""
                row_ts = clean_text(row["ts"], 80)
                parsed_rows.append((row_bot, row_persona, row_ts))
                if row_bot:
                    prev_cnt, prev_ts = bot_stats.get(row_bot, (0, ""))
                    bot_stats[row_bot] = (prev_cnt + 1, max(prev_ts, row_ts))

            resolved_bot = clean_text(bot_id, 120)
            if not resolved_bot:
                resolved_bot = _pick_dominant(bot_stats)
            if not resolved_bot:
                # Fallback to global DB ONLY when there is a single unambiguous specific bot.
                global_bots: set[str] = set()
                for row in conn.execute(
                    """
                    SELECT owner_bot_id, platform
                    FROM memories
                    WHERE lifecycle != 'archived'
                      AND COALESCE(owner_bot_id, '') NOT IN ('', 'self')
                    GROUP BY owner_bot_id, platform
                    LIMIT 20
                    """
                ).fetchall():
                    specific = _specific_owner(row["owner_bot_id"], row["platform"])
                    if specific:
                        global_bots.add(specific)
                if len(global_bots) == 1:
                    resolved_bot = next(iter(global_bots))

            persona_stats: dict[str, tuple[int, str]] = {}
            for row_bot, row_persona, row_ts in parsed_rows:
                if not row_persona:
                    continue
                if resolved_bot and row_bot and row_bot != resolved_bot:
                    continue
                prev_cnt, prev_ts = persona_stats.get(row_persona, (0, ""))
                persona_stats[row_persona] = (prev_cnt + 1, max(prev_ts, row_ts))

            resolved_persona = _pick_dominant(persona_stats)
            if not resolved_persona:
                # Fallback to global DB ONLY when there is a single unambiguous persona.
                p_clauses = [
                    "lifecycle != 'archived'",
                    "json_valid(metadata)",
                    "COALESCE(json_extract(metadata, '$.persona_id'), '') NOT IN ('', 'legacy')",
                ]
                p_params: list[Any] = []
                if resolved_bot:
                    p_clauses.append("COALESCE(owner_bot_id, '') IN ('', 'self', ?)")
                    p_params.append(resolved_bot)
                global_personas: set[str] = set()
                for row in conn.execute(
                    f"""
                    SELECT DISTINCT json_extract(metadata, '$.persona_id') AS persona_id
                    FROM memories
                    WHERE {' AND '.join(p_clauses)}
                    LIMIT 10
                    """,
                    p_params,
                ).fetchall():
                    pid = clean_text(row["persona_id"], 96)
                    if pid and pid != "legacy":
                        global_personas.add(pid)
                if len(global_personas) == 1:
                    resolved_persona = next(iter(global_personas))

        return {"bot_id": resolved_bot, "persona_id": resolved_persona}

    async def owner_bot_counts(self) -> dict[str, int]:
        return await self._run_recoverable_database_operation(self._owner_bot_counts_sync)

    def _owner_bot_counts_sync(self) -> dict[str, int]:
        with self._read_conn_sync() as conn:
            return {
                row["owner"] or "<empty>": int(row["count"] or 0)
                for row in conn.execute(
                    "SELECT owner_bot_id AS owner, COUNT(*) AS count FROM memories "
                    "GROUP BY owner_bot_id ORDER BY count DESC LIMIT 20"
                ).fetchall()
            }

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
        return await asyncio.to_thread(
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

    def _available_disk_bytes(self) -> int | None:
        try:
            target_dir = self.db_path.parent if self.db_path.parent.exists() else Path(".")
            return int(shutil.disk_usage(target_dir).free)
        except OSError:
            return None

    def _full_vacuum_disk_preflight(self, db_bytes: int) -> dict[str, Any]:
        """Pre-flight disk check for full VACUUM: require >= 2.2x primary DB + 64 MiB free (fail-closed)."""
        size_bytes = max(0, int(db_bytes))
        required_free_bytes = int(math.ceil(size_bytes * 2.2)) + 64 * 1024 * 1024
        available_free_bytes = self._available_disk_bytes()
        if available_free_bytes is None:
            req_mb = required_free_bytes / (1024 * 1024)
            return {
                "ok": False,
                "reason": "disk_usage_unavailable",
                "db_bytes": size_bytes,
                "required_free_bytes": required_free_bytes,
                "available_free_bytes": None,
                "message": (
                    f"无法读取磁盘剩余空间，出于安全保护已阻断深度整理压缩（全量 VACUUM，"
                    f"需确认至少预留 2.2 倍主库空间 + 64 MiB，约 {req_mb:.1f} MiB）。"
                    f"建议先改用「一键常规无损瘦身」。"
                ),
            }
        ok = available_free_bytes >= required_free_bytes
        if ok:
            reason = ""
            message = ""
        else:
            reason = "insufficient_disk_space"
            db_mb = size_bytes / (1024 * 1024)
            req_mb = required_free_bytes / (1024 * 1024)
            free_mb = available_free_bytes / (1024 * 1024)
            message = (
                f"磁盘剩余空间不足，已安全取消深度整理压缩（全量 VACUUM）。"
                f"当前主库约 {db_mb:.1f} MiB，深度压缩需至少预留 2.2 倍主库空间 + 64 MiB（约 {req_mb:.1f} MiB），"
                f"当前磁盘仅剩约 {free_mb:.1f} MiB。建议先清理磁盘空间，或先使用「一键常规无损瘦身」。"
            )
        return {
            "ok": ok,
            "reason": reason,
            "db_bytes": size_bytes,
            "required_free_bytes": required_free_bytes,
            "available_free_bytes": available_free_bytes,
            "message": message,
        }

    async def database_health_snapshot(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._database_health_snapshot_sync)

    async def scrub_bloated_timeline_metadata(
        self,
        *,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, Any]:
        """Safely scrub legacy stringified Group dumps from ``timeline.metadata`` in bounded batches.

        Preserve timeline metadata referenced by capture receipts, active source
        watches or current role inputs.
        """
        return await asyncio.to_thread(
            self._scrub_bloated_timeline_metadata_sync,
            batch_size,
            max_rows,
        )

    def _scrub_bloated_timeline_metadata_sync(
        self,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, Any]:
        safe_batch = max(16, min(2000, int(batch_size or 500)))
        if max_rows is None:
            unlimited = True
            limit_rows = 0
        else:
            parsed = int(max_rows)
            unlimited = parsed < 0
            limit_rows = max(0, parsed)
        if self._read_only or (not unlimited and limit_rows == 0):
            return {
                "skipped": True,
                "scanned": 0,
                "scrubbed": 0,
                "skipped_watched": 0,
                "bytes_before": 0,
                "bytes_after": 0,
                "bytes_saved": 0,
            }
        scanned = 0
        scrubbed = 0
        skipped_watched = 0
        bytes_before = 0
        bytes_after = 0
        last_rowid = 0
        protection_queries = (
            ("life_message_source_watches", "source_id", "state='active'"),
            ("role_input_versions", "source_id", "source_kind='timeline' AND state='current'"),
            ("capture_sources", "timeline_id", "state='current'"),
        )
        while unlimited or scanned < limit_rows:
            take = safe_batch if unlimited else min(safe_batch, limit_rows - scanned)
            if take <= 0:
                break
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rid, id, metadata
                    FROM timeline
                    WHERE rowid > ?
                      AND (
                          metadata LIKE '%Group ID:%'
                          OR metadata LIKE '%Group ID：%'
                          OR metadata LIKE '%GroupID:%'
                          OR metadata LIKE '%Group(%'
                          OR metadata LIKE '%Group (%'
                          OR metadata LIKE '% Name:%'
                          OR metadata LIKE '% Name：%'
                          OR metadata LIKE '%object at 0x%'
                      )
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rowid, take),
                ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["_rid"])
            scanned += len(rows)
            updates: list[tuple[str, str, str]] = []
            for row in rows:
                rid = clean_text(row["id"], 160)
                if not rid:
                    continue
                raw_meta = str(row["metadata"] or "")
                parsed_meta = json_loads(raw_meta, None)
                if not isinstance(parsed_meta, dict):
                    continue
                cleaned_meta = self._sanitize_timeline_metadata_dict(parsed_meta)
                if cleaned_meta == parsed_meta:
                    continue
                encoded = json_dumps(cleaned_meta)
                if encoded == raw_meta:
                    continue
                updates.append((rid, raw_meta, encoded))
            if updates:
                with self._lock, self._transaction_sync():
                    protected_ids: set[str] = set()
                    active_queries = tuple(
                        query for query in protection_queries if self._table_exists_sync(query[0])
                    )
                    for chunk in _chunk_sequence([rid for rid, _, _ in updates], SQLITE_IN_CHUNK_SIZE):
                        placeholders = ",".join("?" for _ in chunk)
                        for table, column, active_condition in active_queries:
                            protected_ids.update(
                                row[0] for row in self._conn.execute(
                                    f"SELECT {column} FROM {table} WHERE {active_condition} AND {column} IN ({placeholders})",
                                    chunk,
                                )
                            )
                    for rid, raw_meta, encoded in updates:
                        if rid in protected_ids:
                            skipped_watched += 1
                            continue
                        try:
                            cur = self._conn.execute(
                                "UPDATE timeline SET metadata=? WHERE id=? AND metadata=?",
                                (encoded, rid, raw_meta),
                            )
                        except sqlite3.IntegrityError:
                            # Revoked timeline row guarded by life_message_source_no_rebind: skip safely.
                            skipped_watched += 1
                            continue
                        if cur.rowcount:
                            scrubbed += 1
                            bytes_before += len(raw_meta.encode("utf-8"))
                            bytes_after += len(encoded.encode("utf-8"))
            if len(rows) < take:
                break
            time.sleep(0)
        return {
            "skipped": False,
            "scanned": scanned,
            "scrubbed": scrubbed,
            "skipped_watched": skipped_watched,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "bytes_saved": max(0, bytes_before - bytes_after),
        }

    def _database_health_snapshot_sync(self) -> dict[str, Any]:
        target_precision = normalize_vector_precision(
            getattr(self, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
        )
        target_elem_bytes = vector_precision_element_bytes(target_precision)
        files = self._database_file_snapshot()
        disk_preflight = self._full_vacuum_disk_preflight(int(files.get("db_bytes", 0)))
        with self._read_conn_sync() as conn:
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            auto_vacuum = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "")
            emb_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' AND dimension>0 AND length(vector)=dimension*8 THEN 1 ELSE 0 END), 0) AS float64_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' AND dimension>0 AND length(vector)=dimension*4 THEN 1 ELSE 0 END), 0) AS float32_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' AND dimension>0 AND length(vector)=dimension*2 THEN 1 ELSE 0 END), 0) AS float16_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)!='blob' THEN 1 ELSE 0 END), 0) AS json_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' THEN length(vector) ELSE length(CAST(vector AS BLOB)) END), 0) AS vector_bytes,
                    COALESCE(SUM(CASE WHEN dimension>0 THEN dimension * ? ELSE 0 END), 0) AS target_vector_bytes,
                    COALESCE(SUM(CASE WHEN dimension>0 THEN dimension * 2 ELSE 0 END), 0) AS float16_vector_bytes
                FROM memory_embeddings
                """,
                (target_elem_bytes,),
            ).fetchone()
            archived_orphan_embeddings = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM memory_embeddings e
                    LEFT JOIN memories m ON m.id = e.memory_id
                    WHERE m.id IS NULL OR m.lifecycle = 'archived'
                    """
                ).fetchone()[0]
                or 0
            )
            fts_meta = conn.execute(
                "SELECT value FROM schema_metadata WHERE key='memory_fts_schema_version'"
            ).fetchone()
            has_legacy_content_index = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_memories_content'"
                ).fetchone()
            )
        vector_bytes = int(emb_row["vector_bytes"] or 0) if emb_row else 0
        target_vector_bytes = int(emb_row["target_vector_bytes"] or 0) if emb_row else 0
        float16_vector_bytes = int(emb_row["float16_vector_bytes"] or 0) if emb_row else 0
        estimated_transcode_savings = max(0, vector_bytes - target_vector_bytes)
        estimated_float16_savings = max(0, vector_bytes - float16_vector_bytes)
        float64_rows = int(emb_row["float64_rows"] or 0) if emb_row else 0
        float32_rows = int(emb_row["float32_rows"] or 0) if emb_row else 0
        json_rows = int(emb_row["json_rows"] or 0) if emb_row else 0
        freelist_bytes = freelist_count * page_size
        recommendations: list[str] = []
        if float64_rows > 0:
            recommendations.append(
                f"检测到 {float64_rows} 条旧版 float64 向量，执行一键瘦身可转为 {target_precision} 并预计节省约 {round(estimated_transcode_savings / (1024 * 1024), 1)} MiB。"
            )
        if target_precision == "float16" and (float32_rows > 0 or json_rows > 0):
            mismatched = float32_rows + json_rows
            recommendations.append(
                f"检测到 {mismatched} 条非 float16 向量与当前精度配置不一致，执行一键瘦身或等待维护任务可平滑转为 float16，预计节省约 {round(estimated_transcode_savings / (1024 * 1024), 1)} MiB。"
            )
        elif target_precision == "float32" and float32_rows > 0 and estimated_float16_savings >= 16 * 1024 * 1024:
            recommendations.append(
                f"当前 {float32_rows} 条 float32 向量约占 {round(vector_bytes / (1024 * 1024), 1)} MiB，可在「检索进阶 → 向量存储精度」启用 float16 或执行半精度瘦身，预计节省约 {round(estimated_float16_savings / (1024 * 1024), 1)} MiB 且召回质量几乎无损。"
            )
        if archived_orphan_embeddings > 0:
            recommendations.append(f"检测到 {archived_orphan_embeddings} 条已归档/孤儿记忆向量可安全清理。")
        if auto_vacuum != 2:
            recommendations.append("当前库尚未开启 incremental auto_vacuum，执行完整瘦身可开启并回收空闲页。")
        if freelist_bytes >= 8 * 1024 * 1024:
            recommendations.append(f"存在约 {round(freelist_bytes / (1024 * 1024), 1)} MiB 空闲页可回收。")
        return {
            "db_path": str(self.db_path),
            "files": files,
            "total_bytes": int(files.get("db_bytes", 0)) + int(files.get("wal_bytes", 0)) + int(files.get("shm_bytes", 0)),
            "page_size": page_size,
            "page_count": page_count,
            "freelist_count": freelist_count,
            "freelist_bytes": freelist_bytes,
            "auto_vacuum": auto_vacuum,
            "journal_mode": journal_mode,
            "vector_precision": target_precision,
            "embeddings": {
                "total_rows": int(emb_row["total_rows"] or 0) if emb_row else 0,
                "float64_rows": float64_rows,
                "float32_rows": float32_rows,
                "float16_rows": int(emb_row["float16_rows"] or 0) if emb_row else 0,
                "json_rows": json_rows,
                "archived_orphan_rows": archived_orphan_embeddings,
                "vector_bytes": vector_bytes,
                "estimated_transcode_savings_bytes": estimated_transcode_savings,
                "estimated_float16_savings_bytes": estimated_float16_savings,
            },
            "fts_schema_version": clean_text(fts_meta["value"], 64) if fts_meta else "legacy",
            "fts_uses_rowid": bool(self._fts_uses_rowid),
            "has_legacy_content_index": has_legacy_content_index,
            "disk_preflight": disk_preflight,
            "recommendations": recommendations,
        }

    async def optimize_and_shrink(
        self,
        *,
        target_precision: str = "",
        transcode_limit: int | None = 20000,
        vacuum_pages: int = 2000,
        run_full_vacuum: bool = False,
    ) -> dict[str, Any]:
        """Run embedding precision transcode + incremental/full vacuum + PRAGMA optimize.

        ``transcode_limit == 0`` skips embedding transcoding cleanly;
        ``transcode_limit is None`` or ``< 0`` transcodes all mismatched rows;
        ``transcode_limit > 0`` caps transcoded rows to that limit.
        """
        return await asyncio.to_thread(
            self._optimize_and_shrink_sync,
            target_precision,
            transcode_limit,
            vacuum_pages,
            run_full_vacuum,
        )

    def _table_rowid_bounds_sync(self, table: str) -> tuple[int, int | None, int | None]:
        row = self._conn.execute(
            f"SELECT COUNT(*), MIN(rowid), MAX(rowid) FROM {table}"
        ).fetchone()
        if row is None:
            return (0, None, None)
        return (int(row[0] or 0), row[1], row[2])

    def _optimize_and_shrink_sync(
        self,
        target_precision: str = "",
        transcode_limit: int | None = 20000,
        vacuum_pages: int = 2000,
        run_full_vacuum: bool = False,
    ) -> dict[str, Any]:
        precision = normalize_vector_precision(
            target_precision or getattr(self, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
        )
        before = self._database_file_snapshot()
        before_total = int(before.get("db_bytes", 0)) + int(before.get("wal_bytes", 0)) + int(before.get("shm_bytes", 0))
        disk_preflight = self._full_vacuum_disk_preflight(int(before.get("db_bytes", 0)))
        if run_full_vacuum and not disk_preflight["ok"]:
            preflight_code = str(disk_preflight.get("reason") or "insufficient_disk_space")
            return {
                "ok": False,
                "error_code": preflight_code,
                "error": disk_preflight["message"],
                "disk_preflight": disk_preflight,
                "transcode": {
                    "skipped": True,
                    "target_precision": precision,
                    "transcoded": 0,
                    "purged_orphans": 0,
                    "skipped_invalid": 0,
                    "bytes_before": 0,
                    "bytes_after": 0,
                    "bytes_saved": 0,
                },
                "vacuum_mode": f"full_vacuum_blocked_{preflight_code}",
                "fts_rebuilt": [],
                "before_bytes": before_total,
                "after_bytes": before_total,
                "bytes_reclaimed": 0,
            }
        if transcode_limit is not None and int(transcode_limit) == 0:
            transcode = {
                "skipped": True,
                "target_precision": precision,
                "transcoded": 0,
                "purged_orphans": 0,
                "skipped_invalid": 0,
                "bytes_before": 0,
                "bytes_after": 0,
                "bytes_saved": 0,
            }
        else:
            transcode = self._transcode_memory_embeddings_sync(
                target_precision=precision,
                batch_size=500,
                max_rows=transcode_limit,
                purge_archived_orphans=True,
            )
        vacuum_mode = "none"
        fts_rebuilt: list[str] = []
        blocked_after_transcode: dict[str, Any] | None = None
        with self._lock:
            _run_bounded_pragma_optimize(self._conn)
            try:
                auto_vacuum = int(self._conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
            except sqlite3.OperationalError:
                auto_vacuum = 0
            if run_full_vacuum:
                current_files = self._database_file_snapshot()
                disk_preflight = self._full_vacuum_disk_preflight(
                    max(int(before.get("db_bytes", 0)), int(current_files.get("db_bytes", 0)))
                )
                if not disk_preflight["ok"]:
                    preflight_code = str(disk_preflight.get("reason") or "insufficient_disk_space")
                    vacuum_mode = f"full_vacuum_blocked_{preflight_code}"
                    blocked_after_transcode = disk_preflight
                else:
                    mem_bounds_before: tuple[int, int | None, int | None] | None = None
                    tl_bounds_before: tuple[int, int | None, int | None] | None = None
                    try:
                        if self._fts_enabled and self._fts_uses_rowid:
                            mem_bounds_before = self._table_rowid_bounds_sync("memories")
                        if self._source_fts_enabled:
                            tl_bounds_before = self._table_rowid_bounds_sync("timeline")
                    except sqlite3.OperationalError:
                        mem_bounds_before = None
                        tl_bounds_before = None
                    try:
                        if auto_vacuum != 2:
                            self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                        self._conn.execute("VACUUM")
                        vacuum_mode = "full_vacuum_incremental_enabled"
                    except sqlite3.OperationalError as exc:
                        vacuum_mode = f"full_vacuum_skipped:{clean_text(exc, 80)}"
                    else:
                        # Guard implicit rowid-keyed FTS5 tables in case a SQLite build
                        # compacts implicit rowids during VACUUM.
                        if mem_bounds_before is not None:
                            try:
                                if self._table_rowid_bounds_sync("memories") != mem_bounds_before:
                                    self._rebuild_memory_fts_sync()
                                    self._conn.commit()
                                    fts_rebuilt.append("memory_fts")
                            except sqlite3.OperationalError:
                                pass
                        if tl_bounds_before is not None:
                            try:
                                if self._table_rowid_bounds_sync("timeline") != tl_bounds_before:
                                    with self._transaction_sync():
                                        self._conn.execute(
                                            "INSERT INTO timeline_source_fts(timeline_source_fts) VALUES('rebuild')"
                                        )
                                    fts_rebuilt.append("timeline_source_fts")
                            except sqlite3.OperationalError:
                                pass
            elif auto_vacuum == 2 and vacuum_pages > 0:
                try:
                    step = max(1, min(2048, int(vacuum_pages)))
                    budget = max(int(vacuum_pages), 16384)
                    reclaimed_pages = 0
                    while reclaimed_pages < budget:
                        before_free = int(self._conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                        if before_free <= 0:
                            break
                        take = min(step, budget - reclaimed_pages, before_free)
                        self._conn.execute(f"PRAGMA incremental_vacuum({take})")
                        after_free = int(self._conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                        freed_now = max(0, before_free - after_free)
                        if freed_now <= 0:
                            break
                        reclaimed_pages += freed_now
                    vacuum_mode = "incremental_vacuum"
                except sqlite3.OperationalError as exc:
                    vacuum_mode = f"incremental_vacuum_skipped:{clean_text(exc, 80)}"
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
        after = self._database_file_snapshot()
        after_total = int(after.get("db_bytes", 0)) + int(after.get("wal_bytes", 0)) + int(after.get("shm_bytes", 0))
        if blocked_after_transcode is not None:
            blocked_code = str(blocked_after_transcode.get("reason") or "insufficient_disk_space")
            return {
                "ok": False,
                "error_code": blocked_code,
                "error": blocked_after_transcode["message"],
                "disk_preflight": blocked_after_transcode,
                "transcode": transcode,
                "vacuum_mode": vacuum_mode,
                "fts_rebuilt": fts_rebuilt,
                "before_bytes": before_total,
                "after_bytes": after_total,
                "bytes_reclaimed": max(0, before_total - after_total),
            }
        return {
            "ok": True,
            "disk_preflight": disk_preflight,
            "transcode": transcode,
            "vacuum_mode": vacuum_mode,
            "fts_rebuilt": fts_rebuilt,
            "before_bytes": before_total,
            "after_bytes": after_total,
            "bytes_reclaimed": max(0, before_total - after_total),
        }

    def _stats_sync(self) -> dict[str, Any]:
        with self._read_conn_sync() as conn:
            mem_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN review_status='pending' THEN 1 ELSE 0 END), 0) AS pending,
                    COALESCE(SUM(CASE WHEN lifecycle='stable_memory' THEN 1 ELSE 0 END), 0) AS stable
                FROM memories
                """
            ).fetchone()
            total = int(mem_counts["total"] or 0) if mem_counts else 0
            pending = int(mem_counts["pending"] or 0) if mem_counts else 0
            stable = int(mem_counts["stable"] or 0) if mem_counts else 0
            identities = conn.execute("SELECT COUNT(*) FROM identities").fetchone()[0]
            timeline = conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0]
            relationships = conn.execute("SELECT COUNT(*) FROM relationship_edges").fetchone()[0]
            knowledge_nodes = conn.execute("SELECT COUNT(*) FROM knowledge_nodes").fetchone()[0]
            knowledge_edges = conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()[0]
            open_threads = conn.execute(
                "SELECT COUNT(*) FROM cross_window_threads WHERE status='open'"
            ).fetchone()[0]
            injection_logs = conn.execute("SELECT COUNT(*) FROM injection_logs").fetchone()[0]
            acl_rules = conn.execute("SELECT COUNT(*) FROM memory_acl_rules WHERE enabled=1").fetchone()[0]
            by_scope = {
                row["scope"]: row["count"]
                for row in conn.execute("SELECT scope, COUNT(*) AS count FROM memories GROUP BY scope").fetchall()
            }
            # Rows owned by a different Bot are invisible to recall by design, so
            # an owner that drifted (a redeployed adapter, a second platform) used
            # to look like missing memory. Surface the split next to the counts.
            by_owner_bot = {
                row["owner"] or "<empty>": row["count"]
                for row in conn.execute(
                    "SELECT owner_bot_id AS owner, COUNT(*) AS count FROM memories "
                    "GROUP BY owner_bot_id ORDER BY count DESC LIMIT 20"
                ).fetchall()
            }
        current_wal_files = self._database_file_snapshot()
        last_wal_health = dict(self._last_wal_health)
        memory_storage = {
            "database_bytes": max(0, int(current_wal_files.get("db_bytes") or 0)),
            "wal_bytes": max(0, int(current_wal_files.get("wal_bytes") or 0)),
            "shm_bytes": max(0, int(current_wal_files.get("shm_bytes") or 0)),
        }
        memory_storage["total_bytes"] = sum(memory_storage.values())
        return {
            "db_path": str(self.db_path),
            "memory_storage_bytes": memory_storage["total_bytes"],
            "memory_storage": memory_storage,
            "total_memories": total,
            "pending_review": pending,
            "stable_memories": stable,
            "identities": identities,
            "timeline_events": timeline,
            "relationships": relationships,
            "knowledge_nodes": knowledge_nodes,
            "knowledge_edges": knowledge_edges,
            "open_threads": open_threads,
            "injection_logs": injection_logs,
            "acl_rules": acl_rules,
            "by_scope": by_scope,
            "by_owner_bot": by_owner_bot,
            "wal": {
                **last_wal_health,
                **current_wal_files,
                "current_files": current_wal_files,
                "last_health_check": last_wal_health,
                "last_database_error": dict(self._last_database_error),
                "last_recovery_failure": dict(self._last_recovery_failure),
                "database_recovery_attempts": self._database_recovery_attempts,
                "database_recovery_successes": self._database_recovery_successes,
            },
        }

    async def add_import_batch(
        self,
        *,
        source_plugin: str,
        source_path: str,
        mode: str,
        stats: dict[str, Any],
    ) -> str:
        return await asyncio.to_thread(
            self._add_import_batch_sync, source_plugin, source_path, mode, stats
        )

    def _add_import_batch_sync(
        self, source_plugin: str, source_path: str, mode: str, stats: dict[str, Any]
    ) -> str:
        row_id = new_id("import")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO import_batches(id, source_plugin, source_path, mode, stats, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (row_id, source_plugin, source_path, mode, json_dumps(stats), utc_now()),
            )
            self._conn.commit()
        return row_id

    async def import_batch_ops(self, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """批量导入写入（portable JSONL 导入用），合并为单事务一次 commit。

        ops 为有序写入描述列表，元素形如：
          - {"kind": "memory", "record": MemoryRecord, "review_reason": str}
          - {"kind": "identity", "params": {platform, entity, aliases, profile, confidence}}
          - {"kind": "relationship", "params": {详见 _upsert_relationship_sync 关键字参数}}
          - {"kind": "timeline", "params": {event_type, session_id, scope, subject_id,
             object_id, content, metadata, occurred_at}, "summarize": bool}
          - {"kind": "acl_rule", "params": {owner_scope, owner_id, reader_scope,
             reader_id, effect, enabled, note}}
          - {"kind": "acl_policy", "params": {window_scope, window_id, read_mode,
             share_mode, capture_enabled, recall_enabled}}
        单项失败被 SAVEPOINT 隔离，不拖累整批；全部完成后一次 commit。
        返回与 ops 等长的结果列表，每项为 {"ok": bool, ...}。
        """
        return await asyncio.to_thread(self._import_batch_ops_sync, ops)

    def _import_batch_ops_sync(
        self, ops: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not ops:
            return results
        with self._lock:
            with self._transaction_sync():
                for index, op in enumerate(ops):
                    kind = "unknown"
                    try:
                        if not isinstance(op, dict):
                            raise TypeError("batch operation must be a mapping")
                        kind = clean_text(op.get("kind"), 40) or "unknown"
                        with self._transaction_sync():  # 单项 SAVEPOINT 隔离失败
                            if kind == "memory":
                                memory_id = self._insert_memory_sync(
                                    op["record"],
                                    op.get("review_reason") or "",
                                    _commit=False,
                                )
                                results.append({"ok": True, "memory_id": memory_id})
                            elif kind == "identity":
                                row_id = self._upsert_identity_row_locked(
                                    **op["params"]
                                )
                                results.append({"ok": True, "row_id": row_id})
                            elif kind == "relationship":
                                row_id = self._upsert_relationship_sync(
                                    _commit=False, **op["params"]
                                )
                                results.append({"ok": True, "row_id": row_id})
                            elif kind == "timeline":
                                event_id = self._add_timeline_event_sync(
                                    **op["params"]
                                )
                                if op.get("summarize"):
                                    self._mark_timeline_summarized_sync(
                                        [event_id], _commit=False
                                    )
                                results.append({"ok": True, "event_id": event_id})
                            elif kind == "acl_rule":
                                result = self._upsert_acl_rule_sync(
                                    _commit=False, **op["params"]
                                )
                                results.append({"ok": True, "result": result})
                            elif kind == "acl_policy":
                                result = self._upsert_acl_policy_sync(
                                    _commit=False, **op["params"]
                                )
                                results.append({"ok": True, "result": result})
                            else:
                                results.append(
                                    {"ok": False, "code": f"unknown_batch_op:{kind}"}
                                )
                    except Exception as exc:
                        logger.warning(
                            "[MemoryCompanion] 批量导入单项失败 index=%s kind=%s error=%s",
                            index,
                            kind,
                            exc,
                            exc_info=True,
                        )
                        results.append(
                            {
                                "ok": False,
                                "code": "batch_op_error",
                                "error": clean_text(str(exc), 300),
                            }
                        )
        return results

    async def upsert_emotion_event(self, value: Any) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(self._upsert_emotion_event_sync, value)

    def _upsert_emotion_event_sync(self, value: Any) -> dict[str, Any]:
        from .emotion_event_contract import normalize_emotion_event

        event = normalize_emotion_event(value, producer_plugin="memory_companion")
        with self._lock:
            with self._transaction_sync():
                existing_rows = self._conn.execute(
                    "SELECT * FROM emotion_events WHERE event_id=?",
                    (event["event_id"],),
                ).fetchall()
                event_domain = self._emotion_event_identity_domain(event)
                if any(
                    self._emotion_event_identity_domain(self._emotion_event_row(row)) != event_domain
                    for row in existing_rows
                ):
                    raise ValueError("emotion event_id is already bound to another identity domain")
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO emotion_events(
                        event_id, revision, trace_id, producer_plugin, origin_kind, platform,
                        bot_id, scope, session_id, actor_ref, target_ref, quoted_target_ref,
                        event_type, intensity, confidence, valence_hint, arousal_hint,
                        vulnerability_hint, source_rule, occurred_at, expires_at, dedupe_key,
                        payload_hash, privacy_level, applied_interaction, applied_energy_delta,
                        correction_of, status, reason_codes, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        event["event_id"], event["revision"], event["trace_id"], event["producer_plugin"],
                        event["origin_kind"], event["platform"], event["bot_id"], event["scope"],
                        event["session_id"], json_dumps(event["actor_ref"]), json_dumps(event["target_ref"]),
                        json_dumps(event["quoted_target_ref"]), event["event_type"], event["intensity"],
                        event["confidence"], event["valence_hint"], event["arousal_hint"],
                        event["vulnerability_hint"], event["source_rule"], event["occurred_at"],
                        event["expires_at"], event["dedupe_key"], event["payload_hash"],
                        event["privacy_level"], event["applied_interaction"], event["applied_energy_delta"],
                        event["correction_of"], event["status"], json_dumps(event["reason_codes"]), utc_now(),
                    ),
                )
        return event

    async def get_emotion_trace(self, trace_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return await self._run_recoverable_database_operation(self._get_emotion_trace_sync, trace_id, limit)

    def _get_emotion_trace_sync(self, trace_id: str, limit: int) -> list[dict[str, Any]]:
        trace = clean_text(trace_id, 96)
        if not trace:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM emotion_events WHERE trace_id=? ORDER BY revision ASC LIMIT ?",
                (trace, max(1, min(500, int(limit or 100)))),
            ).fetchall()
        return [self._emotion_event_row(row) for row in rows]

    async def get_emotion_trace_diagnostic(
        self,
        trace_id: str,
        *,
        bot_id: str = "",
        scope: str = "",
        session_id: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return await self._run_recoverable_database_operation(
            self._get_emotion_trace_diagnostic_sync, trace_id, bot_id, scope, session_id, limit
        )

    def _get_emotion_trace_diagnostic_sync(
        self,
        trace_id: str,
        bot_id: str,
        scope: str,
        session_id: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        trace = clean_text(trace_id, 96)
        if not trace:
            return []
        clauses = ["e.trace_id=?"]
        params: list[Any] = [trace]
        for column, value, size in (("bot_id", bot_id, 160), ("scope", scope, 24), ("session_id", session_id, 220)):
            cleaned = clean_text(value, size)
            if cleaned:
                clauses.append(f"e.{column}=?")
                params.append(cleaned)
        params.append(max(1, min(100, int(limit or 100))))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT e.* FROM emotion_events e WHERE {' AND '.join(clauses)} ORDER BY e.revision ASC LIMIT ?",
                params,
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                event = self._emotion_event_row(row)
                delivery_rows = self._conn.execute(
                    """
                    SELECT consumer_id, attempts, first_delivered_at, last_delivered_at, acked_at
                    FROM emotion_event_deliveries
                    WHERE event_id=? AND revision=?
                    ORDER BY consumer_id ASC LIMIT 20
                    """,
                    (event["event_id"], event["revision"]),
                ).fetchall()
                deliveries = []
                for delivery in delivery_rows:
                    values = dict(delivery)
                    values["consumer_id"] = clean_text(
                        values.get("consumer_id"), 120
                    ).split("@", 1)[0]
                    deliveries.append(values)
                result.append(self._emotion_diagnostic_projection(event, deliveries))
        return result

    async def get_emotion_trace_summary(
        self,
        *,
        bot_id: str = "",
        scope: str = "",
        session_id: str = "",
        cursor: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._get_emotion_trace_summary_sync, bot_id, scope, session_id, cursor, limit
        )

    def _get_emotion_trace_summary_sync(
        self,
        bot_id: str,
        scope: str,
        session_id: str,
        cursor: str,
        limit: int,
    ) -> dict[str, Any]:
        clauses = ["1=1"]
        params: list[Any] = []
        for column, value, size in (("bot_id", bot_id, 160), ("scope", scope, 24), ("session_id", session_id, 220)):
            cleaned = clean_text(value, size)
            if cleaned:
                clauses.append(f"e.{column}=?")
                params.append(cleaned)
        try:
            offset = max(0, min(100000, int(cursor or 0)))
        except (TypeError, ValueError):
            offset = 0
        bounded = max(1, min(100, int(limit or 20)))
        params.extend((bounded + 1, offset))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT e.*
                FROM emotion_events e
                WHERE {' AND '.join(clauses)}
                  AND {self._emotion_latest_revision_clause('e', 'newer')}
                ORDER BY e.occurred_at DESC, e.event_id DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
        page = [self._emotion_event_row(row) for row in rows[:bounded]]
        return {
            "items": [{
                "trace_id": clean_text(item.get("trace_id"), 96),
                "event_id": clean_text(item.get("event_id"), 96),
                "revision": int(item.get("revision") or 1),
                "event_type": clean_text(item.get("event_type"), 48),
                "status": clean_text(item.get("status"), 24),
                "occurred_at": clean_text(item.get("occurred_at"), 48),
                "session_hash": self._diagnostic_hash(item.get("session_id")),
            } for item in page],
            "next_cursor": str(offset + bounded) if len(rows) > bounded else "",
            "has_more": len(rows) > bounded,
        }

    @classmethod
    def _emotion_diagnostic_projection(cls, event: dict[str, Any], deliveries: list[sqlite3.Row]) -> dict[str, Any]:
        return {
            "schema_version": "emotion_trace_diagnostic.v1",
            "event_id": clean_text(event.get("event_id"), 96),
            "trace_id": clean_text(event.get("trace_id"), 96),
            "revision": int(event.get("revision") or 1),
            "producer_plugin": clean_text(event.get("producer_plugin"), 80),
            "origin_kind": clean_text(event.get("origin_kind"), 40),
            "event_type": clean_text(event.get("event_type"), 48),
            "intensity": float(event.get("intensity") or 0.0),
            "confidence": float(event.get("confidence") or 0.0),
            "status": clean_text(event.get("status"), 24),
            "source_rule": clean_text(event.get("source_rule"), 80),
            "occurred_at": clean_text(event.get("occurred_at"), 48),
            "applied_interaction": clean_text(event.get("applied_interaction"), 32),
            "applied_energy_delta": float(event.get("applied_energy_delta") or 0.0),
            "correction_of": clean_text(event.get("correction_of"), 96),
            "actor": cls._diagnostic_ref(event.get("actor_ref")),
            "target": cls._diagnostic_ref(event.get("target_ref")),
            "quoted_target": cls._diagnostic_ref(event.get("quoted_target_ref")),
            "scope": clean_text(event.get("scope"), 24),
            "session_hash": cls._diagnostic_hash(event.get("session_id")),
            "deliveries": [{
                "consumer_id": clean_text(row["consumer_id"], 80),
                "attempts": max(0, int(row["attempts"] or 0)),
                "first_delivered_at": clean_text(row["first_delivered_at"], 48),
                "last_delivered_at": clean_text(row["last_delivered_at"], 48),
                "acked": bool(row["acked_at"]),
                "acked_at": clean_text(row["acked_at"], 48),
            } for row in deliveries],
        }

    @classmethod
    def _diagnostic_ref(cls, value: Any) -> dict[str, str]:
        source = value if isinstance(value, dict) else {}
        return {
            "kind": clean_text(source.get("kind"), 24),
            "role": clean_text(source.get("role"), 40),
            "id_hash": cls._diagnostic_hash(source.get("id")),
        }

    @staticmethod
    def _diagnostic_hash(value: Any) -> str:
        cleaned = clean_text(value, 220)
        return hashlib.sha256(cleaned.encode("utf-8", errors="ignore")).hexdigest()[:12] if cleaned else ""

    async def list_emotion_events(
        self,
        *,
        bot_id: str = "",
        session_id: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return await self._run_recoverable_database_operation(
            self._list_emotion_events_sync, bot_id, session_id, limit
        )

    def _list_emotion_events_sync(self, bot_id: str, session_id: str, limit: int) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if clean_text(bot_id, 160):
            clauses.append("bot_id=?")
            params.append(clean_text(bot_id, 160))
        if clean_text(session_id, 220):
            clauses.append("session_id=?")
            params.append(clean_text(session_id, 220))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(500, int(limit or 50))))
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"SELECT * FROM emotion_events{where} ORDER BY occurred_at DESC, revision DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._emotion_event_row(row) for row in rows]

    async def list_emotion_event_deliveries(
        self,
        *,
        consumer_id: str,
        bot_id: str,
        scope: str,
        platform: str,
        user_id: str,
        session_id: str,
        allow_cross_window: bool = False,
        cursor: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._list_emotion_event_deliveries_sync,
            consumer_id,
            bot_id,
            scope,
            platform,
            user_id,
            session_id,
            allow_cross_window,
            cursor,
            limit,
        )

    def _list_emotion_event_deliveries_sync(
        self,
        consumer_id: str,
        bot_id: str,
        scope: str,
        platform: str,
        user_id: str,
        session_id: str,
        allow_cross_window: bool,
        cursor: str,
        limit: int,
    ) -> dict[str, Any]:
        domain = self._emotion_delivery_domain(
            consumer_id=consumer_id,
            bot_id=bot_id,
            scope=scope,
            platform=platform,
            user_id=user_id,
            session_id=session_id,
            allow_cross_window=allow_cross_window,
        )
        if domain is None:
            return self._empty_emotion_delivery("delivery_domain_required")
        try:
            bounded_limit = max(1, min(20, int(limit or 10)))
        except (TypeError, ValueError):
            bounded_limit = 10
        cursor_value = clean_text(cursor, 400)
        cursor_position = self._parse_emotion_delivery_cursor(cursor_value)
        if cursor_value and cursor_position is None:
            return self._empty_emotion_delivery()
        delivery_consumer_id = self._emotion_delivery_consumer_key(
            domain["consumer_id"], domain
        )
        clauses = [
            "e.origin_kind='memory_recall'",
            "e.status NOT IN ('ignored','expired')",
            "COALESCE(d.acked_at, '')=''",
            "e.bot_id=?",
            "LOWER(e.scope)=?",
            "e.platform=?",
            "json_valid(e.actor_ref)",
            "json_extract(e.actor_ref, '$.kind')='user'",
            "CAST(json_extract(e.actor_ref, '$.id') AS TEXT)=?",
            "json_valid(e.target_ref)",
            "json_extract(e.target_ref, '$.kind')='bot'",
            "CAST(json_extract(e.target_ref, '$.id') AS TEXT)=?",
            """(
                e.expires_at=''
                OR (
                    (instr(e.expires_at, 'Z') > 0 OR substr(e.expires_at, -6, 1) IN ('+', '-'))
                    AND julianday(e.expires_at) IS NOT NULL
                    AND julianday(e.expires_at) > julianday('now')
                )
            )""",
        ]
        params: list[Any] = [
            delivery_consumer_id,
            domain["bot_id"],
            domain["scope"],
            domain["platform"],
            domain["user_id"],
            domain["bot_id"],
        ]
        if not domain["allow_cross_window"]:
            clauses.append("e.session_id=?")
            params.append(domain["session_id"])
        if cursor_position is not None:
            occurred_at, event_id, revision = cursor_position
            clauses.append(
                """(
                    e.occurred_at < ?
                    OR (e.occurred_at=? AND e.event_id < ?)
                    OR (e.occurred_at=? AND e.event_id=? AND e.revision < ?)
                )"""
            )
            params.extend((
                occurred_at,
                occurred_at,
                event_id,
                occurred_at,
                event_id,
                revision,
            ))
        params.append(bounded_limit + 1)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT e.*
                FROM emotion_events e
                LEFT JOIN emotion_event_deliveries d
                  ON d.event_id=e.event_id AND d.revision=e.revision AND d.consumer_id=?
                WHERE {' AND '.join(clauses)}
                  AND {self._emotion_latest_revision_clause('e', 'newer')}
                ORDER BY e.occurred_at DESC, e.event_id DESC, e.revision DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            events = [
                event
                for event in (self._emotion_event_row(row) for row in rows)
                if (
                    self._emotion_event_in_delivery_domain(event, domain)
                    and not self._emotion_event_is_expired(event)
                )
            ]
            page = events[:bounded_limit]
            has_more = len(events) > bounded_limit
            delivered_at = utc_now()
            for event in page:
                self._conn.execute(
                    """
                    INSERT INTO emotion_event_deliveries(
                        event_id, revision, consumer_id, attempts,
                        first_delivered_at, last_delivered_at, acked_at
                    ) VALUES(?,?,?,1,?,?,'')
                    ON CONFLICT(event_id, revision, consumer_id) DO UPDATE SET
                        attempts=emotion_event_deliveries.attempts+1,
                        last_delivered_at=excluded.last_delivered_at
                    """,
                    (
                        event["event_id"],
                        event["revision"],
                        delivery_consumer_id,
                        delivered_at,
                        delivered_at,
                    ),
                )
            self._conn.commit()
        projection = [self._emotion_delivery_projection(event) for event in page]
        return {
            "schema_version": "emotion_afterglow_delivery.v1",
            "events": projection,
            "next_cursor": self._emotion_delivery_cursor(page[-1]) if page and has_more else "",
            "has_more": has_more,
        }

    async def ack_emotion_event_deliveries(
        self,
        *,
        consumer_id: str,
        event_refs: list[dict[str, Any]],
        bot_id: str,
        scope: str,
        platform: str,
        user_id: str,
        session_id: str,
        allow_cross_window: bool = False,
    ) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(
            self._ack_emotion_event_deliveries_sync,
            consumer_id,
            event_refs,
            bot_id,
            scope,
            platform,
            user_id,
            session_id,
            allow_cross_window,
        )

    def _ack_emotion_event_deliveries_sync(
        self,
        consumer_id: str,
        event_refs: list[dict[str, Any]],
        bot_id: str,
        scope: str,
        platform: str,
        user_id: str,
        session_id: str,
        allow_cross_window: bool,
    ) -> dict[str, Any]:
        domain = self._emotion_delivery_domain(
            consumer_id=consumer_id,
            bot_id=bot_id,
            scope=scope,
            platform=platform,
            user_id=user_id,
            session_id=session_id,
            allow_cross_window=allow_cross_window,
        )
        if domain is None or not isinstance(event_refs, list):
            return {"acked": 0, "consumer_id": clean_text(consumer_id, 80), "error_code": "delivery_domain_required"}
        unique_refs: set[tuple[str, int]] = set()
        for item in event_refs[:100]:
            if not isinstance(item, dict):
                continue
            event_id = clean_text(item.get("event_id"), 96)
            try:
                revision = max(1, min(1000000, int(item.get("revision") or 1)))
            except (TypeError, ValueError):
                continue
            if event_id:
                unique_refs.add((event_id, revision))
        acked_at = utc_now()
        acked = 0
        delivery_consumer_id = self._emotion_delivery_consumer_key(
            domain["consumer_id"], domain
        )
        with self._lock:
            for event_id, revision in unique_refs:
                row = self._conn.execute(
                    "SELECT * FROM emotion_events WHERE event_id=? AND revision=?",
                    (event_id, revision),
                ).fetchone()
                if row is None:
                    continue
                event = self._emotion_event_row(row)
                if (
                    not self._emotion_event_in_delivery_domain(event, domain)
                    or self._emotion_event_is_expired(event)
                ):
                    continue
                result = self._conn.execute(
                    """
                    UPDATE emotion_event_deliveries
                    SET acked_at=?
                    WHERE event_id=? AND revision=? AND consumer_id=? AND acked_at=''
                    """,
                    (acked_at, event_id, revision, delivery_consumer_id),
                )
                acked += max(0, int(result.rowcount or 0))
            self._conn.commit()
        return {"acked": acked, "consumer_id": domain["consumer_id"], "acked_at": acked_at}

    @staticmethod
    def _empty_emotion_delivery(error_code: str = "") -> dict[str, Any]:
        result = {
            "schema_version": "emotion_afterglow_delivery.v1",
            "events": [],
            "next_cursor": "",
            "has_more": False,
        }
        if error_code:
            result["error_code"] = error_code
        return result

    @staticmethod
    def _emotion_delivery_domain(
        *,
        consumer_id: Any,
        bot_id: Any,
        scope: Any,
        platform: Any,
        user_id: Any,
        session_id: Any,
        allow_cross_window: Any,
    ) -> dict[str, Any] | None:
        domain = {
            "consumer_id": clean_text(consumer_id, 80),
            "bot_id": clean_text(bot_id, 160),
            "scope": clean_text(scope, 24).lower(),
            "platform": clean_text(platform, 80),
            "user_id": clean_text(user_id, 160),
            "session_id": clean_text(session_id, 220),
            "allow_cross_window": allow_cross_window,
        }
        if (
            not all(domain[key] for key in ("consumer_id", "bot_id", "platform", "user_id", "session_id"))
            or domain["scope"] != "private"
            or type(domain["allow_cross_window"]) is not bool
        ):
            return None
        return domain

    @staticmethod
    def _emotion_event_in_delivery_domain(event: dict[str, Any], domain: dict[str, Any]) -> bool:
        actor = event.get("actor_ref") if isinstance(event.get("actor_ref"), dict) else {}
        target = event.get("target_ref") if isinstance(event.get("target_ref"), dict) else {}
        return (
            clean_text(event.get("origin_kind"), 40) == "memory_recall"
            and clean_text(event.get("bot_id"), 160) == domain["bot_id"]
            and clean_text(event.get("scope"), 24).lower() == domain["scope"]
            and clean_text(event.get("platform"), 80) == domain["platform"]
            and clean_text(actor.get("kind"), 24) == "user"
            and clean_text(actor.get("id"), 160) == domain["user_id"]
            and clean_text(target.get("kind"), 24) == "bot"
            and clean_text(target.get("id"), 160) == domain["bot_id"]
            and (
                domain["allow_cross_window"]
                or clean_text(event.get("session_id"), 220) == domain["session_id"]
            )
        )

    @staticmethod
    def _emotion_event_identity_domain(event: dict[str, Any]) -> tuple[str, ...]:
        actor = event.get("actor_ref") if isinstance(event.get("actor_ref"), dict) else {}
        target = event.get("target_ref") if isinstance(event.get("target_ref"), dict) else {}
        return (
            clean_text(event.get("producer_plugin"), 80),
            clean_text(event.get("origin_kind"), 40),
            clean_text(event.get("platform"), 80),
            clean_text(event.get("bot_id"), 160),
            clean_text(event.get("scope"), 24).lower(),
            clean_text(event.get("session_id"), 220),
            clean_text(actor.get("kind"), 24),
            clean_text(actor.get("id"), 160),
            clean_text(target.get("kind"), 24),
            clean_text(target.get("id"), 160),
        )

    @staticmethod
    def _emotion_delivery_consumer_key(consumer_id: str, domain: dict[str, Any]) -> str:
        """Namespace delivery state so legacy duplicate event IDs cannot share acks."""

        identity = json_dumps({
            "consumer_id": clean_text(consumer_id, 80),
            "bot_id": clean_text(domain.get("bot_id"), 160),
            "scope": clean_text(domain.get("scope"), 24).lower(),
            "platform": clean_text(domain.get("platform"), 80),
            "user_id": clean_text(domain.get("user_id"), 160),
            "session_id": clean_text(domain.get("session_id"), 220),
        })
        return f"{clean_text(consumer_id, 80)}@{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"

    @staticmethod
    def _emotion_latest_revision_clause(event_alias: str, newer_alias: str) -> str:
        def ref_value(alias: str, column: str, key: str) -> str:
            return (
                f"COALESCE(CASE WHEN json_valid({alias}.{column}) "
                f"THEN CAST(json_extract({alias}.{column}, '$.{key}') AS TEXT) END, '')"
            )

        return f"""NOT EXISTS (
            SELECT 1
            FROM emotion_events {newer_alias}
            WHERE {newer_alias}.event_id={event_alias}.event_id
              AND {newer_alias}.producer_plugin={event_alias}.producer_plugin
              AND {newer_alias}.origin_kind={event_alias}.origin_kind
              AND {newer_alias}.platform={event_alias}.platform
              AND {newer_alias}.bot_id={event_alias}.bot_id
              AND LOWER({newer_alias}.scope)=LOWER({event_alias}.scope)
              AND {newer_alias}.session_id={event_alias}.session_id
              AND {ref_value(newer_alias, 'actor_ref', 'kind')}={ref_value(event_alias, 'actor_ref', 'kind')}
              AND {ref_value(newer_alias, 'actor_ref', 'id')}={ref_value(event_alias, 'actor_ref', 'id')}
              AND {ref_value(newer_alias, 'target_ref', 'kind')}={ref_value(event_alias, 'target_ref', 'kind')}
              AND {ref_value(newer_alias, 'target_ref', 'id')}={ref_value(event_alias, 'target_ref', 'id')}
              AND {newer_alias}.revision>{event_alias}.revision
        )"""

    @staticmethod
    def _emotion_event_is_expired(event: dict[str, Any], *, now: datetime | None = None) -> bool:
        expires_at = clean_text(event.get("expires_at"), 48)
        if not expires_at:
            return False
        try:
            parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return True
            return parsed.astimezone(timezone.utc) <= (now or datetime.now(timezone.utc))
        except (TypeError, ValueError, OverflowError):
            return True

    @staticmethod
    def _emotion_delivery_cursor(event: dict[str, Any]) -> str:
        return json_dumps({
            "occurred_at": clean_text(event.get("occurred_at"), 48),
            "event_id": clean_text(event.get("event_id"), 96),
            "revision": max(1, int(event.get("revision") or 1)),
        })

    @staticmethod
    def _parse_emotion_delivery_cursor(value: Any) -> tuple[str, str, int] | None:
        cursor = clean_text(value, 400)
        if not cursor:
            return None
        payload = json_loads(cursor, {})
        if isinstance(payload, dict):
            occurred_at = clean_text(payload.get("occurred_at"), 48)
            event_id = clean_text(payload.get("event_id"), 96)
            revision = payload.get("revision")
            try:
                normalized_revision = max(1, min(1_000_000, int(revision)))
            except (TypeError, ValueError):
                normalized_revision = 0
            if occurred_at and event_id and normalized_revision:
                return occurred_at, event_id, normalized_revision
        legacy = cursor.rsplit("|", 2)
        if len(legacy) != 3:
            return None
        occurred_at = clean_text(legacy[0], 48)
        event_id = clean_text(legacy[1], 96)
        try:
            revision = max(1, min(1_000_000, int(legacy[2])))
        except (TypeError, ValueError):
            return None
        return (occurred_at, event_id, revision) if occurred_at and event_id else None

    @staticmethod
    def _emotion_delivery_projection(event: dict[str, Any]) -> dict[str, Any]:
        from .affect_modulation import normalize_affect_modulation

        projection = {
            "event_id": clean_text(event.get("event_id"), 96),
            "revision": max(1, int(event.get("revision") or 1)),
            "trace_id": clean_text(event.get("trace_id"), 96),
            "event_type": clean_text(event.get("event_type"), 48),
            "intensity": float(event.get("intensity") or 0.0),
            "confidence": float(event.get("confidence") or 0.0),
            "energy_delta": float(event.get("applied_energy_delta") or 0.0),
            "valence": float(event.get("valence_hint") or 0.0),
            "arousal": float(event.get("arousal_hint") or 0.0),
            "vulnerability": float(event.get("vulnerability_hint") or 0.0),
            "occurred_at": clean_text(event.get("occurred_at"), 48),
            "expires_at": clean_text(event.get("expires_at"), 48),
        }
        projection["affect_modulation"] = normalize_affect_modulation({
            "valence": projection["valence"],
            "arousal": projection["arousal"],
            "vulnerability": projection["vulnerability"],
            "confidence": projection["confidence"],
            "source_event_ids": [projection["event_id"]],
        })
        return projection

    @staticmethod
    def _emotion_event_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        for key in ("actor_ref", "target_ref", "quoted_target_ref"):
            result[key] = json_loads(result.get(key), {})
        result["reason_codes"] = json_loads(result.get("reason_codes"), [])
        result.pop("created_at", None)
        result["schema_version"] = "companion_emotion_event.v1"
        return result

    def _remove_legacy_redaction_tracking_triggers_sync(self) -> None:
        """Remove legacy triggers that made every safe write rescan the full store.

        Store write APIs redact text and metadata before persistence. The old
        triggers could not distinguish those safe writes from legacy data, so
        one new chat message invalidated the marker and forced an O(N) scan on
        the next startup.
        """
        self._conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_redaction_memories_insert;
            DROP TRIGGER IF EXISTS trg_redaction_memories_update;
            DROP TRIGGER IF EXISTS trg_redaction_timeline_insert;
            DROP TRIGGER IF EXISTS trg_redaction_timeline_update;
            """
        )

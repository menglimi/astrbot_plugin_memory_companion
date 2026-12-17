"""Shared storage constants, hardware SQLite tuning helpers, keyset cursors, and caches."""
from __future__ import annotations
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from dataclasses import dataclass
from typing import Any
from ..memory_atom import row_value
from ..models import MemoryRecord, clean_text
_ACL_UNSET = object()


_RECORD_LIGHT_CACHE_MAX_ENTRIES = 16384


_PERSON_RELATION_FIELDS = ("relation_address", "relation_label", "relation_note")


DEFAULT_SQLITE_ANALYSIS_LIMIT = 400


SQLITE_IN_CHUNK_SIZE = 450


LARGE_DB_FULL_VACUUM_THRESHOLD_BYTES = 256 * 1024 * 1024


PRUNE_DELETE_BATCH_SIZE = 500


CLOSE_DRAIN_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class _FtsRebuildSpec:
    """Declarative registry entry for an implicit-rowid-bound FTS5 table."""

    fts_table: str
    source_table: str
    enabled_attr: str
    rebuild_method: str
    requires_rowid_flag: str = ""
    misalignment_method: str = ""


_FTS_REBUILD_REGISTRY: tuple[_FtsRebuildSpec, ...] = (
    _FtsRebuildSpec(
        fts_table="memory_fts",
        source_table="memories",
        enabled_attr="_fts_enabled",
        rebuild_method="_rebuild_memory_fts_sync",
        requires_rowid_flag="_fts_uses_rowid",
    ),
    _FtsRebuildSpec(
        fts_table="timeline_source_fts",
        source_table="timeline",
        enabled_attr="_source_fts_enabled",
        rebuild_method="_rebuild_timeline_source_fts_sync",
    ),
    _FtsRebuildSpec(
        fts_table="knowledge_label_trgm",
        source_table="knowledge_nodes",
        enabled_attr="_knowledge_trgm_enabled",
        rebuild_method="_rebuild_knowledge_label_trgm_sync",
        misalignment_method="_knowledge_trgm_is_misaligned_sync",
    ),
    _FtsRebuildSpec(
        fts_table="knowledge_label_cjk_fts",
        source_table="knowledge_nodes",
        enabled_attr="_knowledge_cjk_fts_enabled",
        rebuild_method="_rebuild_knowledge_cjk_fts_sync",
        misalignment_method="_knowledge_cjk_fts_is_misaligned_sync",
    ),
)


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
    """Return total concurrent read-only connections for the persistent LIFO pool (capped <= 4)."""
    cpus = max(1, int(_detect_cpu_count() if cpu_count is None else cpu_count))
    tier = _sqlite_hardware_tier(total_memory_mb=total_memory_mb)
    if tier == "low":
        return 2
    return min(4, max(2, cpus))


def _sqlite_connection_pragmas(
    *,
    role: str = "main",
    total_memory_mb: int | None = None,
    cpu_count: int | None = None,
) -> dict[str, Any]:
    """Return hardware-adaptive, role-tiered SQLite cache_size / temp_store / mmap_size PRAGMAs.

    Role-tiered page caches keep total SQLite cache memory bounded <= 160 MiB even on 16+ GiB hosts:
    - main: full tier budget (8 / 32 / 64 MiB)
    - read: dedicated readers capped at <= 16 MiB (8 / 16 / 16 MiB)
    - pool: pooled overflow readers capped at <= 8 MiB (8 / 8 / 8 MiB)
    """
    ram_mb = _detect_total_memory_mb() if total_memory_mb is None else total_memory_mb
    tier = _sqlite_hardware_tier(total_memory_mb=ram_mb)
    norm_role = str(role or "main").strip().lower()
    if tier == "low":
        base_cache_kb = 8192
        mmap_bytes = 0
    elif tier == "high":
        base_cache_kb = 65536
        # >= 20 GiB hosts can safely map up to 1 GiB so ~850 MiB production DBs
        # stay resident in OS page cache without ReadFile syscall churn.
        mmap_bytes = 1073741824 if (ram_mb is not None and ram_mb >= 20480) else 536870912
    else:
        base_cache_kb = 32768
        mmap_bytes = 268435456
    if norm_role == "pool":
        cache_kb = min(base_cache_kb, 8192)
    elif norm_role == "read":
        cache_kb = min(base_cache_kb, 16384)
    else:
        cache_kb = base_cache_kb
    return {
        "cache_size": -cache_kb,
        "temp_store": "MEMORY",
        "mmap_size": 0 if sys.platform == "win32" else mmap_bytes,
        "tier": tier,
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


def encode_time_keyset_cursor(
    *, occurred_at: str = "", created_at: str = "", row_id: str = ""
) -> str:
    """Encode a stable Keyset pagination cursor for (event_time DESC, created_at DESC, id DESC)."""
    payload = json.dumps(
        {
            "v": 1,
            "o": clean_text(occurred_at, 80),
            "c": clean_text(created_at, 80),
            "i": clean_text(row_id, 160),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_time_keyset_cursor(token: Any) -> tuple[str, str, str] | None:
    """Decode a Keyset cursor token (or 3-tuple) into (occurred_at, created_at, id)."""
    if isinstance(token, tuple) and len(token) == 3:
        row_id = clean_text(token[2], 160)
        if not row_id:
            return None
        return (clean_text(token[0], 80), clean_text(token[1], 80), row_id)
    raw = clean_text(token, 512)
    if not raw:
        return None
    pad = "=" * ((4 - len(raw) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode((raw + pad).encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    row_id = clean_text(data.get("i"), 160)
    if not row_id:
        return None
    return (clean_text(data.get("o"), 80), clean_text(data.get("c"), 80), row_id)


def _keyset_seek_predicate(
    conn: sqlite3.Connection,
    time_sql: str,
    cursor: tuple[str, str, str] | str | None,
) -> tuple[str, list[Any]]:
    """Build an expression-index-friendly Keyset seek predicate for SQLite.

    SQLite does not match row-value comparisons ``(expr, created_at, id) < (?, ?, ?)``
    against expression indexes, so we emit an explicit scalar upper bound ``expr <= ?``
    (which triggers an O(log N) B-Tree seek on ``idx_memories_list_order`` /
    ``idx_timeline_*``) combined with the strict tuple tie-breaker.
    """
    parsed = decode_time_keyset_cursor(cursor) if cursor is not None else None
    if parsed is None:
        return "", []
    cur_occurred, cur_created, cur_id = parsed
    row = conn.execute(
        "SELECT COALESCE(julianday(NULLIF(?, '')), julianday(NULLIF(?, '')), 0)",
        (cur_occurred, cur_created),
    ).fetchone()
    cursor_jd = float(row[0]) if row and row[0] is not None else 0.0
    clause = (
        f" AND {time_sql} <= ?"
        f" AND ({time_sql} < ? OR created_at < ? OR (created_at = ? AND id < ?))"
    )
    return clause, [cursor_jd, cursor_jd, cur_created, cur_created, cur_id]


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


PERSON_WEIGHT_EVIDENCE_LIMIT = 400


PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS = 180.0


PERSON_WEIGHT_NEGATIVE_EVENTS = frozenset(
    {"hurt", "boundary", "external_negative"}
)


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

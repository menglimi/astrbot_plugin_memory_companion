"""REQ-041 revisioned namespace-scoped record store.

This is the new-path storage primitive.  It never guesses a namespace and it
does not fall back to legacy tables.  Callers must pass a validated context and
an assurance-authorized purpose on every read and write.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any, Iterator
import weakref

from .namespace import AssurancePolicy, NamespaceContext
from .scoped_domain_contract import (
    SCHEMA_VERSION,
    ScopedDomainContractError,
    build_scoped_domain_payload,
    validate_scoped_domain_payload,
)


MAX_RECORD_BYTES = 262144
DEFAULT_SQLITE_ANALYSIS_LIMIT = 400
_ERASED_PAYLOAD_JSON = "{}"


def _run_bounded_pragma_optimize(
    conn: sqlite3.Connection,
    *,
    analysis_limit: int = DEFAULT_SQLITE_ANALYSIS_LIMIT,
) -> None:
    """Run ``PRAGMA optimize`` under an explicit ``analysis_limit`` bound."""
    limit = max(100, int(analysis_limit))
    try:
        conn.execute(f"PRAGMA analysis_limit={limit}")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("PRAGMA optimize")
    except sqlite3.OperationalError:
        pass
_ERASED_PAYLOAD_HASH = hashlib.sha256(_ERASED_PAYLOAD_JSON.encode("utf-8")).hexdigest()
RECORD_KINDS = frozenset({"profile_fact", "memory", "rule", "evidence", "summary"})
_PURPOSE_BY_KIND = {
    "profile_fact": ("profile_read", "profile_write"),
    "memory": ("memory_read", "memory_write"),
    "summary": ("memory_read", "memory_write"),
    "rule": ("rule_read", "rule_write"),
    "evidence": ("rule_read", "rule_write"),
}


class ScopedStoreError(RuntimeError):
    pass


class ScopedRecordConflict(ScopedStoreError):
    pass


class ScopedRevisionGap(ScopedStoreError):
    pass


def _token(value: Any, limit: int = 128) -> str:
    if not isinstance(value, str):
        return ""
    result = value.strip()
    if not result or len(result) > limit or any(ord(ch) < 32 for ch in result):
        return ""
    return result


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _payload(value: Any) -> tuple[str, str]:
    if not isinstance(value, dict):
        raise ScopedStoreError("scoped_payload_invalid")
    try:
        encoded = _canonical(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ScopedStoreError("scoped_payload_invalid") from exc
    if len(encoded.encode("utf-8")) > MAX_RECORD_BYTES:
        raise ScopedStoreError("scoped_payload_too_large")
    return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class _ThreadConnectionReaper:
    """Thread-local token whose GC closes an exited worker thread's SQLite handle."""

    __slots__ = ("__weakref__",)


def _reap_thread_connection(
    conn: sqlite3.Connection,
    connections: list[sqlite3.Connection],
    lock: threading.Lock,
) -> None:
    with lock:
        try:
            connections.remove(conn)
        except ValueError:
            return
    try:
        conn.close()
    except Exception:  # pragma: no cover - best-effort cleanup on thread exit
        pass


class ScopedStore:
    def __init__(
        self,
        path: str | Path,
        *,
        clock: Any = None,
        initialize: bool = True,
        synchronous: str = "NORMAL",
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock if callable(clock) else time.time
        sync_mode = str(synchronous or "NORMAL").strip().upper()
        self._synchronous = sync_mode if sync_mode in {"OFF", "NORMAL", "FULL", "EXTRA"} else "NORMAL"
        self._lock = threading.RLock()
        # 复用连接：每次操作都 sqlite3.connect() + close() 会让机械盘上的
        # WAL/fsync 成本被放大数倍（见 issue #61），这里改成每线程一条长连接。
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        self._op_cond = threading.Condition()
        self._active_ops = 0
        self._closing = False
        self._generation = 0
        self._closed = False
        self._active_epoch = ""
        self._active_policy_version = ""
        self._epoch_revision = 0
        self._initialized = False
        if initialize:
            self.initialize()

    def _connect(self) -> sqlite3.Connection:
        # check_same_thread=False：连接仍然按线程隔离（每线程一条），
        # 但 close() 需要能从任意线程关掉其它线程的连接——默认的
        # check_same_thread=True 会让跨线程 close() 抛 ProgrammingError，
        # 在 Windows 上表现为 sqlite 文件被锁死、临时目录删不掉。
        conn = sqlite3.connect(
            str(self.path), timeout=15.0, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            if int(conn.execute("PRAGMA page_count").fetchone()[0] or 0) == 0:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA synchronous={self._synchronous}")
        conn.execute("PRAGMA wal_autocheckpoint=500")
        conn.execute("PRAGMA secure_delete=ON")
        try:
            conn.execute(f"PRAGMA analysis_limit={DEFAULT_SQLITE_ANALYSIS_LIMIT}")
        except sqlite3.OperationalError:
            pass
        try:
            from .store import _sqlite_hardware_tier
            tier = _sqlite_hardware_tier()
        except Exception:
            tier = "mid"
        # req041_scoped.db holds compact namespace records that fit comfortably in SQLite's
        # RAM page cache. Keeping mmap_size=0 avoids Windows ERROR_USER_MAPPED_FILE when a
        # background thread runs VACUUM / incremental_vacuum while sibling thread-local
        # connections remain open (which otherwise leaves an untruncated multi-MB file tail).
        if tier == "low":
            pragmas = ("PRAGMA cache_size=-4096", "PRAGMA temp_store=MEMORY", "PRAGMA mmap_size=0")
        elif tier == "high":
            pragmas = ("PRAGMA cache_size=-16384", "PRAGMA temp_store=MEMORY", "PRAGMA mmap_size=0")
        else:
            pragmas = ("PRAGMA cache_size=-8192", "PRAGMA temp_store=MEMORY", "PRAGMA mmap_size=0")
        for pragma in pragmas:
            try:
                conn.execute(pragma)
            except sqlite3.OperationalError:
                pass
        return conn

    @contextmanager
    def _track_operation(self) -> Iterator[None]:
        depth = int(getattr(self._local, "op_depth", 0) or 0)
        if depth > 0:
            self._local.op_depth = depth + 1
            try:
                yield
            finally:
                self._local.op_depth = depth
            return
        with self._op_cond:
            if self._closing or self._closed:
                raise ScopedStoreError("scoped_store_closed")
            self._active_ops += 1
        self._local.op_depth = 1
        try:
            yield
        finally:
            self._local.op_depth = 0
            with self._op_cond:
                self._active_ops = max(0, self._active_ops - 1)
                self._op_cond.notify_all()

    def _thread_connection(self) -> sqlite3.Connection:
        """Return this thread's reusable connection, opening it on first use."""
        while True:
            with self._connections_lock:
                if self._closed or (
                    self._closing and int(getattr(self._local, "op_depth", 0) or 0) <= 0
                ):
                    raise ScopedStoreError("scoped_store_closed")
                current_gen = self._generation
            conn = getattr(self._local, "connection", None)
            conn_gen = getattr(self._local, "generation", None)
            if conn is not None and conn_gen == current_gen:
                return conn
            if conn is not None:
                self._local.connection = None
                self._local.generation = None
                self._local.reaper = None
            conn = self._connect()
            stale = False
            with self._connections_lock:
                if self._closed or (
                    self._closing and int(getattr(self._local, "op_depth", 0) or 0) <= 0
                ):
                    stale = True
                    closed_now = True
                elif self._generation != current_gen:
                    stale = True
                    closed_now = False
                else:
                    reaper = _ThreadConnectionReaper()
                    weakref.finalize(
                        reaper,
                        _reap_thread_connection,
                        conn,
                        self._connections,
                        self._connections_lock,
                    )
                    self._connections.append(conn)
                    self._local.connection = conn
                    self._local.generation = current_gen
                    self._local.reaper = reaper
                    return conn
            if stale:
                try:
                    conn.close()
                except Exception:
                    pass
                if closed_now:
                    raise ScopedStoreError("scoped_store_closed")

    def _truncate_wal(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._track_operation():
            conn = self._thread_connection()
            try:
                yield conn
            except Exception:
                # 只读路径不该留悬挂事务；显式回滚，别把坏状态留给下一个调用。
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._track_operation():
            with self._lock:
                conn = self._thread_connection()
                if conn.in_transaction:
                    # 嵌套调用复用外层事务，避免第二次 BEGIN 直接报错。
                    yield conn
                    return
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                    if conn.in_transaction:
                        conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

    def close(self) -> None:
        """Drain in-flight operations, lock writes, and close every opened connection."""
        with self._op_cond:
            if self._closed:
                return
            self._closing = True
            deadline = time.monotonic() + 5.0
            while self._active_ops > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._op_cond.wait(timeout=min(0.05, remaining))
        with self._lock:
            with self._connections_lock:
                self._closed = True
                self._generation += 1
                connections = list(self._connections)
                self._connections.clear()
            # Close sibling connections first so the final handle can cleanly
            # checkpoint and remove -wal/-shm files on Windows.
            for conn in connections[:-1]:
                try:
                    conn.close()
                except Exception:  # pragma: no cover - 收尾失败不该盖住调用方
                    pass
            if connections:
                last_conn = connections[-1]
                try:
                    if last_conn.in_transaction:
                        last_conn.execute("ROLLBACK")
                except Exception:  # pragma: no cover
                    pass
                try:
                    last_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:  # pragma: no cover
                    pass
                try:
                    last_conn.close()
                except Exception:  # pragma: no cover
                    pass
            for attr in ("connection", "generation", "reaper"):
                try:
                    setattr(self._local, attr, None)
                except Exception:  # pragma: no cover
                    pass

    def reset_connection_after_failed_initialize(self) -> None:
        """Recycle thread-local handles across all threads after a failed initialize()."""
        with self._lock:
            with self._op_cond:
                self._closing = False
                self._op_cond.notify_all()
            with self._connections_lock:
                self._generation += 1
                connections = list(self._connections)
                self._connections.clear()
                self._closed = False
            for conn in connections:
                try:
                    conn.close()
                except Exception:  # pragma: no cover
                    pass
            for attr in ("connection", "generation", "reaper"):
                try:
                    setattr(self._local, attr, None)
                except Exception:  # pragma: no cover
                    pass

    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self._initialize()
            self._initialized = True

    def _initialize(self) -> None:
        with self._connection() as conn:
            try:
                page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
                if page_count == 0:
                    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            except sqlite3.OperationalError:
                pass
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scoped_records (
                    namespace_scope TEXT NOT NULL,
                    record_kind TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    migration_epoch TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    erased INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(namespace_scope, record_kind, record_id)
                );
                CREATE INDEX IF NOT EXISTS idx_scoped_records_list
                    ON scoped_records(namespace_scope, record_kind, deleted, revision, record_id);
                CREATE TABLE IF NOT EXISTS scoped_operations (
                    event_id TEXT NOT NULL,
                    migration_epoch TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    result_code TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(event_id, migration_epoch)
                );
                CREATE INDEX IF NOT EXISTS idx_scoped_operations_created
                    ON scoped_operations(created_at);
                CREATE TABLE IF NOT EXISTS scoped_epoch_state (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    migration_epoch TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scoped_epoch_operations (
                    operation_id TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL,
                    result_code TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scoped_namespace_operations (
                    operation_id TEXT NOT NULL,
                    migration_epoch TEXT NOT NULL,
                    namespace_scope TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(operation_id,migration_epoch)
                );
                """
            )
            columns = {
                str(row["name"]) for row in conn.execute("PRAGMA table_info(scoped_records)").fetchall()
            }
            if "erased" not in columns:
                # 旧库兼容：擦除标记列用幂等 ALTER 补上，默认 0，历史行全部可读。
                conn.execute(
                    "ALTER TABLE scoped_records ADD COLUMN erased INTEGER NOT NULL DEFAULT 0"
                )
            state = conn.execute(
                "SELECT migration_epoch,policy_version,revision FROM scoped_epoch_state WHERE singleton=1"
            ).fetchone()
            if state is not None:
                self._active_epoch = state["migration_epoch"]
                self._active_policy_version = state["policy_version"]
                self._epoch_revision = int(state["revision"])
            _run_bounded_pragma_optimize(conn)

    def _authorize(self, context: NamespaceContext | None, record_kind: str, *, write: bool) -> None:
        if record_kind not in RECORD_KINDS:
            raise ScopedStoreError("scoped_record_kind_invalid")
        purpose = _PURPOSE_BY_KIND[record_kind][1 if write else 0]
        decision = AssurancePolicy.authorize(context, purpose)
        if not decision.allowed:
            raise ScopedStoreError(decision.code)
        if self._active_epoch:
            assert context is not None
            if context.migration_epoch != self._active_epoch:
                raise ScopedStoreError("scoped_migration_epoch_stale")
            if context.policy_version != self._active_policy_version:
                raise ScopedStoreError("scoped_policy_version_stale")

    def epoch_status(self) -> dict[str, Any]:
        return {
            "bound": bool(self._active_epoch),
            "migration_epoch": self._active_epoch,
            "policy_version": self._active_policy_version,
            "revision": self._epoch_revision,
        }

    def bind_epoch(
        self,
        *,
        operation_id: str,
        expected_previous_epoch: str,
        migration_epoch: str,
        policy_version: str,
    ) -> str:
        operation = _token(operation_id)
        expected = _token(expected_previous_epoch) if expected_previous_epoch else ""
        epoch = _token(migration_epoch)
        policy = _token(policy_version, 64)
        if not operation or not epoch or not policy or epoch == expected:
            raise ScopedStoreError("scoped_epoch_binding_invalid")
        request_hash = hashlib.sha256(
            _canonical({"expected": expected, "epoch": epoch, "policy": policy}).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior = conn.execute(
                "SELECT request_hash,result_code FROM scoped_epoch_operations WHERE operation_id=?",
                (operation,),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_epoch_operation_conflict")
                return "duplicate"
            state = conn.execute(
                "SELECT migration_epoch,policy_version,revision FROM scoped_epoch_state WHERE singleton=1"
            ).fetchone()
            current = state["migration_epoch"] if state is not None else ""
            current_policy = state["policy_version"] if state is not None else ""
            current_revision = int(state["revision"]) if state is not None else 0
            if current == epoch and current_policy == policy:
                result = "current"
                revision = current_revision
            else:
                if current != expected:
                    raise ScopedRecordConflict("scoped_epoch_compare_and_swap_failed")
                revision = current_revision + 1
                conn.execute(
                    """INSERT INTO scoped_epoch_state(singleton,migration_epoch,policy_version,revision,updated_at)
                       VALUES(1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET
                       migration_epoch=excluded.migration_epoch,policy_version=excluded.policy_version,
                       revision=excluded.revision,updated_at=excluded.updated_at""",
                    (epoch, policy, revision, now),
                )
                result = "bound" if current_revision == 0 else "rotated"
            conn.execute(
                "INSERT INTO scoped_epoch_operations(operation_id,request_hash,result_code,revision,created_at) VALUES(?,?,?,?,?)",
                (operation, request_hash, result, revision, now),
            )
        self._active_epoch = epoch
        self._active_policy_version = policy
        self._epoch_revision = revision
        return result

    @staticmethod
    def _scope(context: NamespaceContext) -> str:
        # Durable ownership is stable across policy revisions and migration
        # epochs.  Assurance/status/policy still gate each operation, but must
        # not silently create a second physical namespace for the same owner.
        # This local key is never emitted to logs; cache_scope() remains the
        # redacted, revision-aware cache key.
        return _canonical({
            "kind": context.kind,
            "persona_id": context.persona_id,
            "identity_id": context.identity_id,
            "group_id": context.group_id,
        })

    def upsert(
        self,
        context: NamespaceContext,
        *,
        record_kind: str,
        record_id: str,
        revision: int,
        payload: dict[str, Any],
        event_id: str,
    ) -> str:
        self._authorize(context, record_kind, write=True)
        identifier = _token(record_id)
        event = _token(event_id)
        if not identifier or not event or revision < 1:
            raise ScopedStoreError("scoped_envelope_invalid")
        if str(record_id or "").startswith("req041-") or (
            isinstance(payload, dict) and payload.get("schema_version") == SCHEMA_VERSION
        ):
            try:
                validate_scoped_domain_payload(context, record_kind, payload)
            except ScopedDomainContractError as exc:
                raise ScopedStoreError(str(exc)) from exc
        encoded, digest = _payload(payload)
        scope = self._scope(context)
        request_hash = hashlib.sha256(
            _canonical({
                "scope": scope, "kind": record_kind, "id": identifier, "revision": revision,
                "payload_hash": digest, "policy_version": context.policy_version,
            }).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior_operation = conn.execute(
                "SELECT request_hash,result_code FROM scoped_operations WHERE event_id=? AND migration_epoch=?",
                (event, context.migration_epoch),
            ).fetchone()
            if prior_operation is not None:
                if prior_operation["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_event_conflict")
                return "duplicate"
            row = conn.execute(
                "SELECT revision,payload_hash,deleted,erased FROM scoped_records WHERE namespace_scope=? AND record_kind=? AND record_id=?",
                (scope, record_kind, identifier),
            ).fetchone()
            if row is None:
                if revision != 1:
                    raise ScopedRevisionGap(f"scoped_revision_gap:0:{revision}")
                result = "created"
            else:
                current = int(row["revision"])
                if int(row["deleted"]) == 1:
                    raise ScopedRecordConflict("scoped_record_tombstoned")
                if revision == current and row["payload_hash"] == digest:
                    result = "duplicate"
                elif revision != current + 1:
                    raise ScopedRevisionGap(f"scoped_revision_gap:{current}:{revision}")
                else:
                    result = "updated"
            if result != "duplicate":
                conn.execute(
                    """INSERT INTO scoped_records(
                        namespace_scope,record_kind,record_id,revision,payload_json,payload_hash,
                        policy_version,migration_epoch,deleted,erased,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,0,0,?)
                    ON CONFLICT(namespace_scope,record_kind,record_id) DO UPDATE SET
                        revision=excluded.revision,payload_json=excluded.payload_json,payload_hash=excluded.payload_hash,
                        policy_version=excluded.policy_version,migration_epoch=excluded.migration_epoch,
                        deleted=0,erased=0,updated_at=excluded.updated_at""",
                    (
                        scope, record_kind, identifier, revision, encoded, digest,
                        context.policy_version, context.migration_epoch, now,
                    ),
                )
            conn.execute(
                "INSERT INTO scoped_operations(event_id,migration_epoch,request_hash,result_code,created_at) VALUES(?,?,?,?,?)",
                (event, context.migration_epoch, request_hash, result, now),
            )
        return result

    def read(self, context: NamespaceContext, *, record_kind: str, record_id: str) -> dict[str, Any] | None:
        self._authorize(context, record_kind, write=False)
        identifier = _token(record_id)
        if not identifier:
            raise ScopedStoreError("scoped_record_id_invalid")
        with self._connection() as conn:
            row = conn.execute(
                """SELECT revision,payload_json,payload_hash,policy_version,migration_epoch,updated_at
                FROM scoped_records WHERE namespace_scope=? AND record_kind=? AND record_id=? AND deleted=0""",
                (self._scope(context), record_kind, identifier),
            ).fetchone()
        if row is None:
            return None
        return {
            "record_id": identifier,
            "record_kind": record_kind,
            "revision": int(row["revision"]),
            "payload": json.loads(row["payload_json"]),
            "payload_hash": row["payload_hash"],
            "policy_version": row["policy_version"],
            "migration_epoch": row["migration_epoch"],
            "updated_at": row["updated_at"],
        }

    def list_records(self, context: NamespaceContext, *, record_kind: str, limit: int = 100) -> list[dict[str, Any]]:
        self._authorize(context, record_kind, write=False)
        safe_limit = max(1, min(1000, int(limit)))
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT record_id,revision,payload_json,payload_hash,policy_version,migration_epoch,updated_at
                FROM scoped_records WHERE namespace_scope=? AND record_kind=? AND deleted=0
                AND erased=0
                ORDER BY revision,record_id LIMIT ?""",
                (self._scope(context), record_kind, safe_limit),
            ).fetchall()
        return [
            {
                "record_id": row["record_id"], "record_kind": record_kind, "revision": int(row["revision"]),
                "payload": json.loads(row["payload_json"]), "payload_hash": row["payload_hash"],
                "policy_version": row["policy_version"], "migration_epoch": row["migration_epoch"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def tombstone(
        self,
        context: NamespaceContext,
        *,
        record_kind: str,
        record_id: str,
        revision: int,
        event_id: str,
    ) -> str:
        self._authorize(context, record_kind, write=True)
        identifier = _token(record_id)
        event = _token(event_id)
        if not identifier or not event or revision < 1:
            raise ScopedStoreError("scoped_envelope_invalid")
        scope = self._scope(context)
        request_hash = hashlib.sha256(
            _canonical({"scope": scope, "kind": record_kind, "id": identifier, "revision": revision, "delete": True}).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior = conn.execute(
                "SELECT request_hash FROM scoped_operations WHERE event_id=? AND migration_epoch=?",
                (event, context.migration_epoch),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_event_conflict")
                return "duplicate"
            row = conn.execute(
                "SELECT revision,deleted FROM scoped_records WHERE namespace_scope=? AND record_kind=? AND record_id=?",
                (scope, record_kind, identifier),
            ).fetchone()
            if row is None or revision != int(row["revision"]) + 1:
                current = int(row["revision"]) if row is not None else 0
                raise ScopedRevisionGap(f"scoped_revision_gap:{current}:{revision}")
            if int(row["deleted"]) == 1:
                raise ScopedRecordConflict("scoped_record_tombstoned")
            conn.execute(
                """UPDATE scoped_records SET revision=?,payload_json=?,payload_hash=?,deleted=1,erased=1,updated_at=?
                   WHERE namespace_scope=? AND record_kind=? AND record_id=?""",
                (revision, _ERASED_PAYLOAD_JSON, _ERASED_PAYLOAD_HASH, now, scope, record_kind, identifier),
            )
            conn.execute(
                "INSERT INTO scoped_operations(event_id,migration_epoch,request_hash,result_code,created_at) VALUES(?,?,?,?,?)",
                (event, context.migration_epoch, request_hash, "tombstoned", now),
            )
        self._truncate_wal()
        return "tombstoned"

    def tombstone_namespace(
        self,
        context: NamespaceContext,
        *,
        operation_id: str,
        reason_code: str,
        record_prefix: str = "req041-",
    ) -> dict[str, Any]:
        purpose = "rule_write" if context.kind == "persona_global" else "memory_write"
        decision = AssurancePolicy.authorize(context, purpose)
        if not decision.allowed:
            raise ScopedStoreError(decision.code)
        if self._active_epoch and (
            context.migration_epoch != self._active_epoch
            or context.policy_version != self._active_policy_version
        ):
            raise ScopedStoreError("scoped_migration_epoch_stale")
        operation = _token(operation_id)
        reason = _token(reason_code, 80)
        prefix = _token(record_prefix, 40)
        if not operation or not reason or not prefix:
            raise ScopedStoreError("scoped_namespace_tombstone_invalid")
        scope = self._scope(context)
        request_hash = hashlib.sha256(
            _canonical({"scope": scope, "reason": reason, "prefix": prefix}).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior = conn.execute(
                "SELECT request_hash,result_json FROM scoped_namespace_operations WHERE operation_id=? AND migration_epoch=?",
                (operation, context.migration_epoch),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_namespace_operation_conflict")
                return json.loads(prior["result_json"])
            rows = conn.execute(
                """SELECT record_kind,record_id,revision FROM scoped_records
                   WHERE namespace_scope=? AND deleted=0 AND record_id LIKE ? ORDER BY record_kind,record_id""",
                (scope, f"{prefix}%"),
            ).fetchall()
            for row in rows:
                conn.execute(
                    """UPDATE scoped_records SET revision=?,payload_json=?,payload_hash=?,deleted=1,erased=1,updated_at=?
                       WHERE namespace_scope=? AND record_kind=? AND record_id=? AND deleted=0""",
                    (
                        int(row["revision"]) + 1, _ERASED_PAYLOAD_JSON, _ERASED_PAYLOAD_HASH,
                        now, scope, row["record_kind"], row["record_id"],
                    ),
                )
            result = {
                "code": "namespace_tombstoned" if rows else "namespace_already_empty",
                "count": len(rows),
                "reason_code": reason,
            }
            conn.execute(
                """INSERT INTO scoped_namespace_operations(
                       operation_id,migration_epoch,namespace_scope,request_hash,result_json,created_at
                   ) VALUES(?,?,?,?,?,?)""",
                (operation, context.migration_epoch, scope, request_hash, _canonical(result), now),
            )
        self._truncate_wal()
        return result

    def tombstone_identity_scopes(
        self,
        context: NamespaceContext,
        *,
        operation_id: str,
        reason_code: str,
        record_prefix: str = "req041-",
    ) -> dict[str, Any]:
        """Permanently tombstone one person's private/member projections atomically.

        The caller must authorize with the person's formal private context.  We
        intentionally discover every historical group-member scope inside the
        same transaction so stale groups cannot be orphaned by a caller's
        incomplete context list.  Group-shared and persona-global ownership is
        never part of an individual archive.
        """
        decision = AssurancePolicy.authorize(context, "memory_write")
        if not decision.allowed:
            raise ScopedStoreError(decision.code)
        if context.kind != "private" or context.group_id or not context.identity_id:
            raise ScopedStoreError("scoped_identity_archive_context_invalid")
        if self._active_epoch:
            if context.migration_epoch != self._active_epoch:
                raise ScopedStoreError("scoped_migration_epoch_stale")
            if context.policy_version != self._active_policy_version:
                raise ScopedStoreError("scoped_policy_version_stale")
        operation = _token(operation_id)
        reason = _token(reason_code, 80)
        prefix = _token(record_prefix, 40)
        if not operation or not reason or not prefix:
            raise ScopedStoreError("scoped_identity_archive_invalid")
        target = _canonical({
            "kind": "identity_scopes",
            "persona_id": context.persona_id,
            "identity_id": context.identity_id,
        })
        request_hash = hashlib.sha256(
            _canonical({"target": target, "reason": reason, "prefix": prefix}).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior = conn.execute(
                "SELECT request_hash,result_json FROM scoped_namespace_operations WHERE operation_id=? AND migration_epoch=?",
                (operation, context.migration_epoch),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_namespace_operation_conflict")
                return json.loads(prior["result_json"])
            # 同一类 bug：真实 record_id 是 uuid，按前缀匹配会假成功；归属字段在
            # namespace_scope JSON 里，先 instr() 粗筛再按 kind/persona/identity 精判。
            persona_needle = '"persona_id":' + _canonical(context.persona_id)
            identity_needle = '"identity_id":' + _canonical(context.identity_id)
            candidates = conn.execute(
                """SELECT namespace_scope,record_kind,record_id,revision FROM scoped_records
                   WHERE deleted=0 AND instr(namespace_scope, ?) > 0 AND instr(namespace_scope, ?) > 0
                   ORDER BY namespace_scope,record_kind,record_id""",
                (persona_needle, identity_needle),
            ).fetchall()
            rows: list[sqlite3.Row] = []
            scopes: set[str] = set()
            for row in candidates:
                try:
                    owner = json.loads(row["namespace_scope"])
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(owner, dict):
                    continue
                if (
                    owner.get("kind") in {"private", "group_member"}
                    and owner.get("persona_id") == context.persona_id
                    and owner.get("identity_id") == context.identity_id
                ):
                    rows.append(row)
                    scopes.add(str(row["namespace_scope"]))
            for row in rows:
                conn.execute(
                    """UPDATE scoped_records SET revision=?,payload_json=?,payload_hash=?,deleted=1,erased=1,updated_at=?
                       WHERE namespace_scope=? AND record_kind=? AND record_id=? AND deleted=0""",
                    (
                        int(row["revision"]) + 1, _ERASED_PAYLOAD_JSON, _ERASED_PAYLOAD_HASH,
                        now, row["namespace_scope"],
                        row["record_kind"], row["record_id"],
                    ),
                )
            result = {
                "code": "identity_scopes_tombstoned" if rows else "identity_scopes_already_empty",
                "count": len(rows),
                "deleted": len(rows),
                "namespace_count": len(scopes),
                "reason_code": reason,
            }
            conn.execute(
                """INSERT INTO scoped_namespace_operations(
                       operation_id,migration_epoch,namespace_scope,request_hash,result_json,created_at
                   ) VALUES(?,?,?,?,?,?)""",
                (operation, context.migration_epoch, target, request_hash, _canonical(result), now),
            )
        self._truncate_wal()
        return result

    def erase_group_scopes(
        self,
        context: NamespaceContext,
        *,
        operation_id: str,
        reason_code: str = "group_reset",
        record_prefix: str = "req041-",
    ) -> dict[str, Any]:
        """Atomically empty one group's shared/member projections without banning reuse."""
        decision = AssurancePolicy.authorize(context, "memory_write")
        if not decision.allowed:
            raise ScopedStoreError(decision.code)
        if context.kind != "group_shared" or context.identity_id or not context.group_id:
            raise ScopedStoreError("scoped_group_erase_context_invalid")
        if self._active_epoch:
            if context.migration_epoch != self._active_epoch:
                raise ScopedStoreError("scoped_migration_epoch_stale")
            if context.policy_version != self._active_policy_version:
                raise ScopedStoreError("scoped_policy_version_stale")
        operation = _token(operation_id)
        reason = _token(reason_code, 80)
        prefix = _token(record_prefix, 40)
        if not operation or not reason or not prefix:
            raise ScopedStoreError("scoped_group_erase_invalid")
        target = _canonical({
            "kind": "group_scopes", "persona_id": context.persona_id, "group_id": context.group_id,
        })
        request_hash = hashlib.sha256(
            _canonical({"target": target, "reason": reason, "prefix": prefix}).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior = conn.execute(
                "SELECT request_hash,result_json FROM scoped_namespace_operations WHERE operation_id=? AND migration_epoch=?",
                (operation, context.migration_epoch),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_namespace_operation_conflict")
                return json.loads(prior["result_json"])
            # 真实 record_id 是 uuid，旧实现用 record_id LIKE 'req041-%' 只能命中
            # 测试数据，线上一条都擦不到（返回成功但库里什么都没擦）。归属信息
            # 在 namespace_scope 的 JSON 里，按 persona_id/group_id 精确匹配；
            # instr() 只做便宜的前置过滤，真正的判定仍在下面按 JSON 字段做。
            # record_prefix 仍保留在 request_hash 里，只为旧 operation 幂等兼容。
            persona_needle = '"persona_id":' + _canonical(context.persona_id)
            group_needle = '"group_id":' + _canonical(context.group_id)
            candidates = conn.execute(
                """SELECT namespace_scope,record_kind,record_id,revision,payload_json,payload_hash,erased
                   FROM scoped_records
                   WHERE deleted=0 AND instr(namespace_scope, ?) > 0 AND instr(namespace_scope, ?) > 0
                   ORDER BY namespace_scope,record_kind,record_id""",
                (persona_needle, group_needle),
            ).fetchall()
            rows: list[tuple[sqlite3.Row, str, str]] = []
            scopes: set[str] = set()
            for row in candidates:
                if int(row["erased"]):
                    # 已经擦空的行不重复 bump revision；用新 operation_id 再擦是 no-op。
                    continue
                try:
                    owner = json.loads(row["namespace_scope"])
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise ScopedStoreError("scoped_group_erase_record_invalid") from exc
                if not isinstance(owner, dict) or not isinstance(payload, dict):
                    raise ScopedStoreError("scoped_group_erase_record_invalid")
                if not (
                    owner.get("kind") in {"group_shared", "group_member"}
                    and owner.get("persona_id") == context.persona_id
                    and owner.get("group_id") == context.group_id
                ):
                    continue
                try:
                    cleared = build_scoped_domain_payload(
                        domain=str(payload.get("domain") or ""),
                        source_kind=str(payload.get("source_kind") or owner.get("kind") or ""),
                        content={}, source_revision=int(payload.get("source_revision") or 0) + 1,
                        approval_state=str(payload.get("approval_state") or "not_applicable"),
                        approved_by=str(payload.get("approved_by") or ""),
                    )
                    validate_scoped_domain_payload(
                        NamespaceContext(
                            kind=str(owner.get("kind") or ""), persona_id=str(owner.get("persona_id") or ""),
                            identity_id=str(owner.get("identity_id") or ""), group_id=str(owner.get("group_id") or ""),
                            assurance=context.assurance, profile_status=context.profile_status,
                            policy_version=context.policy_version, migration_epoch=context.migration_epoch,
                        ),
                        str(row["record_kind"]), cleared,
                    )
                    encoded, digest = _payload(cleared)
                except (TypeError, ValueError, ScopedDomainContractError, ScopedStoreError) as exc:
                    raise ScopedStoreError("scoped_group_erase_record_invalid") from exc
                rows.append((row, encoded, digest))
                scopes.add(str(row["namespace_scope"]))
            for row, encoded, digest in rows:
                conn.execute(
                    """UPDATE scoped_records SET revision=?,payload_json=?,payload_hash=?,erased=1,updated_at=?
                       WHERE namespace_scope=? AND record_kind=? AND record_id=? AND deleted=0""",
                    (
                        int(row["revision"]) + 1, encoded, digest, now, row["namespace_scope"],
                        row["record_kind"], row["record_id"],
                    ),
                )
            result = {
                "code": "group_scopes_erased" if rows else "group_scopes_already_empty",
                "count": len(rows), "deleted": len(rows),
                "namespace_count": len(scopes), "reason_code": reason,
            }
            conn.execute(
                """INSERT INTO scoped_namespace_operations(
                       operation_id,migration_epoch,namespace_scope,request_hash,result_json,created_at
                   ) VALUES(?,?,?,?,?,?)""",
                (operation, context.migration_epoch, target, request_hash, _canonical(result), now),
            )
        self._truncate_wal()
        return result

    def erase_persona_scopes(
        self,
        context: NamespaceContext,
        *,
        operation_id: str,
        reason_code: str = "persona_reset",
        record_prefix: str = "req041-",
    ) -> dict[str, Any]:
        """Atomically empty every managed projection owned by one persona."""
        decision = AssurancePolicy.authorize(context, "rule_write")
        if not decision.allowed:
            raise ScopedStoreError(decision.code)
        if context.kind != "persona_global" or context.identity_id or context.group_id:
            raise ScopedStoreError("scoped_persona_erase_context_invalid")
        if self._active_epoch:
            if context.migration_epoch != self._active_epoch:
                raise ScopedStoreError("scoped_migration_epoch_stale")
            if context.policy_version != self._active_policy_version:
                raise ScopedStoreError("scoped_policy_version_stale")
        operation = _token(operation_id)
        reason = _token(reason_code, 80)
        prefix = _token(record_prefix, 40)
        if not operation or not reason or not prefix:
            raise ScopedStoreError("scoped_persona_erase_invalid")
        target = _canonical({"kind": "persona_scopes", "persona_id": context.persona_id})
        request_hash = hashlib.sha256(
            _canonical({"target": target, "reason": reason, "prefix": prefix}).encode("utf-8")
        ).hexdigest()
        now = float(self._clock())
        with self._transaction() as conn:
            prior = conn.execute(
                "SELECT request_hash,result_json FROM scoped_namespace_operations WHERE operation_id=? AND migration_epoch=?",
                (operation, context.migration_epoch),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise ScopedRecordConflict("scoped_namespace_operation_conflict")
                return json.loads(prior["result_json"])
            # 同 erase_group_scopes：真实 record_id 是 uuid，按 owner 的
            # namespace_scope 里 persona_id 精确匹配，前缀只用于旧 operation 哈希。
            persona_needle = '"persona_id":' + _canonical(context.persona_id)
            candidates = conn.execute(
                """SELECT namespace_scope,record_kind,record_id,revision,payload_json,payload_hash,erased
                   FROM scoped_records
                   WHERE deleted=0 AND instr(namespace_scope, ?) > 0
                   ORDER BY namespace_scope,record_kind,record_id""",
                (persona_needle,),
            ).fetchall()
            rows: list[tuple[sqlite3.Row, str, str]] = []
            scopes: set[str] = set()
            kinds: set[str] = set()
            for row in candidates:
                if int(row["erased"]):
                    continue
                try:
                    owner = json.loads(row["namespace_scope"])
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise ScopedStoreError("scoped_persona_erase_record_invalid") from exc
                if not isinstance(owner, dict) or not isinstance(payload, dict):
                    raise ScopedStoreError("scoped_persona_erase_record_invalid")
                if owner.get("persona_id") != context.persona_id:
                    continue
                try:
                    cleared = build_scoped_domain_payload(
                        domain=str(payload.get("domain") or ""),
                        source_kind=str(payload.get("source_kind") or owner.get("kind") or ""),
                        content={}, source_revision=int(payload.get("source_revision") or 0) + 1,
                        approval_state=str(payload.get("approval_state") or "not_applicable"),
                        approved_by=str(payload.get("approved_by") or ""),
                    )
                    validate_scoped_domain_payload(
                        NamespaceContext(
                            kind=str(owner.get("kind") or ""), persona_id=str(owner.get("persona_id") or ""),
                            identity_id=str(owner.get("identity_id") or ""), group_id=str(owner.get("group_id") or ""),
                            assurance=context.assurance, profile_status=context.profile_status,
                            policy_version=context.policy_version, migration_epoch=context.migration_epoch,
                        ),
                        str(row["record_kind"]), cleared,
                    )
                    encoded, digest = _payload(cleared)
                except (TypeError, ValueError, ScopedDomainContractError, ScopedStoreError) as exc:
                    raise ScopedStoreError("scoped_persona_erase_record_invalid") from exc
                rows.append((row, encoded, digest))
                scopes.add(str(row["namespace_scope"]))
                kinds.add(str(owner.get("kind") or ""))
            for row, encoded, digest in rows:
                conn.execute(
                    """UPDATE scoped_records SET revision=?,payload_json=?,payload_hash=?,erased=1,updated_at=?
                       WHERE namespace_scope=? AND record_kind=? AND record_id=? AND deleted=0""",
                    (
                        int(row["revision"]) + 1, encoded, digest, now, row["namespace_scope"],
                        row["record_kind"], row["record_id"],
                    ),
                )
            result = {
                "code": "persona_scopes_erased" if rows else "persona_scopes_already_empty",
                "count": len(rows), "deleted": len(rows), "namespace_count": len(scopes),
                "namespace_kinds": sorted(kinds), "reason_code": reason,
            }
            conn.execute(
                """INSERT INTO scoped_namespace_operations(
                       operation_id,migration_epoch,namespace_scope,request_hash,result_json,created_at
                   ) VALUES(?,?,?,?,?,?)""",
                (operation, context.migration_epoch, target, request_hash, _canonical(result), now),
            )
        self._truncate_wal()
        return result

    def _available_disk_bytes(self) -> int | None:
        try:
            target_dir = self.path.parent if self.path.parent.exists() else Path(".")
            return int(shutil.disk_usage(target_dir).free)
        except OSError:
            return None

    def _full_vacuum_disk_preflight(self, db_bytes: int) -> dict[str, Any]:
        """Pre-flight disk check for scoped DB full VACUUM: require >= 2.2x DB + 64 MiB free (fail-closed)."""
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
                    f"无法读取副库磁盘剩余空间，出于安全保护已阻断副库深度整理压缩（全量 VACUUM，"
                    f"需确认至少预留 2.2 倍副库空间 + 64 MiB，约 {req_mb:.1f} MiB）。"
                    f"建议改用「一键常规无损瘦身」。"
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
                f"副库所在磁盘剩余空间不足，已安全阻断副库全量 VACUUM。"
                f"当前副库约 {db_mb:.1f} MiB，需至少预留 2.2 倍副库空间 + 64 MiB（约 {req_mb:.1f} MiB），"
                f"当前磁盘仅剩约 {free_mb:.1f} MiB。建议改用「一键常规无损瘦身」。"
            )
        return {
            "ok": ok,
            "reason": reason,
            "db_bytes": size_bytes,
            "required_free_bytes": required_free_bytes,
            "available_free_bytes": available_free_bytes,
            "message": message,
        }

    def _drain_incremental_vacuum_locked(
        self,
        conn: sqlite3.Connection,
        *,
        step_pages: int = 4096,
        max_pages: int = 32768,
    ) -> int:
        """Drain freelist pages in bounded incremental_vacuum batches until empty or capped."""
        step = max(1, int(step_pages or 4096))
        budget = max(step, int(max_pages or step))
        reclaimed_pages = 0
        while reclaimed_pages < budget:
            try:
                before_free = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            except sqlite3.OperationalError:
                break
            if before_free <= 0:
                break
            take = min(step, budget - reclaimed_pages, before_free)
            try:
                conn.execute(f"PRAGMA incremental_vacuum({take})").fetchall()
            except sqlite3.OperationalError:
                break
            try:
                after_free = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            except sqlite3.OperationalError:
                break
            freed_now = max(0, before_free - after_free)
            if freed_now <= 0:
                break
            reclaimed_pages += freed_now
        return reclaimed_pages

    def compact_storage(
        self,
        *,
        vacuum_pages: int = 4096,
        max_incremental_pages: int = 32768,
        run_full_vacuum: bool = False,
        auto_compact_severe_waste: bool = True,
        severe_waste_ratio: float = 0.5,
        severe_waste_min_bytes: int = 4 * 1024 * 1024,
        force_vacuum: bool = False,
    ) -> dict[str, Any]:
        """Reclaim freelist & untruncated file-tail bloat on ``req041_scoped.db`` safely."""
        before_db = self.path.stat().st_size if self.path.exists() else 0
        wal_path = Path(f"{self.path}-wal")
        shm_path = Path(f"{self.path}-shm")
        before_wal = wal_path.stat().st_size if wal_path.exists() else 0
        before_shm = shm_path.stat().st_size if shm_path.exists() else 0
        before_total = before_db + before_wal + before_shm

        vacuumed = False
        vacuum_mode = "none"
        disk_preflight: dict[str, Any] | None = None
        freelist_before = 0
        freelist_after = 0
        incremental_pages_reclaimed = 0

        with self._lock:
            with self._connection() as conn:
                try:
                    auto_vacuum = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
                    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
                    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
                    freelist_before = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                    prev_mmap = int(conn.execute("PRAGMA mmap_size").fetchone()[0] or 0)
                except sqlite3.OperationalError:
                    auto_vacuum = 0
                    page_size = 4096
                    page_count = 0
                    freelist_before = 0
                    prev_mmap = 0

                db_bytes_now = self.path.stat().st_size if self.path.exists() else 0
                logical_bytes = page_count * page_size
                untruncated_tail = max(0, db_bytes_now - logical_bytes)
                should_full_vacuum = bool(
                    run_full_vacuum
                    and (force_vacuum or auto_vacuum != 2 or freelist_before > 0 or untruncated_tail > 0)
                )

                # Temporarily drop mmap on this connection during vacuum/truncation so Windows
                # releases mapped sections and truncates the file tail cleanly.
                if prev_mmap > 0 and (should_full_vacuum or freelist_before > 0 or untruncated_tail > 0):
                    try:
                        conn.execute("PRAGMA mmap_size=0")
                    except sqlite3.OperationalError:
                        pass

                try:
                    if not should_full_vacuum and auto_vacuum == 2 and vacuum_pages > 0:
                        incremental_pages_reclaimed = self._drain_incremental_vacuum_locked(
                            conn,
                            step_pages=vacuum_pages,
                            max_pages=max(vacuum_pages, int(max_incremental_pages or vacuum_pages)),
                        )
                        if incremental_pages_reclaimed > 0 or freelist_before == 0:
                            vacuumed = incremental_pages_reclaimed > 0 or vacuumed
                            vacuum_mode = "incremental_vacuum"

                    # A legacy database may lack incremental vacuum. Measure
                    # residual waste after any incremental work and checkpoint.
                    if not should_full_vacuum and auto_compact_severe_waste and page_count > 0:
                        try:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                            remaining_pages = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
                            remaining_free = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                        except sqlite3.OperationalError:
                            remaining_pages = page_count
                            remaining_free = freelist_before
                        db_bytes_now = self.path.stat().st_size if self.path.exists() else 0
                        tail_bytes = max(0, db_bytes_now - remaining_pages * page_size)
                        waste_bytes = remaining_free * page_size + tail_bytes
                        if (
                            db_bytes_now > 0
                            and db_bytes_now >= max(0, int(severe_waste_min_bytes))
                            and waste_bytes / db_bytes_now >= float(severe_waste_ratio)
                        ):
                            should_full_vacuum = True

                    if should_full_vacuum:
                        db_bytes_vac = self.path.stat().st_size if self.path.exists() else 0
                        disk_preflight = self._full_vacuum_disk_preflight(db_bytes_vac)
                        if not disk_preflight["ok"]:
                            reason = str(disk_preflight.get("reason") or "insufficient_disk_space")
                            vacuum_mode = f"full_vacuum_blocked_{reason}"
                            if auto_vacuum == 2 and vacuum_pages > 0 and incremental_pages_reclaimed == 0:
                                incremental_pages_reclaimed = self._drain_incremental_vacuum_locked(
                                    conn,
                                    step_pages=vacuum_pages,
                                    max_pages=max(vacuum_pages, int(max_incremental_pages or vacuum_pages)),
                                )
                                if incremental_pages_reclaimed > 0:
                                    vacuumed = True
                        else:
                            try:
                                if auto_vacuum != 2:
                                    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                                conn.execute("VACUUM")
                                vacuumed = True
                                vacuum_mode = (
                                    "full_vacuum_incremental_enabled"
                                    if run_full_vacuum
                                    else "auto_full_vacuum_severe_waste"
                                )
                            except sqlite3.OperationalError:
                                vacuum_mode = "full_vacuum_skipped"
                finally:
                    if prev_mmap > 0:
                        try:
                            conn.execute(f"PRAGMA mmap_size={prev_mmap}")
                        except sqlite3.OperationalError:
                            pass

                _run_bounded_pragma_optimize(conn)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.OperationalError:
                    pass
                try:
                    freelist_after = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                except sqlite3.OperationalError:
                    freelist_after = 0

        after_db = self.path.stat().st_size if self.path.exists() else 0
        after_wal = wal_path.stat().st_size if wal_path.exists() else 0
        after_shm = shm_path.stat().st_size if shm_path.exists() else 0
        after_total = after_db + after_wal + after_shm

        result: dict[str, Any] = {
            "vacuumed": vacuumed,
            "vacuum_mode": vacuum_mode,
            "incremental_pages_reclaimed": incremental_pages_reclaimed,
            "freelist_pages_before": freelist_before,
            "freelist_pages_after": freelist_after,
            "before_bytes": before_total,
            "after_bytes": after_total,
            "bytes_reclaimed": max(0, before_total - after_total),
        }
        if disk_preflight is not None:
            result["disk_preflight"] = disk_preflight
            if not disk_preflight["ok"]:
                result["vacuum_skipped_reason"] = str(disk_preflight.get("reason") or "insufficient_disk_space")
                result["vacuum_skipped_message"] = str(disk_preflight.get("message") or "")
        return result

    def prune_expired_operations(
        self,
        *,
        older_than_seconds: float = 14 * 86400.0,
        limit: int = 20000,
        vacuum_pages: int = 4096,
        run_full_vacuum: bool = False,
        auto_compact_severe_waste: bool = True,
    ) -> dict[str, Any]:
        """Prune aged idempotency rows from ``scoped_operations`` and reclaim free pages."""
        retention = max(60.0, float(older_than_seconds or (14 * 86400.0)))
        cutoff = float(self._clock()) - retention
        max_delete = max(0, int(limit or 0))
        batch_size = 2000
        deleted_total = 0
        while max_delete == 0 or deleted_total < max_delete:
            take = batch_size if max_delete == 0 else min(batch_size, max_delete - deleted_total)
            with self._transaction() as conn:
                cur = conn.execute(
                    """DELETE FROM scoped_operations
                       WHERE rowid IN (
                           SELECT rowid FROM scoped_operations
                           WHERE created_at < ?
                           ORDER BY created_at ASC
                           LIMIT ?
                       )""",
                    (cutoff, take),
                )
                removed = max(0, int(cur.rowcount or 0))
            deleted_total += removed
            if removed < take:
                break
        compacted = self.compact_storage(
            vacuum_pages=vacuum_pages,
            run_full_vacuum=run_full_vacuum,
            auto_compact_severe_waste=auto_compact_severe_waste,
            force_vacuum=bool(deleted_total > 0),
        )
        return {
            "deleted_operations": deleted_total,
            "cutoff_ts": cutoff,
            **compacted,
        }

    def health_snapshot(self) -> dict[str, Any]:
        """Read-only storage metrics for ``req041_scoped.db``."""
        db_bytes = self.path.stat().st_size if self.path.exists() else 0
        wal_path = Path(f"{self.path}-wal")
        shm_path = Path(f"{self.path}-shm")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        shm_bytes = shm_path.stat().st_size if shm_path.exists() else 0
        disk_preflight = self._full_vacuum_disk_preflight(db_bytes)
        with self._connection() as conn:
            records = int(conn.execute("SELECT COUNT(*) FROM scoped_records").fetchone()[0] or 0)
            operations = int(conn.execute("SELECT COUNT(*) FROM scoped_operations").fetchone()[0] or 0)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            auto_vacuum = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "")
        logical_bytes = page_count * page_size
        freelist_bytes = freelist_count * page_size
        used_bytes = max(0, (page_count - freelist_count) * page_size)
        untruncated_tail_bytes = max(0, db_bytes - logical_bytes)
        wasted_bytes = freelist_bytes + untruncated_tail_bytes
        waste_ratio = round(wasted_bytes / db_bytes, 4) if db_bytes > 0 else 0.0
        needs_compaction = bool(db_bytes >= 2 * 1024 * 1024 and waste_ratio >= 0.4)
        return {
            "path": str(self.path),
            "db_bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "shm_bytes": shm_bytes,
            "total_bytes": db_bytes + wal_bytes + shm_bytes,
            "scoped_records": records,
            "disk_preflight": disk_preflight,
            "scoped_operations": operations,
            "page_size": page_size,
            "page_count": page_count,
            "logical_bytes": logical_bytes,
            "used_bytes": used_bytes,
            "freelist_count": freelist_count,
            "freelist_bytes": freelist_bytes,
            "untruncated_tail_bytes": untruncated_tail_bytes,
            "wasted_bytes": wasted_bytes,
            "waste_ratio": waste_ratio,
            "needs_compaction": needs_compaction,
            "auto_vacuum": auto_vacuum,
            "journal_mode": journal_mode,
            "synchronous": self._synchronous,
        }


__all__ = [
    "MAX_RECORD_BYTES", "RECORD_KINDS", "ScopedRecordConflict", "ScopedRevisionGap", "ScopedStore",
    "ScopedStoreError",
]

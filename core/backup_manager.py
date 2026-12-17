"""Consistent SQLite snapshot backup manager with integrity verification and rolling retention.

All backups live strictly inside ``<data_dir>/backups/`` with a manifest file
tracking trigger type, plugin/schema versions, byte size, SHA-256 checksum,
and ``PRAGMA integrity_check`` status.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat as stat_mod
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable


TRIGGER_TYPES = frozenset({"version_upgrade", "pre_migration", "daily_auto", "manual"})
MIN_TOTAL_MB = 64
MAX_TOTAL_MB = 51200
DEFAULT_MAX_TOTAL_MB = 512
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 365
DEFAULT_RETENTION_DAYS = 7
DEFAULT_BACKUP_PAGES_PER_STEP = 2048
DEFAULT_BACKUP_SLEEP_SECONDS = 0.01
DEFAULT_MIN_KEEP_COPIES = 3
DEFAULT_QUOTA_HEADROOM_FACTOR = 1.15
WEEKLY_FULL_INTEGRITY_INTERVAL_DAYS = 7
MANIFEST_FILENAME = "manifest.json"
MANIFEST_VERSION = 1


def compute_effective_max_total_mb(
    configured_max_total_mb: int,
    *,
    db_size_bytes: int = 0,
    min_keep_copies: int = DEFAULT_MIN_KEEP_COPIES,
    headroom_factor: float = DEFAULT_QUOTA_HEADROOM_FACTOR,
) -> int:
    """Return effective rolling backup quota (MiB) with a dynamic large-DB floor.

    Ensures a single large database (e.g. > 512 MiB) never causes auto-pruning
    to wipe all historical snapshots down to a single copy:
    ``effective = max(configured_mb, ceil(db_mb * min_keep * 1.15))``.
    """
    safe_cfg_mb = min(MAX_TOTAL_MB, max(0, int(configured_max_total_mb)))
    if safe_cfg_mb == 0:
        return 0
    safe_db_bytes = max(0, int(db_size_bytes or 0))
    safe_keep = max(0, int(min_keep_copies or 0))
    if safe_db_bytes <= 0 or safe_keep <= 0:
        return safe_cfg_mb
    db_mb = safe_db_bytes / (1024 * 1024)
    floor_mb = int(math.ceil(db_mb * safe_keep * max(1.0, float(headroom_factor))))
    return min(MAX_TOTAL_MB, max(safe_cfg_mb, floor_mb))


def compute_effective_max_total_bytes(
    configured_max_total_mb: int,
    *,
    db_size_bytes: int = 0,
    min_keep_copies: int = DEFAULT_MIN_KEEP_COPIES,
    headroom_factor: float = DEFAULT_QUOTA_HEADROOM_FACTOR,
) -> int:
    """Return effective rolling backup quota in bytes with a dynamic large-DB floor."""
    safe_cfg_mb = min(MAX_TOTAL_MB, max(0, int(configured_max_total_mb)))
    if safe_cfg_mb == 0:
        return 0
    safe_cfg_bytes = safe_cfg_mb * 1024 * 1024
    safe_db_bytes = max(0, int(db_size_bytes or 0))
    safe_keep = max(0, int(min_keep_copies or 0))
    if safe_db_bytes <= 0 or safe_keep <= 0:
        return safe_cfg_bytes
    floor_bytes = int(math.ceil(safe_db_bytes * safe_keep * max(1.0, float(headroom_factor))))
    return min(MAX_TOTAL_MB * 1024 * 1024, max(safe_cfg_bytes, floor_bytes))


def clamp_backup_max_total_mb(value: Any, *, default: int = DEFAULT_MAX_TOTAL_MB) -> int:
    """Clamp user-configured rolling backup quota (MB) to ``[64, 51200]`` (up to 50 GB)."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(MIN_TOTAL_MB, min(MAX_TOTAL_MB, parsed))


def clamp_backup_retention_days(value: Any, *, default: int = DEFAULT_RETENTION_DAYS) -> int:
    """Clamp user-configured rolling backup retention window (days) to ``[1, 365]``."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, parsed))

_SAFE_BACKUP_ID_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}\.(?:version_upgrade|pre_migration|daily_auto|manual)\.\d{8}T\d{6}(?:\d{6})?Z\.[0-9a-fA-F]{4,16}\.db$"
)
_FILENAME_TRIGGER_RE = re.compile(r"\.(version_upgrade|pre_migration|daily_auto|manual)\.")
_HASH_CHUNK_BYTES = 64 * 1024

_FORBIDDEN_WINDOWS_ROOT_DIRS = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "system volume information",
        "$recycle.bin",
        "recovery",
        "boot",
    }
)
_FORBIDDEN_POSIX_ROOT_DIRS = frozenset(
    {
        "bin",
        "sbin",
        "usr",
        "etc",
        "var",
        "sys",
        "proc",
        "dev",
        "boot",
        "lib",
        "lib64",
    }
)


_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)
_WINDOWS_LEGACY_MAX_PATH = 259
_BACKUP_FILENAME_HEADROOM_CHARS = 80
_WINDOWS_TRANSIENT_LOCK_WINERRORS = frozenset({5, 32, 33})


def _windows_long_paths_enabled() -> bool:
    if os.name != "nt":
        return True
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\FileSystem",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
            return bool(int(val) == 1)
    except Exception:
        return False


def _replace_file_with_retry(
    src: Path | str,
    dst: Path | str,
    *,
    max_attempts: int = 6,
    base_delay: float = 0.03,
) -> None:
    """Atomic ``os.replace`` with bounded backoff for Windows Defender / indexer transient locks."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            is_transient = isinstance(exc, PermissionError) or (
                os.name == "nt" and winerr in _WINDOWS_TRANSIENT_LOCK_WINERRORS
            )
            if not is_transient or attempt + 1 >= attempts:
                raise
            time.sleep(min(0.25, base_delay * (2**attempt)))


def _is_reparse_or_symlink(path: Path) -> bool:
    """Detect symlinks and Windows NTFS directory junctions without misflagging 8.3 short paths."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        pass
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            st = os.lstat(str(path))
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                return True
        except OSError:
            pass
    return False


def _is_forbidden_system_dir(resolved: Path) -> bool:
    if resolved == resolved.parent:
        return True
    parts = resolved.parts
    if resolved.drive:
        return len(parts) >= 2 and parts[1].casefold() in _FORBIDDEN_WINDOWS_ROOT_DIRS
    if len(parts) >= 2 and parts[1].lower() in _FORBIDDEN_POSIX_ROOT_DIRS:
        return True
    return False


def validate_custom_backup_dir(
    raw_path: Any,
    *,
    db_path: Path | None = None,
    check_writable: bool = False,
) -> Path | None:
    """Validate an optional custom backup directory path.

    Returns ``None`` when ``raw_path`` is empty (meaning use the default
    ``<data_dir>/backups/`` directory). Raises ``ValueError`` with a clear
    Chinese user-facing explanation if unsafe or unwritable.
    """
    if raw_path is None:
        return None
    if not isinstance(raw_path, str):
        raise ValueError("自动备份保存目录必须是字符串路径")
    if "\x00" in raw_path or "\n" in raw_path or "\r" in raw_path:
        raise ValueError("自动备份保存目录包含非法控制字符")
    cleaned = raw_path.strip()
    if not cleaned:
        return None
    if len(cleaned) > 400:
        raise ValueError("自动备份保存目录路径过长（最多 400 字符）")
    if cleaned.startswith(("\\\\", "//")):
        raise ValueError("不支持网络共享或设备命名空间路径，请填写本地磁盘绝对目录")

    raw_parts = [part for part in re.split(r"[\\/]+", cleaned) if part]
    if ".." in raw_parts:
        raise ValueError("自动备份保存目录不允许包含上级目录跳转（..）")
    for part in raw_parts:
        if len(part) == 2 and part[1] == ":":
            continue
        base_part = part.rstrip(" .").split(".", 1)[0].casefold()
        if base_part in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise ValueError("自动备份保存目录包含系统保留设备名（如 CON/NUL/PRN），请填写普通文件夹路径")

    # Reject POSIX system roots even when passed on Windows or cross-platform tests.
    if cleaned.startswith("/") and not (len(cleaned) >= 3 and cleaned[1] == ":"):
        posix_parts = PurePosixPath(cleaned).parts
        if len(posix_parts) <= 1:
            raise ValueError("不允许直接将文件系统根目录设为备份目录，请指定独立子目录")
        if posix_parts[1].lower() in _FORBIDDEN_POSIX_ROOT_DIRS:
            raise ValueError("不允许将系统关键目录设为备份目录，请选择独立数据目录")

    candidate = Path(cleaned)
    if not candidate.is_absolute():
        raise ValueError("自动备份保存目录必须填写绝对路径（例如 D:\\AstrBotBackups\\memory_companion）")
    if os.name == "nt" and not candidate.drive:
        raise ValueError("自动备份保存目录必须包含盘符的绝对路径（例如 D:\\AstrBotBackups\\memory_companion）")

    for ancestor in (candidate, *candidate.parents):
        if ancestor == ancestor.parent:
            break
        try:
            if _is_reparse_or_symlink(ancestor):
                if os.name == "nt" or str(ancestor) not in {"/tmp", "/var"}:
                    raise ValueError("自动备份保存目录不能指向或经过符号链接或目录联接")
        except OSError as exc:
            raise ValueError("无法校验该目录路径，请检查路径是否存在或权限是否正确") from exc

    try:
        if candidate.exists() and not candidate.is_dir():
            raise ValueError("指定路径已存在且不是目录，请填写文件夹路径")
    except OSError as exc:
        raise ValueError("无法访问指定备份目录，请检查磁盘与权限") from exc

    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise ValueError("无法解析该备份目录路径") from exc

    if resolved == resolved.parent:
        raise ValueError("不允许直接将磁盘或文件系统根目录设为备份目录，请指定独立子目录")
    if _is_forbidden_system_dir(resolved):
        raise ValueError("不允许将系统关键目录设为备份目录，请选择独立数据目录")

    if db_path is not None:
        live_db_path = Path(db_path).resolve(strict=False)
        if resolved == live_db_path or resolved == live_db_path.parent:
            raise ValueError("不能直接将记忆主库所在目录设为备份目录，请使用 backups 子目录或其他独立目录")

    if os.name == "nt" and not _windows_long_paths_enabled():
        effective_dir_len = max(len(cleaned), len(str(resolved)))
        if effective_dir_len + _BACKUP_FILENAME_HEADROOM_CHARS > _WINDOWS_LEGACY_MAX_PATH:
            raise ValueError(
                "自动备份保存目录路径过长（Windows 默认路径上限 260 字符，需为快照文件名预留 80 字符余量，请改用更短路径）"
            )

    if check_writable:
        try:
            resolved.mkdir(parents=True, exist_ok=True)
            _best_effort_chmod(resolved, 0o700)
            if _is_reparse_or_symlink(resolved) or not resolved.is_dir():
                raise ValueError("备份目录不是有效的本地文件夹")
            probe = resolved / f".memory_companion.daily_auto.probe_{secrets.token_hex(8)}.db.scoped.tmp"
            try:
                probe.write_bytes(b"ok")
            finally:
                if probe.exists():
                    try:
                        probe.unlink()
                    except OSError:
                        pass
        except ValueError:
            raise
        except OSError as exc:
            raise ValueError("备份目录无法创建或不可写，请检查磁盘权限与路径是否正确") from exc

    return resolved


def _disk_usage_for_dir(path: Path) -> tuple[int, int]:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return max(0, int(usage.free)), max(0, int(usage.total))
    except OSError:
        return 0, 0


class BackupError(RuntimeError):
    """Base error raised when a managed SQLite backup fails."""

    def __init__(self, message: str, *, code: str = "backup_failed") -> None:
        super().__init__(message)
        self.code = code


class BackupIntegrityError(BackupError):
    """Raised when a backup snapshot fails ``PRAGMA integrity_check`` or ``PRAGMA quick_check``."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="backup_integrity_failed")


class BackupCancelledError(BackupError):
    """Raised when an online backup is interrupted by store shutdown."""

    def __init__(self, message: str = "backup cancelled during shutdown") -> None:
        super().__init__(message, code="backup_cancelled")


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime | None = None) -> str:
    value = dt or _utc_now_dt()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_iso_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clean_label(value: Any, limit: int = 160) -> str:
    return " ".join(str(value or "").strip().split())[:limit]


def _file_sha256(
    path: Path,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            if cancel_check is not None and cancel_check():
                raise BackupCancelledError("backup checksum cancelled during shutdown")
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _integrity_check_connection(
    conn: sqlite3.Connection,
    *,
    quick: bool = False,
) -> tuple[bool, str]:
    pragma = "PRAGMA quick_check" if quick else "PRAGMA integrity_check"
    rows = conn.execute(pragma).fetchall()
    messages = [str(row[0] or "").strip() for row in rows if row]
    if len(messages) == 1 and messages[0].lower() == "ok":
        return True, "ok"
    detail = "; ".join(messages[:5]) or f"{pragma} returned empty result"
    return False, detail


def _open_readonly_backup_source(db_path: Path, *, timeout: float = 10.0) -> sqlite3.Connection:
    """Open a short-lived read-only SQLite connection for lock-free online backup."""
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout, check_same_thread=False)
    try:
        conn.execute("PRAGMA query_only=1")
        conn.execute(f"PRAGMA busy_timeout={int(max(1.0, float(timeout)) * 1000)}")
        try:
            conn.execute("PRAGMA mmap_size=0")
        except sqlite3.OperationalError:
            pass
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


def _integrity_check_file(path: Path) -> tuple[bool, str]:
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    with closing(conn):
        try:
            conn.execute("PRAGMA mmap_size=0")
        except sqlite3.OperationalError:
            pass
        return _integrity_check_connection(conn)


def _sanitize_integrity_error(exc: BaseException) -> str:
    if isinstance(exc, sqlite3.DatabaseError):
        msg = _clean_label(exc, 160).lower()
        if "not a database" in msg:
            return "file is not a database"
        if "malformed" in msg:
            return "database disk image is malformed"
        if "encrypted" in msg:
            return "database is encrypted or unreadable"
        return f"sqlite_error:{type(exc).__name__}"
    return f"check_failed:{type(exc).__name__}"


def _cleanup_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(f"{path.name}{suffix}")
        try:
            if sidecar.exists() and not sidecar.is_symlink():
                sidecar.unlink()
        except OSError:
            pass


def _is_safe_backup_id(value: Any) -> bool:
    raw = str(value or "").strip()
    return bool(
        raw
        and "/" not in raw
        and "\\" not in raw
        and "\x00" not in raw
        and ".." not in raw
        and _SAFE_BACKUP_ID_RE.match(raw)
    )


def _best_effort_chmod(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


class BackupManager:
    """Manage consistent SQLite snapshots, integrity verification, and rolling retention."""

    def __init__(self, backups_dir: Path, *, db_stem: str = "memory_companion") -> None:
        self.backups_dir = Path(backups_dir)
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", str(db_stem or "memory_companion")).strip("_")
        self.db_stem = safe_stem or "memory_companion"
        self.manifest_path = self.backups_dir / MANIFEST_FILENAME
        self._lock = threading.RLock()

    def _ensure_dir(self) -> Path:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        _best_effort_chmod(self.backups_dir, 0o700)
        return self.backups_dir

    def resolve_safe_path(self, backup_id: str) -> Path:
        """Resolve ``backup_id`` strictly inside ``self.backups_dir``; reject any traversal."""
        raw = str(backup_id or "").strip()
        if not _is_safe_backup_id(raw):
            raise ValueError("invalid_backup_id")
        root = self.backups_dir.resolve()
        candidate = root / raw
        if candidate.is_symlink():
            raise ValueError("invalid_backup_id")
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise ValueError("invalid_backup_id") from exc
        if resolved.parent != root or resolved.name != raw:
            raise ValueError("invalid_backup_id")
        return resolved

    def _read_manifest_locked(self) -> dict[str, dict[str, Any]]:
        if not self.manifest_path.exists():
            return {}
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = raw.get("backups") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return {}
        by_id: dict[str, dict[str, Any]] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            bid = str(item.get("id") or item.get("filename") or "").strip()
            if not _is_safe_backup_id(bid):
                continue
            by_id[bid] = self._normalize_entry(bid, item)
        return by_id

    @staticmethod
    def _normalize_entry(backup_id: str, item: dict[str, Any], *, file_stat: os.stat_result | None = None) -> dict[str, Any]:
        trigger = str(item.get("trigger") or "").strip().lower()
        if trigger not in TRIGGER_TYPES:
            match = _FILENAME_TRIGGER_RE.search(backup_id)
            trigger = match.group(1) if match else "manual"
        created_at = str(item.get("created_at") or "").strip()
        if _parse_iso_utc(created_at) is None:
            if file_stat is not None:
                created_at = _iso_utc(datetime.fromtimestamp(file_stat.st_mtime, tz=timezone.utc))
            else:
                created_at = _iso_utc()
        size_bytes = int(file_stat.st_size) if file_stat is not None else max(0, int(item.get("size_bytes") or 0))
        status = str(item.get("integrity_status") or "unchecked").strip().lower()
        if status not in {"ok", "corrupted", "unchecked"}:
            status = "unchecked"
        integrity_mode = _clean_label(item.get("integrity_mode"), 32).lower()
        if integrity_mode not in {"quick_check", "integrity_check"}:
            integrity_mode = "integrity_check" if status == "ok" else ""
        return {
            "id": backup_id,
            "filename": backup_id,
            "trigger": trigger,
            "created_at": created_at,
            "plugin_version": _clean_label(item.get("plugin_version"), 64),
            "schema_version": _clean_label(item.get("schema_version"), 64),
            "size_bytes": size_bytes,
            "sha256": _clean_label(item.get("sha256"), 128),
            "integrity_status": status,
            "integrity_mode": integrity_mode,
            "integrity_checked_at": _clean_label(item.get("integrity_checked_at"), 64),
            "integrity_detail": _clean_label(item.get("integrity_detail"), 240),
            "pinned": bool(item.get("pinned", False)),
            "note": _clean_label(item.get("note"), 200),
        }

    def _write_manifest_locked(self, entries_by_id: dict[str, dict[str, Any]]) -> None:
        self._ensure_dir()
        ordered = sorted(
            entries_by_id.values(),
            key=lambda row: (row.get("created_at") or "", row.get("id") or ""),
            reverse=True,
        )
        payload = {
            "manifest_version": MANIFEST_VERSION,
            "updated_at": _iso_utc(),
            "backups": ordered,
        }
        tmp_path = self.backups_dir / f".{MANIFEST_FILENAME}.{secrets.token_hex(4)}.tmp"
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            _best_effort_chmod(tmp_path, 0o600)
            _replace_file_with_retry(tmp_path, self.manifest_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _reconcile_entries_locked(self) -> tuple[dict[str, dict[str, Any]], bool]:
        manifest = self._read_manifest_locked()
        if not self.backups_dir.exists():
            return {}, bool(manifest)
        reconciled: dict[str, dict[str, Any]] = {}
        changed = False
        root = self.backups_dir.resolve()
        for child in sorted(self.backups_dir.iterdir(), key=lambda p: p.name):
            if child.name == MANIFEST_FILENAME or child.name.startswith("."):
                continue
            if child.is_symlink() or not child.is_file():
                continue
            if not _is_safe_backup_id(child.name):
                continue
            try:
                resolved = child.resolve(strict=True)
                if resolved.parent != root:
                    continue
                stat = child.stat()
            except OSError:
                continue
            prior = manifest.get(child.name)
            entry = self._normalize_entry(child.name, prior or {}, file_stat=stat)
            reconciled[child.name] = entry
            if prior is None or prior.get("size_bytes") != entry["size_bytes"]:
                changed = True
        if set(manifest.keys()) != set(reconciled.keys()):
            changed = True
        return reconciled, changed

    def _should_use_quick_check(
        self,
        trigger: str,
        created_dt: datetime,
        integrity_mode: str = "auto",
    ) -> bool:
        mode = str(integrity_mode or "auto").strip().lower()
        if mode in {"full", "integrity_check"}:
            return False
        if mode in {"quick", "quick_check"}:
            return True
        if trigger in {"pre_migration", "version_upgrade"}:
            return False
        if trigger == "daily_auto":
            utc_dt = created_dt.astimezone(timezone.utc)
            if utc_dt.weekday() == 6:
                return False
            cutoff = utc_dt - timedelta(days=WEEKLY_FULL_INTEGRITY_INTERVAL_DAYS)
            with self._lock:
                entries = self._read_manifest_locked()
            has_recent_full = False
            for item in entries.values():
                if (
                    item.get("integrity_status") == "ok"
                    and item.get("integrity_mode") == "integrity_check"
                ):
                    checked_dt = _parse_iso_utc(
                        item.get("integrity_checked_at") or item.get("created_at")
                    )
                    if checked_dt is not None and checked_dt >= cutoff:
                        has_recent_full = True
                        break
            return has_recent_full
        return True

    def create_backup(
        self,
        source_conn: sqlite3.Connection | None = None,
        *,
        source_db_path: Path | str | None = None,
        trigger: str = "manual",
        plugin_version: str = "",
        schema_version: str = "",
        note: str = "",
        pinned: bool = False,
        auto_prune: bool = True,
        max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
        max_total_bytes: int | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        min_keep_copies: int = DEFAULT_MIN_KEEP_COPIES,
        db_size_bytes: int = 0,
        pages_per_step: int = DEFAULT_BACKUP_PAGES_PER_STEP,
        sleep_seconds: float = DEFAULT_BACKUP_SLEEP_SECONDS,
        integrity_mode: str = "auto",
        cancel_check: Callable[[], bool] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Take a consistent online SQLite backup, verify integrity, and register it in manifest.

        When ``source_db_path`` is supplied, the snapshot opens a dedicated short-lived
        ``mode=ro`` source connection and runs paginated yielding ``backup()``, integrity
        verification, and SHA-256 hashing completely lock-free so foreground writers are
        never stalled.
        """
        clean_trigger = str(trigger or "manual").strip().lower()
        if clean_trigger not in TRIGGER_TYPES:
            raise ValueError(f"unsupported backup trigger: {clean_trigger}")
        if source_conn is None and source_db_path is None:
            raise ValueError("either source_conn or source_db_path is required")

        created_dt = now or _utc_now_dt()
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        stamp = created_dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        filename = f"{self.db_stem}.{clean_trigger}.{stamp}.{secrets.token_hex(2)}.db"

        use_quick = self._should_use_quick_check(clean_trigger, created_dt, integrity_mode)
        safe_pages = max(1, int(pages_per_step)) if int(pages_per_step) > 0 else -1
        safe_sleep = max(0.0, float(sleep_seconds))

        def _check_cancelled() -> None:
            if cancel_check is not None and cancel_check():
                raise BackupCancelledError("backup cancelled during shutdown")

        def _progress_callback(_status: int, _remaining: int, _total: int) -> None:
            _check_cancelled()

        self._ensure_dir()
        final_path = self.resolve_safe_path(filename)
        temp_path = self.backups_dir / f".{filename}.tmp"

        # Phase 1: lock-free paginated online copy, integrity verification, and SHA-256.
        try:
            _check_cancelled()
            opened_src: sqlite3.Connection | None = None
            if source_db_path is not None:
                src_path = Path(source_db_path)
                if src_path.is_file():
                    opened_src = _open_readonly_backup_source(src_path)
                    active_src = opened_src
                elif source_conn is not None:
                    active_src = source_conn
                else:
                    raise BackupError(f"source database does not exist: {src_path}")
            else:
                assert source_conn is not None
                active_src = source_conn
                try:
                    active_src.commit()
                except sqlite3.Error:
                    pass

            try:
                with closing(sqlite3.connect(str(temp_path), timeout=30.0)) as dest_conn:
                    try:
                        dest_conn.execute("PRAGMA mmap_size=0")
                    except sqlite3.OperationalError:
                        pass
                    try:
                        active_src.backup(
                            dest_conn,
                            pages=safe_pages,
                            sleep=safe_sleep,
                            progress=_progress_callback if cancel_check is not None else None,
                        )
                    finally:
                        if opened_src is not None:
                            try:
                                opened_src.close()
                            except Exception:
                                pass
                            opened_src = None
                    _check_cancelled()
                    dest_conn.execute("PRAGMA journal_mode=DELETE").fetchall()
                    ok, detail = _integrity_check_connection(dest_conn, quick=use_quick)
            finally:
                if opened_src is not None:
                    try:
                        opened_src.close()
                    except Exception:
                        pass

            _cleanup_sqlite_sidecars(temp_path)
            if not ok:
                check_label = "PRAGMA quick_check" if use_quick else "PRAGMA integrity_check"
                raise BackupIntegrityError(f"backup failed {check_label}: {detail}")
            _check_cancelled()
            checksum = _file_sha256(temp_path, cancel_check=cancel_check)
            _check_cancelled()
            stat = temp_path.stat()
            _best_effort_chmod(temp_path, 0o600)
            _replace_file_with_retry(temp_path, final_path)
        except BackupError:
            _cleanup_sqlite_sidecars(temp_path)
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            raise
        except Exception as exc:
            _cleanup_sqlite_sidecars(temp_path)
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            raise BackupError(f"backup snapshot failed: {type(exc).__name__}: {exc}") from exc

        # Phase 2: brief manifest update + rolling retention under BackupManager._lock.
        checked_at = _iso_utc(created_dt)
        entry = self._normalize_entry(
            filename,
            {
                "id": filename,
                "filename": filename,
                "trigger": clean_trigger,
                "created_at": checked_at,
                "plugin_version": plugin_version,
                "schema_version": schema_version,
                "size_bytes": stat.st_size,
                "sha256": checksum,
                "integrity_status": "ok",
                "integrity_mode": "quick_check" if use_quick else "integrity_check",
                "integrity_checked_at": checked_at,
                "integrity_detail": "ok",
                "pinned": bool(pinned),
                "note": note,
            },
            file_stat=stat,
        )
        effective_db_bytes = max(int(db_size_bytes or 0), int(stat.st_size))
        with self._lock:
            entries, _ = self._reconcile_entries_locked()
            entries[filename] = entry
            self._write_manifest_locked(entries)

            prune_report: dict[str, Any] = {
                "pruned_count": 0,
                "pruned_ids": [],
                "freed_bytes": 0,
            }
            if auto_prune:
                try:
                    prune_report = self._prune_locked(
                        entries,
                        max_total_mb=max_total_mb,
                        max_total_bytes=max_total_bytes,
                        retention_days=retention_days,
                        min_keep_copies=min_keep_copies,
                        db_size_bytes=effective_db_bytes,
                        now=created_dt,
                        protect_ids={filename},
                    )
                except Exception:
                    # Never turn an already-verified backup (especially pre_migration)
                    # into a failure because pruning hit an external file lock.
                    pass

            return {**entry, "path": str(final_path), "pruned": prune_report}

    def list_backups(
        self,
        *,
        max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
        max_total_bytes: int | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        daily_enabled: bool = True,
        plugin_version: str = "",
        last_backup_plugin_version: str = "",
        last_pre_migration_backup: str = "",
        db_size_bytes: int = 0,
        using_custom_dir: bool = False,
        configured_backup_dir: str = "",
    ) -> dict[str, Any]:
        """List backups newest-first along with rolling capacity and policy summary."""
        with self._lock:
            entries, changed = self._reconcile_entries_locked()
            if changed and self.backups_dir.exists():
                try:
                    self._write_manifest_locked(entries)
                except OSError:
                    pass
            ordered = sorted(
                entries.values(),
                key=lambda row: (row.get("created_at") or "", row.get("id") or ""),
                reverse=True,
            )
            total_bytes = sum(int(item.get("size_bytes") or 0) for item in ordered)
            safe_max_mb = min(MAX_TOTAL_MB, max(0, int(max_total_mb)))
            safe_db_bytes = max(0, int(db_size_bytes or 0))
            inferred_db_bytes = max(
                safe_db_bytes,
                max(
                    (
                        int(item.get("size_bytes") or 0)
                        for item in ordered
                        if item.get("integrity_status") == "ok"
                    ),
                    default=0,
                ),
            )
            effective_max_mb = compute_effective_max_total_mb(
                safe_max_mb,
                db_size_bytes=inferred_db_bytes,
            )
            resolved_max_bytes = (
                max(0, int(max_total_bytes))
                if max_total_bytes is not None
                else safe_max_mb * 1024 * 1024
            )
            effective_max_bytes = (
                resolved_max_bytes
                if max_total_bytes is not None
                else compute_effective_max_total_bytes(
                    safe_max_mb,
                    db_size_bytes=inferred_db_bytes,
                )
            )
            safe_days = min(MAX_RETENTION_DAYS, max(0, int(retention_days)))
            disk_free_bytes, disk_total_bytes = _disk_usage_for_dir(self.backups_dir)
            newest = ordered[0] if ordered else None
            return {
                "backups": ordered,
                "summary": {
                    "total_count": len(ordered),
                    "total_bytes": total_bytes,
                    "db_size_bytes": safe_db_bytes,
                    "disk_free_bytes": disk_free_bytes,
                    "disk_total_bytes": disk_total_bytes,
                    "using_custom_dir": bool(using_custom_dir),
                    "configured_backup_dir": str(configured_backup_dir or "").strip()[:400] if using_custom_dir else "",
                    "max_total_mb": safe_max_mb,
                    "max_total_bytes": resolved_max_bytes,
                    "effective_max_total_mb": effective_max_mb,
                    "effective_max_total_bytes": effective_max_bytes,
                    "min_keep_copies": DEFAULT_MIN_KEEP_COPIES,
                    "dynamic_quota_applied": effective_max_bytes > resolved_max_bytes,
                    "max_total_mb_min": MIN_TOTAL_MB,
                    "max_total_mb_limit": MAX_TOTAL_MB,
                    "retention_days": safe_days,
                    "retention_days_min": MIN_RETENTION_DAYS,
                    "retention_days_limit": MAX_RETENTION_DAYS,
                    "daily_enabled": bool(daily_enabled),
                    "plugin_version": _clean_label(plugin_version, 64),
                    "last_backup_plugin_version": _clean_label(last_backup_plugin_version, 64),
                    "last_backup_at": newest["created_at"] if newest else "",
                    "last_trigger": newest["trigger"] if newest else "",
                    "last_pre_migration_backup": _clean_label(last_pre_migration_backup, 220),
                    "backups_dir_name": self.backups_dir.name,
                },
            }

    def verify_backup(self, backup_id: str) -> dict[str, Any]:
        """Run ``PRAGMA integrity_check`` and SHA-256 verification lock-free on one snapshot."""
        # Phase 1: Briefly hold self._lock only to validate path and snapshot metadata.
        with self._lock:
            target = self.resolve_safe_path(backup_id)
            if not target.exists() or not target.is_file():
                raise FileNotFoundError(backup_id)
            entries, _ = self._reconcile_entries_locked()
            stat = target.stat()
            existing = entries.get(target.name) or self._normalize_entry(
                target.name, {}, file_stat=stat
            )
            expected_sha256 = str(existing.get("sha256") or "").strip()

        # Phase 2: Perform expensive integrity_check + SHA-256 completely outside self._lock.
        try:
            ok, detail = _integrity_check_file(target)
        except Exception as exc:
            ok, detail = False, _sanitize_integrity_error(exc)
        actual_sha256 = _file_sha256(target)
        sha256_match = (not expected_sha256) or (actual_sha256 == expected_sha256)
        if ok and not sha256_match:
            ok = False
            detail = "sha256_mismatch"
        checked_at = _iso_utc()

        # Phase 3: Re-acquire self._lock briefly to persist updated manifest entry.
        with self._lock:
            if not target.exists() or not target.is_file():
                raise FileNotFoundError(backup_id)
            entries, _ = self._reconcile_entries_locked()
            fresh_stat = target.stat()
            entry = entries.get(target.name) or self._normalize_entry(
                target.name, {}, file_stat=fresh_stat
            )
            entry["size_bytes"] = int(fresh_stat.st_size)
            if not str(entry.get("sha256") or "").strip():
                entry["sha256"] = actual_sha256
            entry["integrity_status"] = "ok" if ok else "corrupted"
            entry["integrity_mode"] = "integrity_check"
            entry["integrity_checked_at"] = checked_at
            entry["integrity_detail"] = _clean_label(detail, 240)
            entries[target.name] = entry
            self._write_manifest_locked(entries)
            return {
                "ok": ok,
                "id": target.name,
                "integrity_status": entry["integrity_status"],
                "integrity_detail": entry["integrity_detail"],
                "sha256_match": sha256_match,
                "size_bytes": entry["size_bytes"],
                "checked_at": checked_at,
            }

    def delete_backup(self, backup_id: str) -> dict[str, Any]:
        """Safely delete one backup file strictly inside ``backups_dir``."""
        with self._lock:
            target = self.resolve_safe_path(backup_id)
            if not target.exists() or not target.is_file():
                raise FileNotFoundError(backup_id)
            freed = int(target.stat().st_size)
            target.unlink()
            _cleanup_sqlite_sidecars(target)
            entries, _ = self._reconcile_entries_locked()
            entries.pop(target.name, None)
            self._write_manifest_locked(entries)
            return {
                "ok": True,
                "id": target.name,
                "freed_bytes": freed,
            }

    def prune_backups(
        self,
        *,
        max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
        max_total_bytes: int | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        min_keep_copies: int = DEFAULT_MIN_KEEP_COPIES,
        db_size_bytes: int = 0,
        now: datetime | None = None,
        protect_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Prune expired and over-capacity non-pinned snapshots while keeping the newest verified snapshot."""
        with self._lock:
            entries, _ = self._reconcile_entries_locked()
            return self._prune_locked(
                entries,
                max_total_mb=max_total_mb,
                max_total_bytes=max_total_bytes,
                retention_days=retention_days,
                min_keep_copies=min_keep_copies,
                db_size_bytes=db_size_bytes,
                now=now or _utc_now_dt(),
                protect_ids=set(protect_ids or ()),
            )

    def _prune_locked(
        self,
        entries: dict[str, dict[str, Any]],
        *,
        max_total_mb: int,
        max_total_bytes: int | None = None,
        retention_days: int,
        min_keep_copies: int = DEFAULT_MIN_KEEP_COPIES,
        db_size_bytes: int = 0,
        now: datetime,
        protect_ids: set[str],
    ) -> dict[str, Any]:
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        ordered_newest = sorted(
            entries.values(),
            key=lambda row: (row.get("created_at") or "", row.get("id") or ""),
            reverse=True,
        )
        protected: set[str] = set(protect_ids)
        for item in ordered_newest:
            if item.get("pinned"):
                protected.add(item["id"])
        # Always preserve the newest verified snapshot so the user is never left
        # without a valid rollback point even if a single DB exceeds max_total_mb.
        newest_verified = next(
            (item["id"] for item in ordered_newest if item.get("integrity_status") == "ok"),
            None,
        )
        if newest_verified:
            protected.add(newest_verified)

        pruned_ids: list[str] = []
        freed_bytes = 0

        def _remove_item(item: dict[str, Any]) -> bool:
            nonlocal freed_bytes
            bid = item["id"]
            if bid in protected:
                return False
            try:
                path = self.resolve_safe_path(bid)
                if path.exists() and path.is_file():
                    size = int(path.stat().st_size)
                    path.unlink()
                    _cleanup_sqlite_sidecars(path)
                else:
                    size = int(item.get("size_bytes") or 0)
                    _cleanup_sqlite_sidecars(path)
            except (ValueError, OSError):
                return False
            entries.pop(bid, None)
            pruned_ids.append(bid)
            freed_bytes += size
            return True

        # Pass 1: retention window (oldest first).
        safe_days = min(MAX_RETENTION_DAYS, max(0, int(retention_days)))
        if safe_days > 0:
            cutoff = now.astimezone(timezone.utc) - timedelta(days=safe_days)
            for item in reversed(ordered_newest):
                if item["id"] not in entries or item["id"] in protected:
                    continue
                created_dt = _parse_iso_utc(item.get("created_at"))
                if created_dt is not None and created_dt < cutoff:
                    _remove_item(item)

        # Pass 2: capacity cap (oldest first) with dynamic large-DB floor so a
        # single DB larger than max_total_mb never wipes all historical snapshots.
        unit_db_bytes = max(
            max(0, int(db_size_bytes or 0)),
            max(
                (
                    int(item.get("size_bytes") or 0)
                    for item in ordered_newest
                    if item.get("integrity_status") == "ok"
                ),
                default=0,
            ),
        )
        safe_max_bytes = (
            max(0, int(max_total_bytes))
            if max_total_bytes is not None
            else compute_effective_max_total_bytes(
                max_total_mb,
                db_size_bytes=unit_db_bytes,
                min_keep_copies=min_keep_copies,
            )
        )
        if safe_max_bytes > 0:
            remaining_oldest = sorted(
                entries.values(),
                key=lambda row: (row.get("created_at") or "", row.get("id") or ""),
            )
            total_bytes = sum(int(item.get("size_bytes") or 0) for item in remaining_oldest)
            for item in remaining_oldest:
                if total_bytes <= safe_max_bytes:
                    break
                if item["id"] in protected:
                    continue
                size = int(item.get("size_bytes") or 0)
                if _remove_item(item):
                    total_bytes -= size

        if pruned_ids:
            self._write_manifest_locked(entries)

        remaining_bytes = sum(int(item.get("size_bytes") or 0) for item in entries.values())
        return {
            "pruned_count": len(pruned_ids),
            "pruned_ids": pruned_ids,
            "freed_bytes": freed_bytes,
            "remaining_count": len(entries),
            "remaining_bytes": remaining_bytes,
            "effective_max_total_bytes": safe_max_bytes,
        }

    def needs_daily_backup(self, *, now: datetime | None = None) -> bool:
        """Return True if no verified ``daily_auto`` snapshot exists for the current UTC day."""
        current = now or _utc_now_dt()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        today_key = current.astimezone(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            entries, _ = self._reconcile_entries_locked()
            for item in entries.values():
                if item.get("trigger") != "daily_auto" or item.get("integrity_status") != "ok":
                    continue
                created_dt = _parse_iso_utc(item.get("created_at"))
                if created_dt is not None and created_dt.astimezone(timezone.utc).strftime("%Y-%m-%d") == today_key:
                    return False
            return True

    def maybe_create_daily_backup(
        self,
        source_conn: sqlite3.Connection | None = None,
        *,
        source_db_path: Path | str | None = None,
        enabled: bool = True,
        plugin_version: str = "",
        schema_version: str = "",
        max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
        max_total_bytes: int | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        min_keep_copies: int = DEFAULT_MIN_KEEP_COPIES,
        db_size_bytes: int = 0,
        pages_per_step: int = DEFAULT_BACKUP_PAGES_PER_STEP,
        sleep_seconds: float = DEFAULT_BACKUP_SLEEP_SECONDS,
        integrity_mode: str = "auto",
        cancel_check: Callable[[], bool] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Create today's rolling ``daily_auto`` backup if enabled and not yet taken today."""
        if not enabled:
            return {"ok": True, "skipped": True, "reason": "daily_backup_disabled"}
        current = now or _utc_now_dt()
        if not self.needs_daily_backup(now=current):
            pruned = self.prune_backups(
                max_total_mb=max_total_mb,
                max_total_bytes=max_total_bytes,
                retention_days=retention_days,
                min_keep_copies=min_keep_copies,
                db_size_bytes=db_size_bytes,
                now=current,
            )
            return {"ok": True, "skipped": True, "reason": "already_backed_up_today", "pruned": pruned}
        created = self.create_backup(
            source_conn,
            source_db_path=source_db_path,
            trigger="daily_auto",
            plugin_version=plugin_version,
            schema_version=schema_version,
            note="每日自动滚动备份",
            auto_prune=True,
            max_total_mb=max_total_mb,
            max_total_bytes=max_total_bytes,
            retention_days=retention_days,
            min_keep_copies=min_keep_copies,
            db_size_bytes=db_size_bytes,
            pages_per_step=pages_per_step,
            sleep_seconds=sleep_seconds,
            integrity_mode=integrity_mode,
            cancel_check=cancel_check,
            now=current,
        )
        return {"ok": True, "skipped": False, "backup": created}

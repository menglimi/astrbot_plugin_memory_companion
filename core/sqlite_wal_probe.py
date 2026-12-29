"""SQLite WAL filesystem safety probe and graceful DELETE fallback.

Automatically verifies whether the target database directory supports SQLite
WAL mode safely (detecting Docker Desktop mounts like ``virtiofs``/``9p``/
``drvfs``/``grpcfuse``, network shares like NFS/SMB/CIFS/UNC, or real WAL
locking failures) and falls back cleanly to ``DELETE`` journal mode without
crashing with ``SQLITE_IOERR`` / ``SQLITE_CANTOPEN``.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any

from .astrbot_compat import logger
from .models import clean_text

VALID_SQLITE_JOURNAL_MODES = ("auto", "wal", "delete")

# Known network / virtualized shared filesystems where SQLite -shm mmap locks
# frequently corrupt or fail with SQLITE_IOERR.
UNSAFE_WAL_FILESYSTEMS: frozenset[str] = frozenset(
    {
        "9p",
        "cifs",
        "drvfs",
        "fuse.rclone",
        "fuse.sshfs",
        "grpcfuse",
        "nfs",
        "nfs4",
        "smb",
        "smb2",
        "smb3",
        "smbfs",
        "vboxsf",
        "virtiofs",
        "vmhgfs",
    }
)

_TROUBLESHOOT_LOCK = threading.Lock()
_LAST_TROUBLESHOOT_LOG_TS: float = 0.0
_TROUBLESHOOT_COOLDOWN_SECONDS = 300.0


@dataclass(frozen=True)
class WalProbeResult:
    """Result of probing SQLite WAL suitability for a database directory."""

    wal_mode: bool
    journal_mode: str  # "WAL" | "DELETE"
    requested_mode: str  # "auto" | "wal" | "delete"
    healthy: bool
    fallback_reason: str
    filesystem: str
    probe_ms: float

    @property
    def label_zh(self) -> str:
        if self.wal_mode:
            return "WAL 高速并发模式"
        return "安全降级模式 (DELETE)"

    @property
    def detail_zh(self) -> str:
        if self.wal_mode:
            fs_hint = f"（{self.filesystem}）" if self.filesystem else ""
            return f"当前磁盘{fs_hint}支持 SQLite WAL 并发读写，已启用多连接读池。"
        if self.fallback_reason == "configured_delete":
            return "已按配置使用 DELETE 日志模式与严格落盘，适合慢盘或共享目录。"
        if self.fallback_reason.startswith("unsafe_filesystem:"):
            fs = self.fallback_reason.split(":", 1)[1] or self.filesystem or "共享盘"
            return (
                f"检测到虚拟化/网络文件系统（{fs}），已自动降级为 DELETE 日志模式与单读连接，"
                "避免 Docker/NAS 共享目录触发 SQLITE_IOERR 崩溃。"
            )
        if self.fallback_reason == "unc_network_path":
            return "检测到 Windows 网络共享路径（UNC），已自动降级为 DELETE 日志模式保障数据安全。"
        reason = self.fallback_reason or "wal_probe_failed"
        return (
            f"WAL 锁探针未通过（{reason}），已自动降级为 DELETE 日志模式与单读连接；"
            "请检查杀毒软件/网盘同步是否锁定 -shm 文件或磁盘空间不足。"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "wal_mode": bool(self.wal_mode),
            "journal_mode": self.journal_mode,
            "requested_mode": self.requested_mode,
            "healthy": bool(self.healthy),
            "fallback_reason": self.fallback_reason,
            "filesystem": self.filesystem,
            "probe_ms": round(float(self.probe_ms), 2),
            "label_zh": self.label_zh,
            "detail_zh": self.detail_zh,
        }


def normalize_journal_mode(value: Any, *, default: str = "auto") -> str:
    text = clean_text(value, 24).lower()
    if text in VALID_SQLITE_JOURNAL_MODES:
        return text
    return default


def _unescape_mountinfo_path(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _detect_windows_filesystem(target_path: str | Path) -> str:
    """Detect Windows drive type (remote SMB drive vs local NTFS/exFAT/FAT32/ReFS)."""
    try:
        import ctypes

        resolved = os.path.abspath(str(target_path or "."))
        drive, _ = os.path.splitdrive(resolved)
        if not drive:
            return ""
        root = drive + "\\"
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        # DRIVE_REMOTE == 4 (mapped network drive such as Z:\ -> SMB/CIFS share)
        drive_type = int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)))
        if drive_type == 4:
            return "smb"
        fs_buf = ctypes.create_unicode_buffer(64)
        ok = kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root),
            None,
            0,
            None,
            None,
            None,
            fs_buf,
            len(fs_buf),
        )
        if ok and fs_buf.value:
            return fs_buf.value.strip().lower()
    except Exception:
        pass
    return ""


_DEFAULT_MOUNTINFO_PATH = "/proc/self/mountinfo"


def detect_mount_filesystem(
    target_path: str | Path,
    *,
    mountinfo_path: str | Path = _DEFAULT_MOUNTINFO_PATH,
) -> str:
    """Detect the filesystem type for ``target_path`` (Windows Win32 API or Linux mountinfo)."""
    raw_str = str(target_path or "")
    if raw_str.startswith("\\\\") or raw_str.startswith("//"):
        return "smb"

    custom_mountinfo = str(mountinfo_path or "") != _DEFAULT_MOUNTINFO_PATH
    if sys.platform == "win32" and not custom_mountinfo:
        return _detect_windows_filesystem(target_path)

    mi = Path(mountinfo_path)
    if not mi.exists():
        return ""
    if raw_str.startswith("/"):
        import posixpath

        resolved = posixpath.normpath(raw_str)
    else:
        try:
            resolved = str(Path(target_path).resolve())
        except OSError:
            resolved = os.path.abspath(raw_str) if raw_str else "/"

    best_len = -1
    best_fs = ""
    try:
        lines = mi.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""

    for line in lines:
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        left_parts = left.split()
        right_parts = right.split()
        if len(left_parts) < 5 or not right_parts:
            continue
        mount_point = _unescape_mountinfo_path(left_parts[4])
        fs_type = right_parts[0].strip().lower()
        if not mount_point or not fs_type:
            continue
        if mount_point == "/":
            matched = resolved.startswith("/")
        else:
            norm_mp = mount_point.rstrip("/")
            matched = resolved == norm_mp or resolved.startswith(norm_mp + "/")
        if matched and len(mount_point) > best_len:
            best_len = len(mount_point)
            best_fs = fs_type
    return best_fs


def _cleanup_probe_files(probe_db: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{probe_db}{suffix}")
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            pass


def _run_wal_lock_probe(directory: Path) -> tuple[bool, str]:
    """Create a tiny temporary SQLite DB, enable WAL, write, read, and clean up."""
    probe_db = directory / f".wal_probe_{os.getpid()}_{threading.get_ident()}.db"
    conn: sqlite3.Connection | None = None
    reader: sqlite3.Connection | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(probe_db), timeout=2.0)
        mode_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        actual_mode = str(mode_row[0] if mode_row else "").strip().upper()
        if actual_mode != "WAL":
            return False, f"journal_mode_returned_{actual_mode or 'unknown'}"
        conn.execute("CREATE TABLE IF NOT EXISTS _probe (k INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT OR REPLACE INTO _probe (k, v) VALUES (1, 'ok')")
        conn.commit()
        reader = sqlite3.connect(f"{probe_db.resolve().as_uri()}?mode=ro", timeout=2.0, uri=True)
        row = reader.execute("SELECT v FROM _probe WHERE k=1").fetchone()
        if row is None or row[0] != "ok":
            return False, "wal_read_verification_failed"
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True, ""
    except sqlite3.Error as exc:
        return False, f"sqlite_error:{type(exc).__name__}"
    except OSError as exc:
        return False, f"os_error:{type(exc).__name__}"
    finally:
        for handle in (reader, conn):
            if handle is not None:
                try:
                    handle.close()
                except sqlite3.Error:
                    pass
        _cleanup_probe_files(probe_db)


def probe_sqlite_wal_safety(
    db_path: str | Path,
    *,
    requested_mode: Any = "auto",
    mountinfo_path: str | Path = "/proc/self/mountinfo",
    run_live_probe: bool = True,
) -> WalProbeResult:
    """Probe whether ``db_path`` safely supports WAL or must fall back to DELETE."""
    started = time.perf_counter()
    mode = normalize_journal_mode(requested_mode, default="auto")
    raw_str = str(db_path or "")
    target_dir = Path(db_path).parent if raw_str else Path(".")
    detect_target: str | Path = raw_str if raw_str.startswith("/") else target_dir

    if mode == "delete":
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        fs = detect_mount_filesystem(detect_target, mountinfo_path=mountinfo_path)
        return WalProbeResult(
            wal_mode=False,
            journal_mode="DELETE",
            requested_mode=mode,
            healthy=True,
            fallback_reason="configured_delete",
            filesystem=fs,
            probe_ms=elapsed_ms,
        )

    if mode == "wal":
        fs = detect_mount_filesystem(detect_target, mountinfo_path=mountinfo_path)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return WalProbeResult(
            wal_mode=True,
            journal_mode="WAL",
            requested_mode=mode,
            healthy=True,
            fallback_reason="",
            filesystem=fs,
            probe_ms=elapsed_ms,
        )

    # Auto mode: check UNC paths, Linux mountinfo, then live temporary WAL probe.
    if raw_str.startswith("\\\\") or raw_str.startswith("//"):
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return WalProbeResult(
            wal_mode=False,
            journal_mode="DELETE",
            requested_mode=mode,
            healthy=False,
            fallback_reason="unc_network_path",
            filesystem="smb",
            probe_ms=elapsed_ms,
        )

    fs = detect_mount_filesystem(detect_target, mountinfo_path=mountinfo_path)
    if fs in UNSAFE_WAL_FILESYSTEMS:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return WalProbeResult(
            wal_mode=False,
            journal_mode="DELETE",
            requested_mode=mode,
            healthy=False,
            fallback_reason=f"unsafe_filesystem:{fs}",
            filesystem=fs,
            probe_ms=elapsed_ms,
        )

    if run_live_probe:
        ok, err_reason = _run_wal_lock_probe(target_dir)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if not ok:
            return WalProbeResult(
                wal_mode=False,
                journal_mode="DELETE",
                requested_mode=mode,
                healthy=False,
                fallback_reason=err_reason or "wal_probe_failed",
                filesystem=fs,
                probe_ms=elapsed_ms,
            )
    else:
        elapsed_ms = (time.perf_counter() - started) * 1000.0

    return WalProbeResult(
        wal_mode=True,
        journal_mode="WAL",
        requested_mode=mode,
        healthy=True,
        fallback_reason="",
        filesystem=fs,
        probe_ms=elapsed_ms,
    )


def apply_journal_mode_safely(
    connection: sqlite3.Connection,
    probe: WalProbeResult,
    *,
    read_only: bool = False,
) -> WalProbeResult:
    """Apply the probed journal mode (and safe DELETE fallback pragmas) to a connection."""
    if read_only:
        timeout_ms = 3000 if probe.wal_mode else 10000
        try:
            connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
        except sqlite3.Error:
            pass
        return probe

    if probe.wal_mode:
        try:
            row = connection.execute("PRAGMA journal_mode=WAL").fetchone()
            actual = str(row[0] if row else "").strip().upper()
            if actual == "WAL":
                return probe
            # WAL silently rejected by filesystem/driver -> fall back cleanly
            probe = WalProbeResult(
                wal_mode=False,
                journal_mode="DELETE",
                requested_mode=probe.requested_mode,
                healthy=False,
                fallback_reason=f"pragma_wal_returned_{actual or 'unknown'}",
                filesystem=probe.filesystem,
                probe_ms=probe.probe_ms,
            )
        except sqlite3.Error as exc:
            log_sqlite_io_troubleshooting(exc, context="enable_wal")
            probe = WalProbeResult(
                wal_mode=False,
                journal_mode="DELETE",
                requested_mode=probe.requested_mode,
                healthy=False,
                fallback_reason=f"wal_enable_error:{type(exc).__name__}",
                filesystem=probe.filesystem,
                probe_ms=probe.probe_ms,
            )

    # DELETE fallback (or explicit delete): checkpoint existing WAL cleanly first.
    try:
        cur_row = connection.execute("PRAGMA journal_mode").fetchone()
        cur_mode = str(cur_row[0] if cur_row else "").strip().upper()
        if cur_mode == "WAL":
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA busy_timeout=10000")
    except sqlite3.Error as exc:
        log_sqlite_io_troubleshooting(exc, context="fallback_delete")
    return probe


def configure_sidecar_wal_connection(connection: sqlite3.Connection, db_path: str | Path) -> WalProbeResult:
    """Probe and configure WAL (or safe DELETE fallback) on a sidecar SQLite DB."""
    probe = probe_sqlite_wal_safety(db_path, requested_mode="auto")
    applied = apply_journal_mode_safely(connection, probe)
    if applied.wal_mode:
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=3000")
        connection.execute("PRAGMA wal_autocheckpoint=500")
    connection.execute("PRAGMA temp_store=MEMORY")
    return applied


def log_sqlite_io_troubleshooting(exc: BaseException, *, context: str = "") -> None:
    """Emit rate-limited Chinese troubleshooting guidance on SQLite I/O or lock errors."""
    global _LAST_TROUBLESHOOT_LOG_TS
    msg = str(exc or "").lower()
    if not any(tok in msg for tok in ("disk i/o", "ioerr", "cantopen", "locked", "readonly", "busy")):
        return
    now = time.monotonic()
    with _TROUBLESHOOT_LOCK:
        if now - _LAST_TROUBLESHOOT_LOG_TS < _TROUBLESHOOT_COOLDOWN_SECONDS:
            return
        _LAST_TROUBLESHOOT_LOG_TS = now
    logger.warning(
        "[MemoryCompanion] SQLite 存储读写异常（%s）：%s。"
        "排查建议：① 若运行在 Docker/WSL/NAS 共享目录，请确认已启用 sqlite_journal_mode=auto 或改为 delete；"
        "② 检查杀毒软件/网盘同步工具是否占用 -wal/-shm 文件；③ 确认数据目录权限与剩余磁盘空间充足。",
        context or "sqlite",
        clean_text(exc, 240),
    )

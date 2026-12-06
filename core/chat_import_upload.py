"""Chunked large-file upload session manager & ``data/`` whitelist path guard.

Handles:
1. Configurable upload size limit (``historical_chat_import.max_upload_mb``,
   default 32 MiB, range 8–128 MiB).
2. Controlled chunked upload sessions (``init`` / ``chunk`` / ``complete`` /
   ``abort``) with per-chunk <= 4 MiB enforcement, SHA-256 verification,
   automatic TTL cleanup, and Windows-safe zero-handle-leak directory removal.
3. Strict ``Path.resolve()`` + ``is_relative_to(allowed_root)`` local-file
   direct-read guard rejecting ``..``, absolute paths, and symlink escapes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from .models import clean_text, utc_now


DEFAULT_MAX_UPLOAD_MB = 32
MIN_MAX_UPLOAD_MB = 8
MAX_MAX_UPLOAD_MB = 128

CHUNK_THRESHOLD_BYTES = 4 * 1024 * 1024  # > 4 MiB triggers automatic chunked upload
DEFAULT_CHUNK_BYTES = 3 * 1024 * 1024    # 3 MiB raw == exact 4.00 MiB base64 JSON payload
MIN_CHUNK_BYTES = 1024                   # 1 KiB lower bound for tests/custom callers
MAX_CHUNK_BYTES = 4 * 1024 * 1024        # Hard per-chunk raw ceiling (<= 4 MiB)

SESSION_TTL_SECONDS = 3600
MAX_ACTIVE_SESSIONS = 16
STREAM_COPY_BLOCK_BYTES = 65_536

SUPPORTED_IMPORT_EXTENSIONS = frozenset({".txt", ".log", ".md", ".json"})
TELEGRAM_HTML_EXPORT_HINT = (
    "检测到 HTML 文件（Telegram Desktop 默认导出格式为 HTML，暂不支持直接解析）；"
    "请在 Telegram Desktop 导出聊天记录时将「格式 (Format)」切换为「机读 JSON (Machine-readable JSON)」，"
    "然后导入生成的 result.json 文件"
)
_BLOCKED_NON_INBOX_PREFIXES = frozenset(
    {
        "backups",
        "backup",
        "audit",
        "portable_exports",
        "exports",
        "logs",
        "cache",
        "tmp",
        "temp",
    }
)

_SESSION_ID_RE = re.compile(r"^chunkup_[0-9a-f]{24}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WIN_RETRY_DELAYS = (0.02, 0.05, 0.12, 0.25)


class LocalImportSecurityError(PermissionError):
    """Raised when a local import path attempts traversal, absolute access, or symlink escape."""


@dataclass(slots=True)
class AssembledUpload:
    session_id: str
    path: Path
    filename: str
    total_bytes: int
    sha256: str
    base_year: int
    chat_id: str


def clamp_max_upload_mb(raw: Any, *, default: int = DEFAULT_MAX_UPLOAD_MB) -> int:
    """Coerce and clamp ``historical_chat_import.max_upload_mb`` into [8, 128]."""
    if isinstance(raw, bool) or raw is None:
        return int(default)
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return int(default)
    return max(MIN_MAX_UPLOAD_MB, min(MAX_MAX_UPLOAD_MB, value))


def validate_max_upload_mb(raw: Any) -> int:
    """Strictly validate ``historical_chat_import.max_upload_mb`` for config updates."""
    if isinstance(raw, bool) or raw is None:
        raise ValueError(
            f"历史聊天导入单文件大小上限必须在 {MIN_MAX_UPLOAD_MB} 到 {MAX_MAX_UPLOAD_MB} MiB 之间"
        )
    try:
        numeric = float(str(raw).strip())
        value = int(numeric)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"历史聊天导入单文件大小上限必须为整数（{MIN_MAX_UPLOAD_MB}–{MAX_MAX_UPLOAD_MB} MiB）"
        ) from exc
    if not math.isfinite(numeric) or numeric != value:
        raise ValueError(
            f"历史聊天导入单文件大小上限必须为整数（{MIN_MAX_UPLOAD_MB}–{MAX_MAX_UPLOAD_MB} MiB）"
        )
    if value < MIN_MAX_UPLOAD_MB or value > MAX_MAX_UPLOAD_MB:
        raise ValueError(
            f"历史聊天导入单文件大小上限必须在 {MIN_MAX_UPLOAD_MB} 到 {MAX_MAX_UPLOAD_MB} MiB 之间"
        )
    return value


def rmtree_win_safe(path: Path) -> bool:
    """Remove a directory tree with short exponential backoff for transient Windows locks."""
    if not path.exists() and not path.is_symlink():
        return False
    last_exc: OSError | None = None
    for attempt in range(len(_WIN_RETRY_DELAYS) + 1):
        try:
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)
            else:
                shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            last_exc = exc
            if attempt < len(_WIN_RETRY_DELAYS):
                time.sleep(_WIN_RETRY_DELAYS[attempt])
    if last_exc is not None:
        raise last_exc
    return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(data)
    for attempt in range(len(_WIN_RETRY_DELAYS) + 1):
        try:
            os.replace(tmp, path)
            return
        except OSError:
            if attempt < len(_WIN_RETRY_DELAYS):
                time.sleep(_WIN_RETRY_DELAYS[attempt])
            else:
                tmp.unlink(missing_ok=True)
                raise


def _normalize_sha256(raw: Any, *, field_name: str = "sha256") -> str:
    text = clean_text(raw, 128).lower()
    if not text:
        return ""
    if not _SHA256_HEX_RE.fullmatch(text):
        raise ValueError(f"{field_name} 格式无效，应为 64 位十六进制 SHA-256 摘要")
    return text


def validate_import_extension(suffix: str) -> None:
    """Validate an import file extension, giving actionable Chinese guidance for Telegram HTML."""
    lowered = str(suffix or "").lower()
    if lowered in {".html", ".htm"}:
        raise ValueError(TELEGRAM_HTML_EXPORT_HINT)
    if lowered not in SUPPORTED_IMPORT_EXTENSIONS:
        raise ValueError("仅支持 TXT、LOG、Markdown、QQChatExporter JSON 或 Telegram Desktop result.json 文件")


def _validate_filename(filename: str) -> str:
    safe_name = Path(str(filename or "conversation.txt")).name
    if not safe_name or safe_name in {".", ".."}:
        raise ValueError("文件名无效")
    validate_import_extension(Path(safe_name).suffix.lower())
    return safe_name


def _validate_base_year(raw: Any) -> int:
    try:
        year = int(raw or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("缺失年份起点必须是整数") from exc
    if year and not 1970 <= year <= 2200:
        raise ValueError("缺失年份起点必须在 1970 到 2200 之间")
    return year


class LocalImportPathGuard:
    """Enforces ``historical_chat_imports/inbox`` whitelist direct-read security."""

    def __init__(self, allowed_root: Path, *, inbox_subdir: str = "historical_chat_imports/inbox") -> None:
        base_dir = Path(allowed_root).expanduser()
        sub_parts = [part for part in str(inbox_subdir or "").replace("\\", "/").split("/") if part and part != "."]
        self.data_root = base_dir
        self.inbox_dir = base_dir.joinpath(*sub_parts) if sub_parts else base_dir
        self.allowed_root = self.inbox_dir
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def _resolved_allowed_root(self) -> Path:
        return self.inbox_dir.resolve(strict=False)

    @staticmethod
    def _clean_relative_input(raw_path: Any) -> str:
        raw = str(raw_path or "").strip()
        while len(raw) >= 2 and (
            (raw[0] == raw[-1] and raw[0] in {'"', "'"})
            or (raw[0] == "“" and raw[-1] == "”")
            or (raw[0] == "‘" and raw[-1] == "’")
        ):
            raw = raw[1:-1].strip()
        if not raw:
            raise ValueError("请填写白名单导入目录（historical_chat_imports/inbox）内的相对文件路径")
        if "\x00" in raw or any(ord(ch) < 32 for ch in raw):
            raise LocalImportSecurityError("路径包含非法控制字符，已拒绝访问")
        lower = raw.lower()
        if lower.startswith("file://"):
            raise LocalImportSecurityError("本地直读仅接受白名单目录内的相对路径，禁止使用 file:// 绝对路径")
        if raw.startswith("~"):
            raise LocalImportSecurityError("本地直读仅接受白名单目录内的相对路径，禁止使用用户主目录路径")
        if raw.startswith("/") or raw.startswith("\\") or _WINDOWS_DRIVE_RE.match(raw):
            raise LocalImportSecurityError("本地直读仅接受白名单目录内的相对路径，禁止使用绝对路径")
        normalized = raw.replace("\\", "/")
        if normalized.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized):
            raise LocalImportSecurityError("本地直读仅接受白名单目录内的相对路径，禁止使用绝对路径")
        posix = PurePosixPath(normalized)
        parts = [part for part in posix.parts if part not in {"", "."}]
        if not parts:
            raise ValueError("请填写白名单导入目录（historical_chat_imports/inbox）内的相对文件路径")
        if any(part == ".." for part in parts):
            raise LocalImportSecurityError("检测到路径穿越（..），已拒绝访问白名单目录之外的文件")
        if any(_WINDOWS_DRIVE_RE.match(part) or ":" in part for part in parts):
            raise LocalImportSecurityError("路径包含非法盘符或冒号分段，已拒绝访问")
        return "/".join(parts)

    def resolve_file(self, raw_path: Any, *, max_upload_bytes: int) -> Path:
        """Resolve a user-supplied relative path strictly within ``historical_chat_imports/inbox``."""
        rel_posix = self._clean_relative_input(raw_path)
        parts = rel_posix.split("/")
        inbox_resolved = self._resolved_allowed_root()
        first_lower = parts[0].lower()

        if first_lower == "historical_chat_imports":
            if len(parts) >= 3 and parts[1].lower() == "inbox":
                parts = parts[2:]
            else:
                raise LocalImportSecurityError(
                    "禁止直接读取插件内部暂存目录；请将导出文件放入专用目录 historical_chat_imports/inbox 后填写相对路径"
                )
        elif first_lower in _BLOCKED_NON_INBOX_PREFIXES:
            raise LocalImportSecurityError(
                "本地直读白名单仅限专用导入目录 historical_chat_imports/inbox，禁止访问备份、日志或其他数据目录"
            )

        candidate = inbox_resolved.joinpath(*parts)

        # First non-strict resolve catches even dangling symlinks / junctions pointing outside inbox.
        try:
            resolved_probe = candidate.resolve(strict=False)
        except OSError as exc:
            raise LocalImportSecurityError(f"路径无法安全解析：{clean_text(exc, 120)}") from exc
        if not resolved_probe.is_relative_to(inbox_resolved):
            raise LocalImportSecurityError("禁止访问白名单导入目录之外的路径（符号链接逃逸已拦截）")

        suffix_hint = Path(parts[-1]).suffix.lower()
        if suffix_hint in {".html", ".htm"}:
            raise ValueError(TELEGRAM_HTML_EXPORT_HINT)

        if not candidate.exists():
            raise ValueError(
                f"白名单导入目录内未找到文件“{rel_posix}”；请将导出文件放到专用目录 {self.inbox_dir} 后填写相对路径"
            )

        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise LocalImportSecurityError(f"路径解析失败：{clean_text(exc, 120)}") from exc
        if not resolved.is_relative_to(inbox_resolved):
            raise LocalImportSecurityError("禁止访问白名单导入目录之外的路径（符号链接越权已拦截）")

        if resolved == inbox_resolved or not resolved.is_file():
            raise ValueError("本地直读路径必须指向具体文件，不能是目录")

        validate_import_extension(resolved.suffix.lower())

        size = resolved.stat().st_size
        if size <= 0:
            raise ValueError("本地导入文件为空")
        max_bytes = max(1, int(max_upload_bytes))
        if size > max_bytes:
            limit_mb = max(1, round(max_bytes / (1024 * 1024)))
            actual_mb = size / (1024 * 1024)
            raise ValueError(
                f"本地文件大小（{actual_mb:.1f} MiB）超过当前上限 {limit_mb} MiB；"
                "请在「设置 → 历史聊天导入」中调大单文件上限（最大 128 MiB）后重试"
            )
        return resolved


class ChunkedUploadManager:
    """Manages server-side chunked upload sessions inside a controlled temp root."""

    def __init__(self, session_root: Path, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self.session_root = Path(session_root)
        self.session_root.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = max(60, int(ttl_seconds))
        self._lock = threading.RLock()
        self._finalizing_sessions: set[str] = set()

    def _session_dir(self, session_id: str) -> Path:
        normalized = clean_text(session_id, 64)
        if not _SESSION_ID_RE.fullmatch(normalized):
            raise ValueError("分片上传会话 ID 无效")
        return self.session_root / normalized

    @staticmethod
    def _parse_iso_utc(raw: Any) -> datetime | None:
        text = clean_text(raw, 80)
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def cleanup_expired_sessions(self) -> int:
        """Delete expired or orphaned chunk sessions (skipping active finalizations)."""
        removed = 0
        if not self.session_root.is_dir():
            return 0
        now = datetime.now(tz=timezone.utc)
        with self._lock:
            children = list(self.session_root.iterdir())
            for child in children:
                if not child.is_dir() or child.name in self._finalizing_sessions:
                    continue
                meta_path = child / "session.json"
                expired = False
                if meta_path.is_file():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        expires_at = self._parse_iso_utc(meta.get("expires_at"))
                        if expires_at is not None and expires_at <= now:
                            expired = True
                    except Exception:
                        try:
                            age = time.time() - child.stat().st_mtime
                            expired = age >= self.ttl_seconds
                        except OSError:
                            expired = False
                else:
                    try:
                        age = time.time() - child.stat().st_mtime
                        expired = age >= self.ttl_seconds
                    except OSError:
                        expired = False
                if expired:
                    try:
                        if rmtree_win_safe(child):
                            removed += 1
                    except OSError:
                        continue
        return removed

    def _read_session_meta(self, session_dir: Path) -> dict[str, Any]:
        meta_path = session_dir / "session.json"
        if not meta_path.is_file():
            raise ValueError("分片上传会话不存在或已过期，请重新选择文件上传")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("分片上传会话元数据损坏，请重新上传") from exc
        if not isinstance(meta, dict):
            raise ValueError("分片上传会话元数据损坏，请重新上传")
        expires_at = self._parse_iso_utc(meta.get("expires_at"))
        if expires_at is not None and expires_at <= datetime.now(tz=timezone.utc):
            rmtree_win_safe(session_dir)
            raise ValueError("分片上传会话已超时清理，请重新上传")
        return meta

    @staticmethod
    def _expected_chunk_length(total_bytes: int, chunk_size: int, total_chunks: int, chunk_index: int) -> int:
        if chunk_index < total_chunks - 1:
            return chunk_size
        remainder = total_bytes - chunk_index * chunk_size
        return remainder

    @staticmethod
    def _received_chunk_indices(chunks_dir: Path, total_chunks: int) -> list[int]:
        if not chunks_dir.is_dir():
            return []
        found: list[int] = []
        for idx in range(total_chunks):
            if (chunks_dir / f"{idx:06d}.part").is_file():
                found.append(idx)
        return found

    def init_session(
        self,
        *,
        filename: str,
        total_bytes: int,
        max_upload_bytes: int,
        chunk_size: int | None = None,
        file_sha256: str = "",
        base_year: int = 0,
        chat_id: str = "",
    ) -> dict[str, Any]:
        safe_name = _validate_filename(filename)
        year = _validate_base_year(base_year)
        expected_file_sha = _normalize_sha256(file_sha256, field_name="file_sha256")
        clean_chat_id = clean_text(chat_id, 120)

        try:
            total = int(total_bytes)
        except (TypeError, ValueError) as exc:
            raise ValueError("total_bytes 必须是正整数") from exc
        if total <= 0:
            raise ValueError("上传文件为空")
        max_bytes = max(1, int(max_upload_bytes))
        if total > max_bytes:
            limit_mb = max(1, round(max_bytes / (1024 * 1024)))
            raise ValueError(
                f"对话文件大小（{total / (1024 * 1024):.1f} MiB）超过当前上限 {limit_mb} MiB；"
                "请在「设置 → 历史聊天导入」中调大单文件上限（最大 128 MiB），或改用本地白名单路径直读"
            )

        if chunk_size is None or int(chunk_size or 0) <= 0:
            resolved_chunk = DEFAULT_CHUNK_BYTES
        else:
            try:
                requested = int(chunk_size)
            except (TypeError, ValueError) as exc:
                raise ValueError("chunk_size 必须是正整数") from exc
            if requested > MAX_CHUNK_BYTES:
                raise ValueError(f"单片大小不能超过 {MAX_CHUNK_BYTES // (1024 * 1024)} MiB")
            resolved_chunk = max(MIN_CHUNK_BYTES, min(MAX_CHUNK_BYTES, requested))

        total_chunks = max(1, math.ceil(total / resolved_chunk))
        self.session_root.mkdir(parents=True, exist_ok=True)

        with self._lock:
            self.cleanup_expired_sessions()
            active = [child for child in self.session_root.iterdir() if child.is_dir()]
            if len(active) >= MAX_ACTIVE_SESSIONS:
                raise ValueError("同时进行的分片上传会话过多，请稍候或取消旧上传后重试")

            try:
                usage = shutil.disk_usage(self.session_root)
                needed = total * 2 + 16 * 1024 * 1024
                if usage.free < needed:
                    raise ValueError("磁盘剩余空间不足，无法暂存大文件分片")
            except OSError:
                pass

            session_id = "chunkup_" + secrets.token_hex(12)
            session_dir = self.session_root / session_id
            chunks_dir = session_dir / "chunks"
            chunks_dir.mkdir(parents=True, exist_ok=True)

            now = datetime.now(tz=timezone.utc)
            expires_at = (now + timedelta(seconds=self.ttl_seconds)).isoformat(timespec="seconds")
            meta = {
                "session_id": session_id,
                "filename": safe_name,
                "total_bytes": total,
                "chunk_size": resolved_chunk,
                "total_chunks": total_chunks,
                "max_upload_bytes": max_bytes,
                "file_sha256": expected_file_sha,
                "base_year": year,
                "chat_id": clean_chat_id,
                "created_at": utc_now(),
                "expires_at": expires_at,
            }
            _atomic_write_json(session_dir / "session.json", meta)

        return {
            "session_id": session_id,
            "filename": safe_name,
            "total_bytes": total,
            "chunk_size": resolved_chunk,
            "total_chunks": total_chunks,
            "max_upload_bytes": max_bytes,
            "received_chunks": [],
            "expires_at": expires_at,
        }

    def write_chunk(
        self,
        *,
        session_id: str,
        chunk_index: int,
        chunk_bytes: bytes,
        chunk_sha256: str = "",
    ) -> dict[str, Any]:
        session_dir = self._session_dir(session_id)
        expected_sha = _normalize_sha256(chunk_sha256, field_name="chunk_sha256")
        if not isinstance(chunk_bytes, (bytes, bytearray)):
            raise ValueError("分片内容无效")
        raw_bytes = bytes(chunk_bytes)
        if not raw_bytes:
            raise ValueError("分片内容为空")
        if len(raw_bytes) > MAX_CHUNK_BYTES:
            raise ValueError(f"单片大小超出上限（最大 {MAX_CHUNK_BYTES // (1024 * 1024)} MiB）")

        try:
            index = int(chunk_index)
        except (TypeError, ValueError) as exc:
            raise ValueError("chunk_index 必须是整数") from exc

        with self._lock:
            if session_dir.name in self._finalizing_sessions:
                raise ValueError("该分片上传会话正在合并校验中，请稍候")
            meta = self._read_session_meta(session_dir)
            total_bytes = int(meta["total_bytes"])
            chunk_size = int(meta["chunk_size"])
            total_chunks = int(meta["total_chunks"])
            max_upload_bytes = int(meta["max_upload_bytes"])
            if index < 0 or index >= total_chunks:
                raise ValueError(f"分片索引越界：index={index}，总分片数={total_chunks}")

            expected_len = self._expected_chunk_length(total_bytes, chunk_size, total_chunks, index)
            if len(raw_bytes) != expected_len:
                raise ValueError(
                    f"分片 {index} 长度不匹配：预期 {expected_len} 字节，实际 {len(raw_bytes)} 字节"
                )
            if total_bytes > max_upload_bytes:
                raise ValueError("上传总大小超出允许上限")

            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if expected_sha and actual_sha != expected_sha:
                raise ValueError(f"分片 {index} SHA-256 校验失败，请重试上传")

            chunks_dir = session_dir / "chunks"
            chunks_dir.mkdir(parents=True, exist_ok=True)
            part_path = chunks_dir / f"{index:06d}.part"
            tmp_path = chunks_dir / f".{index:06d}.{secrets.token_hex(4)}.tmp"
            try:
                with tmp_path.open("wb") as handle:
                    handle.write(raw_bytes)
                os.replace(tmp_path, part_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            received = self._received_chunk_indices(chunks_dir, total_chunks)
            received_bytes = sum(
                self._expected_chunk_length(total_bytes, chunk_size, total_chunks, idx)
                for idx in received
            )
            return {
                "session_id": meta["session_id"],
                "chunk_index": index,
                "chunk_bytes": len(raw_bytes),
                "chunk_sha256": actual_sha,
                "received_chunks": received,
                "received_bytes": received_bytes,
                "total_bytes": total_bytes,
                "total_chunks": total_chunks,
                "complete_ready": len(received) == total_chunks,
            }

    @contextmanager
    def finalize_session(
        self,
        *,
        session_id: str,
        file_sha256: str = "",
        max_upload_bytes: int | None = None,
        base_year: int | None = None,
        chat_id: str | None = None,
    ) -> Iterator[AssembledUpload]:
        """Assemble chunks in order, verify SHA-256, yield path, and clean up chunks only after success."""
        session_dir = self._session_dir(session_id)
        session_key = session_dir.name
        provided_sha = _normalize_sha256(file_sha256, field_name="file_sha256")
        with self._lock:
            if session_key in self._finalizing_sessions:
                raise ValueError("该分片上传会话正在合并解析中，请勿重复提交")
            meta = self._read_session_meta(session_dir)
            self._finalizing_sessions.add(session_key)

        cleanup_session_dir = False
        assembled_path: Path | None = None
        try:
            total_bytes = int(meta["total_bytes"])
            chunk_size = int(meta["chunk_size"])
            total_chunks = int(meta["total_chunks"])
            effective_max = int(max_upload_bytes) if max_upload_bytes is not None else int(meta["max_upload_bytes"])
            if total_bytes > effective_max:
                cleanup_session_dir = True
                limit_mb = max(1, round(effective_max / (1024 * 1024)))
                raise ValueError(f"上传文件超出当前上限（{limit_mb} MiB），已清理临时分片")

            init_sha = clean_text(meta.get("file_sha256"), 128).lower()
            if init_sha and provided_sha and init_sha != provided_sha:
                raise ValueError("初始化与完成阶段提供的文件 SHA-256 不一致")
            expected_sha = provided_sha or init_sha

            chunks_dir = session_dir / "chunks"
            missing = [
                idx for idx in range(total_chunks) if not (chunks_dir / f"{idx:06d}.part").is_file()
            ]
            if missing:
                sample = "、".join(str(idx) for idx in missing[:5])
                raise ValueError(f"仍有 {len(missing)} 个分片未上传完成（缺失分片：{sample}）")

            safe_name = str(meta["filename"])
            suffix = Path(safe_name).suffix.lower()
            assembled_path = session_dir / f"assembled{suffix}"
            hasher = hashlib.sha256()
            written_total = 0

            with assembled_path.open("wb") as out_handle:
                for idx in range(total_chunks):
                    part_path = chunks_dir / f"{idx:06d}.part"
                    expected_len = self._expected_chunk_length(total_bytes, chunk_size, total_chunks, idx)
                    part_written = 0
                    with part_path.open("rb") as in_handle:
                        while True:
                            block = in_handle.read(STREAM_COPY_BLOCK_BYTES)
                            if not block:
                                break
                            out_handle.write(block)
                            hasher.update(block)
                            part_written += len(block)
                            written_total += len(block)
                            if written_total > effective_max:
                                raise ValueError("合并后的文件大小超出允许上限")
                    if part_written != expected_len:
                        raise ValueError(
                            f"分片 {idx} 完整性校验失败：预期 {expected_len} 字节，实际 {part_written} 字节"
                        )

            if written_total != total_bytes:
                raise ValueError(
                    f"文件合并大小不匹配：预期 {total_bytes} 字节，实际 {written_total} 字节"
                )
            actual_sha = hasher.hexdigest()
            if expected_sha and actual_sha != expected_sha:
                raise ValueError("完整文件 SHA-256 校验失败，已保留已上传分片以便校验重试或重传")

            resolved_year = _validate_base_year(base_year) if base_year is not None else int(meta.get("base_year") or 0)
            resolved_chat_id = (
                clean_text(chat_id, 120) if chat_id is not None else clean_text(meta.get("chat_id"), 120)
            )
            yield AssembledUpload(
                session_id=str(meta["session_id"]),
                path=assembled_path,
                filename=safe_name,
                total_bytes=written_total,
                sha256=actual_sha,
                base_year=resolved_year,
                chat_id=resolved_chat_id,
            )
            cleanup_session_dir = True
        finally:
            try:
                if cleanup_session_dir:
                    rmtree_win_safe(session_dir)
                elif assembled_path is not None:
                    try:
                        assembled_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            finally:
                with self._lock:
                    self._finalizing_sessions.discard(session_key)

    def abort_session(self, session_id: str) -> dict[str, Any]:
        session_dir = self._session_dir(session_id)
        with self._lock:
            if session_dir.name in self._finalizing_sessions:
                raise ValueError("该分片上传会话正在合并解析中，请稍候再取消")
            existed = rmtree_win_safe(session_dir)
            self.cleanup_expired_sessions()
        return {
            "session_id": session_dir.name,
            "aborted": True,
            "existed": existed,
        }

"""Secure storage and validation for customizable panel brand icons.

MIT License — clean-room module for Memory Companion panel branding.
Persists a single validated raster icon (PNG/JPEG/WEBP/GIF) strictly inside
the plugin's data directory via atomic temp-file + os.replace().
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

BRAND_ICON_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB raw decoded cap
BRAND_ICON_MAX_EDGE = 256
BRAND_ICON_MAX_PIXELS = 16_000_000
BRAND_ICON_MAX_GIF_FRAMES = 60
BRAND_ICON_BASENAME = "panel_brand_icon"

# Allowed raster extensions & canonical MIME types (SVG/HTML strictly forbidden).
EXT_TO_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MIME_TO_EXT: dict[str, str] = {mime: ext for ext, mime in EXT_TO_MIME.items()}

_DATA_URL_RE = re.compile(
    r"^\s*data:(image/(?:png|jpeg|jpg|webp|gif))\s*;\s*base64\s*,([A-Za-z0-9+/=\s]+)\s*$",
    re.IGNORECASE,
)

_FORBIDDEN_MARKUP_SNIPPETS = (
    b"<svg",
    b"<?xml",
    b"<!doctype",
    b"<html",
    b"<script",
    b"javascript:",
)

try:  # Pillow is optional; validated raw bytes work cleanly if absent.
    from PIL import Image, ImageOps

    _HAS_PIL = True
except Exception:  # pragma: no cover - optional dependency fallback
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    _HAS_PIL = False


class BrandIconValidationError(ValueError):
    """Structured validation error raised on invalid/unsafe icon payloads."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)


@dataclass(frozen=True)
class ValidatedBrandIcon:
    data: bytes
    mime: str
    ext: str


@dataclass(frozen=True)
class StoredBrandIcon:
    data: bytes
    mime: str
    ext: str
    size: int
    updated_at: str
    etag: str


def detect_raster_magic(raw: bytes) -> tuple[str, str] | None:
    """Return (mime, ext) iff raw bytes start with valid PNG/JPEG/WEBP/GIF magic."""
    if not raw or len(raw) < 8:
        return None
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", ".gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def _contains_forbidden_markup_prefix(raw: bytes) -> bool:
    head = raw[:512].lstrip(b" \t\r\n\xef\xbb\xbf").lower()
    return any(head.startswith(prefix) or prefix in head for prefix in _FORBIDDEN_MARKUP_SNIPPETS)


def _contains_polyglot_script_marker(raw: bytes) -> bool:
    lower = raw.lower()
    return b"<script" in lower or b"<svg" in lower or b"</script>" in lower


def decode_brand_icon_data_url(data_url: str) -> bytes:
    """Decode and bound a base64 raster data URL (rejecting SVG/HTML/oversize)."""
    if not isinstance(data_url, str) or not data_url.strip():
        raise BrandIconValidationError(
            "brand_icon_empty",
            "请先选择要上传的图标图片。",
            status=400,
        )
    stripped = data_url.strip()
    # Reject obviously oversized payloads before regex/base64 decoding.
    max_b64_chars = ((BRAND_ICON_MAX_BYTES * 4) // 3) + 256
    if len(stripped) > max_b64_chars:
        raise BrandIconValidationError(
            "brand_icon_too_large",
            "图标文件超过 2 MB 上限，请压缩或裁剪后再上传。",
            status=413,
        )
    match = _DATA_URL_RE.match(stripped)
    if not match:
        raise BrandIconValidationError(
            "brand_icon_unsupported_format",
            "仅支持 PNG、JPEG、WEBP 或 GIF 图片格式，不支持 SVG 或 HTML。",
            status=400,
        )
    b64_payload = re.sub(r"\s+", "", match.group(2))
    if not b64_payload:
        raise BrandIconValidationError(
            "brand_icon_empty",
            "图标内容为空，请重新选择图片。",
            status=400,
        )
    try:
        raw = base64.b64decode(b64_payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BrandIconValidationError(
            "brand_icon_invalid_base64",
            "图标 Base64 编码损坏，请重新选择图片。",
            status=400,
        ) from exc
    if not raw:
        raise BrandIconValidationError(
            "brand_icon_empty",
            "图标内容为空，请重新选择图片。",
            status=400,
        )
    if len(raw) > BRAND_ICON_MAX_BYTES:
        raise BrandIconValidationError(
            "brand_icon_too_large",
            "图标文件超过 2 MB 上限，请压缩或裁剪后再上传。",
            status=413,
        )
    return raw


def validate_and_normalize_brand_icon(
    raw: bytes,
    *,
    max_edge: int = BRAND_ICON_MAX_EDGE,
    use_pillow: bool = True,
) -> ValidatedBrandIcon:
    """Validate magic bytes, block SVG/HTML/polyglots, and cleanly normalize pixels."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
        raise BrandIconValidationError(
            "brand_icon_empty",
            "图标内容为空，请重新选择图片。",
            status=400,
        )
    payload = bytes(raw)
    if len(payload) > BRAND_ICON_MAX_BYTES:
        raise BrandIconValidationError(
            "brand_icon_too_large",
            "图标文件超过 2 MB 上限，请压缩或裁剪后再上传。",
            status=413,
        )
    if _contains_forbidden_markup_prefix(payload):
        raise BrandIconValidationError(
            "brand_icon_unsupported_format",
            "检测到非位图或脚本标记，仅支持 PNG、JPEG、WEBP、GIF。",
            status=400,
        )
    magic = detect_raster_magic(payload)
    if magic is None:
        raise BrandIconValidationError(
            "brand_icon_unsupported_format",
            "文件头校验未通过：仅支持真实 PNG、JPEG、WEBP 或 GIF 图片。",
            status=400,
        )
    mime, ext = magic

    if use_pillow and _HAS_PIL and Image is not None and ImageOps is not None:
        return _normalize_with_pillow(payload, mime, ext, max_edge=max_edge)

    # Fallback when Pillow is absent: enforce extra anti-polyglot check on raw bytes.
    if _contains_polyglot_script_marker(payload):
        raise BrandIconValidationError(
            "brand_icon_invalid_image",
            "图片包含异常脚本特征，已拒绝保存。",
            status=400,
        )
    return ValidatedBrandIcon(data=payload, mime=mime, ext=ext)


def _normalize_with_pillow(
    payload: bytes,
    magic_mime: str,
    magic_ext: str,
    *,
    max_edge: int,
) -> ValidatedBrandIcon:
    assert Image is not None and ImageOps is not None
    expected_formats = {
        "image/png": "PNG",
        "image/jpeg": "JPEG",
        "image/webp": "WEBP",
        "image/gif": "GIF",
    }
    expected_fmt = expected_formats[magic_mime]
    prev_max_pixels = getattr(Image, "MAX_IMAGE_PIXELS", None)
    try:
        Image.MAX_IMAGE_PIXELS = BRAND_ICON_MAX_PIXELS
        with Image.open(BytesIO(payload)) as probe:
            actual_fmt = str(probe.format or "").upper()
            if actual_fmt != expected_fmt:
                raise BrandIconValidationError(
                    "brand_icon_invalid_image",
                    "图片内容与文件头不匹配，请重新导出后再上传。",
                    status=400,
                )
            width, height = probe.size
            if width <= 0 or height <= 0 or width * height > BRAND_ICON_MAX_PIXELS:
                raise BrandIconValidationError(
                    "brand_icon_invalid_dimensions",
                    "图片尺寸异常或过大，请裁剪后再上传。",
                    status=400,
                )
            is_animated_gif = (
                actual_fmt == "GIF"
                and bool(getattr(probe, "is_animated", False))
                and int(getattr(probe, "n_frames", 1) or 1) > 1
            )
            if is_animated_gif:
                n_frames = int(getattr(probe, "n_frames", 1) or 1)
                if n_frames > BRAND_ICON_MAX_GIF_FRAMES:
                    raise BrandIconValidationError(
                        "brand_icon_too_many_frames",
                        f"GIF 动图帧数过多（最多支持 {BRAND_ICON_MAX_GIF_FRAMES} 帧）。",
                        status=400,
                    )
                if _contains_polyglot_script_marker(payload):
                    raise BrandIconValidationError(
                        "brand_icon_invalid_image",
                        "GIF 包含异常脚本标记，已拒绝保存。",
                        status=400,
                    )
                for idx in range(n_frames):
                    probe.seek(idx)
                    probe.load()
                if max(width, height) <= max_edge:
                    return ValidatedBrandIcon(data=payload, mime="image/gif", ext=".gif")
                frames: list[Any] = []
                durations: list[int] = []
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
                for idx in range(n_frames):
                    probe.seek(idx)
                    frame = probe.convert("RGBA")
                    frame.thumbnail((max_edge, max_edge), resample)
                    frames.append(frame)
                    durations.append(max(20, int(probe.info.get("duration", 80) or 80)))
                out = BytesIO()
                frames[0].save(
                    out,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=int(probe.info.get("loop", 0) or 0),
                    disposal=2,
                    optimize=False,
                )
                normalized = out.getvalue()
                if len(normalized) > BRAND_ICON_MAX_BYTES:
                    raise BrandIconValidationError(
                        "brand_icon_too_large",
                        "处理后的 GIF 超过 2 MB 上限，请改用静态图或裁剪后重试。",
                        status=413,
                    )
                return ValidatedBrandIcon(data=normalized, mime="image/gif", ext=".gif")

            # Static PNG / JPEG / WEBP / single-frame GIF: strip EXIF/polyglots via clean re-encode.
            img = ImageOps.exif_transpose(probe)
            img.load()
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
            if max(img.size) > max_edge:
                img = img.copy()
                img.thumbnail((max_edge, max_edge), resample)

            out = BytesIO()
            if actual_fmt == "JPEG":
                rgb = img.convert("RGB")
                rgb.save(out, format="JPEG", quality=92, optimize=True)
                out_mime, out_ext = "image/jpeg", ".jpg"
            elif actual_fmt == "WEBP":
                rgba = img.convert("RGBA") if "A" in img.getbands() else img.convert("RGB")
                rgba.save(out, format="WEBP", quality=92, method=4)
                out_mime, out_ext = "image/webp", ".webp"
            else:
                rgba = img.convert("RGBA")
                rgba.save(out, format="PNG", optimize=True)
                out_mime, out_ext = "image/png", ".png"
            normalized = out.getvalue()
            if not normalized or len(normalized) > BRAND_ICON_MAX_BYTES:
                raise BrandIconValidationError(
                    "brand_icon_too_large",
                    "图标处理后仍超过 2 MB 上限，请换一张更小的图片。",
                    status=413,
                )
            return ValidatedBrandIcon(data=normalized, mime=out_mime, ext=out_ext)
    except BrandIconValidationError:
        raise
    except Exception as exc:
        raise BrandIconValidationError(
            "brand_icon_invalid_image",
            "无法解析该图片文件，请确认图片未损坏且为标准 PNG/JPEG/WEBP/GIF。",
            status=400,
        ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max_pixels


class BrandIconStore:
    """Atomic, path-confined brand icon storage rooted inside plugin data_dir."""

    def __init__(self, data_dir: Path | str) -> None:
        raw_dir = str(data_dir or "").strip()
        if not raw_dir:
            raise ValueError("data_dir must be non-empty")
        self._data_dir = Path(raw_dir).resolve()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    def _safe_candidate(self, ext: str) -> Path:
        if ext not in EXT_TO_MIME:
            raise ValueError(f"unsupported icon extension: {ext}")
        candidate = (self._data_dir / f"{BRAND_ICON_BASENAME}{ext}").resolve()
        if candidate.parent != self._data_dir:
            raise BrandIconValidationError(
                "brand_icon_path_violation",
                "图标路径校验失败。",
                status=400,
            )
        return candidate

    def _find_existing_path(self) -> tuple[Path, str] | None:
        if not self._data_dir.exists():
            return None
        matches: list[tuple[float, Path, str]] = []
        for ext in EXT_TO_MIME:
            candidate = self._data_dir / f"{BRAND_ICON_BASENAME}{ext}"
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved.parent != self._data_dir:
                continue
            try:
                mtime = resolved.stat().st_mtime
            except OSError:
                continue
            matches.append((mtime, resolved, ext))
        if not matches:
            return None
        matches.sort(key=lambda item: item[0], reverse=True)
        _, path, ext = matches[0]
        return path, ext

    @staticmethod
    def _format_mtime(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    @staticmethod
    def _etag(data: bytes) -> str:
        return f'"{hashlib.sha256(data).hexdigest()[:24]}"'

    def read_binary(self) -> StoredBrandIcon | None:
        found = self._find_existing_path()
        if found is None:
            return None
        path, ext = found
        try:
            st = path.stat()
            if st.st_size <= 0 or st.st_size > BRAND_ICON_MAX_BYTES:
                return None
            data = path.read_bytes()
        except OSError:
            return None
        magic = detect_raster_magic(data)
        if magic is None:
            return None
        mime, _magic_ext = magic
        return StoredBrandIcon(
            data=data,
            mime=mime,
            ext=ext,
            size=len(data),
            updated_at=self._format_mtime(st.st_mtime),
            etag=self._etag(data),
        )

    def read_meta(self, icon_url_base: str, *, include_data: bool = False) -> dict[str, Any]:
        stored = self.read_binary()
        if stored is None:
            payload: dict[str, Any] = {
                "custom": False,
                "updated_at": "",
                "mime": "",
                "size": 0,
                "url": "",
            }
            if include_data:
                payload["data_url"] = ""
            return payload
        sep = "&" if "?" in icon_url_base else "?"
        ver = stored.etag.strip('"')
        payload = {
            "custom": True,
            "updated_at": stored.updated_at,
            "mime": stored.mime,
            "size": stored.size,
            "url": f"{icon_url_base}{sep}v={ver}",
        }
        if include_data:
            b64 = base64.b64encode(stored.data).decode("ascii")
            payload["data_url"] = f"data:{stored.mime};base64,{b64}"
        return payload

    def save_bytes(
        self,
        raw: bytes,
        *,
        icon_url_base: str,
        use_pillow: bool = True,
    ) -> dict[str, Any]:
        validated = validate_and_normalize_brand_icon(raw, use_pillow=use_pillow)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        target = self._safe_candidate(validated.ext)
        tmp = self._data_dir / f"{BRAND_ICON_BASENAME}.{secrets.token_hex(8)}.tmp"
        try:
            with open(tmp, "wb") as handle:
                handle.write(validated.data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

        # Remove stale icon files of other extensions so only one canonical file exists.
        for other_ext in EXT_TO_MIME:
            if other_ext == validated.ext:
                continue
            other = self._data_dir / f"{BRAND_ICON_BASENAME}{other_ext}"
            if other.is_symlink() or not other.exists():
                continue
            try:
                if other.resolve().parent == self._data_dir:
                    other.unlink()
            except OSError:
                pass

        meta = self.read_meta(icon_url_base, include_data=False)
        meta["ok"] = True
        return meta

    def delete(self) -> dict[str, Any]:
        removed = False
        if self._data_dir.exists():
            for ext in EXT_TO_MIME:
                candidate = self._data_dir / f"{BRAND_ICON_BASENAME}{ext}"
                if candidate.is_symlink() or not candidate.exists():
                    continue
                try:
                    if candidate.resolve().parent == self._data_dir:
                        candidate.unlink()
                        removed = True
                except OSError:
                    pass
        return {"ok": True, "custom": False, "removed": removed}

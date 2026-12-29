"""Perceptual Image Memory (64-bit dHash + Caption Vector Recall, MIT Clean-Room).

Provides fast (<1ms) perceptual deduplication and cross-session visual recall
strictly bounded by MemoryCompanion's ``ScopeEnvelope`` privacy wall:
  - 64-bit difference hash (dHash) via Pillow (9x8 grayscale horizontal gradient)
    with graceful SHA-256 fallback if Pillow is unavailable or bytes are invalid.
  - Hamming distance ``<= 6`` matches recompressed / resized duplicates (e.g. PNG
    re-encoded as JPEG) in sub-millisecond time without extra vision LLM calls.
  - Optional caption vector cosine similarity recall when a text query asks about
    a previously seen image.
  - Per-turn ``<visual_memory_hints>`` injection strictly into Zone C
    (``req.extra_user_content_parts`` via ``append_temp_text``) so static
    ``system_prompt`` KV cache prefixes remain 100% invariant.
"""

from __future__ import annotations

from array import array
import asyncio
import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import re
import time
from typing import Any

from .astrbot_compat import append_temp_text
from .models import SessionContext, clean_text
from .scope_envelope import ScopeEnvelope

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional runtime dependency fallback
    _PILImage = None

DEFAULT_DHASH_MAX_HAMMING = 6
DEFAULT_CAPTION_MIN_SIMILARITY = 0.72
DEFAULT_VISUAL_HINT_LIMIT = 2
DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS = 200
MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MiB safety cap for local read

VISUAL_MEMORY_HINTS_HEADER = "<visual_memory_hints>"
VISUAL_MEMORY_HINTS_FOOTER = "</visual_memory_hints>"

EVENT_OBSERVED_IMAGE_REFS_ATTR = "_memory_observed_image_asset_ids"
EVENT_OBSERVED_NEW_IMAGE_REFS_ATTR = "_memory_observed_new_image_asset_ids"
TIMELINE_IMAGE_ASSET_IDS_KEY = "image_asset_ids"
TIMELINE_IMAGE_REFS_KEY = "image_refs"
COMPANION_V2_IMAGE_OBSERVATIONS_KEY = "_companion_v2_image_observations"
COMPANION_VISION_CAPTION_READY_EVENT = "vision.caption.ready"
_READY_CAPTION_STATUSES: frozenset[str] = frozenset({"", "ready", "ok", "cached"})

_IMAGE_CAPTION_TAG_RE = re.compile(
    r"<image_caption>(.*?)</image_caption>",
    re.IGNORECASE | re.DOTALL,
)
_SUMMARY_ANCHOR_WITH_NAME_RE = re.compile(
    r"\[(?:P\d+|BOT)\]\s*[（(]([^()（）]{1,48})[）)]",
    re.IGNORECASE,
)
_SUMMARY_ANCHOR_TAG_RE = re.compile(
    r"\[(?:P\d+|BOT)\]\s*[:：]?\s*",
    re.IGNORECASE,
)
_CQ_CODE_RE = re.compile(r"\[CQ:[^\]]+\]", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？!?])\s*|\n+|(?<=[.;])\s+")
_ALNUM_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_GENERIC_IMAGE_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "[图片]",
        "[动画表情]",
        "图片",
        "[image]",
        "[photo]",
        "[img]",
        "image",
        "[image captioning failed]",
    }
)


@dataclass(slots=True)
class ImageMemoryMatch:
    asset_id: str
    dhash64: str
    content_sha256: str
    caption: str = ""
    seen_count: int = 1
    first_seen_at: str = ""
    last_seen_at: str = ""
    linked_memory_ids: list[str] = field(default_factory=list)
    match_kind: str = "dhash_near"  # exact_sha256 | dhash_near | caption_vector
    hamming_distance: int | None = None
    similarity: float = 1.0


@dataclass(slots=True)
class CompanionImageObservation:
    sha256: str = ""
    md5: str = ""
    dhash64: str = ""
    caption: str = ""
    caption_status: str = ""
    thumb_path: str = ""
    is_sticker: bool = False
    message_id: str = ""
    image_bytes: bytes | None = None


def compute_sha256_hex(image_bytes: bytes) -> str:
    if not image_bytes:
        return ""
    return hashlib.sha256(image_bytes).hexdigest()


def compute_dhash64(image_bytes: bytes) -> str | None:
    """Compute a 64-bit horizontal-gradient difference hash (16 lowercase hex chars).

    Resizes the image to 9x8 grayscale and compares adjacent horizontal pixels
    ``(x, y) > (x + 1, y)``. Robust against format recompression (PNG <-> JPEG),
    minor resizing, and slight gamma/color adjustments. Returns ``None`` if
    Pillow is unavailable or ``image_bytes`` cannot be decoded.
    """
    if not image_bytes or _PILImage is None:
        return None
    try:
        with _PILImage.open(io.BytesIO(image_bytes)) as img:
            gray = img.convert("L")
            resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "LANCZOS", _PILImage.BICUBIC)
            small = gray.resize((9, 8), resample)
            get_flat = getattr(small, "get_flattened_data", None)
            pixels = list(get_flat()) if callable(get_flat) else list(small.getdata())
    except Exception:
        return None
    if len(pixels) != 72:
        return None
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return f"{bits:016x}"


def hamming_distance_hex64(hash_a: str, hash_b: str) -> int:
    """Compute exact 64-bit Hamming distance between two 16-char hex dHash strings."""
    a = clean_text(hash_a, 32)
    b = clean_text(hash_b, 32)
    if not a or not b:
        return 64
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return 64


def pack_embedding_f32(vector: Sequence[float] | None) -> bytes | None:
    if not vector:
        return None
    try:
        arr = array("f", (float(v) for v in vector))
    except (TypeError, ValueError, OverflowError):
        return None
    if not arr:
        return None
    return arr.tobytes()


def unpack_embedding_f32(blob: bytes | bytearray | memoryview | None) -> list[float]:
    if not blob:
        return []
    raw = bytes(blob)
    if len(raw) < 4 or len(raw) % 4 != 0:
        return []
    arr = array("f")
    arr.frombytes(raw)
    return list(arr)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / math.sqrt(norm_a * norm_b)))


def _decode_local_image_source(source: Any) -> bytes | None:
    """Resolve raw bytes from bytes/data-URI/local file path; never performs HTTP I/O."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        raw = bytes(source)
        return raw if 0 < len(raw) <= MAX_INLINE_IMAGE_BYTES else None
    if not isinstance(source, str):
        return None
    text = source.strip()
    if not text:
        return None
    if text.startswith("base64://"):
        b64_part = text[9:].strip()
        if not b64_part or len(b64_part) > (MAX_INLINE_IMAGE_BYTES * 4 // 3 + 64):
            return None
        try:
            raw = base64.b64decode(b64_part, validate=False)
            return raw if 0 < len(raw) <= MAX_INLINE_IMAGE_BYTES else None
        except Exception:
            return None
    if text.startswith("data:image/") and ";base64," in text:
        b64_part = text.split(";base64,", 1)[1].strip()
        if not b64_part or len(b64_part) > (MAX_INLINE_IMAGE_BYTES * 4 // 3 + 64):
            return None
        try:
            raw = base64.b64decode(b64_part, validate=False)
            return raw if 0 < len(raw) <= MAX_INLINE_IMAGE_BYTES else None
        except Exception:
            return None
    if text.startswith(("http://", "https://")):
        # Never block the hot path with remote network downloads
        return None
    local_str = text[7:] if text.startswith("file://") else text
    if local_str.startswith("/") and len(local_str) >= 3 and local_str[2] == ":":
        local_str = local_str[1:]
    try:
        path = Path(local_str)
        if path.is_file() and 0 < path.stat().st_size <= MAX_INLINE_IMAGE_BYTES:
            return path.read_bytes()
    except OSError:
        return None
    return None


def _clean_image_caption_candidate(value: Any, *, max_chars: int = 320) -> str:
    """Normalize a real image caption candidate while filtering placeholders and raw URLs."""
    if not isinstance(value, str):
        return ""
    cleaned = clean_text(value, max_chars)
    if not cleaned:
        return ""
    lowered = cleaned.casefold()
    if lowered in _GENERIC_IMAGE_PLACEHOLDERS:
        return ""
    if lowered.startswith(("http://", "https://", "file://", "base64://", "data:image/")):
        return ""
    return cleaned


def _extract_caption_tags(text: Any, *, max_chars: int = 320) -> list[str]:
    if not isinstance(text, str) or "<image_caption" not in text.casefold():
        return []
    found: list[str] = []
    for match in _IMAGE_CAPTION_TAG_RE.finditer(text):
        cleaned = _clean_image_caption_candidate(match.group(1), max_chars=max_chars)
        if cleaned:
            found.append(cleaned)
    return found


def _collect_caption_values(raw: Any, *, max_chars: int = 320) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        tagged = _extract_caption_tags(raw, max_chars=max_chars)
        if tagged:
            return tagged
        cleaned = _clean_image_caption_candidate(raw, max_chars=max_chars)
        return [cleaned] if cleaned else []
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        for item in raw:
            out.extend(_collect_caption_values(item, max_chars=max_chars))
        return out
    return []


def _attachment_mask(event: Any) -> list[bool]:
    """Read only the current message's structured image and sticker markers."""
    obj = getattr(event, "message_obj", None)
    raw = getattr(obj, "raw_message", None)
    chain = raw.get("message") if isinstance(raw, Mapping) else None
    if not isinstance(chain, (tuple, list)):
        chain = getattr(obj, "message", None)
    if not chain and callable(getattr(event, "get_messages", None)):
        try:
            chain = event.get_messages()
        except (AttributeError, TypeError, ValueError):
            return []
    mask: list[bool] = []
    for segment in chain if isinstance(chain, (list, tuple)) else ():
        if isinstance(segment, Mapping):
            if segment.get("type") != "image":
                continue
            info = segment.get("data")
            source = info if isinstance(info, Mapping) else segment
            sticker = source.get("emoji_id") or source.get("emoji_package_id")
            subtype, summary = source.get("sub_type"), source.get("summary")
        elif type(segment).__name__.casefold() == "image":
            sticker = getattr(segment, "emoji_id", None) or getattr(segment, "emoji_package_id", None)
            subtype, summary = getattr(segment, "sub_type", None), getattr(segment, "summary", None)
        else:
            continue
        mask.append(not sticker and str(subtype) != "1" and clean_text(summary, 40) not in {"[动画表情]", "[表情]"})
    if not mask:
        extra = getattr(event, "extra", None)
        payloads = extra.get("_memory_inbound_images") if isinstance(extra, Mapping) else None
        if isinstance(payloads, (tuple, list)):
            mask = [True for blob in payloads if blob]
    return mask


def _photo_captions(mask: list[bool], captions: list[str]) -> list[str]:
    if not mask:
        return captions
    if all(mask) and len(captions) <= len(mask):
        return captions
    if len(captions) != len(mask):
        return []
    return [text for text, photo in zip(captions, mask) if photo]


def _host_photo_captions(req: Any) -> list[str]:
    """Read complete host-generated parts, never tags embedded in ordinary text."""
    from .sensitive_data import redact_sensitive_text

    parts = getattr(req, "extra_user_content_parts", None)
    if not isinstance(parts, (list, tuple)):
        return []
    found: list[str] = []
    for part in parts:
        text = getattr(part, "text", None)
        if isinstance(text, str) and _IMAGE_CAPTION_TAG_RE.fullmatch(text.strip()):
            found.extend(redact_sensitive_text(value) for value in _extract_caption_tags(text))
    return found


def current_photo_terms(event: Any, req: Any) -> list[str]:
    """Use a description for retrieval only while its current attachments are present."""
    all_v2 = extract_companion_v2_image_observations(
        event=event,
        req=req,
        max_images=4,
        include_stickers=True,
        load_local_bytes=False,
    )
    if all_v2:
        photo_v2 = [obs.caption for obs in all_v2 if not obs.is_sticker and obs.caption]
        if photo_v2:
            return list(dict.fromkeys(photo_v2[:4]))
        if all(obs.is_sticker for obs in all_v2):
            return []
    found = _host_photo_captions(req)
    if not found:
        return []
    mask = _attachment_mask(event)
    if not any(mask):
        return []
    captions = _photo_captions(mask, found)
    return list(dict.fromkeys(captions[:4]))


def _raw_companion_v2_observations(event: Any = None, req: Any = None) -> list[Mapping[str, Any]]:
    """Read structured ``_companion_v2_image_observations`` from event.extra or req."""
    raw: Any = None
    if event is not None:
        extra = getattr(event, "extra", None)
        if isinstance(extra, Mapping):
            raw = extra.get(COMPANION_V2_IMAGE_OBSERVATIONS_KEY)
    if not isinstance(raw, (list, tuple)) and req is not None:
        raw = getattr(req, COMPANION_V2_IMAGE_OBSERVATIONS_KEY, None)
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def extract_companion_v2_image_observations(
    event: Any = None,
    req: Any = None,
    *,
    max_images: int = 4,
    include_stickers: bool = False,
    load_local_bytes: bool = True,
) -> list[CompanionImageObservation]:
    """Parse native ``private_companion`` v2 image observations without breaking standalone fallback."""
    from .sensitive_data import redact_sensitive_text

    raw_items = _raw_companion_v2_observations(event=event, req=req)
    if not raw_items:
        return []
    cap = max(1, int(max_images or 4))
    out: list[CompanionImageObservation] = []
    seen_keys: set[str] = set()
    for item in raw_items:
        is_sticker = bool(item.get("is_sticker"))
        if is_sticker and not include_stickers:
            continue
        sha = clean_text(item.get("sha256") or item.get("content_sha256"), 128).lower()
        md5 = clean_text(item.get("md5"), 64).lower()
        dhash = clean_text(item.get("dhash64"), 32).lower()
        status = clean_text(item.get("caption_status"), 32).lower()
        thumb_path = clean_text(item.get("thumb_path"), 512)
        message_id = clean_text(item.get("message_id"), 160)
        caption = ""
        if status in _READY_CAPTION_STATUSES:
            raw_cap = _clean_image_caption_candidate(item.get("caption"), max_chars=320)
            if raw_cap:
                caption = redact_sensitive_text(raw_cap)
        raw_bytes: bytes | None = None
        if load_local_bytes and thumb_path:
            raw_bytes = _decode_local_image_source(thumb_path)
            if raw_bytes:
                if not sha:
                    sha = compute_sha256_hex(raw_bytes)
                if not dhash:
                    dhash = compute_dhash64(raw_bytes) or ""
        dedup_key = sha or dhash or md5 or thumb_path or (f"cap:{caption}" if caption else "")
        if not dedup_key or dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        out.append(
            CompanionImageObservation(
                sha256=sha,
                md5=md5,
                dhash64=dhash,
                caption=caption,
                caption_status=status,
                thumb_path=thumb_path,
                is_sticker=is_sticker,
                message_id=message_id,
                image_bytes=raw_bytes,
            )
        )
        if len(out) >= cap:
            break
    return out


def extract_companion_v2_probe_hashes(
    event: Any = None,
    req: Any = None,
    *,
    max_images: int = 4,
) -> list[tuple[str, str]]:
    """Return deduplicated ``(sha256, dhash64)`` probes from Companion V2 observations."""
    obs_list = extract_companion_v2_image_observations(
        event=event,
        req=req,
        max_images=max_images,
        include_stickers=False,
        load_local_bytes=False,
    )
    return [(obs.sha256, obs.dhash64) for obs in obs_list if obs.sha256 or obs.dhash64]


def _collect_turn_image_captions(
    event: Any = None,
    req: Any = None,
    *,
    max_images: int = 4,
) -> list[str]:
    """Collect explicit VLM / multimodal image captions from Companion V2, AstrBot request, and event context."""
    cap = max(1, int(max_images or 4))
    captions: list[str] = []

    def _extend(items: Sequence[str]) -> None:
        for item in items:
            if item and item not in captions:
                captions.append(item)
                if len(captions) >= cap:
                    return

    v2_obs = extract_companion_v2_image_observations(
        event=event,
        req=req,
        max_images=cap,
        include_stickers=False,
        load_local_bytes=False,
    )
    if v2_obs:
        _extend([obs.caption for obs in v2_obs if obs.caption])
        if len(captions) >= cap:
            return captions

    if req is not None:
        parts = getattr(req, "extra_user_content_parts", None)
        if isinstance(parts, (list, tuple)):
            for part in parts:
                part_text = getattr(part, "text", None)
                if not isinstance(part_text, str):
                    part_text = part if isinstance(part, str) else ""
                _extend(_extract_caption_tags(part_text))
                if len(captions) >= cap:
                    return captions
        _extend(_extract_caption_tags(getattr(req, "prompt", None)))
        if len(captions) >= cap:
            return captions
        for attr in ("image_captions", "image_caption"):
            _extend(_collect_caption_values(getattr(req, attr, None)))
            if len(captions) >= cap:
                return captions

    if event is not None:
        raw_extra = getattr(event, "extra", None)
        if isinstance(raw_extra, Mapping):
            for key in (
                "_memory_inbound_image_captions",
                "image_captions",
                "image_caption",
                "vlm_caption",
                "multimodal_image_caption",
            ):
                _extend(_collect_caption_values(raw_extra.get(key)))
                if len(captions) >= cap:
                    return captions

    return captions


def _extract_segment_caption(seg: Any) -> str:
    """Extract an optional non-placeholder description from an Image message segment."""
    for attr in ("caption", "description", "alt", "summary", "title"):
        val = getattr(seg, attr, None)
        cleaned = _clean_image_caption_candidate(val)
        if cleaned:
            return cleaned
    return ""


def extract_inbound_image_entries(
    event: Any = None,
    req: Any = None,
    *,
    max_images: int = 4,
) -> list[tuple[bytes, str]]:
    """Collect deduplicated ``(image_bytes, caption)`` pairs from Companion V2 or AstrBot request/event."""
    cap = max(1, int(max_images or 4))
    raw_items: list[tuple[str, bytes]] = []
    seen_sha: set[str] = set()
    seg_caption_by_sha: dict[str, str] = {}
    v2_caption_by_sha: dict[str, str] = {}
    v2_sticker_shas: set[str] = set()

    def _add(raw: bytes | None, seg_caption: str = "") -> None:
        if not raw:
            return
        digest = compute_sha256_hex(raw)
        if not digest:
            return
        if seg_caption and digest not in seg_caption_by_sha:
            seg_caption_by_sha[digest] = seg_caption
        if digest not in seen_sha and len(raw_items) < cap:
            seen_sha.add(digest)
            raw_items.append((digest, raw))

    v2_all = extract_companion_v2_image_observations(
        event=event,
        req=req,
        max_images=cap * 2,
        include_stickers=True,
        load_local_bytes=True,
    )
    for obs in v2_all:
        if obs.is_sticker:
            if obs.sha256:
                v2_sticker_shas.add(obs.sha256)
            continue
        if obs.sha256 and obs.caption:
            v2_caption_by_sha[obs.sha256] = obs.caption
        if obs.image_bytes:
            _add(obs.image_bytes, seg_caption=obs.caption)

    if req is not None:
        for url_or_bytes in getattr(req, "image_urls", None) or ():
            _add(_decode_local_image_source(url_or_bytes))

    if event is not None:
        raw_extra = getattr(event, "extra", None)
        if isinstance(raw_extra, Mapping):
            for blob in raw_extra.get("_memory_inbound_images") or ():
                _add(_decode_local_image_source(blob))
        msg_obj = getattr(event, "message_obj", None)
        chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
        if isinstance(chain, (list, tuple)):
            for seg in chain:
                seg_type = type(seg).__name__.lower()
                if "image" not in seg_type:
                    continue
                seg_cap = _extract_segment_caption(seg)
                for attr in ("bytes", "data", "file", "path", "url"):
                    val = getattr(seg, attr, None)
                    if val:
                        _add(_decode_local_image_source(val), seg_caption=seg_cap)
                        break

    if not raw_items:
        return []

    turn_captions = _collect_turn_image_captions(event=event, req=req, max_images=cap)
    entries: list[tuple[bytes, str]] = []
    for idx, (digest, raw) in enumerate(raw_items[:cap]):
        if digest in v2_sticker_shas:
            continue
        caption = v2_caption_by_sha.get(digest, "")
        if not caption:
            if idx < len(turn_captions):
                caption = turn_captions[idx]
            elif len(turn_captions) == 1:
                caption = turn_captions[0]
        if not caption:
            caption = seg_caption_by_sha.get(digest, "")
        entries.append((raw, caption))
    return entries


def extract_inbound_image_captions(
    event: Any = None,
    req: Any = None,
    *,
    max_images: int = 4,
) -> list[str]:
    """Return available per-image captions (or turn-level VLM captions if bytes are absent)."""
    entries = extract_inbound_image_entries(event=event, req=req, max_images=max_images)
    if entries:
        return [caption for _blob, caption in entries]
    return _collect_turn_image_captions(event=event, req=req, max_images=max_images)


def extract_inbound_image_payloads(
    event: Any = None,
    req: Any = None,
    *,
    max_images: int = 4,
) -> list[bytes]:
    """Collect local/inline image bytes from an AstrBot request or message event."""
    return [blob for blob, _caption in extract_inbound_image_entries(event=event, req=req, max_images=max_images)]


def _strip_summary_anchor_tags(text: str) -> str:
    """Strip internal summarizer participant/priority tags like ``[P0]``/``[P1]``/``[P2]``/``[BOT]``."""
    if not text:
        return ""
    stripped = _SUMMARY_ANCHOR_WITH_NAME_RE.sub(r"\1", text)
    stripped = _SUMMARY_ANCHOR_TAG_RE.sub("", stripped)
    return stripped


def _strip_inline_media_placeholders(text: str) -> str:
    """Remove raw CQ codes and bracketed generic image placeholders from turn text."""
    if not text:
        return ""
    cleaned = _CQ_CODE_RE.sub(" ", text)
    for placeholder in _GENERIC_IMAGE_PLACEHOLDERS:
        if placeholder.startswith("[") and placeholder.endswith("]"):
            if placeholder in cleaned:
                cleaned = cleaned.replace(placeholder, " ")
            elif placeholder.casefold() in cleaned.casefold():
                cleaned = re.sub(re.escape(placeholder), " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def sanitize_image_caption(
    value: Any,
    *,
    max_chars: int = DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
) -> str:
    """Normalize a summary/turn image caption, stripping ``[P0]``/``[P1]``/``[P2]`` tags and placeholders."""
    if not isinstance(value, str):
        return ""
    cap = max(1, min(int(max_chars or DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS), 400))
    text = _strip_inline_media_placeholders(_strip_summary_anchor_tags(value))
    return _clean_image_caption_candidate(text, max_chars=cap)


def _split_summary_clauses(text: str) -> list[str]:
    """Split a summary paragraph into individual sentence clauses without NLP wordlists."""
    if not isinstance(text, str) or not text.strip():
        return []
    parts = [part.strip() for part in _CLAUSE_SPLIT_RE.split(text.strip()) if part and part.strip()]
    return parts


def _structural_overlap_tokens(text: str) -> set[str]:
    """Extract structural ASCII tokens and CJK bigrams for matching turn text to summary clauses."""
    if not isinstance(text, str) or not text.strip():
        return set()
    cleaned = _strip_inline_media_placeholders(_strip_summary_anchor_tags(text))
    tokens: set[str] = {m.group(0).casefold() for m in _ALNUM_TOKEN_RE.finditer(cleaned)}
    for m in _CJK_RUN_RE.finditer(cleaned):
        run = m.group(0)
        for idx in range(len(run) - 1):
            tokens.add(run[idx : idx + 2])
    return tokens


def _parse_row_metadata_dict(metadata: Any) -> dict[str, Any]:
    if isinstance(metadata, Mapping):
        return dict(metadata)
    if isinstance(metadata, str):
        raw = metadata.strip()
        if raw and raw != "{}":
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except Exception:
                return {}
    return {}


def _select_matched_key_fact(
    payload: Mapping[str, Any] | None,
    *,
    matched_row_ids: Sequence[str] = (),
    max_chars: int = DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
) -> str:
    if not isinstance(payload, Mapping):
        return ""
    ref_set = {clean_text(rid, 160) for rid in (matched_row_ids or ()) if clean_text(rid, 160)}
    if not ref_set:
        return ""
    candidate_lists = []
    for key in ("key_facts_with_refs", "key_facts"):
        raw_facts = payload.get(key)
        if isinstance(raw_facts, (list, tuple)):
            candidate_lists.extend(raw_facts)
    if not candidate_lists:
        return ""
    best_fact = ""
    best_overlap = 0
    for item in candidate_lists:
        if not isinstance(item, Mapping):
            continue
        fact_refs: set[str] = set()
        for ref in item.get("refs") or ():
            val = clean_text(ref, 160)
            if val:
                fact_refs.add(val)
        for ev in item.get("evidence") or ():
            if isinstance(ev, Mapping):
                val = clean_text(ev.get("ref"), 160)
                if val:
                    fact_refs.add(val)
        overlap = len(ref_set & fact_refs)
        if overlap <= 0:
            continue
        candidate = sanitize_image_caption(item.get("fact"), max_chars=max_chars)
        if not candidate:
            continue
        if overlap > best_overlap or (overlap == best_overlap and (not best_fact or len(candidate) < len(best_fact))):
            best_overlap = overlap
            best_fact = candidate
    return best_fact


def _select_best_summary_clause(
    raw_summary: str,
    *,
    scope: str = "",
    sender_name: str = "",
    turn_text: str = "",
    multi_asset_batch: bool = False,
    max_chars: int = DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
) -> str:
    clauses = _split_summary_clauses(raw_summary)
    if not clauses:
        return ""
    is_group = clean_text(scope, 32).lower() == "group"
    norm_sender = clean_text(sender_name, 80)
    turn_tokens = _structural_overlap_tokens(turn_text)

    def _clause_score(clause: str) -> tuple[int, int]:
        score = 0
        if norm_sender and norm_sender.casefold() in clause.casefold():
            score += 10
        if turn_tokens:
            clause_tokens = _structural_overlap_tokens(clause)
            overlap = len(turn_tokens & clause_tokens)
            if overlap > 0:
                score += min(overlap * 2, 12)
        return score, -len(clause)

    if len(clauses) == 1:
        sanitized = sanitize_image_caption(clauses[0], max_chars=max_chars)
        if not sanitized:
            return ""
        score, _ = _clause_score(clauses[0])
        if is_group and (multi_asset_batch or (len(sanitize_image_caption(turn_text, max_chars=max_chars)) >= 4 and score == 0)):
            return sanitized if score > 0 else ""
        return sanitized

    # Multiple clauses / potentially multi-topic summary: NEVER dump the entire paragraph!
    scored = [(idx, _clause_score(clause), clause) for idx, clause in enumerate(clauses)]
    best_idx, (best_score, _), best_clause = max(scored, key=lambda item: (item[1][0], item[1][1], -item[0]))
    if best_score > 0:
        return sanitize_image_caption(best_clause, max_chars=max_chars)
    if is_group or multi_asset_batch:
        # Unmatched image in a multi-topic group batch: keep summary in linked_memory_ids only.
        return ""
    # Single-asset non-group fallback: prefer turn caption if present, otherwise first concise clause.
    if len(sanitize_image_caption(turn_text, max_chars=max_chars)) >= 4:
        return ""
    return sanitize_image_caption(clauses[0], max_chars=max_chars)


def build_summary_image_caption(
    payload: Mapping[str, Any] | None,
    *,
    fallback_content: str = "",
    max_chars: int = DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
    scope: str = "",
    turn_text: str = "",
    sender_name: str = "",
    matched_row_ids: Sequence[str] = (),
    multi_asset_batch: bool = False,
) -> str:
    """Derive a concise, clean historical image caption (<=200 chars, no ``[P#]`` tags or multi-topic dumps)."""
    cap = max(1, min(int(max_chars or DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS), DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS))

    # 1. Prefer a traced key_fact directly referencing this image's turn/reply rows.
    matched_fact = _select_matched_key_fact(
        payload,
        matched_row_ids=matched_row_ids,
        max_chars=cap,
    )
    if matched_fact:
        return matched_fact

    cleaned_turn = sanitize_image_caption(turn_text, max_chars=cap)

    # 2. Select a single matched/concise clause from the summary (strip [P0]/[P1]/[P2], never dump multi-topic group text).
    raw_summary = ""
    if isinstance(payload, Mapping):
        for key in ("canonical_summary", "persona_summary", "summary"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                raw_summary = val.strip()
                break
    if not raw_summary and isinstance(fallback_content, str):
        raw_summary = fallback_content.strip()

    if raw_summary:
        selected = _select_best_summary_clause(
            raw_summary,
            scope=scope,
            sender_name=sender_name,
            turn_text=cleaned_turn,
            multi_asset_batch=multi_asset_batch,
            max_chars=cap,
        )
        if selected:
            return selected

    # 3. Fall back to the specific turn/message caption when no summary clause matched this image.
    return cleaned_turn


def resolve_summary_image_caption_for_asset(
    *,
    asset_id: str = "",
    asset_user_id: str = "",
    asset_seen_at: str = "",
    scope: str = "",
    rows: Sequence[Mapping[str, Any]] = (),
    payload: Mapping[str, Any] | None = None,
    fallback_content: str = "",
    max_chars: int = DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
    total_bound_assets: int = 1,
) -> str:
    """Resolve a clean per-image backfill caption for one asset within a summarized batch."""
    norm_aid = clean_text(asset_id, 120)
    norm_uid = clean_text(asset_user_id, 120)
    seen_dt = parse_iso_utc(asset_seen_at)
    row_list = [row for row in (rows or ()) if isinstance(row, Mapping)]

    matched_indices: list[int] = []
    if norm_aid:
        for idx, row in enumerate(row_list):
            refs = extract_image_refs_from_metadata(row.get("metadata"))
            if norm_aid in refs:
                matched_indices.append(idx)

    # Fallback: match temporally closest timeline row (preferring same sender user_id)
    if not matched_indices and seen_dt is not None and row_list:
        best_idx: int | None = None
        best_rank: tuple[int, float] | None = None
        for idx, row in enumerate(row_list):
            row_dt = parse_iso_utc(row.get("occurred_at")) or parse_iso_utc(row.get("created_at"))
            if row_dt is None:
                continue
            delta_s = abs((row_dt - seen_dt).total_seconds())
            if delta_s > 180.0:
                continue
            row_uid = clean_text(row.get("subject_id"), 120)
            row_type = clean_text(row.get("event_type"), 40).lower()
            user_mismatch = 0 if (norm_uid and row_uid == norm_uid) else (2 if (norm_uid and row_uid and row_type == "user_message") else 1)
            rank = (user_mismatch, delta_s)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_idx = idx
        if best_idx is not None:
            matched_indices.append(best_idx)

    matched_row_ids: list[str] = []
    turn_text = ""
    sender_name = ""
    for idx in matched_indices:
        row = row_list[idx]
        rid = clean_text(row.get("id"), 160)
        if rid and rid not in matched_row_ids:
            matched_row_ids.append(rid)
        meta = _parse_row_metadata_dict(row.get("metadata"))
        if not sender_name:
            sender_name = clean_text(meta.get("sender_name") or meta.get("user_name"), 80)
        row_type = clean_text(row.get("event_type"), 40).lower()
        if not turn_text and row_type != "bot_response":
            candidate_text = sanitize_image_caption(row.get("content"), max_chars=max_chars)
            if candidate_text:
                turn_text = candidate_text
        # Include immediate paired bot_response row id for key_fact ref lookup when unambiguous.
        if idx + 1 < len(row_list):
            next_row = row_list[idx + 1]
            if clean_text(next_row.get("event_type"), 40).lower() == "bot_response":
                t_cur = parse_iso_utc(row.get("occurred_at")) or parse_iso_utc(row.get("created_at"))
                t_nxt = parse_iso_utc(next_row.get("occurred_at")) or parse_iso_utc(next_row.get("created_at"))
                if t_cur is None or t_nxt is None or 0.0 <= (t_nxt - t_cur).total_seconds() <= 180.0:
                    nxt_id = clean_text(next_row.get("id"), 160)
                    if nxt_id and nxt_id not in matched_row_ids:
                        matched_row_ids.append(nxt_id)

    if not sender_name and norm_uid:
        for row in row_list:
            if clean_text(row.get("subject_id"), 120) == norm_uid:
                meta = _parse_row_metadata_dict(row.get("metadata"))
                cand_name = clean_text(meta.get("sender_name") or meta.get("user_name"), 80)
                if cand_name:
                    sender_name = cand_name
                    break

    return build_summary_image_caption(
        payload,
        fallback_content=fallback_content,
        max_chars=max_chars,
        scope=scope,
        turn_text=turn_text,
        sender_name=sender_name,
        matched_row_ids=matched_row_ids,
        multi_asset_batch=int(total_bound_assets or 1) > 1,
    )


def extract_image_refs_from_metadata(metadata: Any, *, limit: int = 16) -> list[str]:
    """Extract deduplicated observed image asset IDs from timeline/summary metadata."""
    parsed = metadata
    if isinstance(parsed, str):
        text = parsed.strip()
        if not text or text == "{}":
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return []
    if not isinstance(parsed, Mapping):
        return []
    out: list[str] = []
    cap = max(1, int(limit or 16))
    for key in (TIMELINE_IMAGE_ASSET_IDS_KEY, TIMELINE_IMAGE_REFS_KEY, "image_ref", "asset_id"):
        raw = parsed.get(key)
        if isinstance(raw, str):
            val = clean_text(raw, 120)
            if val and val not in out:
                out.append(val)
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                val = clean_text(item, 120)
                if val and val not in out:
                    out.append(val)
                    if len(out) >= cap:
                        return out
        if len(out) >= cap:
            return out
    return out


def parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def record_image_observation(
    store: Any,
    *,
    image_bytes: bytes = b"",
    ctx: SessionContext,
    caption: str = "",
    memory_id: str = "",
    embedding: Sequence[float] | None = None,
    embedding_space: str = "",
    visibility: str = "",
    max_hamming: int = DEFAULT_DHASH_MAX_HAMMING,
    content_sha256: str = "",
    dhash64: str = "",
) -> dict[str, Any] | None:
    """Compute dHash + SHA-256 (or reuse precomputed digests) and upsert within ScopeEnvelope."""
    del embedding_space
    if not callable(getattr(store, "upsert_image_asset", None)):
        return None
    sha256_hex = clean_text(content_sha256, 128).lower()
    dhash_hex = clean_text(dhash64, 32).lower()
    if image_bytes and (not sha256_hex or not dhash_hex):
        def _compute_digests() -> tuple[str, str]:
            return (
                sha256_hex or compute_sha256_hex(image_bytes),
                dhash_hex or (compute_dhash64(image_bytes) or ""),
            )

        sha256_hex, dhash_hex = await asyncio.to_thread(_compute_digests)
    if not sha256_hex and not dhash_hex:
        return None
    env = ScopeEnvelope.from_context(ctx)
    if env.has_attribution_conflict:
        return None
    effective_vis = clean_text(visibility, 32)
    if not effective_vis:
        effective_vis = "group_public" if env.is_group else "private_pair"
    emb_blob = pack_embedding_f32(embedding)
    return await store.upsert_image_asset(
        content_sha256=sha256_hex,
        dhash64=dhash_hex,
        scope=env.scope or clean_text(ctx.scope, 32),
        owner_bot_id=env.owner_bot_id or clean_text(ctx.bot_id, 120),
        persona_id=env.persona_id or clean_text(ctx.persona_id, 120),
        session_id=env.session_id or clean_text(ctx.session_id, 160),
        group_id=env.group_id or clean_text(ctx.group_id, 120),
        user_id=env.user_id or clean_text(ctx.user_id, 120),
        visibility=effective_vis,
        caption=clean_text(caption, 400),
        embedding_blob=emb_blob,
        memory_id=clean_text(memory_id, 120),
        max_hamming=max(0, int(max_hamming)),
    )


async def recall_visual_memories(
    store: Any,
    *,
    ctx: SessionContext,
    image_bytes_list: Sequence[bytes] = (),
    probe_digests: Sequence[tuple[str, str]] = (),
    query_embedding: Sequence[float] | None = None,
    embedding_space: str = "",
    limit: int = DEFAULT_VISUAL_HINT_LIMIT,
    max_hamming: int = DEFAULT_DHASH_MAX_HAMMING,
    min_caption_similarity: float = DEFAULT_CAPTION_MIN_SIMILARITY,
    allow_group_public_in_private: bool = False,
    exclude_asset_ids: Sequence[str] | set[str] | frozenset[str] = (),
) -> tuple[list[ImageMemoryMatch], float]:
    """Recall scoped visual memories by perceptual dHash (<=6 bits) or caption embedding."""
    del embedding_space
    t0 = time.perf_counter()
    if not callable(getattr(store, "list_scoped_image_assets", None)):
        return [], 0.0
    if not image_bytes_list and not probe_digests and not query_embedding:
        return [], 0.0

    env = ScopeEnvelope.from_context(ctx)
    if env.has_attribution_conflict:
        return [], round((time.perf_counter() - t0) * 1000.0, 3)

    assets = await store.list_scoped_image_assets(
        scope=env.scope,
        session_id=env.session_id,
        group_id=env.group_id,
        owner_bot_id=env.owner_bot_id,
        persona_id=env.persona_id,
        user_id=env.user_id,
        strict_session_only=env.strict_session_only,
        allow_group_public_in_private=allow_group_public_in_private,
        envelope=env,
        limit=256,
    )
    if not assets:
        return [], round((time.perf_counter() - t0) * 1000.0, 3)

    excluded = {clean_text(x, 120) for x in (exclude_asset_ids or ()) if clean_text(x, 120)}

    # Pre-hash inbound images off the event loop + include precomputed Companion V2 (sha256, dhash64) probes
    raw_blobs = [blob for blob in (image_bytes_list or ()) if blob]
    if raw_blobs:
        probe_hashes: list[tuple[str, str | None]] = await asyncio.to_thread(
            lambda: [(compute_sha256_hex(blob), compute_dhash64(blob)) for blob in raw_blobs]
        )
    else:
        probe_hashes = []
    seen_probes: set[tuple[str, str]] = {(s, d or "") for s, d in probe_hashes}
    for raw_sha, raw_dh in probe_digests or ():
        s = clean_text(raw_sha, 128).lower()
        d = clean_text(raw_dh, 32).lower()
        if (s or d) and (s, d) not in seen_probes:
            seen_probes.add((s, d))
            probe_hashes.append((s, d or None))
    safe_hamming = max(0, int(max_hamming))
    best_by_id: dict[str, ImageMemoryMatch] = {}

    for row in assets:
        aid = str(row.get("id") or "")
        if not aid or aid in excluded:
            continue
        row_sha = str(row.get("content_sha256") or "")
        row_dhash = str(row.get("dhash64") or "")
        caption = clean_text(row.get("caption"), 320)
        seen_count = max(1, int(row.get("seen_count") or 1))
        linked_ids = list(row.get("linked_memory_ids") or ())

        # 1. Perceptual / exact image match (<1ms bitwise XOR popcount)
        for p_sha, p_dhash in probe_hashes:
            if p_sha and row_sha and p_sha == row_sha:
                cand = ImageMemoryMatch(
                    asset_id=aid,
                    dhash64=row_dhash,
                    content_sha256=row_sha,
                    caption=caption,
                    seen_count=seen_count,
                    first_seen_at=str(row.get("first_seen_at") or ""),
                    last_seen_at=str(row.get("last_seen_at") or ""),
                    linked_memory_ids=linked_ids,
                    match_kind="exact_sha256",
                    hamming_distance=0,
                    similarity=1.0,
                )
                prev = best_by_id.get(aid)
                if prev is None or cand.similarity > prev.similarity:
                    best_by_id[aid] = cand
            elif p_dhash and row_dhash:
                dist = hamming_distance_hex64(p_dhash, row_dhash)
                if dist <= safe_hamming:
                    sim = round(1.0 - (dist / 64.0), 4)
                    cand = ImageMemoryMatch(
                        asset_id=aid,
                        dhash64=row_dhash,
                        content_sha256=row_sha,
                        caption=caption,
                        seen_count=seen_count,
                        first_seen_at=str(row.get("first_seen_at") or ""),
                        last_seen_at=str(row.get("last_seen_at") or ""),
                        linked_memory_ids=linked_ids,
                        match_kind="dhash_near",
                        hamming_distance=dist,
                        similarity=sim,
                    )
                    prev = best_by_id.get(aid)
                    if prev is None or cand.similarity > prev.similarity:
                        best_by_id[aid] = cand

        # 2. Optional caption vector cosine similarity recall
        if query_embedding and row.get("embedding_blob"):
            row_vec = unpack_embedding_f32(row.get("embedding_blob"))
            sim = cosine_similarity(query_embedding, row_vec)
            if sim >= float(min_caption_similarity):
                cand = ImageMemoryMatch(
                    asset_id=aid,
                    dhash64=row_dhash,
                    content_sha256=row_sha,
                    caption=caption,
                    seen_count=seen_count,
                    first_seen_at=str(row.get("first_seen_at") or ""),
                    last_seen_at=str(row.get("last_seen_at") or ""),
                    linked_memory_ids=linked_ids,
                    match_kind="caption_vector",
                    hamming_distance=None,
                    similarity=round(sim, 4),
                )
                prev = best_by_id.get(aid)
                if prev is None or cand.similarity > prev.similarity:
                    best_by_id[aid] = cand

    ranked = sorted(
        best_by_id.values(),
        key=lambda m: (-m.similarity, -m.seen_count, m.asset_id),
    )[: max(1, int(limit or DEFAULT_VISUAL_HINT_LIMIT))]
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return ranked, elapsed_ms


def render_visual_memory_hints(
    matches: Sequence[ImageMemoryMatch],
    *,
    max_items: int = DEFAULT_VISUAL_HINT_LIMIT,
) -> str:
    """Format compact ``<visual_memory_hints>`` block for Zone C per-turn injection."""
    items = list(matches or ())[: max(1, int(max_items or DEFAULT_VISUAL_HINT_LIMIT))]
    if not items:
        return ""
    lines = [VISUAL_MEMORY_HINTS_HEADER]
    for idx, match in enumerate(items, start=1):
        caption = clean_text(match.caption, 200) or "（无历史图片说明）"
        when = clean_text(match.first_seen_at, 16).replace("T", " ")
        meta_parts = [f"seen={match.seen_count}", f"match={match.match_kind}"]
        if match.hamming_distance is not None:
            meta_parts.append(f"dhash_dist={match.hamming_distance}")
        else:
            meta_parts.append(f"sim={match.similarity:.2f}")
        if when:
            meta_parts.append(f"first_seen={when}")
        if match.linked_memory_ids:
            meta_parts.append(f"refs={','.join(match.linked_memory_ids[:2])}")
        lines.append(f"- [{idx}] {caption} ({', '.join(meta_parts)})")
    lines.append(VISUAL_MEMORY_HINTS_FOOTER)
    return "\n".join(lines)


def inject_visual_memory_hints(
    req: Any,
    matches: Sequence[ImageMemoryMatch],
    *,
    max_items: int = DEFAULT_VISUAL_HINT_LIMIT,
) -> bool:
    """Inject visual hints strictly into Zone C (``extra_user_content_parts``), never ``system_prompt``."""
    block = render_visual_memory_hints(matches, max_items=max_items)
    if not block or req is None:
        return False
    return bool(append_temp_text(req, block))

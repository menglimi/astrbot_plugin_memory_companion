"""Clean-room Telegram Desktop ``result.json`` streaming export parser.

Interoperates with the public Telegram Desktop JSON export schema (both
single-chat exports with top-level ``messages`` and full-account multi-chat
exports with top-level ``chats.list``) using pure Python standard library
streaming JSON decoding for bounded memory usage on large files.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, TextIO

from .local_time import local_tz
from .models import clean_text, sanitize_utf8_text, stable_fingerprint


TELEGRAM_PRIVATE_CHAT_TYPES = frozenset({"", "personal_chat", "bot_chat", "saved_messages"})
TELEGRAM_NON_PRIVATE_CHAT_TYPES = frozenset(
    {
        "private_group",
        "public_group",
        "private_supergroup",
        "public_supergroup",
        "private_channel",
        "public_channel",
        "replies",
        "verification_codes",
    }
)
TELEGRAM_CHAT_TYPES = (TELEGRAM_PRIVATE_CHAT_TYPES | TELEGRAM_NON_PRIVATE_CHAT_TYPES) - {""}

# Safety guard preventing runaway memory allocation on pathological inputs while
# comfortably covering multi-year 128 MiB private chat histories.
MAX_UPLOAD_MESSAGES_GUARD = 200_000
MAX_JSON_DEPTH = 128
_REPLY_SNIPPET_CACHE_LIMIT = 50_000
_STREAM_CHUNK_CHARS = 262_144
_STREAM_COMPACT_THRESHOLD = 131_072
_MAX_SINGLE_JSON_ELEMENT_CHARS = 2 * 1024 * 1024


class _HashingBinaryStream(io.BufferedIOBase):
    """Streaming binary proxy that updates a SHA-256 hasher as TextIOWrapper reads."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self._hasher = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def read(self, size: int | None = -1) -> bytes:
        data = self._raw.read(-1 if size is None else size)
        if data:
            self._hasher.update(data)
        return data

    def read1(self, size: int = -1) -> bytes:
        reader = getattr(self._raw, "read1", self._raw.read)
        data = reader(size)
        if data:
            self._hasher.update(data)
        return data

    def drain_and_hexdigest(self) -> str:
        while True:
            chunk = self._raw.read(65536)
            if not chunk:
                break
            self._hasher.update(chunk)
        return self._hasher.hexdigest()

    @property
    def closed(self) -> bool:
        return bool(self._raw.closed)

    def close(self) -> None:
        self._raw.close()


def _assert_max_json_depth(value: Any, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively verify a decoded JSON container does not exceed ``max_depth``."""
    if not isinstance(value, (dict, list)):
        return
    limit = max(1, int(max_depth))
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            raise ValueError(f"JSON 嵌套深度超过安全上限（{limit} 层）")
        if isinstance(node, dict):
            for child in node.values():
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
        elif isinstance(node, list):
            for child in node:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


@dataclass(slots=True)
class TelegramChatSummary:
    index: int
    chat_id: str
    name: str
    chat_type: str
    is_private: bool
    message_count: int = 0
    service_count: int = 0
    first_at: str = ""
    last_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "chat_id": self.chat_id,
            "name": self.name,
            "chat_type": self.chat_type,
            "is_private": self.is_private,
            "message_count": self.message_count,
            "service_count": self.service_count,
            "first_at": self.first_at,
            "last_at": self.last_at,
        }


@dataclass(slots=True)
class TelegramInspectionResult:
    format_kind: str  # "qq_chat_exporter" | "telegram_single" | "telegram_multi" | "unknown"
    chats: list[TelegramChatSummary] = field(default_factory=list)
    personal_information: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TelegramParseResult:
    needs_chat_selection: bool
    source_format: str
    chats: list[dict[str, Any]] = field(default_factory=list)
    personal_information: dict[str, Any] = field(default_factory=dict)
    chat_id: str = ""
    chat_name: str = ""
    chat_type: str = ""
    is_private: bool = True
    messages: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    source_metadata: dict[str, Any] = field(default_factory=dict)
    identity_context: dict[str, Any] = field(default_factory=dict)
    speaker_suggestions: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False


class _StreamingJsonReader:
    """Bounded-memory streaming JSON object/array reader built purely on stdlib.

    Uses ``json.JSONDecoder.raw_decode`` on a sliding text window while skipping
    unselected branches in O(depth) memory without instantiating Python dicts.
    """

    def __init__(self, stream: TextIO, *, chunk_chars: int = _STREAM_CHUNK_CHARS) -> None:
        self._stream = stream
        self._chunk_chars = max(4096, int(chunk_chars))
        self._decoder = json.JSONDecoder()
        self._buf = ""
        self._pos = 0
        self._eof = False

    def _compact(self) -> None:
        if self._pos >= _STREAM_COMPACT_THRESHOLD:
            self._buf = self._buf[self._pos :]
            self._pos = 0

    def _read_more(self) -> bool:
        if self._eof:
            return False
        if self._pos > 0:
            self._buf = self._buf[self._pos :]
            self._pos = 0
        chunk = self._stream.read(self._chunk_chars)
        if not chunk:
            self._eof = True
            return False
        self._buf += chunk
        return True

    def skip_ws(self) -> None:
        while True:
            length = len(self._buf)
            while self._pos < length and self._buf[self._pos] in " \t\r\n":
                self._pos += 1
            if self._pos < length:
                self._compact()
                return
            if not self._read_more():
                return

    def peek_char(self) -> str:
        self.skip_ws()
        if self._pos >= len(self._buf):
            return ""
        return self._buf[self._pos]

    def expect_char(self, expected: str) -> None:
        ch = self.peek_char()
        if ch != expected:
            raise ValueError(f"JSON 格式无效：预期 {expected!r}，实际读取到 {ch or 'EOF'!r}")
        self._pos += 1

    def read_value(self, *, max_chars: int = _MAX_SINGLE_JSON_ELEMENT_CHARS, max_depth: int = MAX_JSON_DEPTH) -> Any:
        self.skip_ws()
        if self._pos >= len(self._buf):
            raise ValueError("JSON 解析失败：文件意外提前结束")
        while True:
            try:
                value, next_pos = self._decoder.raw_decode(self._buf, self._pos)
            except RecursionError as exc:
                raise ValueError(f"JSON 嵌套深度超过安全上限（{max_depth} 层）") from exc
            except json.JSONDecodeError as exc:
                if self._eof:
                    raise ValueError(f"JSON 解析失败：{exc.msg}") from exc
                if len(self._buf) - self._pos >= max_chars:
                    raise ValueError("JSON 单个元素过大，超出安全解析上限") from exc
                if not self._read_more():
                    raise ValueError(f"JSON 解析失败：{exc.msg}") from exc
                continue

            # Guard against chunk-boundary truncation of numbers/keywords:
            # if decoding stopped exactly at the buffer end before EOF, pull one
            # more chunk and re-decode so digits are never split mid-token.
            if next_pos >= len(self._buf) and not self._eof:
                if len(self._buf) - self._pos < max_chars and self._read_more():
                    continue
            _assert_max_json_depth(value, max_depth=max_depth)
            self._pos = next_pos
            self._compact()
            return value

    def _skip_string(self) -> None:
        self.expect_char('"')
        while True:
            length = len(self._buf)
            pos = self._pos
            while pos < length:
                quote_idx = self._buf.find('"', pos)
                slash_idx = self._buf.find("\\", pos)
                if quote_idx == -1 and slash_idx == -1:
                    pos = length
                    break
                if slash_idx != -1 and (quote_idx == -1 or slash_idx < quote_idx):
                    if slash_idx + 1 >= length:
                        self._pos = slash_idx
                        if not self._read_more():
                            raise ValueError("JSON 解析失败：字符串转义未结束")
                        length = len(self._buf)
                        pos = self._pos
                        continue
                    pos = slash_idx + 2
                    continue
                self._pos = quote_idx + 1
                self._compact()
                return
            self._pos = pos
            if not self._read_more():
                raise ValueError("JSON 解析失败：字符串未闭合")

    def skip_value(self, *, max_depth: int = MAX_JSON_DEPTH) -> None:
        """Skip any JSON value iteratively without allocating Python containers."""
        depth_limit = max(1, int(max_depth))
        depth = 0
        stack: list[str] = ["value"]
        while stack:
            state = stack.pop()
            if state == "value":
                ch = self.peek_char()
                if not ch:
                    raise ValueError("JSON 解析失败：文件意外提前结束")
                if ch == '"':
                    self._skip_string()
                elif ch == "{":
                    self._pos += 1
                    depth += 1
                    if depth > depth_limit:
                        raise ValueError(f"JSON 嵌套深度超过安全上限（{depth_limit} 层）")
                    if self.peek_char() == "}":
                        self._pos += 1
                        depth -= 1
                    else:
                        stack.append("obj_next")
                        stack.append("obj_entry")
                elif ch == "[":
                    self._pos += 1
                    depth += 1
                    if depth > depth_limit:
                        raise ValueError(f"JSON 嵌套深度超过安全上限（{depth_limit} 层）")
                    if self.peek_char() == "]":
                        self._pos += 1
                        depth -= 1
                    else:
                        stack.append("arr_next")
                        stack.append("value")
                else:
                    self.read_value()
            elif state == "obj_entry":
                self._skip_string()
                self.expect_char(":")
                stack.append("value")
            elif state == "obj_next":
                ch = self.peek_char()
                if ch == ",":
                    self._pos += 1
                    stack.append("obj_next")
                    stack.append("obj_entry")
                elif ch == "}":
                    self._pos += 1
                    depth -= 1
                else:
                    raise ValueError(f"JSON 对象格式无效：预期 ',' 或 '}}'，实际为 {ch or 'EOF'!r}")
            elif state == "arr_next":
                ch = self.peek_char()
                if ch == ",":
                    self._pos += 1
                    stack.append("arr_next")
                    stack.append("value")
                elif ch == "]":
                    self._pos += 1
                    depth -= 1
                else:
                    raise ValueError(f"JSON 数组格式无效：预期 ',' 或 ']'，实际为 {ch or 'EOF'!r}")

    def iter_object_keys(self) -> Iterator[str]:
        """Yield keys in a JSON object; caller MUST consume or skip each value."""
        self.expect_char("{")
        if self.peek_char() == "}":
            self._pos += 1
            return
        while True:
            key = self.read_value()
            if not isinstance(key, str):
                raise ValueError("JSON 对象键必须是字符串")
            self.expect_char(":")
            yield key
            sep = self.peek_char()
            if sep == ",":
                self._pos += 1
                continue
            if sep == "}":
                self._pos += 1
                return
            raise ValueError(f"JSON 对象格式无效：预期 ',' 或 '}}'，实际为 {sep or 'EOF'!r}")

    def iter_array_items(self) -> Iterator[Any]:
        """Yield decoded elements from a JSON array one item at a time."""
        self.expect_char("[")
        if self.peek_char() == "]":
            self._pos += 1
            return
        while True:
            yield self.read_value()
            sep = self.peek_char()
            if sep == ",":
                self._pos += 1
                continue
            if sep == "]":
                self._pos += 1
                return
            raise ValueError(f"JSON 数组格式无效：预期 ',' 或 ']'，实际为 {sep or 'EOF'!r}")


def _looks_like_telegram_message(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    msg_type = clean_text(raw.get("type"), 40).casefold()
    if msg_type in {"message", "service"} and (
        "date_unixtime" in raw
        or "date" in raw
        or "from_id" in raw
        or "text_entities" in raw
        or "actor_id" in raw
        or "action" in raw
    ):
        return True
    if "date_unixtime" in raw and ("from" in raw or "from_id" in raw or "text" in raw):
        return True
    if "text_entities" in raw and isinstance(raw.get("text_entities"), list):
        return True
    return False


def _strip_telegram_user_prefix(raw_id: Any) -> str:
    text = clean_text(raw_id, 120)
    if text.lower().startswith("user") and text[4:].isdigit():
        return text[4:]
    return text


def _normalize_chat_id(raw_id: Any, *, fallback_index: int = 0) -> str:
    if raw_id is not None and not isinstance(raw_id, bool):
        text = clean_text(raw_id, 120)
        if text:
            return text
    return f"index:{fallback_index}"


def _extract_entity_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return ""
    entity_type = clean_text(item.get("type"), 40).casefold()
    text = str(item.get("text") or "")
    if entity_type == "text_link":
        href = clean_text(item.get("href"), 2000)
        if href and href != text.strip():
            return f"[{text}]({href})" if text.strip() else href
        return text or href
    if entity_type == "link":
        href = clean_text(item.get("href"), 2000)
        return text or href
    if entity_type == "pre":
        if not text:
            return ""
        lang = clean_text(item.get("language"), 40)
        return f"\n```{lang}\n{text}\n```\n"
    if entity_type == "code":
        if not text:
            return ""
        if "`" not in text and "\n" not in text:
            return f"`{text}`"
        return text
    return text


def _extract_rich_text(raw_text: Any, raw_entities: Any = None) -> str:
    """Reconstruct full plain/markdown text from Telegram ``text`` and ``text_entities``."""
    parts: list[str] = []
    if isinstance(raw_text, list) and raw_text:
        entity_hrefs: dict[str, str] = {}
        if isinstance(raw_entities, list):
            for ent in raw_entities:
                if isinstance(ent, dict) and clean_text(ent.get("type"), 40).casefold() == "text_link":
                    ent_text = str(ent.get("text") or "")
                    ent_href = clean_text(ent.get("href"), 2000)
                    if ent_text and ent_href and ent_text not in entity_hrefs:
                        entity_hrefs[ent_text] = ent_href
        for item in raw_text:
            if (
                isinstance(item, dict)
                and clean_text(item.get("type"), 40).casefold() == "text_link"
                and not clean_text(item.get("href"), 2000)
            ):
                fallback_href = entity_hrefs.get(str(item.get("text") or ""), "")
                if fallback_href:
                    item = {**item, "href": fallback_href}
            piece = _extract_entity_text(item)
            if piece:
                parts.append(piece)
        rendered = "".join(parts)
    elif isinstance(raw_entities, list) and any(isinstance(ent, dict) for ent in raw_entities):
        for ent in raw_entities:
            piece = _extract_entity_text(ent)
            if piece:
                parts.append(piece)
        rendered = "".join(parts)
    elif isinstance(raw_text, str):
        rendered = raw_text
    else:
        rendered = ""
    return sanitize_utf8_text(rendered).replace("\r\n", "\n").replace("\r", "\n").strip()


def _extract_media_placeholder(raw: dict[str, Any]) -> str:
    media_type = clean_text(raw.get("media_type"), 60).casefold()
    if media_type == "sticker":
        emoji = clean_text(raw.get("sticker_emoji"), 16)
        return f"[贴纸 {emoji}]" if emoji else "[贴纸]"
    if media_type == "voice_message":
        duration = raw.get("duration_seconds")
        try:
            secs = int(duration) if duration is not None and not isinstance(duration, bool) else 0
        except (TypeError, ValueError):
            secs = 0
        return f"[语音 {secs}s]" if secs > 0 else "[语音]"
    if media_type == "video_message":
        return "[视频消息]"
    if media_type == "video_file":
        return "[视频]"
    if media_type == "animation":
        return "[动图]"
    if media_type == "audio_file":
        title = clean_text(raw.get("title"), 80)
        performer = clean_text(raw.get("performer"), 60)
        label = f"{performer} - {title}" if performer and title else (title or performer)
        return f"[音频: {label}]" if label else "[音频]"
    if media_type:
        return f"[媒体: {media_type}]"

    if clean_text(raw.get("photo"), 240):
        return "[图片]"

    poll = raw.get("poll")
    if isinstance(poll, dict):
        question = _extract_rich_text(poll.get("question"))
        return f"[投票: {clean_text(question, 120)}]" if question else "[投票]"

    if isinstance(raw.get("location_information"), dict):
        return "[位置]"

    contact = raw.get("contact_information")
    if isinstance(contact, dict):
        first = clean_text(contact.get("first_name"), 40)
        last = clean_text(contact.get("last_name"), 40)
        full_name = f"{first} {last}".strip() or clean_text(contact.get("phone_number"), 40)
        return f"[联系人: {full_name}]" if full_name else "[联系人]"

    file_ref = clean_text(raw.get("file"), 240)
    if file_ref:
        file_name = clean_text(raw.get("file_name"), 120) or Path(file_ref).name
        if file_name and not file_name.startswith("("):
            return f"[文件: {file_name}]"
        return "[文件]"
    return ""


def _parse_telegram_time(raw: dict[str, Any]) -> tuple[datetime, datetime, str] | None:
    """Return ``(local_dt, utc_dt, raw_time_str)`` prioritizing ``date_unixtime``."""
    raw_unix = raw.get("date_unixtime")
    raw_date = clean_text(raw.get("date"), 80)
    if raw_unix is not None and not isinstance(raw_unix, bool):
        text_unix = str(raw_unix).strip()
        if text_unix:
            try:
                ts = float(text_unix)
                if math.isfinite(ts) and ts > 0:
                    if ts > 10_000_000_000:
                        ts /= 1000.0
                    utc_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                    return utc_dt.astimezone(local_tz()), utc_dt, raw_date or text_unix
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    if not raw_date:
        return None
    try:
        moment = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=local_tz())
    local_dt = moment.astimezone(local_tz())
    utc_dt = local_dt.astimezone(timezone.utc)
    return local_dt, utc_dt, raw_date


def _telegram_speaker(raw: dict[str, Any]) -> tuple[str, str, str]:
    name = clean_text(raw.get("from"), 80)
    from_id = clean_text(raw.get("from_id"), 120)
    if name and from_id:
        return f"{name} [{from_id}]", from_id, name
    label = name or from_id or "未知说话人"
    return label, from_id, name


class TelegramExportParser:
    """Clean-room parser for Telegram Desktop single-chat & multi-chat ``result.json``."""

    @staticmethod
    def is_telegram_export_payload(payload: Any) -> bool:
        """Fast in-memory detection matching both single-chat and multi-chat exports."""
        if not isinstance(payload, dict):
            return False
        metadata = payload.get("metadata")
        if isinstance(metadata, dict) and clean_text(metadata.get("name"), 80) == "QQChatExporter":
            return False
        chats = payload.get("chats")
        if isinstance(chats, dict) and isinstance(chats.get("list"), list):
            chat_list = chats["list"]
            if any(
                isinstance(item, dict)
                and (isinstance(item.get("messages"), list) or clean_text(item.get("type"), 40).casefold() in TELEGRAM_CHAT_TYPES)
                for item in chat_list[:10]
            ):
                return True
            if "personal_information" in payload or "about" in payload:
                return True
        raw_messages = payload.get("messages")
        if isinstance(raw_messages, list):
            chat_type = clean_text(payload.get("type"), 40).casefold()
            if chat_type in TELEGRAM_CHAT_TYPES:
                return True
            if raw_messages and any(_looks_like_telegram_message(item) for item in raw_messages[:10]):
                return True
            if "id" in payload and "name" in payload and raw_messages:
                return True
        return False

    def inspect_stream(self, stream: TextIO) -> TelegramInspectionResult:
        """Stream-inspect a JSON file/stream in O(1) memory to detect format and list chats."""
        reader = _StreamingJsonReader(stream)
        if reader.peek_char() != "{":
            return TelegramInspectionResult(format_kind="unknown")

        top_name = ""
        top_type = ""
        top_id: Any = None
        has_top_name = False
        has_top_id = False
        has_about = False
        personal_info: dict[str, Any] = {}
        is_qq_exporter = False
        single_messages_seen = False
        single_summary: TelegramChatSummary | None = None
        single_has_tg_shape = False
        chats_list_seen = False
        multi_chats: list[TelegramChatSummary] = []

        for key in reader.iter_object_keys():
            if key == "metadata" and reader.peek_char() == "{":
                meta = reader.read_value()
                if isinstance(meta, dict) and clean_text(meta.get("name"), 80) == "QQChatExporter":
                    is_qq_exporter = True
                    return TelegramInspectionResult(format_kind="qq_chat_exporter")
            elif key == "name" and reader.peek_char() == '"':
                top_name = clean_text(reader.read_value(), 120)
                has_top_name = True
            elif key == "type" and reader.peek_char() == '"':
                top_type = clean_text(reader.read_value(), 40).casefold()
            elif key == "id" and reader.peek_char() not in "{[":
                top_id = reader.read_value()
                has_top_id = True
            elif key == "about":
                has_about = True
                reader.skip_value()
            elif key == "personal_information" and reader.peek_char() == "{":
                info = reader.read_value()
                if isinstance(info, dict):
                    personal_info = info
            elif key == "messages" and reader.peek_char() == "[":
                single_messages_seen = True
                msg_count, svc_count, first_at, last_at, tg_shape = self._scan_messages_summary(reader)
                single_has_tg_shape = tg_shape
                single_summary = TelegramChatSummary(
                    index=0,
                    chat_id=_normalize_chat_id(top_id, fallback_index=0),
                    name=top_name or "Telegram 会话",
                    chat_type=top_type or "personal_chat",
                    is_private=(top_type in TELEGRAM_PRIVATE_CHAT_TYPES),
                    message_count=msg_count,
                    service_count=svc_count,
                    first_at=first_at,
                    last_at=last_at,
                )
            elif key == "chats" and reader.peek_char() == "{":
                for sub_key in reader.iter_object_keys():
                    if sub_key == "list" and reader.peek_char() == "[":
                        chats_list_seen = True
                        multi_chats = self._scan_chats_list(reader)
                    else:
                        reader.skip_value()
            else:
                reader.skip_value()

        if is_qq_exporter:
            return TelegramInspectionResult(format_kind="qq_chat_exporter")

        if chats_list_seen and (multi_chats or personal_info or has_about):
            return TelegramInspectionResult(
                format_kind="telegram_multi",
                chats=multi_chats,
                personal_information=personal_info,
            )

        if single_messages_seen and single_summary is not None:
            single_summary.chat_id = _normalize_chat_id(top_id, fallback_index=0)
            if top_name:
                single_summary.name = top_name
            if top_type:
                single_summary.chat_type = top_type
                single_summary.is_private = top_type in TELEGRAM_PRIVATE_CHAT_TYPES
            is_tg = (
                top_type in TELEGRAM_CHAT_TYPES
                or single_has_tg_shape
                or (has_top_id and has_top_name and (single_summary.message_count > 0 or single_summary.service_count > 0))
            )
            if is_tg:
                return TelegramInspectionResult(
                    format_kind="telegram_single",
                    chats=[single_summary],
                    personal_information=personal_info,
                )

        return TelegramInspectionResult(format_kind="unknown")

    def inspect_file(self, path: Path) -> TelegramInspectionResult:
        with path.open("r", encoding="utf-8-sig", errors="strict") as handle:
            return self.inspect_stream(handle)

    def inspect_file_with_hash(self, path: Path) -> tuple[TelegramInspectionResult, str]:
        """Inspect a JSON file and compute its full-file SHA-256 in a single disk pass."""
        with path.open("rb") as raw_handle:
            proxy = _HashingBinaryStream(raw_handle)
            wrapper = io.TextIOWrapper(proxy, encoding="utf-8-sig", errors="strict")
            try:
                inspection = self.inspect_stream(wrapper)
            finally:
                wrapper.detach()
            digest = proxy.drain_and_hexdigest()
            return inspection, digest

    def inspect_text(self, text: str) -> TelegramInspectionResult:
        return self.inspect_stream(io.StringIO(text.lstrip("\ufeff")))

    @staticmethod
    def _scan_messages_summary(reader: _StreamingJsonReader) -> tuple[int, int, str, str, bool]:
        msg_count = 0
        svc_count = 0
        first_at = ""
        last_at = ""
        has_tg_shape = False
        probe_checked = 0
        for raw in reader.iter_array_items():
            if not isinstance(raw, dict):
                continue
            if probe_checked < 12:
                probe_checked += 1
                if _looks_like_telegram_message(raw):
                    has_tg_shape = True
            msg_type = clean_text(raw.get("type"), 40).casefold()
            if msg_type == "service" or (msg_type and msg_type != "message"):
                svc_count += 1
                continue
            parsed_time = _parse_telegram_time(raw)
            if parsed_time is None:
                continue
            local_dt = parsed_time[0].isoformat(timespec="seconds")
            msg_count += 1
            if not first_at or local_dt < first_at:
                first_at = local_dt
            if not last_at or local_dt > last_at:
                last_at = local_dt
        return msg_count, svc_count, first_at, last_at, has_tg_shape

    def _scan_chats_list(self, reader: _StreamingJsonReader) -> list[TelegramChatSummary]:
        summaries: list[TelegramChatSummary] = []
        reader.expect_char("[")
        if reader.peek_char() == "]":
            reader._pos += 1
            return summaries
        chat_index = 0
        while True:
            if reader.peek_char() != "{":
                reader.skip_value()
            else:
                c_name = ""
                c_type = ""
                c_id: Any = None
                msg_count = 0
                svc_count = 0
                first_at = ""
                last_at = ""
                for key in reader.iter_object_keys():
                    if key == "name" and reader.peek_char() == '"':
                        c_name = clean_text(reader.read_value(), 120)
                    elif key == "type" and reader.peek_char() == '"':
                        c_type = clean_text(reader.read_value(), 40).casefold()
                    elif key == "id" and reader.peek_char() not in "{[":
                        c_id = reader.read_value()
                    elif key == "messages" and reader.peek_char() == "[":
                        msg_count, svc_count, first_at, last_at, _ = self._scan_messages_summary(reader)
                    else:
                        reader.skip_value()
                cid = _normalize_chat_id(c_id, fallback_index=chat_index)
                summaries.append(
                    TelegramChatSummary(
                        index=chat_index,
                        chat_id=cid,
                        name=c_name or f"会话 {cid}",
                        chat_type=c_type or "personal_chat",
                        is_private=(c_type in TELEGRAM_PRIVATE_CHAT_TYPES),
                        message_count=msg_count,
                        service_count=svc_count,
                        first_at=first_at,
                        last_at=last_at,
                    )
                )
                chat_index += 1
            sep = reader.peek_char()
            if sep == ",":
                reader._pos += 1
                continue
            if sep == "]":
                reader._pos += 1
                return summaries
            raise ValueError(f"Telegram chats.list 格式无效：预期 ',' 或 ']'，实际为 {sep or 'EOF'!r}")

    def parse_file(
        self,
        path: Path,
        *,
        source_hash: str = "",
        chat_id: str = "",
        max_messages: int = MAX_UPLOAD_MESSAGES_GUARD,
        inspection: TelegramInspectionResult | None = None,
    ) -> TelegramParseResult:
        """Stream-parse a Telegram Desktop ``result.json`` file from disk."""
        if inspection is None:
            if not source_hash:
                inspection, source_hash = self.inspect_file_with_hash(path)
            else:
                inspection = self.inspect_file(path)
        elif not source_hash:
            source_hash = self._sha256_file(path)
        return self._dispatch_parse(
            inspection=inspection,
            open_stream=lambda: path.open("r", encoding="utf-8-sig", errors="strict"),
            source_hash=source_hash,
            chat_id=chat_id,
            max_messages=max_messages,
        )

    def parse_text(
        self,
        text: str,
        *,
        source_hash: str = "",
        chat_id: str = "",
        max_messages: int = MAX_UPLOAD_MESSAGES_GUARD,
        inspection: TelegramInspectionResult | None = None,
    ) -> TelegramParseResult:
        """Parse a Telegram Desktop ``result.json`` text string."""
        cleaned = sanitize_utf8_text(text).lstrip("\ufeff")
        if not source_hash:
            source_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        if inspection is None:
            inspection = self.inspect_text(cleaned)
        return self._dispatch_parse(
            inspection=inspection,
            open_stream=lambda: io.StringIO(cleaned),
            source_hash=source_hash,
            chat_id=chat_id,
            max_messages=max_messages,
        )

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    def _dispatch_parse(
        self,
        *,
        inspection: TelegramInspectionResult,
        open_stream: Any,
        source_hash: str,
        chat_id: str,
        max_messages: int,
    ) -> TelegramParseResult:
        if inspection.format_kind not in {"telegram_single", "telegram_multi"}:
            raise ValueError(
                "该 JSON 不是 QQChatExporter 或 Telegram Desktop 聊天导出文件；"
                "请导入 QQChatExporter JSON 或 Telegram Desktop 导出的 result.json，"
                "其他记忆备份请使用对应的可移植档案入口"
            )

        requested_chat = clean_text(chat_id, 120)
        if inspection.format_kind == "telegram_multi":
            chats = inspection.chats
            if not chats:
                raise ValueError("Telegram 多会话导出文件（chats.list）中没有任何会话")
            if not requested_chat:
                if len(chats) == 1:
                    target_chat = chats[0]
                else:
                    return TelegramParseResult(
                        needs_chat_selection=True,
                        source_format="telegram_export_multi_json",
                        chats=[item.to_dict() for item in chats],
                        personal_information=self._safe_personal_info(inspection.personal_information),
                    )
            else:
                target_chat = self._resolve_selected_chat(chats, requested_chat)
            with open_stream() as stream:
                return self._parse_multi_chat_stream(
                    stream,
                    target_chat=target_chat,
                    all_chats=chats,
                    personal_info=inspection.personal_information,
                    source_hash=source_hash,
                    max_messages=max_messages,
                )

        # Single-chat Telegram export
        target_chat = inspection.chats[0]
        with open_stream() as stream:
            return self._parse_single_chat_stream(
                stream,
                target_chat=target_chat,
                personal_info=inspection.personal_information,
                source_hash=source_hash,
                max_messages=max_messages,
            )

    @staticmethod
    def _resolve_selected_chat(chats: list[TelegramChatSummary], selector: str) -> TelegramChatSummary:
        clean_selector = clean_text(selector, 120)
        for item in chats:
            if item.chat_id == clean_selector or f"index:{item.index}" == clean_selector:
                return item
        name_matches = [item for item in chats if item.name.casefold() == clean_selector.casefold()]
        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) > 1:
            raise ValueError(f"存在多个同名 Telegram 会话“{clean_selector}”，请按 chat_id 精确选择")
        raise ValueError(f"未在 Telegram 导出文件中找到指定会话：{clean_selector}")

    def _parse_single_chat_stream(
        self,
        stream: TextIO,
        *,
        target_chat: TelegramChatSummary,
        personal_info: dict[str, Any],
        source_hash: str,
        max_messages: int,
    ) -> TelegramParseResult:
        reader = _StreamingJsonReader(stream)
        chat_name = target_chat.name
        chat_type = target_chat.chat_type
        chat_id = target_chat.chat_id
        collected: dict[str, Any] | None = None

        for key in reader.iter_object_keys():
            if key == "name" and reader.peek_char() == '"':
                chat_name = clean_text(reader.read_value(), 120) or chat_name
            elif key == "type" and reader.peek_char() == '"':
                chat_type = clean_text(reader.read_value(), 40).casefold() or chat_type
            elif key == "id" and reader.peek_char() not in "{[":
                chat_id = _normalize_chat_id(reader.read_value(), fallback_index=0)
            elif key == "personal_information" and reader.peek_char() == "{":
                info = reader.read_value()
                if isinstance(info, dict):
                    personal_info = info
            elif key == "messages" and reader.peek_char() == "[":
                collected = self._consume_messages_array(
                    reader,
                    chat_id=chat_id,
                    chat_name=chat_name,
                    chat_type=chat_type,
                    max_messages=max_messages,
                )
            else:
                reader.skip_value()

        if collected is None:
            raise ValueError("Telegram 导出文件缺少 messages 数组")
        return self._finalize_result(
            collected=collected,
            chat_id=chat_id,
            chat_name=chat_name,
            chat_type=chat_type,
            personal_info=personal_info,
            source_format="telegram_export_json",
            all_chats=[target_chat],
            source_hash=source_hash,
        )

    def _parse_multi_chat_stream(
        self,
        stream: TextIO,
        *,
        target_chat: TelegramChatSummary,
        all_chats: list[TelegramChatSummary],
        personal_info: dict[str, Any],
        source_hash: str,
        max_messages: int,
    ) -> TelegramParseResult:
        reader = _StreamingJsonReader(stream)
        collected: dict[str, Any] | None = None
        chat_name = target_chat.name
        chat_type = target_chat.chat_type
        chat_id = target_chat.chat_id

        for key in reader.iter_object_keys():
            if key == "personal_information" and reader.peek_char() == "{":
                info = reader.read_value()
                if isinstance(info, dict):
                    personal_info = info
            elif key == "chats" and reader.peek_char() == "{":
                for sub_key in reader.iter_object_keys():
                    if sub_key == "list" and reader.peek_char() == "[":
                        reader.expect_char("[")
                        if reader.peek_char() == "]":
                            reader._pos += 1
                            continue
                        current_index = 0
                        while True:
                            if current_index != target_chat.index or reader.peek_char() != "{":
                                reader.skip_value()
                            else:
                                for c_key in reader.iter_object_keys():
                                    if c_key == "name" and reader.peek_char() == '"':
                                        chat_name = clean_text(reader.read_value(), 120) or chat_name
                                    elif c_key == "type" and reader.peek_char() == '"':
                                        chat_type = clean_text(reader.read_value(), 40).casefold() or chat_type
                                    elif c_key == "id" and reader.peek_char() not in "{[":
                                        chat_id = _normalize_chat_id(reader.read_value(), fallback_index=current_index)
                                    elif c_key == "messages" and reader.peek_char() == "[":
                                        collected = self._consume_messages_array(
                                            reader,
                                            chat_id=chat_id,
                                            chat_name=chat_name,
                                            chat_type=chat_type,
                                            max_messages=max_messages,
                                        )
                                    else:
                                        reader.skip_value()
                            current_index += 1
                            sep = reader.peek_char()
                            if sep == ",":
                                reader._pos += 1
                                continue
                            if sep == "]":
                                reader._pos += 1
                                break
                            raise ValueError("Telegram chats.list 格式无效")
                    else:
                        reader.skip_value()
            else:
                reader.skip_value()

        if collected is None:
            raise ValueError(f"未在 Telegram 多会话导出中读取到会话 {target_chat.name} 的消息")
        return self._finalize_result(
            collected=collected,
            chat_id=chat_id,
            chat_name=chat_name,
            chat_type=chat_type,
            personal_info=personal_info,
            source_format="telegram_export_multi_json",
            all_chats=all_chats,
            source_hash=source_hash,
        )

    def _consume_messages_array(
        self,
        reader: _StreamingJsonReader,
        *,
        chat_id: str,
        chat_name: str,
        chat_type: str,
        max_messages: int,
    ) -> dict[str, Any]:
        conversation_identity = stable_fingerprint(
            "telegram_export",
            clean_text(chat_type, 40).casefold(),
            clean_text(chat_id, 120),
            clean_text(chat_name, 120) if not chat_id or chat_id.startswith("index:") else "",
        )
        limit = max(1, int(max_messages or MAX_UPLOAD_MESSAGES_GUARD))
        messages: list[dict[str, Any]] = []
        skipped_service = 0
        skipped_invalid_time = 0
        skipped_empty = 0
        skipped_duplicate = 0
        truncated = False
        seen_ids: set[str] = set()
        seen_snippets: dict[str, tuple[str, str]] = {}
        sender_ids: dict[str, str] = {}
        sender_names: dict[str, str] = {}
        reply_count = 0
        forwarded_count = 0
        media_count = 0

        for source_line, raw in enumerate(reader.iter_array_items(), start=1):
            if not isinstance(raw, dict):
                continue
            msg_type = clean_text(raw.get("type"), 40).casefold()
            if msg_type == "service" or (msg_type and msg_type != "message"):
                skipped_service += 1
                continue
            if len(messages) >= limit:
                truncated = True
                continue

            parsed_time = _parse_telegram_time(raw)
            if parsed_time is None:
                skipped_invalid_time += 1
                continue
            local_dt, utc_dt, raw_time = parsed_time

            source_msg_id = ""
            raw_id = raw.get("id")
            if raw_id is not None and not isinstance(raw_id, bool):
                source_msg_id = clean_text(raw_id, 120)
            if source_msg_id:
                dedupe_key = stable_fingerprint(conversation_identity, source_msg_id)
                if dedupe_key in seen_ids:
                    skipped_duplicate += 1
                    continue
                seen_ids.add(dedupe_key)

            speaker, source_sender_id, display_name = _telegram_speaker(raw)
            sender_ids[speaker] = source_sender_id
            if display_name:
                sender_names[speaker] = display_name

            text_body = _extract_rich_text(raw.get("text"), raw.get("text_entities"))
            media_label = _extract_media_placeholder(raw)
            if media_label:
                media_count += 1
            if media_label and text_body:
                core_content = f"{media_label} {text_body}"
            elif media_label:
                core_content = media_label
            else:
                core_content = text_body

            if not core_content:
                skipped_empty += 1
                continue

            prefixes: list[str] = []
            reply_to_id = ""
            raw_reply = raw.get("reply_to_message_id")
            if raw_reply is not None and not isinstance(raw_reply, bool):
                reply_to_id = clean_text(raw_reply, 120)
            if reply_to_id:
                reply_count += 1
                target_info = seen_snippets.get(reply_to_id)
                if target_info is not None:
                    ref_speaker, ref_excerpt = target_info
                    prefixes.append(f"[回复 {ref_speaker} #{reply_to_id}: {ref_excerpt}]")
                else:
                    prefixes.append(f"[回复 #{reply_to_id}]")

            forwarded_from = clean_text(raw.get("forwarded_from"), 120)
            if forwarded_from:
                forwarded_count += 1
                prefixes.append(f"[转发自 {forwarded_from}]")

            content = (" ".join(prefixes) + " " + core_content).strip() if prefixes else core_content
            content = sanitize_utf8_text(content).strip()
            if not content:
                skipped_empty += 1
                continue
            if len(content) > 16000:
                content = content[:15999].rstrip() + "…"

            if source_msg_id and len(seen_snippets) < _REPLY_SNIPPET_CACHE_LIMIT:
                excerpt = clean_text(core_content.replace("\n", " "), 36)
                seen_snippets[source_msg_id] = (display_name or speaker, excerpt)

            try:
                sequence = int(raw_id) if raw_id is not None and not isinstance(raw_id, bool) else source_line
            except (TypeError, ValueError):
                sequence = source_line
            sequence = max(1, sequence)

            source_evidence = source_msg_id or stable_fingerprint(
                sequence,
                source_sender_id or speaker,
                utc_dt.isoformat(timespec="seconds"),
                content,
            )
            message_id = "tgexport_" + stable_fingerprint(conversation_identity, source_evidence)[:32]

            record: dict[str, Any] = {
                "sequence": sequence,
                "speaker": speaker,
                "raw_time": raw_time,
                "local_time": local_dt.isoformat(timespec="seconds"),
                "occurred_at": utc_dt.isoformat(timespec="seconds"),
                "inferred_year": False,
                "source_line": source_line,
                "content": content,
                "message_id": message_id,
                "source_message_id": source_msg_id,
                "source_message_seq": sequence,
                "source_sender_id": source_sender_id,
                "source_kind": "telegram_export",
            }
            if reply_to_id:
                record["reply_to_message_id"] = reply_to_id
            if forwarded_from:
                record["forwarded_from"] = forwarded_from
            if media_label:
                record["media_placeholder"] = media_label
            messages.append(record)

        return {
            "messages": messages,
            "skipped_service": skipped_service,
            "skipped_invalid_time": skipped_invalid_time,
            "skipped_empty": skipped_empty,
            "skipped_duplicate": skipped_duplicate,
            "truncated": truncated,
            "sender_ids": sender_ids,
            "sender_names": sender_names,
            "reply_count": reply_count,
            "forwarded_count": forwarded_count,
            "media_count": media_count,
        }

    @staticmethod
    def _safe_personal_info(info: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(info, dict):
            return {}
        out: dict[str, Any] = {}
        if info.get("user_id") is not None and not isinstance(info.get("user_id"), bool):
            out["user_id"] = clean_text(info.get("user_id"), 120)
        first = clean_text(info.get("first_name"), 60)
        last = clean_text(info.get("last_name"), 60)
        full_name = f"{first} {last}".strip()
        if full_name:
            out["name"] = full_name
        username = clean_text(info.get("username"), 80)
        if username:
            out["username"] = username
        return out

    def _finalize_result(
        self,
        *,
        collected: dict[str, Any],
        chat_id: str,
        chat_name: str,
        chat_type: str,
        personal_info: dict[str, Any],
        source_format: str,
        all_chats: list[TelegramChatSummary],
        source_hash: str,
    ) -> TelegramParseResult:
        messages: list[dict[str, Any]] = collected["messages"]
        if not messages:
            raise ValueError("Telegram 导出文件中没有可导入的非系统消息；请检查导出内容或选择其他会话")

        messages.sort(key=lambda item: (item["occurred_at"], item["sequence"], item["source_line"]))

        speakers: dict[str, int] = {}
        duplicate_times: dict[str, int] = {}
        for item in messages:
            sp = item["speaker"]
            speakers[sp] = speakers.get(sp, 0) + 1
            lt = item["local_time"]
            duplicate_times[lt] = duplicate_times.get(lt, 0) + 1

        safe_personal = self._safe_personal_info(personal_info)
        self_numeric_id = _strip_telegram_user_prefix(safe_personal.get("user_id", ""))
        peer_numeric_id = _strip_telegram_user_prefix(chat_id)
        sender_ids: dict[str, str] = collected["sender_ids"]
        sender_names: dict[str, str] = collected["sender_names"]

        is_private = clean_text(chat_type, 40).casefold() in TELEGRAM_PRIVATE_CHAT_TYPES
        suggestions: list[dict[str, Any]] = []
        target_users: list[dict[str, str]] = []
        bot_identity: dict[str, Any] = {}

        for sp, count in speakers.items():
            raw_sid = sender_ids.get(sp, "")
            norm_sid = _strip_telegram_user_prefix(raw_sid)
            suggested_role = "unknown"
            confidence = "low"
            reasons: list[str] = []
            rel_candidates: list[dict[str, str]] = []

            if self_numeric_id and norm_sid and norm_sid == self_numeric_id:
                suggested_role = "user"
                confidence = "high"
                reasons.append("Telegram 导出信息将此账号标记为当前导出用户（personal_information）")
                target_users.append({"user_id": norm_sid, "name": sender_names.get(sp) or safe_personal.get("name") or norm_sid})
                rel_candidates = [{"user_id": norm_sid, "name": sender_names.get(sp) or norm_sid}]
            elif chat_type == "bot_chat" and peer_numeric_id and norm_sid and norm_sid == peer_numeric_id:
                suggested_role = "bot"
                confidence = "high"
                reasons.append("Telegram 会话类型为 bot_chat，此说话人为目标 Bot 账号")
                bot_identity = {"bot_id": norm_sid, "self_ids": [norm_sid], "name": sender_names.get(sp) or chat_name}
            elif len(speakers) == 2 and self_numeric_id and any(
                _strip_telegram_user_prefix(sender_ids.get(other, "")) == self_numeric_id
                for other in speakers
                if other != sp
            ):
                suggested_role = "bot"
                confidence = "medium"
                reasons.append("另一位说话人为导出账号本人，此说话人推测为对话对象/Bot（可在确认区核对）")
                if norm_sid:
                    bot_identity = {"bot_id": norm_sid, "self_ids": [norm_sid], "name": sender_names.get(sp) or chat_name}
            elif chat_type == "bot_chat" and len(speakers) == 2 and peer_numeric_id and norm_sid != peer_numeric_id:
                suggested_role = "user"
                confidence = "high"
                reasons.append("Telegram bot_chat 中与 Bot 对话的用户账号")
                if norm_sid:
                    target_users.append({"user_id": norm_sid, "name": sender_names.get(sp) or norm_sid})
                    rel_candidates = [{"user_id": norm_sid, "name": sender_names.get(sp) or norm_sid}]

            suggestions.append(
                {
                    "speaker": sp,
                    "message_count": count,
                    "suggested_role": suggested_role,
                    "confidence": confidence,
                    "reasons": reasons,
                    "relationship_candidates": rel_candidates,
                    "entity_id": norm_sid,
                }
            )

        identity_context: dict[str, Any] = {
            "available": bool(target_users or bot_identity),
            "matches": {},
            "bot": bot_identity,
            "target_users": target_users,
        }

        warnings: list[str] = []
        if collected["skipped_service"]:
            warnings.append(f"已过滤 {collected['skipped_service']} 条 Telegram 服务/系统消息")
        if collected["skipped_invalid_time"]:
            warnings.append(f"已跳过 {collected['skipped_invalid_time']} 条缺少有效时间的消息")
        if collected["skipped_empty"]:
            warnings.append(f"已跳过 {collected['skipped_empty']} 条空内容消息")
        if collected["skipped_duplicate"]:
            warnings.append(f"已按原始消息 ID 去重 {collected['skipped_duplicate']} 条重复消息")
        if collected["truncated"]:
            warnings.append(
                f"该会话消息数量超出单批安全上限（{len(messages)} 条），已截断保留前 {len(messages)} 条；建议按时间分段导出"
            )
        if not is_private:
            warnings.append(f"该 Telegram 会话类型为 {chat_type}（非私聊）；当前不能直接进入单用户私聊记忆导入")

        stats = {
            "source_format": source_format,
            "message_count": len(messages),
            "speaker_count": len(speakers),
            "speakers": speakers,
            "first_at": messages[0]["local_time"],
            "last_at": messages[-1]["local_time"],
            "dialogue_chars": sum(len(str(item["content"])) for item in messages),
            "duplicate_timestamp_groups": sum(1 for count in duplicate_times.values() if count > 1),
            "skipped_service_count": collected["skipped_service"],
            "skipped_invalid_time_count": collected["skipped_invalid_time"],
            "skipped_empty_count": collected["skipped_empty"],
            "skipped_duplicate_count": collected["skipped_duplicate"],
            "reply_context_count": collected["reply_count"],
            "forwarded_message_count": collected["forwarded_count"],
            "media_message_count": collected["media_count"],
        }
        source_metadata = {
            "exporter": {"name": "Telegram Desktop", "format": source_format},
            "platform": "telegram",
            "chat_id": chat_id,
            "chat_name": chat_name,
            "chat_type": chat_type or "personal_chat",
            "is_private": is_private,
            "personal_information": safe_personal,
            "source_hash": source_hash,
        }

        return TelegramParseResult(
            needs_chat_selection=False,
            source_format=source_format,
            chats=[item.to_dict() for item in all_chats],
            personal_information=safe_personal,
            chat_id=chat_id,
            chat_name=chat_name,
            chat_type=chat_type or "personal_chat",
            is_private=is_private,
            messages=messages,
            stats=stats,
            source_metadata=source_metadata,
            identity_context=identity_context,
            speaker_suggestions=suggestions,
            warnings=warnings,
            truncated=bool(collected["truncated"]),
        )

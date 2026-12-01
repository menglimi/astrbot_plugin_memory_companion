from __future__ import annotations

import json
import os

import inspect
import re
from collections.abc import Mapping
from typing import Any, Callable

try:
    from ..unified_profile_contract import validate_profile_dto
except ImportError:  # Existing standalone core.* test/import compatibility.
    from unified_profile_contract import validate_profile_dto  # type: ignore[no-redef]

from .models import EntityRef, SessionContext, clean_text, normalize_explicit_person_binding



_ALIAS_CACHE = {"mtime": None, "map": {}}


def _identity_alias_path():
    """插件数据目录下的身份映射表。"""
    here = os.path.abspath(__file__)
    plugin_dir = os.path.dirname(os.path.dirname(here))          # .../data/plugins/<name>
    data_root = os.path.dirname(os.path.dirname(plugin_dir))     # .../data
    name = os.path.basename(plugin_dir)
    candidates = [
        os.path.join(data_root, "plugin_data", name, "identity_alias.json"),
        os.path.join(plugin_dir, "identity_alias.json"),
    ]
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
        candidates.insert(0, os.path.join(str(get_astrbot_data_path()), "plugin_data",
                                          name, "identity_alias.json"))
    except Exception:
        pass
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0]


_CONFIG_CACHE = {"mtime": None, "enabled": False}


def _identity_config_path():
    """插件配置：data/config/astrbot_plugin_memory_companion_config.json。"""
    here = os.path.abspath(__file__)
    plugin_dir = os.path.dirname(os.path.dirname(here))
    data_root = os.path.dirname(os.path.dirname(plugin_dir))
    return os.path.join(data_root, "config", os.path.basename(plugin_dir) + "_config.json")


def identity_merge_enabled():
    """跨平台身份归一开关，默认关闭（不配置就不改变任何行为）。"""
    try:
        path = _identity_config_path()
        mtime = os.path.getmtime(path) if os.path.exists(path) else None
        if mtime != _CONFIG_CACHE["mtime"]:
            enabled = False
            if mtime is not None:
                with open(path, encoding="utf-8-sig") as fh:
                    cfg = json.load(fh)
                if isinstance(cfg, dict):
                    section = cfg.get("identity")
                    if isinstance(section, dict):
                        enabled = bool(section.get("merge_platform_accounts", False))
                    if "merge_platform_accounts" in cfg:
                        enabled = bool(cfg.get("merge_platform_accounts"))
            _CONFIG_CACHE["mtime"] = mtime
            _CONFIG_CACHE["enabled"] = enabled
        return _CONFIG_CACHE["enabled"]
    except Exception:
        return False


def canonical_user_id(user_id):
    """把同一人在不同平台的账号归一到主 id（补丁）。

    映射表放在插件数据目录：data/plugin_data/astrbot_plugin_memory_companion/identity_alias.json
    形如 {"ou_xxx": "302578963"}；文件改动后下一条消息生效。
    """
    value = clean_text(user_id, 120)
    if not value:
        return value
    if not identity_merge_enabled():
        return value
    try:
        path = _identity_alias_path()
        mtime = os.path.getmtime(path) if os.path.exists(path) else None
        if mtime != _ALIAS_CACHE["mtime"]:
            mapping = {}
            if mtime is not None:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    mapping = {str(k).strip(): str(v).strip() for k, v in raw.items()
                               if str(k).strip() and str(v).strip()}
            _ALIAS_CACHE["mtime"] = mtime
            _ALIAS_CACHE["map"] = mapping
        return _ALIAS_CACHE["map"].get(value, value)
    except Exception:
        return value

async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


_GROUP_REPR_TAIL_RE = re.compile(
    r"\s+(?:Avatar|Owner\s*ID|Admin(?:\s*IDs?)?|Member\s*Count|Max\s*Member\s*Count|Description|Uin|Group\s*Memo)\s*[:：].*$",
    re.IGNORECASE,
)
_GROUP_REPR_PREFIX_RE = re.compile(
    r"^(?:Group\s*ID|Group\s*Name|Name|User\s*ID|User\s*Name|Nick(?:name)?|QQ)\s*[:：]\s*",
    re.IGNORECASE,
)
_GROUP_ID_NAME_RE = re.compile(
    r"^(?:Group\s*ID\s*[:：]\s*\S+|\d{4,})\s+(?:Group\s*)?Name\s*[:：]\s*",
    re.IGNORECASE,
)
_GROUP_DUMP_RE = re.compile(
    r"^(?:Group\s*ID\s*[:：]|Group\s*\(|<[\w.]+\s+object\s+at\s+0x[0-9a-f]+>)",
    re.IGNORECASE,
)
_GROUP_REPR_NAME_RE = re.compile(r"\b(?:group_name|groupname|name)\s*=\s*(['\"])(.*?)\1", re.IGNORECASE)
_EMPTY_GROUP_NAME_TOKENS = frozenset({"", "n/a", "none", "null", "unknown", "nil"})
_DISPLAY_NAME_REACTION_SUFFIX_RE = re.compile(
    r"(?:\s*(?:回应了你的消息\s*[:：].*|撤回了一条消息.*|(?:拍了拍|戳了戳)你.*|已将你(?:移出|禁言).*))+$"
)


def is_bloated_group_name_dump(value: Any) -> bool:
    """Identify a serialized Group representation in historical display fields."""
    if not isinstance(value, str):
        return False
    text = clean_text(value)
    return bool(_GROUP_DUMP_RE.match(text) or _GROUP_ID_NAME_RE.match(text))


def clean_group_display_name(value: Any) -> str:
    """Clean raw group display names and recover titles from stringified Group objects."""
    text = clean_text(value)
    if not text:
        return ""
    if _GROUP_ID_NAME_RE.match(text):
        text = _GROUP_ID_NAME_RE.sub("", text)
    elif _GROUP_DUMP_RE.match(text):
        match = _GROUP_REPR_NAME_RE.search(text)
        text = match.group(2) if match else ""
    text = _GROUP_REPR_TAIL_RE.sub("", text)
    text = _GROUP_REPR_PREFIX_RE.sub("", text)
    cleaned = clean_text(text, 80)
    if cleaned.casefold() in _EMPTY_GROUP_NAME_TOKENS:
        return ""
    return cleaned


def sanitize_group_name(value: Any) -> str:
    """Extract a human-readable group name from a string, dict, or adapter Group object."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return clean_group_display_name(value)
    if isinstance(value, dict):
        for key in ("group_name", "groupname", "name", "title"):
            nested = value.get(key)
            if isinstance(nested, str) and nested.strip():
                cleaned = clean_group_display_name(nested)
                if cleaned:
                    return cleaned
        return ""
    for attr in ("group_name", "groupname", "name", "title"):
        nested = getattr(value, attr, None)
        if isinstance(nested, str) and nested.strip():
            cleaned = clean_group_display_name(nested)
            if cleaned:
                return cleaned
    return clean_group_display_name(value)


def is_noisy_display_name(value: Any) -> bool:
    """Return True when a display name contains adapter dumps or fake reaction suffixes."""
    text = clean_text(value, 160)
    return bool(
        text
        and (
            _DISPLAY_NAME_REACTION_SUFFIX_RE.search(text)
            or is_bloated_group_name_dump(text)
            or _GROUP_REPR_TAIL_RE.search(text)
        )
    )


def sanitize_display_name(value: Any, limit: int = 80) -> str:
    """Strip adapter object details and message-reaction suffixes from a display name."""
    text = clean_text(value, max(160, limit))
    if not text:
        return ""
    if is_bloated_group_name_dump(text) or _GROUP_REPR_TAIL_RE.search(text):
        text = sanitize_group_name(text)
    text = _DISPLAY_NAME_REACTION_SUFFIX_RE.sub("", text).strip()
    return clean_text(text.rstrip(" :：-—·"), limit)


_SYNTHETIC_SESSION_PLATFORMS = frozenset(
    {"private_companion", "private_companion_v2", "together_companion", "bot_personal"}
)


def parse_scope_from_session(session_id: str) -> tuple[str, str]:
    normalized = session_id.lower()
    if normalized.startswith("private_companion_v2:proactive:"):
        target = session_id.split(":", 2)[2].strip()
        if target and target.casefold() not in {"role", "unknown", "self"}:
            return "private", target
        return "unknown", ""
    if ":groupmessage:" in normalized:
        return "group", _tail_after_token(session_id, normalized, ":groupmessage:")
    if ":group:" in normalized:
        return "group", session_id.rsplit(":", 1)[-1]
    if ":friendmessage:" in normalized:
        return "private", _tail_after_token(session_id, normalized, ":friendmessage:")
    if ":privatemessage:" in normalized:
        return "private", _tail_after_token(session_id, normalized, ":privatemessage:")
    if ":friend:" in normalized or ":private:" in normalized:
        return "private", session_id.rsplit(":", 1)[-1]
    return "unknown", ""


def session_target_id(session_id: str, expected_scope: str = "") -> str:
    """Return the stable window target carried by an AstrBot session key."""
    scope, target_id = parse_scope_from_session(clean_text(session_id, 200))
    expected_scope = clean_text(expected_scope, 40)
    if expected_scope and scope != expected_scope:
        return ""
    return clean_text(target_id, 120)


def normalize_session_context_fields(
    *,
    session_id: str = "",
    scope: str = "",
    platform: str = "",
    user_id: str = "",
    group_id: str = "",
) -> dict[str, str]:
    session_id = clean_text(session_id, 200)
    scope = clean_text(scope, 40) or "unknown"
    platform = clean_text(platform, 80)
    user_id = clean_text(user_id, 120)
    group_id = clean_text(group_id, 120)
    parsed_scope, parsed_target = parse_scope_from_session(session_id)
    if scope == "unknown" and parsed_scope != "unknown":
        scope = parsed_scope
    if not platform and session_id and ":" in session_id:
        candidate_platform = clean_text(session_id.split(":", 1)[0], 80)
        if candidate_platform.casefold() not in _SYNTHETIC_SESSION_PLATFORMS:
            platform = candidate_platform
    if scope == "private" and not user_id and parsed_target:
        user_id = clean_text(parsed_target, 120)
    # 补丁：页面/工具侧也会走这个函数，user_id 不归一的话跨平台看不到对方的记忆
    if scope == "private":
        user_id = canonical_user_id(user_id)
    if scope == "group" and not group_id and parsed_target:
        group_id = clean_text(parsed_target, 120)
    return {
        "session_id": session_id,
        "scope": scope,
        "platform": platform,
        "user_id": user_id,
        "group_id": group_id,
    }


def _tail_after_token(original: str, normalized: str, token: str) -> str:
    index = normalized.rfind(token)
    if index < 0:
        return ""
    return original[index + len(token) :]


class IdentityResolver:
    def __init__(
        self,
        bot_id_fallback: Callable[[Any], Any] | None = None,
        persona_id_fallback: Callable[[Any], Any] | None = None,
    ):
        # Some adapters/wrappers do not expose get_self_id().  The fallbacks are
        # deliberately supplied by the host service so identity.py stays
        # independent from AstrBot internals.
        self.bot_id_fallback = bot_id_fallback
        # AstrBot's AstrMessageEvent has no ``persona_id`` attribute, and a
        # single-persona companion install deliberately leaves
        # ``private_companion_persona_id`` unset.  Reading only those two would
        # leave the context without a persona, so persona-tagged memories would
        # be rejected as ``persona_context_missing`` even though the host runs
        # one.  The host service supplies the persona AstrBot applies, and keeps
        # it empty when no persona applies.
        self.persona_id_fallback = persona_id_fallback

    async def resolve_event_context(
        self, event: Any, *, resolve_persona: bool = True
    ) -> SessionContext:
        session_id = clean_text(getattr(event, "unified_msg_origin", "") or "", 200)
        platform = await self._call(event, "get_platform_name")
        if not platform and session_id and ":" in session_id:
            platform = session_id.split(":", 1)[0]

        scope, parsed_target = parse_scope_from_session(session_id)
        group_id = await self._call(event, "get_group_id")
        if group_id:
            scope = "group"
        elif scope == "group" and parsed_target:
            group_id = parsed_target
        group_name = sanitize_group_name(await self._call_value(event, "get_group_name"))
        if not group_name:
            message_obj = getattr(event, "message_obj", None)
            for source in (event, message_obj):
                if source is None:
                    continue
                for attr in ("group_name", "groupname", "group"):
                    value = getattr(source, attr, "")
                    if value:
                        group_name = sanitize_group_name(value)
                        if group_name:
                            break
                if group_name:
                    break
            raw = getattr(message_obj, "raw_message", None)
            if not group_name and isinstance(raw, dict):
                group_name = sanitize_group_name(raw.get("group_name") or raw.get("group") or "")

        user_id = await self._call(event, "get_sender_id")
        if not user_id and scope == "private" and parsed_target:
            user_id = parsed_target

        user_name = sanitize_display_name(await self._call(event, "get_sender_name"))
        bot_id = await self._call(event, "get_self_id")
        if not bot_id and callable(self.bot_id_fallback):
            try:
                bot_id = await maybe_await(self.bot_id_fallback(event))
            except Exception:
                bot_id = ""
        persona_id = await self.resolve_persona_id(event) if resolve_persona else ""
        text = await self._message_text(event)
        message_id = self._message_id(event)

        if not session_id:
            if scope == "group" and group_id:
                session_id = f"{platform or 'unknown'}:GroupMessage:{group_id}"
            elif user_id:
                session_id = f"{platform or 'unknown'}:FriendMessage:{user_id}"

        if scope == "unknown" and user_id:
            scope = "private"

        subject_person_id = ""
        identity_assurance = ""
        profile_dto = getattr(event, "private_companion_unified_profile_context", None)
        if scope == "private" and user_id and not validate_profile_dto(profile_dto):
            person_ref = profile_dto.get("person_ref")
            if isinstance(person_ref, dict) and person_ref.get("profile_status") == "active":
                subject_person_id, identity_assurance = normalize_explicit_person_binding(
                    person_ref.get("person_id"),
                    person_ref.get("identity_assurance"),
                )

        return SessionContext(
            session_id=session_id,
            scope=scope,
            platform=clean_text(platform, 80),
            user_id=canonical_user_id(user_id) if scope == "private" else clean_text(user_id, 120),
            user_name=clean_text(user_name, 80),
            group_id=clean_text(group_id, 120),
            group_name=clean_text(group_name, 80),
            bot_id=clean_text(bot_id, 120),
            persona_id=persona_id,
            subject_person_id=subject_person_id,
            identity_assurance=identity_assurance,
            message_id=clean_text(message_id, 120),
            message_text=clean_text(text, 2000),
        )

    async def resolve_persona_id(self, event: Any) -> str:
        persona_id = clean_text(
            getattr(event, "private_companion_persona_id", "")
            or getattr(event, "persona_id", ""),
            96,
        )
        if persona_id or not callable(self.persona_id_fallback):
            return persona_id
        try:
            return clean_text(await maybe_await(self.persona_id_fallback(event)), 96)
        except Exception:
            return ""

    async def _call(self, event: Any, name: str) -> str:
        value = await self._call_value(event, name)
        return "" if value is None else str(value)

    async def _call_value(self, event: Any, name: str) -> Any:
        func = getattr(event, name, None)
        if not callable(func):
            return None
        try:
            return await maybe_await(func())
        except Exception:
            return None

    async def _message_text(self, event: Any) -> str:
        getter = getattr(event, "get_message_str", None)
        if callable(getter):
            try:
                value = await maybe_await(getter())
                if isinstance(value, str):
                    return self._original_wake_message_text(event, value)
            except Exception:
                pass
        value = getattr(event, "message_str", "")
        return self._original_wake_message_text(event, value) if isinstance(value, str) else ""

    @staticmethod
    def _original_wake_message_text(event: Any, current: str) -> str:
        # Companion validates the active wake prefix without rewriting AstrBot's
        # routing text. Consume only a snapshot that still describes this event.
        snapshot = getattr(event, "_private_companion_wake_message_context", None)
        if not isinstance(snapshot, dict) or bool(getattr(event, "private_companion_proactive_framework", False)):
            return current
        original = snapshot.get("original_text")
        routed = snapshot.get("routed_text")
        prefix = snapshot.get("wake_prefix")
        source = getattr(getattr(event, "message_obj", None), "message_str", None)
        if (
            isinstance(original, str) and isinstance(routed, str)
            and isinstance(prefix, str) and any(char.isalnum() for char in prefix)
            and isinstance(source, str) and source.strip() == original
            and current.strip() == routed and original.startswith(prefix)
            and original[len(prefix):].strip() == routed
        ):
            return original
        return current

    def _message_id(self, event: Any) -> str:
        message_obj = getattr(event, "message_obj", None)
        for source in (message_obj, event):
            if source is None:
                continue
            for attr in ("message_id", "id"):
                value = getattr(source, attr, None)
                if value:
                    return str(value)
        raw = getattr(message_obj, "raw_message", None)
        if isinstance(raw, dict):
            for key in ("message_id", "id"):
                if raw.get(key):
                    return str(raw.get(key))
        return ""


def entity_for_user(ctx: SessionContext) -> EntityRef:
    return EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="current_sender")


def entity_for_current_target(ctx: SessionContext) -> EntityRef:
    if ctx.scope == "group":
        return EntityRef(kind="group", id=ctx.group_id, name=ctx.group_name, role="current_group")
    return EntityRef(kind="user", id=ctx.user_id, name=ctx.user_name, role="current_private_user")


_COMMAND_PREFIXES = ("/", "／", "!", "！", "#", "＃", "﹟")
_HOST_CONTEXT_RESET_EXTRA_KEY = "_clean_group_context_session"


def _strip_leading_message_decorations(value: str) -> str:
    current = (value or "").strip()
    for _ in range(8):
        previous = current
        current = re.sub(r"^(?:\[CQ:at,[^\]]+\]|\[At:[^\]]+\]|\[at:[^\]]+\])\s*", "", current, flags=re.I)
        current = re.sub(
            r"^(?:\[CQ:reply,[^\]]+\]|\[Reply:[^\]]+\]|\[reply:[^\]]+\]|\[引用消息[^\]]*\])\s*",
            "",
            current,
            flags=re.I,
        )
        current = re.sub(r"^(?:<at\b[^>]*>|<reply\b[^>]*>)\s*", "", current, flags=re.I)
        current = re.sub(r"^@\S{1,64}\s+", "", current)
        if current == previous:
            break
    return current.strip()


def has_command_prefix(text: str) -> bool:
    """Return True when ``text`` starts with a slash/command prefix after @/reply decorations."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    candidates = (stripped, _strip_leading_message_decorations(stripped))
    return any(candidate.startswith(_COMMAND_PREFIXES) for candidate in candidates)


def looks_like_command(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        # Empty/whitespace-only text (e.g. bare @-mentions or media/quoted-only
        # turns after segment stripping) is not a slash command.
        return False
    if has_command_prefix(stripped):
        return True
    if re.fullmatch(r"[\W_]+", stripped):
        return True
    return False


def _command_event_extra(event: Any, key: str) -> Any:
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            value = getter(key, None)
        except TypeError:
            try:
                value = getter(key)
            except Exception:
                value = None
        except Exception:
            value = None
        if value is not None:
            return value
    for attr in ("extra", "_extras"):
        mapping = getattr(event, attr, None)
        if isinstance(mapping, Mapping) and key in mapping:
            return mapping[key]
    return None


def event_indicates_context_reset(event: Any) -> bool:
    """Return True after AstrBot marks a context reset as completed."""
    return _command_event_extra(event, _HOST_CONTEXT_RESET_EXTRA_KEY) is True


def _plain_text_from_components(parts: Any) -> str:
    if not isinstance(parts, (list, tuple)):
        return ""
    chunks: list[str] = []
    for part in parts:
        if type(part).__name__ == "Plain":
            text = getattr(part, "text", None)
            if isinstance(text, str):
                chunks.append(text)
            continue
        if isinstance(part, Mapping):
            kind = str(part.get("type") or "").strip().lower()
            if kind in {"plain", "text"}:
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
                else:
                    data = part.get("data")
                    if isinstance(data, Mapping) and isinstance(data.get("text"), str):
                        chunks.append(data["text"])
    return "".join(chunks)


def extract_raw_event_message_texts(event: Any) -> tuple[str, ...]:
    """Collect unstripped raw text candidates preserved on ``event`` before wake-prefix stripping.

    AstrBot's waking stage strips the leading ``wake_prefix`` (such as ``/``) from
    ``event.message_str`` before plugin message hooks run, turning ``/reset`` into
    ``reset``. Inspecting ``message_obj.message`` plain components,
    ``message_obj.message_str``, and ``message_obj.raw_message`` recovers the
    original slash prefix without misclassifying natural prose containing words
    like ``reset``.
    """
    if event is None:
        return ()
    candidates: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and stripped not in candidates:
                candidates.append(stripped)

    message_obj = getattr(event, "message_obj", None)
    if message_obj is not None:
        parts = getattr(message_obj, "message", None)
        _add(_plain_text_from_components(parts))
        _add(getattr(message_obj, "message_str", None))
        raw_message = getattr(message_obj, "raw_message", None)
        if isinstance(raw_message, str):
            _add(raw_message)
        elif isinstance(raw_message, Mapping):
            for key in ("raw_message", "message_str", "text", "content", "message"):
                val = raw_message.get(key)
                if isinstance(val, str):
                    _add(val)
                elif key == "message" and isinstance(val, (list, tuple)):
                    _add(_plain_text_from_components(val))
        elif raw_message is not None:
            for attr in ("raw_message", "message_str", "text", "content"):
                val = getattr(raw_message, attr, None)
                if isinstance(val, str):
                    _add(val)

    get_messages = getattr(event, "get_messages", None)
    if callable(get_messages):
        try:
            _add(_plain_text_from_components(get_messages()))
        except Exception:
            pass

    _add(getattr(event, "message_str", None))
    return tuple(candidates)


def event_looks_like_command(event: Any, text: str = "") -> bool:
    """Return True if ``text`` or the unstripped raw payload on ``event`` is a command."""
    if event_indicates_context_reset(event):
        return True
    parsed = _command_event_extra(event, "handlers_parsed_params")
    handlers = _command_event_extra(event, "activated_handlers")
    if isinstance(parsed, Mapping) and isinstance(handlers, (list, tuple)):
        # The waking stage has already matched commands and stripped any wake
        # prefix. A leading slash in the original text alone is not a command.
        if any(getattr(handler, "handler_full_name", None) in parsed for handler in handlers):
            return True
        normalized = getattr(event, "message_str", None)
        return looks_like_command(normalized if isinstance(normalized, str) else text)
    return looks_like_command(text) or any(
        has_command_prefix(candidate) for candidate in extract_raw_event_message_texts(event)
    )

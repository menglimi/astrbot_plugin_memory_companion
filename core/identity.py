from __future__ import annotations

import inspect
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any, Callable

try:
    from ..unified_profile_contract import validate_profile_dto
except ImportError:  # Existing standalone core.* test/import compatibility.
    from unified_profile_contract import validate_profile_dto  # type: ignore[no-redef]

from .models import EntityRef, SessionContext, clean_text, normalize_explicit_person_binding


_IDENTITY_CACHE_TTL_SECONDS: float = 5.0
_IDENTITY_CACHE_LOCK = threading.RLock()


class _IdentityCacheDict(dict):
    """Dict backing identity caches; external mutations invalidate TTL freshness."""

    __slots__ = ("_checked_at", "_checked_key")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._checked_at: float | None = None
        self._checked_key: Any = None

    def _invalidate_ttl(self) -> None:
        self._checked_at = None
        self._checked_key = None

    def _commit(
        self, values: Mapping[str, Any], *, checked_at: float | None, checked_key: Any
    ) -> None:
        super().update(values)
        self._checked_at = checked_at
        self._checked_key = checked_key

    def clear(self) -> None:
        super().clear()
        self._invalidate_ttl()

    def pop(self, *args: Any) -> Any:
        self._invalidate_ttl()
        return super().pop(*args)

    def popitem(self) -> Any:
        self._invalidate_ttl()
        return super().popitem()

    def setdefault(self, *args: Any) -> Any:
        self._invalidate_ttl()
        return super().setdefault(*args)

    def update(self, *args: Any, **kwargs: Any) -> None:
        super().update(*args, **kwargs)
        self._invalidate_ttl()

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        self._invalidate_ttl()

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self._invalidate_ttl()


_ALIAS_CACHE: _IdentityCacheDict = _IdentityCacheDict(
    {"path": "", "mtime": None, "size": None, "map": {}}
)
_CONFIG_CACHE: _IdentityCacheDict = _IdentityCacheDict(
    {"path": "", "mtime": None, "size": None, "enabled": False}
)
_DATA_ROOT_CACHE: dict[str, Any] = {"key": None, "checked_at": None, "value": None}
_PATH_CACHE: dict[str, tuple[Any, float, str]] = {}
_PLUGIN_DIR_INFO_CACHE: tuple[str, tuple[str, str, str]] | None = None
_DEFAULT_PLUGIN_DIR_NAME = "astrbot_plugin_memory_companion"


def _identity_cache_ttl() -> float:
    try:
        ttl = float(_IDENTITY_CACHE_TTL_SECONDS)
    except (TypeError, ValueError):
        return 0.0
    return ttl if ttl > 0.0 else 0.0


def _astrbot_data_path_callable() -> Any:
    mod = sys.modules.get("astrbot.core.utils.astrbot_path")
    return getattr(mod, "get_astrbot_data_path", None) if mod is not None else None


def _path_cache_key() -> tuple[Any, ...]:
    return (
        str(os.environ.get("ASTRBOT_ROOT") or "").strip(),
        _resolve_astrbot_data_root,
        _astrbot_data_path_callable(),
        __file__,
    )


def _config_cache_key() -> tuple[Any, ...]:
    return (
        _identity_config_path,
        _resolve_astrbot_data_root,
        str(os.environ.get("ASTRBOT_ROOT") or "").strip(),
        _astrbot_data_path_callable(),
        __file__,
    )


def _alias_cache_key() -> tuple[Any, ...]:
    return (
        _identity_alias_path,
        _resolve_astrbot_data_root,
        str(os.environ.get("ASTRBOT_ROOT") or "").strip(),
        _astrbot_data_path_callable(),
        __file__,
    )


def clear_identity_cache() -> None:
    """Clear all cached identity paths, merge flags, and alias mappings."""
    global _PLUGIN_DIR_INFO_CACHE
    with _IDENTITY_CACHE_LOCK:
        _PLUGIN_DIR_INFO_CACHE = None
        _DATA_ROOT_CACHE["key"] = None
        _DATA_ROOT_CACHE["checked_at"] = None
        _DATA_ROOT_CACHE["value"] = None
        _PATH_CACHE.clear()
        _CONFIG_CACHE._commit(
            {"path": "", "mtime": None, "size": None, "enabled": False},
            checked_at=None,
            checked_key=None,
        )
        _ALIAS_CACHE._commit(
            {"path": "", "mtime": None, "size": None, "map": {}},
            checked_at=None,
            checked_key=None,
        )


def _resolve_astrbot_data_root() -> str | None:
    """Resolve AstrBot's active data directory (desktop / custom ASTRBOT_ROOT aware)."""
    ttl = _identity_cache_ttl()
    env_root = str(os.environ.get("ASTRBOT_ROOT") or "").strip()
    now = time.monotonic()
    with _IDENTITY_CACHE_LOCK:
        checked_at = _DATA_ROOT_CACHE["checked_at"]
        if ttl > 0.0 and checked_at is not None:
            lookup_key = (env_root, _astrbot_data_path_callable())
            if _DATA_ROOT_CACHE["key"] == lookup_key and (now - checked_at) < ttl:
                return _DATA_ROOT_CACHE["value"]
    resolved_root: str | None = None
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        resolved = str(get_astrbot_data_path() or "").strip()
        if resolved:
            resolved_root = os.path.realpath(resolved)
    except Exception:
        pass
    if resolved_root is None and env_root:
        resolved_root = os.path.realpath(os.path.join(env_root, "data"))
    with _IDENTITY_CACHE_LOCK:
        _DATA_ROOT_CACHE["key"] = (env_root, _astrbot_data_path_callable())
        _DATA_ROOT_CACHE["checked_at"] = now
        _DATA_ROOT_CACHE["value"] = resolved_root
    return resolved_root


def _plugin_dir_and_name() -> tuple[str, str, str]:
    global _PLUGIN_DIR_INFO_CACHE
    file_path = __file__
    cached = _PLUGIN_DIR_INFO_CACHE
    if cached is not None and cached[0] == file_path:
        return cached[1]
    here = os.path.abspath(file_path)
    plugin_dir = os.path.dirname(os.path.dirname(here))          # .../data/plugins/<name>
    legacy_data_root = os.path.dirname(os.path.dirname(plugin_dir))  # .../data
    name = os.path.basename(plugin_dir) or _DEFAULT_PLUGIN_DIR_NAME
    info = (plugin_dir, legacy_data_root, name)
    _PLUGIN_DIR_INFO_CACHE = (file_path, info)
    return info


def _identity_alias_path() -> str:
    """插件数据目录下的身份映射表。"""
    ttl = _identity_cache_ttl()
    now = time.monotonic()
    with _IDENTITY_CACHE_LOCK:
        cached = _PATH_CACHE.get("alias")
        if ttl > 0.0 and cached is not None:
            c_key, c_at, c_val = cached
            if c_key == _path_cache_key() and (now - c_at) < ttl:
                return c_val
    plugin_dir, legacy_data_root, name = _plugin_dir_and_name()
    candidates: list[str] = []
    data_root = _resolve_astrbot_data_root()
    if data_root:
        candidates.append(os.path.join(data_root, "plugin_data", name, "identity_alias.json"))
        if name != _DEFAULT_PLUGIN_DIR_NAME:
            candidates.append(
                os.path.join(
                    data_root, "plugin_data", _DEFAULT_PLUGIN_DIR_NAME, "identity_alias.json"
                )
            )
    candidates.append(os.path.join(legacy_data_root, "plugin_data", name, "identity_alias.json"))
    candidates.append(os.path.join(plugin_dir, "identity_alias.json"))
    selected = candidates[0]
    for path in candidates:
        if os.path.exists(path):
            selected = path
            break
    with _IDENTITY_CACHE_LOCK:
        _PATH_CACHE["alias"] = (_path_cache_key(), now, selected)
    return selected


def _identity_config_path() -> str:
    """插件配置：优先基于 get_astrbot_data_path() 解析 <data>/config/<plugin>_config.json。"""
    ttl = _identity_cache_ttl()
    now = time.monotonic()
    with _IDENTITY_CACHE_LOCK:
        cached = _PATH_CACHE.get("config")
        if ttl > 0.0 and cached is not None:
            c_key, c_at, c_val = cached
            if c_key == _path_cache_key() and (now - c_at) < ttl:
                return c_val
    _plugin_dir, legacy_data_root, name = _plugin_dir_and_name()
    candidates: list[str] = []
    data_root = _resolve_astrbot_data_root()
    if data_root:
        candidates.append(os.path.join(data_root, "config", f"{name}_config.json"))
        if name != _DEFAULT_PLUGIN_DIR_NAME:
            candidates.append(
                os.path.join(data_root, "config", f"{_DEFAULT_PLUGIN_DIR_NAME}_config.json")
            )
    candidates.append(os.path.join(legacy_data_root, "config", f"{name}_config.json"))
    selected = candidates[0]
    for path in candidates:
        if os.path.exists(path):
            selected = path
            break
    with _IDENTITY_CACHE_LOCK:
        _PATH_CACHE["config"] = (_path_cache_key(), now, selected)
    return selected


def _stat_file_signature(path: str) -> tuple[str, int | None, int | None]:
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return (path, None, None)


def _atomic_write_json_file(path: str, payload: Any) -> str:
    """Atomically write JSON via sibling temp file + fsync + os.replace (Windows-safe)."""
    target = os.path.abspath(str(path))
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_name = (
        f".{os.path.basename(target)}.{os.getpid()}.{threading.get_ident()}"
        f".{secrets.token_hex(4)}.tmp"
    )
    tmp_path = os.path.join(parent or ".", tmp_name)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_exc: OSError | None = None
        for attempt in range(4):
            try:
                os.replace(tmp_path, target)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.015 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        return target
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def save_identity_aliases(mapping: Mapping[str, Any], path: str | None = None) -> str:
    """Atomically persist cross-platform identity alias mapping and refresh cache."""
    cleaned = {
        str(k).strip(): str(v).strip()
        for k, v in (mapping or {}).items()
        if str(k).strip() and str(v).strip()
    }
    with _IDENTITY_CACHE_LOCK:
        now = time.monotonic()
        default_target = _identity_alias_path()
        target = str(path) if path else default_target
        written = _atomic_write_json_file(target, cleaned)
        sig_path, mtime_ns, size = _stat_file_signature(written)
        fresh_key = _alias_cache_key()
        same_target = (
            not path
            or os.path.normcase(os.path.abspath(sig_path))
            == os.path.normcase(os.path.abspath(default_target))
        )
        if same_target:
            _PATH_CACHE["alias"] = (_path_cache_key(), now, sig_path)
        _ALIAS_CACHE._commit(
            {"path": sig_path, "mtime": mtime_ns, "size": size, "map": dict(cleaned)},
            checked_at=now if same_target else None,
            checked_key=fresh_key if same_target else None,
        )
        return written


def identity_merge_enabled() -> bool:
    """跨平台身份归一开关，默认关闭（不配置就不改变任何行为）。"""
    try:
        ttl = _identity_cache_ttl()
        now = time.monotonic()
        with _IDENTITY_CACHE_LOCK:
            if (
                ttl > 0.0
                and _CONFIG_CACHE._checked_at is not None
                and _CONFIG_CACHE._checked_key == _config_cache_key()
                and (now - _CONFIG_CACHE._checked_at) < ttl
            ):
                return bool(_CONFIG_CACHE.get("enabled", False))
            path = _identity_config_path()
            sig_path, mtime_ns, size = _stat_file_signature(path)
            cached_path = _CONFIG_CACHE.get("path")
            cached_mtime = _CONFIG_CACHE.get("mtime")
            cached_size = _CONFIG_CACHE.get("size")
            fresh_key = _config_cache_key()
            if cached_path == sig_path and cached_mtime == mtime_ns and cached_size == size:
                _CONFIG_CACHE._checked_at = now
                _CONFIG_CACHE._checked_key = fresh_key
                return bool(_CONFIG_CACHE.get("enabled", False))
            if mtime_ns is None:
                _CONFIG_CACHE._commit(
                    {"path": sig_path, "mtime": None, "size": None, "enabled": False},
                    checked_at=now,
                    checked_key=fresh_key,
                )
                return False
            with open(sig_path, encoding="utf-8-sig") as fh:
                cfg = json.load(fh)
            enabled = False
            if isinstance(cfg, dict):
                section = cfg.get("identity")
                if isinstance(section, dict):
                    enabled = bool(section.get("merge_platform_accounts", False))
                if "merge_platform_accounts" in cfg:
                    enabled = bool(cfg.get("merge_platform_accounts"))
            _CONFIG_CACHE._commit(
                {"path": sig_path, "mtime": mtime_ns, "size": size, "enabled": enabled},
                checked_at=now,
                checked_key=fresh_key,
            )
            return enabled
    except Exception:
        return False


def _load_identity_alias_map() -> dict[str, str]:
    """读取缓存的跨平台身份别名映射表（仅在 identity_merge_enabled() 开启时调用）。"""
    try:
        ttl = _identity_cache_ttl()
        now = time.monotonic()
        with _IDENTITY_CACHE_LOCK:
            if (
                ttl > 0.0
                and _ALIAS_CACHE._checked_at is not None
                and _ALIAS_CACHE._checked_key == _alias_cache_key()
                and (now - _ALIAS_CACHE._checked_at) < ttl
            ):
                return dict(_ALIAS_CACHE["map"])
            path = _identity_alias_path()
            sig_path, mtime_ns, size = _stat_file_signature(path)
            cached_path = _ALIAS_CACHE.get("path")
            cached_mtime = _ALIAS_CACHE.get("mtime")
            cached_size = _ALIAS_CACHE.get("size")
            fresh_key = _alias_cache_key()
            if cached_path == sig_path and cached_mtime == mtime_ns and cached_size == size:
                _ALIAS_CACHE._checked_at = now
                _ALIAS_CACHE._checked_key = fresh_key
                return dict(_ALIAS_CACHE["map"])
            if mtime_ns is None:
                _ALIAS_CACHE._commit(
                    {"path": sig_path, "mtime": None, "size": None, "map": {}},
                    checked_at=now,
                    checked_key=fresh_key,
                )
                return {}
            with open(sig_path, "r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
            mapping: dict[str, str] = {}
            if isinstance(raw, dict):
                mapping = {
                    str(k).strip(): str(v).strip()
                    for k, v in raw.items()
                    if str(k).strip() and str(v).strip()
                }
            _ALIAS_CACHE._commit(
                {"path": sig_path, "mtime": mtime_ns, "size": size, "map": mapping},
                checked_at=now,
                checked_key=fresh_key,
            )
            return dict(mapping)
    except Exception:
        return {}


def canonical_user_id(user_id):
    """把同一人在不同平台的账号归一到主 id（补丁）。

    映射表放在插件数据目录：data/plugin_data/astrbot_plugin_memory_companion/identity_alias.json
    形如 {"ou_xxx": "302578963"}；文件改动后会在短 TTL 刷新周期内生效。
    """
    value = clean_text(user_id, 120)
    if not value or not identity_merge_enabled():
        return value
    return _load_identity_alias_map().get(value, value)


def identity_alias_group(user_id: Any) -> tuple[str, tuple[str, ...]]:
    """返回 ``(canonical_id, confirmed_alias_ids)``；仅基于显式 ``identity_alias.json``，绝不按昵称猜测。"""
    value = clean_text(user_id, 120)
    if not value:
        return "", ()
    if not identity_merge_enabled():
        return value, (value,)
    mapping = _load_identity_alias_map()
    canonical = mapping.get(value, value)
    members: list[str] = [value]
    if canonical and canonical not in members:
        members.append(canonical)
    for src, dst in sorted(mapping.items()):
        if dst == canonical and src not in members:
            members.append(src)
    return canonical, tuple(members)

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


def _extract_sender_name_tracks(
    event: Any,
    *,
    scope: str = "",
    fallback_sender_name: str = "",
) -> tuple[str, str, str]:
    """Duck-typed extraction of (display_name, group_card, platform_nickname).

    Safely inspects common adapter shapes (OneBot dict sender, Discord Member,
    Telegram User, AstrBot MessageMember) without importing platform SDKs.
    """
    is_group = str(scope or "").strip().lower() == "group"
    fallback = sanitize_display_name(fallback_sender_name)
    group_card = ""
    platform_nickname = ""

    def _clean_candidate(val: Any) -> str:
        if not isinstance(val, str):
            return ""
        return sanitize_display_name(val)

    def _read_mapping_sender(sender: Mapping[str, Any]) -> None:
        nonlocal group_card, platform_nickname
        card = _clean_candidate(
            sender.get("card")
            or sender.get("group_card")
            or sender.get("nick")
            or sender.get("display_name")
        )
        nick = _clean_candidate(
            sender.get("nickname")
            or sender.get("global_name")
            or sender.get("username")
            or sender.get("name")
        )
        if not nick:
            first = _clean_candidate(sender.get("first_name"))
            last = _clean_candidate(sender.get("last_name"))
            if first or last:
                nick = _clean_candidate(f"{first} {last}".strip())
        if is_group and card and not group_card:
            group_card = card
        if nick and not platform_nickname:
            platform_nickname = nick

    def _read_obj_sender(sender: Any) -> None:
        nonlocal group_card, platform_nickname
        if sender is None:
            return
        if isinstance(sender, Mapping):
            _read_mapping_sender(sender)
            return
        card = _clean_candidate(
            getattr(sender, "card", "")
            or getattr(sender, "group_card", "")
            or getattr(sender, "nick", "")
        )
        nick = _clean_candidate(
            getattr(sender, "nickname", "")
            or getattr(sender, "global_name", "")
        )
        if not nick:
            first = _clean_candidate(getattr(sender, "first_name", ""))
            last = _clean_candidate(getattr(sender, "last_name", ""))
            if first or last:
                nick = _clean_candidate(f"{first} {last}".strip())
        if not nick:
            nick = _clean_candidate(
                getattr(sender, "username", "")
                or getattr(sender, "name", "")
            )
        if is_group and card and not group_card:
            group_card = card
        if nick and not platform_nickname:
            platform_nickname = nick

    if event is not None:
        direct_card = _clean_candidate(
            getattr(event, "sender_card", "") or getattr(event, "group_card", "")
        )
        direct_nick = _clean_candidate(
            getattr(event, "platform_nickname", "") or getattr(event, "sender_nickname", "")
        )
        if is_group and direct_card:
            group_card = direct_card
        if direct_nick:
            platform_nickname = direct_nick

        message_obj = getattr(event, "message_obj", None)
        raw_message = getattr(message_obj, "raw_message", None) if message_obj is not None else None
        if isinstance(raw_message, Mapping):
            raw_sender = raw_message.get("sender")
            if raw_sender is not None:
                _read_obj_sender(raw_sender)
            if not platform_nickname:
                raw_from = raw_message.get("from") or raw_message.get("author")
                if raw_from is not None:
                    _read_obj_sender(raw_from)
        elif raw_message is not None:
            for attr in ("sender", "author", "from_user", "member"):
                candidate_sender = getattr(raw_message, attr, None)
                if candidate_sender is not None:
                    _read_obj_sender(candidate_sender)
                    if (not is_group or group_card) and platform_nickname:
                        break

        if message_obj is not None:
            msg_sender = getattr(message_obj, "sender", None)
            if msg_sender is not None:
                # AstrBot's MessageMember.nickname already collapses (card or nickname),
                # so only use its explicit card field or fallback nickname when missing.
                msg_card = _clean_candidate(getattr(msg_sender, "card", "") or getattr(msg_sender, "nick", ""))
                if is_group and msg_card and not group_card:
                    group_card = msg_card
                if not platform_nickname:
                    msg_nick = _clean_candidate(getattr(msg_sender, "nickname", ""))
                    if msg_nick and (not is_group or not group_card or msg_nick != group_card):
                        platform_nickname = msg_nick

    if is_group:
        if not group_card and fallback:
            group_card = fallback
        display_name = group_card or fallback or platform_nickname
    else:
        if not platform_nickname and fallback:
            platform_nickname = fallback
        display_name = fallback or platform_nickname
        group_card = ""
    return display_name, group_card, platform_nickname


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

        raw_sender_name = sanitize_display_name(await self._call(event, "get_sender_name"))
        user_name, group_card, platform_nickname = _extract_sender_name_tracks(
            event,
            scope=scope,
            fallback_sender_name=raw_sender_name,
        )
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
            group_card=clean_text(group_card, 80),
            platform_nickname=clean_text(platform_nickname, 80),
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


SYNTHETIC_BOT_IDS = frozenset({"astrbot", "self", "bot", "bot_self", "unknown"})


def is_synthetic_bot_id(value: Any) -> bool:
    """Return True when ``value`` is empty or a known synthetic/placeholder bot identifier."""
    cleaned = clean_text(value, 160).casefold()
    return not cleaned or cleaned in SYNTHETIC_BOT_IDS


def is_cron_system_prompt_text(text: Any) -> bool:
    """Return True when ``text`` matches AstrBot's scheduler wakeup template."""
    raw = str(text or "").strip()
    if not raw:
        return False
    if "# CRON JOB CONTEXT" in raw:
        return True
    if raw == "Task complete" or raw == "Task complete.":
        return True
    return False


def _event_self_id_quick(event: Any) -> str:
    if event is None:
        return ""
    getter = getattr(event, "get_self_id", None)
    if callable(getter):
        try:
            val = clean_text(getter(), 160)
            if val:
                return val
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None:
        val = clean_text(getattr(msg_obj, "self_id", ""), 160)
        if val:
            return val
    return clean_text(getattr(event, "self_id", ""), 160)


def _event_sender_name_quick(event: Any) -> str:
    if event is None:
        return ""
    getter = getattr(event, "get_sender_name", None)
    if callable(getter):
        try:
            val = clean_text(getter(), 120)
            if val:
                return val
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    sender = getattr(msg_obj, "sender", None) if msg_obj is not None else None
    if sender is not None:
        return clean_text(getattr(sender, "nickname", "") or getattr(sender, "name", ""), 120)
    return ""


def is_synthetic_wakeup_event(event: Any, *, platform_name: str = "") -> bool:
    """Return True for synthetic scheduler/wakeup events that must never enter memory capture.

    Covers both legacy AstrBot (<= 4.29.4, ``platform == "cron"``) and AstrBot 4.30+
    ``AgentWakeupEvent`` (which carries the target adapter's real ``platform_meta`` such
    as ``aiocqhttp`` while hardcoding ``self_id="astrbot"``).
    """
    if clean_text(platform_name, 80).casefold() == "cron":
        return True
    if event is None:
        return False

    platform_meta = getattr(event, "platform_meta", None)
    if platform_meta is not None:
        meta_name = clean_text(getattr(platform_meta, "name", ""), 80).casefold()
        if meta_name == "cron":
            return True

    event_kind = clean_text(getattr(event, "event_kind", ""), 80).casefold()
    type_name = type(event).__name__
    is_wakeup_type = event_kind == "agent_wakeup" or type_name == "AgentWakeupEvent"
    self_id = _event_self_id_quick(event)
    self_id_cf = self_id.casefold()

    if is_wakeup_type:
        source = clean_text(getattr(event, "source", ""), 80).casefold()
        if source == "cron":
            return True
        if source in {"background_task", "plugin", ""} and (not self_id_cf or self_id_cf in SYNTHETIC_BOT_IDS):
            return True

    if self_id_cf == "astrbot":
        sender_name = _event_sender_name_quick(event).casefold()
        if sender_name == "system":
            return True
        msg_text = clean_text(getattr(event, "message_str", ""), 2000)
        if is_cron_system_prompt_text(msg_text):
            return True
        for raw_candidate in extract_raw_event_message_texts(event):
            if is_cron_system_prompt_text(raw_candidate):
                return True

    return False

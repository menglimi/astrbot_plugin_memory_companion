"""Single source of truth for companion bot-alias and platform canonicalization."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
import sqlite3
from typing import Any

from .models import (
    MemoryRecord,
    clean_text,
    json_dumps,
    json_loads,
    stable_fingerprint,
    utc_now,
)

COMPANION_PLUGIN = "astrbot_plugin_private_companion"
COMPANION_ALIAS_SOURCE_PLUGINS = frozenset(
    {
        COMPANION_PLUGIN,
        "private_companion",
        "external",
    }
)
QQ_C2C_SELF_ID = "unknown_selfid"
QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook", "qqofficial"})
KNOWN_ADAPTER_PLATFORMS = frozenset(
    {
        "aiocqhttp",
        "qq_official",
        "qq_official_webhook",
        "qqofficial",
        "telegram",
        "discord",
        "wechat",
        "wechat_native",
        "wechatpadpro",
        "gewechat",
        "wecom",
        "lark",
        "feishu",
        "dingtalk",
        "slack",
        "kook",
        "matrix",
        "line",
        "whatsapp",
        "webchat",
        "satori",
        "misskey",
        "vtb",
    }
)
# Middle-segment kinds that identify a canonical chat window UMO:
# ``<instance>:<chat_kind>:<target>`` (non-chat synthetic namespaces such as
# ``<namespace>:journal:dream`` or ``<namespace>:qzone`` naturally fail this check).
CHAT_UMO_KINDS = frozenset(
    {
        "friendmessage",
        "groupmessage",
        "privatemessage",
        "friend",
        "private",
        "group",
    }
)
NON_CHAT_PLATFORM_PREFIXES = frozenset(
    {"", "cron", "external", "internal", "system", "unknown"}
)
_PLACEHOLDER_OWNERS = frozenset(
    {"", "self", "unknown", "bot", "bot_self", "role", "none", "null", "astrbot"}
)


def _table_exists(
    conn: sqlite3.Connection,
    name: str,
    cache: dict[tuple[Any, ...], Any] | None = None,
) -> bool:
    if cache is not None:
        key = ("table_exists", name)
        if key in cache:
            return bool(cache[key])
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    exists = row is not None
    if cache is not None:
        cache[("table_exists", name)] = exists
    return exists


def _instance_bot_id(instance: str) -> str:
    # Match companion derive_bot_id(account_id) for non-numeric/instance accounts.
    if instance.isascii():
        return "bot-" + instance
    encoded = json.dumps({"native_account": instance}, ensure_ascii=True, separators=(",", ":"))
    return "bot-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def session_namespace_prefix(session_id: str) -> str:
    """Return the leading colon-delimited namespace of ``session_id``, or ``""``."""
    raw = clean_text(session_id, 240)
    if ":" not in raw:
        return ""
    return clean_text(raw.partition(":")[0], 120)


def _parse_chat_umo(session_id: str) -> tuple[str, str, str]:
    """Return ``(instance, scope_hint, target)`` for a canonical chat UMO, else ``("", "", "")``."""
    raw = clean_text(session_id, 240)
    if not raw or ":" not in raw:
        return "", "", ""
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return "", "", ""
    prefix = clean_text(parts[0], 120)
    kind = clean_text(parts[1], 80).casefold()
    target = clean_text(parts[2], 160)
    if not prefix or prefix.casefold() in NON_CHAT_PLATFORM_PREFIXES:
        return "", "", ""
    if kind not in CHAT_UMO_KINDS:
        return "", "", ""
    if not target or target.casefold() in _PLACEHOLDER_OWNERS:
        return "", "", ""
    scope_hint = "group" if kind in {"groupmessage", "group"} else "private"
    return prefix, scope_hint, target


def parse_chat_umo_prefix(session_id: str) -> str:
    """Return the instance prefix iff ``session_id`` is a canonical chat UMO.

    Canonical chat UMOs follow ``<instance>:<chat_kind>:<target>`` where
    ``<chat_kind>`` is a chat channel kind (e.g. ``FriendMessage``,
    ``GroupMessage``, ``PrivateMessage``, ``private``, ``group``).
    Non-chat synthetic namespaces return ``""`` generically without hardcoding
    any plugin name.
    """
    return _parse_chat_umo(session_id)[0]


def resolve_companion_platform_instance(
    *,
    session_id: str = "",
    platform: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Return the best non-synthetic platform instance identifier for a record."""
    chat_prefix = parse_chat_umo_prefix(session_id)
    if chat_prefix:
        return chat_prefix
    meta = metadata if isinstance(metadata, Mapping) else {}
    inst_meta = clean_text(meta.get("platform_instance_id"), 120)
    if inst_meta and inst_meta.casefold() not in NON_CHAT_PLATFORM_PREFIXES:
        return inst_meta
    plat_clean = clean_text(platform, 80)
    if plat_clean and plat_clean.casefold() not in NON_CHAT_PLATFORM_PREFIXES:
        return plat_clean
    meta_plat = clean_text(meta.get("platform"), 80)
    if meta_plat and meta_plat.casefold() not in NON_CHAT_PLATFORM_PREFIXES:
        return meta_plat
    return ""


def resolve_companion_instance_candidates(
    *,
    session_id: str = "",
    platform: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> list[str]:
    """Ordered, deduplicated alias-table outer keys for a companion record.

    Priority:
    1. Canonical chat UMO prefix from ``session_id``
    2. ``metadata["platform_instance_id"]``
    3. Non-synthetic ``platform`` (falling back to ``metadata["platform"]`` when empty)
    4. Synthetic session namespace prefix fallback (backward compatibility when
       an explicit alias is configured under a synthetic namespace key)
    """
    candidates: list[str] = []

    def _add(value: Any) -> None:
        token = clean_text(value, 120)
        if token and token.casefold() not in NON_CHAT_PLATFORM_PREFIXES and token not in candidates:
            candidates.append(token)

    chat_prefix = parse_chat_umo_prefix(session_id)
    meta = metadata if isinstance(metadata, Mapping) else {}
    plat_clean = clean_text(platform, 80)

    if chat_prefix:
        _add(chat_prefix)
        # On a canonical chat UMO, never fall back across instances to a
        # contradicting metadata["platform_instance_id"]; only allow a known
        # adapter platform key for adapter-keyed alias compatibility.
        if plat_clean and plat_clean.casefold() in KNOWN_ADAPTER_PLATFORMS:
            _add(plat_clean)
        elif not plat_clean:
            meta_plat = clean_text(meta.get("platform"), 80)
            if meta_plat and meta_plat.casefold() in KNOWN_ADAPTER_PLATFORMS:
                _add(meta_plat)
        return candidates

    _add(meta.get("platform_instance_id"))
    _add(plat_clean)
    if not plat_clean:
        _add(meta.get("platform"))

    raw_prefix = session_namespace_prefix(session_id)
    if raw_prefix:
        _add(raw_prefix)

    return candidates


def _recognized_echo_tokens(
    *,
    session_id: str = "",
    platform: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> set[str]:
    """Return platform/instance/namespace echo tokens that are not conflicting bot IDs.

    Fail-closed rules:
    - ``"webchat"`` (casefolded) is a valid real ``owner_bot_id`` on webchat,
      so it is never treated as an ignorable platform echo.
    - ``metadata["platform"]`` is only treated as an echo when ``platform`` is
      empty (never when it contradicts an explicit ``platform``).
    - ``metadata["platform_instance_id"]`` is only treated as an echo when it
      agrees with a canonical chat UMO prefix (or on non-chat sessions when it
      does not contradict a non-adapter ``platform``).
    """
    meta = metadata if isinstance(metadata, Mapping) else {}
    chat_prefix = parse_chat_umo_prefix(session_id)
    plat_clean = clean_text(platform, 80)
    meta_plat = clean_text(meta.get("platform"), 80)
    inst_meta = clean_text(meta.get("platform_instance_id"), 120)
    sess_prefix = session_namespace_prefix(session_id)

    tokens: set[str] = set()

    def _add_echo(val: str) -> None:
        if val and val.casefold() != "webchat":
            tokens.add(val)

    if chat_prefix:
        _add_echo(chat_prefix)
        if plat_clean and (
            plat_clean == chat_prefix
            or plat_clean.casefold() in KNOWN_ADAPTER_PLATFORMS
        ):
            _add_echo(plat_clean)
        elif not plat_clean and meta_plat and (
            meta_plat == chat_prefix
            or meta_plat.casefold() in KNOWN_ADAPTER_PLATFORMS
        ):
            _add_echo(meta_plat)
        if inst_meta and inst_meta == chat_prefix:
            _add_echo(inst_meta)
    else:
        if plat_clean:
            _add_echo(plat_clean)
        elif meta_plat:
            _add_echo(meta_plat)
        if inst_meta and (
            not plat_clean
            or inst_meta == plat_clean
            or plat_clean.casefold() in KNOWN_ADAPTER_PLATFORMS
        ):
            _add_echo(inst_meta)
        if sess_prefix:
            _add_echo(sess_prefix)

    return tokens


def collect_companion_owners(record: MemoryRecord) -> set[str]:
    """Collect all non-empty bot owner tokens carried on a MemoryRecord."""
    metadata = record.metadata if isinstance(record.metadata, Mapping) else {}
    raw_values = (
        record.owner_bot_id,
        record.subject.id if record.subject.kind == "bot" else "",
        metadata.get("bot_id"),
        metadata.get("owner_bot_id"),
    )
    return {cleaned for value in raw_values if (cleaned := clean_text(value, 120))}


@dataclass(frozen=True)
class CompanionAliasMatch:
    source: str
    target: str
    matched_key: str
    instance: str


@dataclass(frozen=True)
class CompanionIdentityResolution:
    source: str
    target: str
    platform: str = ""
    platform_instance_id: str = ""
    routing_platform: str = ""
    via: str = ""


def resolve_configured_companion_alias(
    aliases: Mapping[str, Any] | None,
    *,
    session_id: str = "",
    platform: str = "",
    metadata: Mapping[str, Any] | None = None,
    owners: Iterable[str] = (),
) -> CompanionAliasMatch | None:
    """Resolve an explicit ``companion_bot_aliases`` entry (fail-closed)."""
    if not isinstance(aliases, Mapping) or not aliases:
        return None
    owner_set = {cleaned for value in owners if (cleaned := clean_text(value, 120))}
    if not owner_set:
        return None
    candidates = resolve_companion_instance_candidates(
        session_id=session_id,
        platform=platform,
        metadata=metadata,
    )
    if not candidates:
        return None

    matches: list[tuple[str, str, str]] = []
    for cand in candidates:
        mapping = aliases.get(cand)
        if not isinstance(mapping, Mapping):
            continue
        sources = [key for key in owner_set if key.startswith("bot-") and key in mapping]
        if len(sources) > 1:
            return None
        if len(sources) == 1:
            src = sources[0]
            raw_target = mapping[src]
            if not isinstance(raw_target, str):
                return None
            target = raw_target.strip()
            if (
                not target
                or len(target) > 120
                or target.casefold() in _PLACEHOLDER_OWNERS
                or target == src
            ):
                return None
            matches.append((cand, src, target))

    if not matches:
        return None
    if len({(src, tgt) for _, src, tgt in matches}) != 1:
        return None

    matched_key, source, target = matches[0]
    meta = metadata if isinstance(metadata, Mapping) else {}
    recognized = {source, target} | _recognized_echo_tokens(
        session_id=session_id,
        platform=platform,
        metadata=meta,
    )
    recognized.discard("")
    if any(
        owner not in recognized and owner.casefold() not in _PLACEHOLDER_OWNERS
        for owner in owner_set
    ):
        return None

    instance = resolve_companion_platform_instance(
        session_id=session_id,
        platform=platform,
        metadata=metadata,
    )
    return CompanionAliasMatch(
        source=source,
        target=target,
        matched_key=matched_key,
        instance=instance,
    )


def _aliases_mention_source(
    aliases: Mapping[str, Any] | None,
    candidates: Iterable[str],
    source: str,
) -> bool:
    if not isinstance(aliases, Mapping) or not source:
        return False
    for cand in candidates:
        mapping = aliases.get(cand)
        if isinstance(mapping, Mapping) and source in mapping:
            return True
    return False


def qq_companion_source(record: MemoryRecord) -> str:
    """Check the V2 account fields before consulting native chat in this window."""
    if (
        record.source_plugin != COMPANION_PLUGIN
        or record.memory_type not in {"proactive_message", "shared_experience"}
        or record.scope != "private"
        or record.group_id
        or record.subject.kind != "bot"
        or record.object.kind != "user"
    ):
        return ""
    instance, sep, user = record.session_id.partition(":FriendMessage:")
    if not instance or not sep or not user or user != record.object.id:
        return ""
    if (
        record.platform not in {instance, "aiocqhttp"}
        and record.platform not in QQ_OFFICIAL_PLATFORMS
        and record.platform.casefold() not in KNOWN_ADAPTER_PLATFORMS
    ):
        return ""
    meta = record.metadata
    if meta.get("group_id") or any(
        meta.get(key) and meta[key] != user for key in ("user_id", "participant_user_id")
    ):
        return ""
    account = clean_text(meta.get("owner_bot_id"), 120)
    owners = {
        record.owner_bot_id,
        record.subject.id,
        clean_text(meta.get("bot_id"), 120),
        account,
    }
    source = _instance_bot_id(instance)
    target = QQ_C2C_SELF_ID
    # OneBot supplies the native login alongside the V2 subject on shared experiences.
    if account.isdecimal() and record.owner_bot_id == "bot-" + account:
        source = record.owner_bot_id
        target = account
    if source not in owners or owners - {source, instance, target, "", "self"}:
        return ""
    return source


def chat_window_identity(
    conn: sqlite3.Connection,
    session_id: str,
    scope: str,
    source: str,
    *,
    expected_user_id: str = "",
) -> tuple[str, str]:
    """Require strictly one native owner and one known adapter for one exact chat UMO."""
    instance, scope_hint, target = _parse_chat_umo(session_id)
    norm_scope = clean_text(scope, 40).lower() or scope_hint
    src = clean_text(source, 120)
    if not instance or not src or norm_scope not in {"private", "group"}:
        return "", ""
    if scope_hint and norm_scope != scope_hint:
        return "", ""

    if norm_scope == "private":
        user = clean_text(expected_user_id, 160) or target
        rows = conn.execute(
            """
            SELECT DISTINCT bot_id, json_extract(metadata, '$.bot_id'),
                   json_extract(metadata, '$.owner_bot_id'),
                   json_extract(metadata, '$.platform')
            FROM timeline
            WHERE session_id = ? AND scope = 'private' AND event_type = 'user_message'
              AND subject_id = ? AND import_batch_id = '' AND checkpoint_discarded_at = ''
              AND json_valid(metadata) AND COALESCE(json_extract(metadata, '$.source_plugin'), '') = ''
            """,
            (session_id, user),
        )
    else:
        rows = conn.execute(
            """
            SELECT DISTINCT bot_id, json_extract(metadata, '$.bot_id'),
                   json_extract(metadata, '$.owner_bot_id'),
                   json_extract(metadata, '$.platform')
            FROM timeline
            WHERE session_id = ? AND scope = 'group' AND event_type = 'user_message'
              AND import_batch_id = '' AND checkpoint_discarded_at = ''
              AND json_valid(metadata) AND COALESCE(json_extract(metadata, '$.source_plugin'), '') = ''
            """,
            (session_id,),
        )

    owners: set[str] = set()
    platforms: set[str] = set()
    for row in rows:
        owners.update(cleaned for value in row[:3] if (cleaned := clean_text(value, 120)))
        plat = clean_text(row[3], 80)
        if plat:
            platforms.add(plat)
        if len(owners) > 1:
            return "", ""
    if len(platforms) > 1:
        platforms.discard(instance)
    if len(owners) != 1 or len(platforms) != 1:
        return "", ""
    owner = owners.pop()
    platform = platforms.pop()
    if (
        platform.casefold() not in KNOWN_ADAPTER_PLATFORMS
        or owner.casefold() in _PLACEHOLDER_OWNERS
    ):
        return "", ""
    if src == _instance_bot_id(instance) or src == f"bot-{owner}":
        return owner, platform
    return "", ""


def qq_chat_identity(conn: sqlite3.Connection, session_id: str, source: str) -> tuple[str, str]:
    """Require one native owner and one adapter type for the exact private UMO."""
    instance, sep, user = session_id.partition(":FriendMessage:")
    if not instance or not sep or not user:
        return "", ""
    owner, platform = chat_window_identity(
        conn, session_id, "private", source, expected_user_id=user
    )
    if not owner or not platform:
        return "", ""
    if platform in QQ_OFFICIAL_PLATFORMS and owner == QQ_C2C_SELF_ID and source == _instance_bot_id(instance):
        return owner, platform
    if platform == "aiocqhttp" and owner.isdecimal() and source == "bot-" + owner:
        return owner, platform
    return "", ""


def instance_chat_identity(
    conn: sqlite3.Connection,
    instance: str,
    source: str,
    *,
    expected_target: str = "",
) -> tuple[str, str]:
    """Resolve canonical ``(owner_bot_id, known_adapter_platform)`` from native
    ``user_message`` rows in the B-tree indexable binary range
    ``session_id >= '<instance>:' AND session_id < '<instance>;'``.

    - When ``expected_target`` is empty (auto-alignment for non-chat companion records):
      strictly fail-closed unless all native chat rows under ``instance`` agree on
      exactly 1 ``(owner_bot_id, known_adapter_platform)`` and ``source`` matches
      ``_instance_bot_id(instance)`` or ``f"bot-{owner}"``.
    - When ``expected_target`` is provided (platform canonicalization for an explicit
      ``companion_bot_aliases`` mapping or already-canonical owner): resolves the
      sole ``known_adapter_platform`` observed on native chat rows owned by
      ``expected_target`` under ``instance``.
    """
    inst = clean_text(instance, 120)
    src = clean_text(source, 120)
    exp_target = clean_text(expected_target, 120)
    if not inst or inst.casefold() in NON_CHAT_PLATFORM_PREFIXES:
        return "", ""
    if not exp_target and not src:
        return "", ""

    # Exact UTF-8/BINARY prefix range: ord(':') == 0x3A, ord(';') == 0x3B.
    # Avoids LIKE+ESCAPE index invalidation and wildcard injection while seeking
    # directly via B-tree indexes on timeline(session_id, ...).
    range_start = f"{inst}:"
    range_end = f"{inst};"
    rows = conn.execute(
        """
        SELECT DISTINCT session_id, bot_id,
               json_extract(metadata, '$.bot_id'),
               json_extract(metadata, '$.owner_bot_id'),
               json_extract(metadata, '$.platform')
        FROM timeline
        WHERE session_id >= ?
          AND session_id < ?
          AND scope IN ('private', 'group')
          AND event_type = 'user_message'
          AND +import_batch_id = ''
          AND +checkpoint_discarded_at = ''
          AND json_valid(metadata)
          AND COALESCE(json_extract(metadata, '$.source_plugin'), '') = ''
        """,
        (range_start, range_end),
    )

    owners: set[str] = set()
    platforms: set[str] = set()
    target_platforms: set[str] = set()
    for row in rows:
        if parse_chat_umo_prefix(str(row[0] or "")) != inst:
            continue
        row_owners = {
            cleaned for value in row[1:4] if (cleaned := clean_text(value, 120))
        }
        row_platform = clean_text(row[4], 80)
        if exp_target:
            if exp_target in row_owners and not (
                row_owners - {exp_target, inst, "", "self"}
            ):
                if row_platform:
                    target_platforms.add(row_platform)
            continue
        owners.update(row_owners)
        if row_platform:
            platforms.add(row_platform)
        if len(owners) > 1:
            return "", ""

    if exp_target:
        if len(target_platforms) > 1:
            target_platforms.discard(inst)
        known = {p for p in target_platforms if p.casefold() in KNOWN_ADAPTER_PLATFORMS}
        if len(target_platforms) == 1 and len(known) == 1:
            return exp_target, known.pop()
        return "", ""

    if len(platforms) > 1:
        platforms.discard(inst)
    if len(owners) != 1 or len(platforms) != 1:
        return "", ""
    owner = owners.pop()
    platform = platforms.pop()
    if (
        platform.casefold() not in KNOWN_ADAPTER_PLATFORMS
        or owner.casefold() in _PLACEHOLDER_OWNERS
    ):
        return "", ""
    if src == _instance_bot_id(inst) or src == f"bot-{owner}":
        return owner, platform
    return "", ""


def _auto_alignment_source(
    *,
    session_id: str,
    scope: str,
    platform: str,
    metadata: Mapping[str, Any],
    owners: set[str],
    group_id: str = "",
    expected_user_id: str = "",
) -> tuple[str, str, bool]:
    """Extract ``(source_bot_id, instance, is_chat_window)`` if fail-closed checks pass."""
    bot_sources = [o for o in owners if o.startswith("bot-")]
    if len(bot_sources) != 1:
        return "", "", False
    source = bot_sources[0]

    chat_prefix, scope_hint, chat_target = _parse_chat_umo(session_id)
    plat_clean = clean_text(platform, 80)
    meta_plat = clean_text(metadata.get("platform"), 80)
    inst_meta = clean_text(metadata.get("platform_instance_id"), 120)
    sess_prefix = session_namespace_prefix(session_id)

    if chat_prefix:
        norm_scope = clean_text(scope, 40).lower() or scope_hint
        if scope_hint and norm_scope != scope_hint:
            return "", "", False
        if norm_scope == "private":
            if group_id or metadata.get("group_id"):
                return "", "", False
            if expected_user_id and expected_user_id != chat_target:
                return "", "", False
            if any(
                metadata.get(key) and clean_text(metadata.get(key), 160) != chat_target
                for key in ("user_id", "participant_user_id")
            ):
                return "", "", False
        elif norm_scope == "group":
            eff_gid = clean_text(group_id or metadata.get("group_id"), 160)
            if eff_gid and eff_gid != chat_target:
                return "", "", False
        if plat_clean and plat_clean != chat_prefix and plat_clean.casefold() not in KNOWN_ADAPTER_PLATFORMS:
            return "", "", False
        instance = chat_prefix
        is_chat_window = True
    else:
        instance = resolve_companion_platform_instance(
            session_id=session_id,
            platform=platform,
            metadata=metadata,
        )
        if not instance:
            return "", "", False
        is_chat_window = False

    recognized_base = {source} | _recognized_echo_tokens(
        session_id=session_id,
        platform=platform,
        metadata=metadata,
    )
    recognized_base.discard("")
    for owner in owners:
        if owner in recognized_base or owner.casefold() in _PLACEHOLDER_OWNERS:
            continue
        if source == f"bot-{owner}":
            continue
        return "", "", False

    return source, instance, is_chat_window


def _cached_instance_chat_identity(
    conn: sqlite3.Connection,
    instance: str,
    source: str,
    *,
    expected_target: str = "",
    cache: dict[tuple[Any, ...], Any] | None = None,
) -> tuple[str, str]:
    inst = clean_text(instance, 120)
    exp_target = clean_text(expected_target, 120)
    src = "" if exp_target else clean_text(source, 120)
    key = ("inst", inst, src, exp_target)
    if cache is not None and key in cache:
        return cache[key]
    result = instance_chat_identity(conn, inst, src, expected_target=exp_target)
    if cache is not None:
        cache[key] = result
    return result


def _cached_chat_window_identity(
    conn: sqlite3.Connection,
    session_id: str,
    scope: str,
    source: str,
    *,
    expected_user_id: str = "",
    cache: dict[tuple[Any, ...], Any] | None = None,
) -> tuple[str, str]:
    sid = clean_text(session_id, 240)
    norm_scope = clean_text(scope, 40).lower()
    src = clean_text(source, 120)
    exp_user = clean_text(expected_user_id, 160)
    key = ("chat", sid, norm_scope, src, exp_user)
    if cache is not None and key in cache:
        return cache[key]
    result = chat_window_identity(conn, sid, norm_scope, src, expected_user_id=exp_user)
    if cache is not None:
        cache[key] = result
    return result


def resolve_companion_identity_fields(
    conn: sqlite3.Connection | None,
    *,
    session_id: str = "",
    scope: str = "",
    platform: str = "",
    metadata: Mapping[str, Any] | None = None,
    owners: Iterable[str] = (),
    source_plugin: str = "",
    aliases: Mapping[str, Any] | None = None,
    memory_id: str = "",
    memory_type: str = "",
    group_id: str = "",
    expected_user_id: str = "",
    check_prior: bool = False,
    allowed_plugins: frozenset[str] = COMPANION_ALIAS_SOURCE_PLUGINS,
    cache: dict[tuple[Any, ...], Any] | None = None,
) -> CompanionIdentityResolution | None:
    """Resolve companion bot ownership and canonical adapter platform (fail-closed)."""
    norm_plugin = clean_text(source_plugin, 100)
    if norm_plugin not in allowed_plugins:
        return None
    meta = metadata if isinstance(metadata, Mapping) else {}
    owner_set = {cleaned for value in owners if (cleaned := clean_text(value, 120))}
    if not owner_set:
        return None

    plat_clean = clean_text(platform, 80)
    chat_prefix = parse_chat_umo_prefix(session_id)
    candidates = resolve_companion_instance_candidates(
        session_id=session_id,
        platform=platform,
        metadata=meta,
    )

    # 1) Explicit manual companion_bot_aliases takes priority (canonicalizing
    # adapter platform from native chat timeline when available).
    explicit = resolve_configured_companion_alias(
        aliases,
        session_id=session_id,
        platform=platform,
        metadata=meta,
        owners=owner_set,
    )
    if explicit is not None:
        target_platform = ""
        inst_id = explicit.instance
        if (
            conn is not None
            and inst_id
            and (not plat_clean or plat_clean.casefold() not in KNOWN_ADAPTER_PLATFORMS)
            and _table_exists(conn, "timeline", cache)
        ):
            _, resolved_plat = _cached_instance_chat_identity(
                conn,
                inst_id,
                explicit.source,
                expected_target=explicit.target,
                cache=cache,
            )
            if resolved_plat:
                target_platform = resolved_plat
        preserve_inst = (
            inst_id if (inst_id and inst_id.casefold() not in KNOWN_ADAPTER_PLATFORMS) else ""
        )
        eff_plat = target_platform or plat_clean
        routing_plat = (
            chat_prefix
            if (chat_prefix and eff_plat and chat_prefix.casefold() != eff_plat.casefold())
            else ""
        )
        return CompanionIdentityResolution(
            source=explicit.source,
            target=explicit.target,
            platform=target_platform,
            platform_instance_id=preserve_inst,
            routing_platform=routing_plat,
            via="explicit_alias",
        )

    # If the user explicitly configured a mapping for a candidate source on this
    # record and it did not apply (e.g., invalid/conflicting), fail closed.
    bot_sources = [o for o in owner_set if o.startswith("bot-")]
    if len(bot_sources) == 1 and _aliases_mention_source(aliases, candidates, bot_sources[0]):
        return None

    if conn is None or not _table_exists(conn, "timeline", cache):
        return None

    # 2) Zero-config fail-closed auto-alignment via native chat timeline for bot-* owners.
    source, instance, is_chat_window = _auto_alignment_source(
        session_id=session_id,
        scope=scope,
        platform=platform,
        metadata=meta,
        owners=owner_set,
        group_id=group_id,
        expected_user_id=expected_user_id,
    )
    if source:
        # Retries keep the original stored route until the clinic migrates both copies together.
        if check_prior and memory_id and memory_type and _table_exists(conn, "memories", cache):
            prior = conn.execute(
                """
                SELECT owner_bot_id, platform, CASE WHEN json_valid(metadata)
                    THEN json_extract(metadata, '$.companion_original_bot_id') END AS original_bot_id
                FROM memories
                WHERE id = ? AND session_id = ? AND source_plugin = ? AND memory_type = ?
                """,
                (memory_id, session_id, norm_plugin, memory_type),
            ).fetchone()
            if prior and source in {prior["owner_bot_id"], prior["original_bot_id"]}:
                prior_owner = clean_text(prior["owner_bot_id"], 120)
                prior_plat = clean_text(prior["platform"], 80)
                if not prior_owner or prior_owner == source:
                    return None
                preserve_inst = (
                    instance if (instance and instance.casefold() not in KNOWN_ADAPTER_PLATFORMS) else ""
                )
                eff_plat = prior_plat or plat_clean
                routing_plat = (
                    chat_prefix
                    if (chat_prefix and eff_plat and chat_prefix.casefold() != eff_plat.casefold())
                    else ""
                )
                return CompanionIdentityResolution(
                    source=source,
                    target=prior_owner,
                    platform=prior_plat,
                    platform_instance_id=preserve_inst,
                    routing_platform=routing_plat,
                    via="prior_memory",
                )

        if is_chat_window:
            owner, resolved_plat = _cached_chat_window_identity(
                conn,
                session_id,
                scope,
                source,
                expected_user_id=expected_user_id,
                cache=cache,
            )
            via = "chat_window"
        else:
            owner, resolved_plat = _cached_instance_chat_identity(
                conn,
                instance,
                source,
                cache=cache,
            )
            via = "instance_chat"

        if not owner or not resolved_plat or owner == source:
            return None
        if (
            plat_clean
            and plat_clean != instance
            and plat_clean.casefold() != resolved_plat.casefold()
        ):
            return None

        preserve_inst = (
            instance if (instance and instance.casefold() not in KNOWN_ADAPTER_PLATFORMS) else ""
        )
        routing_plat = (
            chat_prefix
            if (chat_prefix and resolved_plat and chat_prefix.casefold() != resolved_plat.casefold())
            else ""
        )
        return CompanionIdentityResolution(
            source=source,
            target=owner,
            platform=resolved_plat,
            platform_instance_id=preserve_inst,
            routing_platform=routing_plat,
            via=via,
        )

    # 3) Already-canonical non-bot-* owner (e.g. runtime_self_id, top-level owner_bot_id,
    # or pre-mapped record carrying companion_original_bot_id) still carrying a custom
    # non-adapter instance name in ``platform`` -> canonicalize ``platform`` while
    # preserving ``platform_instance_id`` (fail-closed on any owner conflict).
    if (
        not bot_sources
        and plat_clean
        and plat_clean.casefold() not in KNOWN_ADAPTER_PLATFORMS
        and plat_clean.casefold() not in NON_CHAT_PLATFORM_PREFIXES
    ):
        if chat_prefix and plat_clean != chat_prefix:
            return None
        echo_tokens = _recognized_echo_tokens(
            session_id=session_id,
            platform=platform,
            metadata=meta,
        )
        concrete_owners = {
            owner
            for owner in owner_set
            if owner not in echo_tokens and owner.casefold() not in _PLACEHOLDER_OWNERS
        }
        if len(concrete_owners) != 1:
            return None
        canon_owner = next(iter(concrete_owners))
        inst_id = resolve_companion_platform_instance(
            session_id=session_id,
            platform=platform,
            metadata=meta,
        )
        if not inst_id or inst_id.casefold() in KNOWN_ADAPTER_PLATFORMS:
            return None
        _, resolved_plat = _cached_instance_chat_identity(
            conn,
            inst_id,
            "",
            expected_target=canon_owner,
            cache=cache,
        )
        if not resolved_plat:
            return None
        orig_source = clean_text(meta.get("companion_original_bot_id"), 120)
        preserve_inst = (
            inst_id if (inst_id and inst_id.casefold() not in KNOWN_ADAPTER_PLATFORMS) else ""
        )
        routing_plat = (
            chat_prefix
            if (chat_prefix and chat_prefix.casefold() != resolved_plat.casefold())
            else ""
        )
        return CompanionIdentityResolution(
            source=orig_source,
            target=canon_owner,
            platform=resolved_plat,
            platform_instance_id=preserve_inst,
            routing_platform=routing_plat,
            via="platform_canonicalize",
        )

    return None


def resolve_companion_record_identity(
    conn: sqlite3.Connection | None,
    record: MemoryRecord,
    aliases: Mapping[str, Any] | None = None,
    *,
    check_prior: bool = True,
    allowed_plugins: frozenset[str] = COMPANION_ALIAS_SOURCE_PLUGINS,
    cache: dict[tuple[Any, ...], Any] | None = None,
) -> CompanionIdentityResolution | None:
    """Resolve companion bot ownership and canonical platform for a ``MemoryRecord``."""
    expected_user = (
        record.object.id
        if (record.scope == "private" and record.object.kind == "user")
        else ""
    )
    return resolve_companion_identity_fields(
        conn,
        session_id=record.session_id,
        scope=record.scope,
        platform=record.platform,
        metadata=record.metadata,
        owners=collect_companion_owners(record),
        source_plugin=record.source_plugin,
        aliases=aliases,
        memory_id=record.id,
        memory_type=record.memory_type,
        group_id=record.group_id,
        expected_user_id=expected_user,
        check_prior=check_prior,
        allowed_plugins=allowed_plugins,
        cache=cache,
    )


def set_companion_owner(
    record: MemoryRecord,
    source: str,
    target: str,
    *,
    platform: str = "",
    platform_instance_id: str = "",
) -> None:
    if source and source != target:
        record.metadata["companion_original_bot_id"] = source
    record.metadata["owner_bot_id"] = target
    record.metadata["bot_id"] = target
    record.owner_bot_id = target
    if record.subject.kind == "bot":
        record.subject = replace(record.subject, id=target)
    inst_clean = clean_text(platform_instance_id, 120)
    if inst_clean and inst_clean.casefold() not in KNOWN_ADAPTER_PLATFORMS:
        record.metadata.setdefault("platform_instance_id", inst_clean)
    plat_clean = clean_text(platform, 80)
    if plat_clean:
        prev_plat = clean_text(record.platform, 80)
        if (
            prev_plat
            and prev_plat.casefold() != plat_clean.casefold()
            and prev_plat.casefold() not in KNOWN_ADAPTER_PLATFORMS
        ):
            record.metadata.setdefault("platform_instance_id", prev_plat)
        record.platform = plat_clean
        record.metadata["platform"] = plat_clean


@dataclass
class QQCompanionRepair:
    source: str
    target: str
    platform: str
    memory_ids: set[str] = field(default_factory=set)
    proactive_ids: set[str] = field(default_factory=set)
    timeline_ids: set[str] = field(default_factory=set)
    batch_ids: set[str] = field(default_factory=set)


@dataclass
class CompanionAliasMemoryRepairItem:
    memory_id: str
    session_id: str
    scope: str
    memory_type: str
    source: str
    target: str
    platform: str = ""
    platform_instance_id: str = ""
    timeline_ids: set[str] = field(default_factory=set)
    batch_ids: set[str] = field(default_factory=set)
    timeline_dedupe_keys: dict[str, str] = field(default_factory=dict)
    timeline_platform_overrides: dict[str, str] = field(default_factory=dict)


def _repaired_timeline_dedupe_key(
    *,
    event_type: str,
    platform: str,
    session_id: str,
    target: str,
    message_id: str,
) -> str:
    msg_id = clean_text(message_id, 120)
    if not msg_id:
        return ""
    return stable_fingerprint(
        "timeline",
        clean_text(event_type, 80),
        clean_text(platform, 80).lower(),
        clean_text(session_id, 200),
        clean_text(target, 120),
        msg_id,
    )


def _resolve_collision_safe_dedupe_key(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    event_type: str,
    platform: str,
    session_id: str,
    target: str,
    message_id: str,
    reserved_dedupe_keys: set[str] | None = None,
) -> str:
    candidate = _repaired_timeline_dedupe_key(
        event_type=event_type,
        platform=platform,
        session_id=session_id,
        target=target,
        message_id=message_id,
    )
    if not candidate:
        return ""
    if reserved_dedupe_keys is not None and candidate in reserved_dedupe_keys:
        return ""
    conflict = conn.execute(
        "SELECT 1 FROM timeline WHERE dedupe_key = ? AND id != ? LIMIT 1",
        (candidate, event_id),
    ).fetchone()
    if conflict is not None:
        return ""
    if reserved_dedupe_keys is not None:
        reserved_dedupe_keys.add(candidate)
    return candidate


@dataclass
class CompanionAliasMemoryRepair:
    session_id: str
    scope: str
    items: list[CompanionAliasMemoryRepairItem] = field(default_factory=list)

    @property
    def memory_ids(self) -> set[str]:
        return {item.memory_id for item in self.items}

    @property
    def timeline_ids(self) -> set[str]:
        out: set[str] = set()
        for item in self.items:
            out.update(item.timeline_ids)
        return out

    @property
    def batch_ids(self) -> set[str]:
        out: set[str] = set()
        for item in self.items:
            out.update(item.batch_ids)
        return out

    @property
    def target_bots(self) -> list[str]:
        return sorted({item.target for item in self.items if item.target})

    @property
    def target_platforms(self) -> list[str]:
        return sorted({item.platform for item in self.items if item.platform})


def plan_qq_companion_repairs(
    conn: sqlite3.Connection, aliases: dict[str, Any]
) -> dict[str, QQCompanionRepair]:
    """Find paired companion writes, including messages already split into batches."""
    sessions = conn.execute(
        """
        SELECT DISTINCT session_id, owner_bot_id FROM memories
        WHERE memory_type IN ('proactive_message', 'shared_experience') AND scope = 'private'
          AND owner_bot_id GLOB 'bot-*' AND source_plugin = ? AND lifecycle != 'archived'
        """,
        (COMPANION_PLUGIN,),
    ).fetchall()
    repairs = {}
    for session_id, source in sessions:
        instance, sep, user = session_id.partition(":FriendMessage:")
        if not instance or not sep or not user:
            continue
        target, platform = qq_chat_identity(conn, session_id, source)
        if not target:
            continue
        mapping = aliases.get(instance)
        if isinstance(mapping, dict) and mapping.get(source, target) != target:
            continue
        plan = QQCompanionRepair(source, target, platform)
        rows = conn.execute(
            """
            SELECT t.id AS event_id, t.metadata AS event_meta,
                   sbe.batch_id AS linked_batch, m.*
            FROM timeline t
            JOIN memories m ON m.id = CASE WHEN json_valid(t.metadata)
                THEN json_extract(t.metadata, '$.memory_id') END
            LEFT JOIN summary_batch_events sbe ON sbe.event_id = t.id
            LEFT JOIN summary_batches b ON b.id = sbe.batch_id
            WHERE t.session_id = ? AND t.scope = 'private' AND t.object_id = ?
              AND t.event_type = m.memory_type AND t.subject_id = ? AND t.bot_id = ?
              AND t.checkpoint_discarded_at = '' AND t.import_batch_id = ''
              AND m.session_id = t.session_id AND m.owner_bot_id = t.bot_id
              AND m.lifecycle != 'archived' AND m.import_batch_id = ''
              AND (sbe.batch_id IS NULL OR (b.session_id = t.session_id AND b.scope = t.scope
                   AND (b.lease_token = '' OR b.lease_expires_at IS NULL OR b.lease_expires_at <= ?)))
              AND NOT EXISTS (
                  SELECT 1 FROM timeline other
                  WHERE t.message_id != '' AND other.session_id = t.session_id
                    AND other.message_id = t.message_id AND other.event_type = t.event_type
                    AND other.subject_id = ? AND other.checkpoint_discarded_at = ''
              )
            """,
            (session_id, user, source, source, utc_now(), target),
        )
        for row in rows:
            record = MemoryRecord.from_row_light(row)
            meta = json_loads(row["event_meta"], {})
            if (
                qq_companion_source(record) != source
                or record.platform not in {instance, platform}
                or meta.get("source_plugin") != COMPANION_PLUGIN
                or meta.get("platform") not in {instance, platform}
                or any(meta.get(key, source) != source for key in ("bot_id", "owner_bot_id"))
                or meta.get("user_id", user) != user
                or meta.get("persona_id", "") != record.metadata.get("persona_id", "")
            ):
                continue
            plan.memory_ids.add(record.id)
            if record.memory_type == "proactive_message":
                plan.proactive_ids.add(record.id)
            plan.timeline_ids.add(row["event_id"])
            if row["linked_batch"]:
                plan.batch_ids.add(row["linked_batch"])
        if plan.memory_ids:
            repairs[session_id] = plan
    return repairs


def _record_needs_repair(
    record: MemoryRecord,
    res: CompanionIdentityResolution,
    mirror_timeline_ids: set[str],
) -> bool:
    if record.owner_bot_id != res.target:
        return True
    if record.subject.kind == "bot" and record.subject.id != res.target:
        return True
    if clean_text(record.metadata.get("owner_bot_id"), 120) != res.target:
        return True
    if clean_text(record.metadata.get("bot_id"), 120) != res.target:
        return True
    if res.platform and clean_text(record.platform, 80) != res.platform:
        return True
    if mirror_timeline_ids:
        return True
    return False


def collect_qq_repair_reserved_dedupe_keys(
    conn: sqlite3.Connection,
    qq_repairs: Mapping[str, QQCompanionRepair] | None,
) -> set[str]:
    """Return candidate ``timeline.dedupe_key`` hashes reserved by ``qq_repairs``."""
    reserved: set[str] = set()
    if not qq_repairs or not _table_exists(conn, "timeline"):
        return reserved
    for plan in qq_repairs.values():
        if not plan.timeline_ids:
            continue
        tids = sorted(plan.timeline_ids)
        marks = ",".join("?" for _ in tids)
        tl_rows = conn.execute(
            f"""
            SELECT id, event_type, session_id, message_id, metadata
            FROM timeline
            WHERE id IN ({marks})
            ORDER BY created_at ASC, id ASC
            """,
            tids,
        ).fetchall()
        for row in tl_rows:
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            eff_platform = clean_text(plan.platform, 80) or clean_text(meta.get("platform"), 80)
            _resolve_collision_safe_dedupe_key(
                conn,
                event_id=str(row["id"]),
                event_type=str(row["event_type"] or ""),
                platform=eff_platform,
                session_id=str(row["session_id"] or ""),
                target=plan.target,
                message_id=str(row["message_id"] or ""),
                reserved_dedupe_keys=reserved,
            )
    return reserved


def plan_companion_alias_memory_repairs(
    conn: sqlite3.Connection,
    aliases: Mapping[str, Any] | None = None,
    *,
    exclude_memory_ids: Iterable[str] = (),
    reserved_dedupe_keys: set[str] | None = None,
) -> dict[tuple[str, str], CompanionAliasMemoryRepair]:
    """Plan repairs for split companion memories (including pre-mapped custom platforms).

    Covers ``persona_life``, ``journal:*``, ``schedule_fragment``, ``qzone_action``,
    ``dream_fragment``, group proactive messages, pre-mapped records carrying
    ``companion_original_bot_id GLOB 'bot-*'`` with un-canonicalized custom
    platforms, and any other companion memory not already claimed by
    ``plan_qq_companion_repairs``, reusing the shared resolver with memoized
    timeline lookups and collision-safe ``dedupe_key`` reservation.
    """
    lookup_cache: dict[tuple[Any, ...], Any] = {}
    if not _table_exists(conn, "memories", lookup_cache):
        return {}
    excluded = set(exclude_memory_ids or ())
    aliases_map = aliases if isinstance(aliases, Mapping) else {}
    has_timeline = _table_exists(conn, "timeline", lookup_cache)
    has_batches = (
        _table_exists(conn, "summary_batches", lookup_cache)
        and _table_exists(conn, "summary_batch_events", lookup_cache)
    )
    now_iso = utc_now()
    reserved_keys = set(reserved_dedupe_keys) if reserved_dedupe_keys is not None else set()

    skip_platforms = sorted(KNOWN_ADAPTER_PLATFORMS | (NON_CHAT_PLATFORM_PREFIXES - {""}))
    skip_marks = ",".join("?" for _ in skip_platforms)

    rows = conn.execute(
        f"""
        SELECT * FROM memories
        WHERE source_plugin = ?
          AND lifecycle != 'archived'
          AND import_batch_id = ''
          AND (
              owner_bot_id GLOB 'bot-*'
              OR (subject_kind = 'bot' AND subject_id GLOB 'bot-*')
              OR (json_valid(metadata) AND (
                  json_extract(metadata, '$.bot_id') GLOB 'bot-*'
                  OR json_extract(metadata, '$.owner_bot_id') GLOB 'bot-*'
              ))
              OR (
                  platform != ''
                  AND LOWER(platform) NOT IN ({skip_marks})
                  AND json_valid(metadata)
                  AND json_extract(metadata, '$.companion_original_bot_id') GLOB 'bot-*'
              )
          )
        ORDER BY created_at ASC, id ASC
        """,
        (COMPANION_PLUGIN, *skip_platforms),
    ).fetchall()

    repairs: dict[tuple[str, str], CompanionAliasMemoryRepair] = {}
    for row in rows:
        memory_id = str(row["id"])
        if memory_id in excluded:
            continue
        record = MemoryRecord.from_row_light(row)
        res = resolve_companion_record_identity(
            conn,
            record,
            aliases_map,
            check_prior=False,
            allowed_plugins=frozenset({COMPANION_PLUGIN}),
            cache=lookup_cache,
        )
        if res is None:
            continue

        mirror_timeline_ids: set[str] = set()
        mirror_batch_ids: set[str] = set()
        mirror_dedupe_keys: dict[str, str] = {}
        if has_timeline:
            batch_select = "sbe.batch_id AS linked_batch" if has_batches else "NULL AS linked_batch"
            batch_joins = (
                "LEFT JOIN summary_batch_events sbe ON sbe.event_id = t.id "
                "LEFT JOIN summary_batches b ON b.id = sbe.batch_id"
                if has_batches
                else ""
            )
            batch_filter = (
                "AND (sbe.batch_id IS NULL OR ("
                "b.session_id = t.session_id AND b.scope = t.scope "
                "AND (b.lease_token = '' OR b.lease_expires_at IS NULL OR b.lease_expires_at <= ?)))"
                if has_batches
                else ""
            )
            tl_params: tuple[Any, ...] = (
                (memory_id, now_iso) if has_batches else (memory_id,)
            )
            tl_rows = conn.execute(
                f"""
                SELECT t.id AS event_id, t.event_type, t.session_id, t.message_id,
                       t.bot_id, t.subject_id, t.metadata AS event_meta,
                       {batch_select}
                FROM timeline t
                {batch_joins}
                WHERE json_valid(t.metadata)
                  AND json_extract(t.metadata, '$.memory_id') = ?
                  AND t.checkpoint_discarded_at = ''
                  AND t.import_batch_id = ''
                  {batch_filter}
                ORDER BY t.created_at ASC, t.id ASC
                """,
                tl_params,
            ).fetchall()

            recognized_tl = {res.source, res.target} | _recognized_echo_tokens(
                session_id=record.session_id,
                platform=record.platform,
                metadata=record.metadata,
            )
            if res.platform and res.platform.casefold() != "webchat":
                recognized_tl.add(res.platform)
            if res.platform_instance_id and res.platform_instance_id.casefold() != "webchat":
                recognized_tl.add(res.platform_instance_id)
            recognized_tl.discard("")

            for tl_row in tl_rows:
                tl_meta = json_loads(tl_row["event_meta"], {})
                if not isinstance(tl_meta, dict):
                    tl_meta = {}
                tl_bot = clean_text(tl_row["bot_id"], 120)
                tl_subj = clean_text(tl_row["subject_id"], 120)
                tl_meta_bot = clean_text(tl_meta.get("bot_id"), 120)
                tl_meta_owner = clean_text(tl_meta.get("owner_bot_id"), 120)
                tl_plat = clean_text(tl_meta.get("platform"), 80)
                tl_owners = {v for v in (tl_bot, tl_subj, tl_meta_bot, tl_meta_owner) if v}
                if any(
                    o not in recognized_tl and o.casefold() not in _PLACEHOLDER_OWNERS
                    for o in tl_owners
                ):
                    continue
                if (
                    tl_bot != res.target
                    or tl_subj != res.target
                    or tl_meta_bot != res.target
                    or tl_meta_owner != res.target
                    or (res.platform and tl_plat != res.platform)
                ):
                    event_id = str(tl_row["event_id"])
                    eff_platform = clean_text(res.platform, 80) or tl_plat
                    safe_dedupe = _resolve_collision_safe_dedupe_key(
                        conn,
                        event_id=event_id,
                        event_type=str(tl_row["event_type"] or ""),
                        platform=eff_platform,
                        session_id=str(tl_row["session_id"] or ""),
                        target=res.target,
                        message_id=str(tl_row["message_id"] or ""),
                        reserved_dedupe_keys=reserved_keys,
                    )
                    mirror_timeline_ids.add(event_id)
                    mirror_dedupe_keys[event_id] = safe_dedupe
                    if tl_row["linked_batch"]:
                        mirror_batch_ids.add(str(tl_row["linked_batch"]))

        if not _record_needs_repair(record, res, mirror_timeline_ids):
            continue

        norm_sid = clean_text(record.session_id, 240)
        norm_scope = clean_text(record.scope, 40).lower() or "unknown"
        bucket_key = (norm_sid, norm_scope)
        plan = repairs.get(bucket_key)
        if plan is None:
            plan = CompanionAliasMemoryRepair(session_id=norm_sid, scope=norm_scope)
            repairs[bucket_key] = plan
        plan.items.append(
            CompanionAliasMemoryRepairItem(
                memory_id=memory_id,
                session_id=norm_sid,
                scope=norm_scope,
                memory_type=clean_text(record.memory_type, 80),
                source=res.source,
                target=res.target,
                platform=res.platform,
                platform_instance_id=res.platform_instance_id,
                timeline_ids=mirror_timeline_ids,
                batch_ids=mirror_batch_ids,
                timeline_dedupe_keys=mirror_dedupe_keys,
            )
        )

    return repairs


def _update_repaired_memory_row(
    store: Any,
    memory_id: str,
    source: str,
    target: str,
    *,
    platform: str,
    platform_instance_id: str,
    now: str,
) -> None:
    conn = store._conn
    row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
    if row is None:
        return
    record = MemoryRecord.from_row_light(row)
    set_companion_owner(
        record,
        source,
        target,
        platform=platform,
        platform_instance_id=platform_instance_id,
    )
    metadata = json_dumps(record.metadata)
    atom = store._memory_atom_record_for_row(
        row,
        reset_semantic_keys=True,
        metadata=metadata,
        platform=record.platform,
        owner_bot_id=record.owner_bot_id,
        subject_id=record.subject.id,
    )
    conn.execute(
        """
        UPDATE memories SET owner_bot_id = ?, subject_id = ?, platform = ?, metadata = ?,
            canonical_key = ?, content_fingerprint = ?, updated_at = ? WHERE id = ?
        """,
        (
            record.owner_bot_id,
            record.subject.id,
            record.platform,
            metadata,
            atom.canonical_key,
            atom.content_fingerprint,
            now,
            memory_id,
        ),
    )
    if _table_exists(conn, "memory_person_links"):
        conn.execute(
            "UPDATE memory_person_links SET bot_id = ?, platform = ?, updated_at = ? WHERE memory_id = ?",
            (record.owner_bot_id, record.platform, now, memory_id),
        )
    refreshed = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
    if refreshed is not None:
        store._upsert_memory_fts_row(refreshed)


def _update_repaired_timeline_row(
    conn: sqlite3.Connection,
    event_id: str,
    source: str,
    target: str,
    *,
    platform: str,
    platform_instance_id: str,
    planned_dedupe_key: str | None = None,
) -> None:
    row = conn.execute("SELECT * FROM timeline WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        return
    meta = json_loads(row["metadata"], {})
    if not isinstance(meta, dict):
        meta = {}
    eff_platform = clean_text(platform, 80) or clean_text(meta.get("platform"), 80)
    inst_clean = clean_text(platform_instance_id, 120)
    if inst_clean and inst_clean.casefold() not in KNOWN_ADAPTER_PLATFORMS:
        meta.setdefault("platform_instance_id", inst_clean)
    if platform:
        prev_plat = clean_text(meta.get("platform"), 80)
        if (
            prev_plat
            and prev_plat.casefold() != platform.casefold()
            and prev_plat.casefold() not in KNOWN_ADAPTER_PLATFORMS
        ):
            meta.setdefault("platform_instance_id", prev_plat)
        meta["platform"] = platform
    meta.update(
        bot_id=target,
        owner_bot_id=target,
    )
    if source and source != target:
        meta["companion_original_bot_id"] = source
    if planned_dedupe_key is not None and planned_dedupe_key == "":
        dedupe = ""
    else:
        dedupe = _resolve_collision_safe_dedupe_key(
            conn,
            event_id=event_id,
            event_type=str(row["event_type"] or ""),
            platform=eff_platform,
            session_id=str(row["session_id"] or ""),
            target=target,
            message_id=str(row["message_id"] or ""),
        )
    conn.execute(
        "UPDATE timeline SET bot_id = ?, subject_id = ?, metadata = ?, dedupe_key = ? WHERE id = ?",
        (target, target, json_dumps(meta), dedupe, event_id),
    )


def apply_qq_companion_repair(store: Any, plan: QQCompanionRepair, now: str) -> None:
    """Run inside the clinic's backup-protected transaction. Keep the original row ids."""
    conn = store._conn
    for memory_id in sorted(plan.memory_ids):
        _update_repaired_memory_row(
            store,
            memory_id,
            plan.source,
            plan.target,
            platform=plan.platform,
            platform_instance_id="",
            now=now,
        )
    for event_id in sorted(plan.timeline_ids):
        _update_repaired_timeline_row(
            conn,
            event_id,
            plan.source,
            plan.target,
            platform=plan.platform,
            platform_instance_id="",
        )
    invalidate = getattr(store, "invalidate_companion_identity_cache", None)
    if callable(invalidate):
        invalidate()


def apply_companion_alias_memory_repair(
    store: Any, plan: CompanionAliasMemoryRepair, now: str
) -> None:
    """Atomically repair split companion memories, links, FTS, and mirror timeline rows."""
    conn = store._conn
    for item in plan.items:
        _update_repaired_memory_row(
            store,
            item.memory_id,
            item.source,
            item.target,
            platform=item.platform,
            platform_instance_id=item.platform_instance_id,
            now=now,
        )
        for event_id in sorted(item.timeline_ids):
            eff_tl_platform = item.timeline_platform_overrides.get(event_id, item.platform)
            planned_dedupe = (
                None
                if event_id in item.timeline_platform_overrides
                else item.timeline_dedupe_keys.get(event_id)
            )
            _update_repaired_timeline_row(
                conn,
                event_id,
                item.source,
                item.target,
                platform=eff_tl_platform,
                platform_instance_id=item.platform_instance_id,
                planned_dedupe_key=planned_dedupe,
            )
    invalidate = getattr(store, "invalidate_companion_identity_cache", None)
    if callable(invalidate):
        invalidate()

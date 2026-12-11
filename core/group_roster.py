"""MIT clean-room multi-platform group roster engine & bounded people-query toolkit.

Provides a three-tier read-only group roster provider with TTL caching, per-group
singleflight coalescing, stale-while-error fallback, inbound O(1) live patching,
zero-wordlist multi-signal fuzzy search, and strict anti-token-bomb UTF-8 caps
(<= 25 items, <= 2,500 bytes compact JSON).

Strictly MIT clean-room original code with zero imports of external plugins or
platform-specific SDKs (all platform adapters are duck-typed and read-only).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import inspect
import json
import re
import time
from typing import Any
import unicodedata

from .models import clean_text
from .scope_envelope import normalize_platform_family
from .sensitive_data import redact_sensitive_text


DEFAULT_TTL_SECONDS = 180.0
STALE_MAX_AGE_SECONDS = 900.0
FRESH_COOLDOWN_SECONDS = 15.0
API_TIMEOUT_SECONDS = 4.0
MAX_CACHED_GROUPS = 64
MAX_PEOPLE_LIMIT = 25
DEFAULT_PEOPLE_LIMIT = 15
MAX_PEOPLE_PAYLOAD_BYTES = 2500

_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x1f\x7f\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]"
)
_TIER3_OBSERVED_ONLY_PLATFORMS = frozenset(
    {
        "weixin_oc",
        "wecom",
        "wecom_ai_bot",
        "dingtalk",
        "weixin_official_account",
        "qqofficial_webhook",
        "webchat",
        "wechat",
        "wechat_native",
        "douyin",
    }
)
_ROLE_RANK = {"owner": 0, "admin": 1, "member": 2}


def sanitize_roster_text(value: Any, limit: int = 48) -> str:
    """Escape tags, strip ASCII controls & BiDi overrides, redact secrets, clamp length."""
    if value is None or isinstance(value, bool):
        return ""
    raw = redact_sensitive_text(str(value))
    raw = _CONTROL_AND_BIDI_RE.sub("", raw)
    raw = " ".join(raw.split())
    if not raw:
        return ""
    raw = raw.replace("<", "&lt;").replace(">", "&gt;")
    cap = max(1, int(limit or 48))
    return raw[:cap]


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, datetime):
        try:
            dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            return max(0, int(dt.timestamp()))
        except Exception:
            return default
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if num >= 0 else None


def _normalize_role(value: Any) -> str:
    raw = clean_text(value, 32).casefold()
    if raw in {"owner", "creator", "guild_owner", "群主"}:
        return "owner"
    if raw in {"admin", "administrator", "manager", "moderator", "管理员"}:
        return "admin"
    return "member"


def _maybe_int_id(value: str) -> int | str:
    cleaned = clean_text(value, 120)
    if cleaned.isdigit():
        try:
            return int(cleaned)
        except ValueError:
            return cleaned
    return cleaned


def _format_unix_date(ts: int) -> str:
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


@dataclass(slots=True)
class RosterMember:
    user_id: str
    card: str = ""
    nickname: str = ""
    role: str = "member"
    title: str = ""
    level: str = ""
    join_time: int = 0
    last_sent_time: int = 0
    shut_up_until: int = 0
    is_robot: bool = False


@dataclass(slots=True)
class GroupRosterSnapshot:
    platform_family: str
    group_id: str
    group_name: str = ""
    member_count: int | None = None
    max_member_count: int | None = None
    owner_id: str = ""
    admin_ids: tuple[str, ...] = ()
    members: tuple[RosterMember, ...] = ()
    by_id: dict[str, RosterMember] = field(default_factory=dict)
    completeness: str = "full"
    source: str = "live"
    fetched_at_mono: float = 0.0
    fetched_at_wall: float = 0.0
    platform_roster_supported: bool = True
    stale: bool = False
    cache_age_sec: int = 0


def _member_from_dict(raw: Mapping[str, Any]) -> RosterMember | None:
    uid = clean_text(raw.get("user_id") or raw.get("id") or raw.get("uid"), 120)
    if not uid:
        return None
    return RosterMember(
        user_id=uid,
        card=sanitize_roster_text(raw.get("card") or raw.get("group_card") or "", 48),
        nickname=sanitize_roster_text(raw.get("nickname") or raw.get("nick") or raw.get("name") or "", 48),
        role=_normalize_role(raw.get("role")),
        title=sanitize_roster_text(raw.get("title") or raw.get("custom_title") or "", 32),
        level=sanitize_roster_text(raw.get("level") or "", 16),
        join_time=_safe_int(raw.get("join_time")),
        last_sent_time=_safe_int(raw.get("last_sent_time")),
        shut_up_until=_safe_int(raw.get("shut_up_until") or raw.get("shut_up_timestamp")),
        is_robot=bool(raw.get("is_robot", False)),
    )


def snapshot_from_cep_dict(
    raw: Any,
) -> tuple[GroupRosterSnapshot | None, RosterMember | None, bool | None]:
    """Deserialize a Fail-Open pure-dict CEP roster payload into a snapshot + optional O(1) member probe."""
    if not isinstance(raw, Mapping):
        return None, None, None
    group_id = clean_text(raw.get("group_id"), 120)
    if not group_id:
        return None, None, None
    platform_family = clean_text(raw.get("platform_family"), 40) or "unknown"
    raw_members = raw.get("members")
    members_list: list[RosterMember] = []
    by_id: dict[str, RosterMember] = {}
    if isinstance(raw_members, Sequence) and not isinstance(raw_members, (str, bytes)):
        for entry in raw_members:
            if not isinstance(entry, Mapping):
                continue
            member = _member_from_dict(entry)
            if member is None:
                continue
            by_id[member.user_id] = member
            members_list.append(member)
    probed_member: RosterMember | None = None
    raw_single = raw.get("member")
    if isinstance(raw_single, Mapping):
        probed_member = _member_from_dict(raw_single)
        if probed_member is not None and probed_member.user_id not in by_id:
            by_id[probed_member.user_id] = probed_member
            members_list.append(probed_member)
    raw_in_group = raw.get("member_in_group")
    member_in_group = raw_in_group if isinstance(raw_in_group, bool) else None

    owner_id = clean_text(raw.get("owner_id"), 120)
    raw_admins = raw.get("admin_ids")
    admin_ids = tuple(
        dict.fromkeys(
            clean_text(a, 120)
            for a in (raw_admins if isinstance(raw_admins, Sequence) and not isinstance(raw_admins, (str, bytes)) else ())
            if clean_text(a, 120)
        )
    )
    if not owner_id:
        for m in members_list:
            if m.role == "owner":
                owner_id = m.user_id
                break
    if not admin_ids:
        admin_ids = tuple(m.user_id for m in members_list if m.role == "admin")

    now_mono = time.monotonic()
    now_wall = time.time()
    fetched_wall = float(raw.get("fetched_at_wall") or now_wall)
    fetched_mono = float(raw.get("fetched_at_mono") or now_mono)
    cache_age = _safe_int(raw.get("cache_age_sec"), default=max(0, int(now_wall - fetched_wall)))
    snap = GroupRosterSnapshot(
        platform_family=platform_family,
        group_id=group_id,
        group_name=sanitize_roster_text(raw.get("group_name") or "", 48),
        member_count=_safe_optional_int(raw.get("member_count")),
        max_member_count=_safe_optional_int(raw.get("max_member_count")),
        owner_id=owner_id,
        admin_ids=admin_ids,
        members=tuple(members_list),
        by_id=by_id,
        completeness=clean_text(raw.get("completeness"), 40) or "full",
        source=clean_text(raw.get("source"), 40) or "cep_shared",
        fetched_at_mono=fetched_mono,
        fetched_at_wall=fetched_wall,
        platform_roster_supported=bool(raw.get("platform_roster_supported", True)),
        stale=bool(raw.get("stale", False)),
        cache_age_sec=cache_age,
    )
    return snap, probed_member, member_in_group


async def _await_with_timeout(value: Any, timeout: float = API_TIMEOUT_SECONDS) -> Any:
    if inspect.isawaitable(value):
        return await asyncio.wait_for(value, timeout=timeout)
    return value


def _detect_onebot_caller(event: Any) -> Any:
    bot = getattr(event, "bot", None)
    if bot is None:
        return None
    api = getattr(bot, "api", None)
    for target in (api, bot):
        if target is None:
            continue
        call_action = getattr(target, "call_action", None)
        if callable(call_action):
            return call_action
    return None


async def _call_onebot(
    call_action: Any,
    action: str,
    *,
    self_id: str = "",
    timeout: float = API_TIMEOUT_SECONDS,
    **kwargs: Any,
) -> Any:
    if self_id:
        try:
            return await _await_with_timeout(
                call_action(action, self_id=_maybe_int_id(self_id), **kwargs),
                timeout=timeout,
            )
        except TypeError:
            pass
    return await _await_with_timeout(call_action(action, **kwargs), timeout=timeout)


def _detect_telegram_client(event: Any) -> Any:
    for attr in ("client", "bot"):
        obj = getattr(event, attr, None)
        if obj is not None and (
            callable(getattr(obj, "get_chat_administrators", None))
            or callable(getattr(obj, "get_chat_member", None))
        ):
            return obj
    return None


def _detect_discord_guild(event: Any) -> Any:
    guild = getattr(event, "guild", None)
    if guild is not None:
        return guild
    msg_obj = getattr(event, "message_obj", None)
    raw = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
    if raw is not None:
        raw_guild = getattr(raw, "guild", None)
        if raw_guild is not None:
            return raw_guild
        channel = getattr(raw, "channel", None)
        if channel is not None:
            ch_guild = getattr(channel, "guild", None)
            if ch_guild is not None:
                return ch_guild
    client = getattr(event, "client", None)
    if client is not None and callable(getattr(client, "get_guild", None)):
        gid = clean_text(getattr(event, "guild_id", ""), 120)
        if gid:
            try:
                return client.get_guild(_maybe_int_id(gid))
            except Exception:
                return None
    return None


def _build_snapshot_from_members(
    *,
    platform_family: str,
    group_id: str,
    group_name: str,
    member_count: int | None,
    max_member_count: int | None,
    members: list[RosterMember],
    owner_id: str = "",
    admin_ids: Sequence[str] = (),
    completeness: str = "full",
    source: str = "live",
    platform_roster_supported: bool = True,
) -> GroupRosterSnapshot:
    by_id: dict[str, RosterMember] = {}
    deduped: list[RosterMember] = []
    for m in members:
        if not m.user_id:
            continue
        if m.user_id in by_id:
            continue
        by_id[m.user_id] = m
        deduped.append(m)

    resolved_owner = clean_text(owner_id, 120)
    admins: list[str] = [clean_text(a, 120) for a in admin_ids if clean_text(a, 120)]
    for m in deduped:
        if m.role == "owner" and not resolved_owner:
            resolved_owner = m.user_id
        elif m.role == "admin" and m.user_id not in admins:
            admins.append(m.user_id)
    if resolved_owner and resolved_owner in by_id and by_id[resolved_owner].role != "owner":
        updated = replace(by_id[resolved_owner], role="owner")
        by_id[resolved_owner] = updated
        deduped = [updated if m.user_id == resolved_owner else m for m in deduped]
    for aid in admins:
        if aid in by_id and by_id[aid].role == "member":
            updated = replace(by_id[aid], role="admin")
            by_id[aid] = updated
            deduped = [updated if m.user_id == aid else m for m in deduped]

    now_mono = time.monotonic()
    now_wall = time.time()
    count = member_count if member_count is not None else (len(deduped) if completeness == "full" and deduped else None)
    return GroupRosterSnapshot(
        platform_family=platform_family,
        group_id=group_id,
        group_name=sanitize_roster_text(group_name, 48),
        member_count=count,
        max_member_count=max_member_count,
        owner_id=resolved_owner,
        admin_ids=tuple(dict.fromkeys(admins)),
        members=tuple(deduped),
        by_id=by_id,
        completeness=completeness,
        source=source,
        fetched_at_mono=now_mono,
        fetched_at_wall=now_wall,
        platform_roster_supported=platform_roster_supported,
        stale=False,
        cache_age_sec=0,
    )


class GroupRosterProvider:
    """Multi-platform read-only group roster provider with TTL, Singleflight, and LRU."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        stale_max_age_seconds: float = STALE_MAX_AGE_SECONDS,
        fresh_cooldown_seconds: float = FRESH_COOLDOWN_SECONDS,
        api_timeout_seconds: float = API_TIMEOUT_SECONDS,
        max_groups: int = MAX_CACHED_GROUPS,
    ) -> None:
        self.ttl_seconds = max(5.0, float(ttl_seconds))
        self.stale_max_age_seconds = max(self.ttl_seconds, float(stale_max_age_seconds))
        self.fresh_cooldown_seconds = max(0.0, float(fresh_cooldown_seconds))
        self.api_timeout_seconds = max(0.2, float(api_timeout_seconds))
        self.max_groups = max(4, int(max_groups))
        self._cache: OrderedDict[tuple[str, str, str], GroupRosterSnapshot] = OrderedDict()
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    def _cache_key(self, platform: str, bot_id: str, group_id: str) -> tuple[str, str, str]:
        fam = normalize_platform_family(platform) or clean_text(platform, 40).casefold() or "unknown"
        return (fam, clean_text(bot_id, 120), clean_text(group_id, 120))

    def _lock_for(self, key: tuple[str, str, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
            if len(self._locks) > self.max_groups * 4:
                for old_key in list(self._locks.keys()):
                    if old_key not in self._cache and not self._locks[old_key].locked():
                        self._locks.pop(old_key, None)
                        if len(self._locks) <= self.max_groups * 2:
                            break
        return lock

    def invalidate(self, *, platform: str = "", bot_id: str = "", group_id: str = "") -> None:
        if not group_id:
            self._cache.clear()
            return
        gid = clean_text(group_id, 120)
        fam = normalize_platform_family(platform) or clean_text(platform, 40).casefold()
        bid = clean_text(bot_id, 120)
        for key in list(self._cache.keys()):
            if key[2] != gid:
                continue
            if fam and key[0] != fam:
                continue
            if bid and key[1] != bid:
                continue
            self._cache.pop(key, None)

    def patch_member_from_context(
        self,
        *,
        platform: str,
        bot_id: str,
        group_id: str,
        user_id: str,
        card: str = "",
        nickname: str = "",
        seen_at: int | None = None,
    ) -> bool:
        """O(1) zero-API inbound live patch when a group's snapshot is already warm."""
        uid = clean_text(user_id, 120)
        gid = clean_text(group_id, 120)
        if not uid or not gid:
            return False
        key = self._cache_key(platform, bot_id, gid)
        snap = self._cache.get(key)
        if snap is None:
            return False
        now_ts = int(seen_at if seen_at is not None else time.time())
        clean_card = sanitize_roster_text(card, 48)
        clean_nick = sanitize_roster_text(nickname, 48)
        existing = snap.by_id.get(uid)
        if existing is not None:
            new_card = clean_card or existing.card
            new_nick = clean_nick or existing.nickname
            new_last = max(existing.last_sent_time, now_ts)
            if (
                new_card == existing.card
                and new_nick == existing.nickname
                and new_last == existing.last_sent_time
            ):
                return False
            updated = replace(existing, card=new_card, nickname=new_nick, last_sent_time=new_last)
            snap.by_id[uid] = updated
            snap.members = tuple(updated if m.user_id == uid else m for m in snap.members)
            return True
        if snap.completeness != "full":
            added = RosterMember(
                user_id=uid,
                card=clean_card,
                nickname=clean_nick,
                last_sent_time=now_ts,
            )
            snap.by_id[uid] = added
            snap.members = (*snap.members, added)
            return True
        return False

    async def get_snapshot(
        self,
        event: Any,
        *,
        platform: str = "",
        bot_id: str = "",
        group_id: str = "",
        group_name: str = "",
        fresh: bool = False,
    ) -> GroupRosterSnapshot:
        """Fetch or reuse a cached group roster snapshot across Tier-1/2/3 platforms."""
        gid = clean_text(group_id, 120)
        raw_plat = clean_text(platform, 40).casefold()
        fam = normalize_platform_family(raw_plat) or raw_plat or "unknown"
        bid = clean_text(bot_id, 120)
        key = (fam, bid, gid)
        now_mono = time.monotonic()

        cached = self._cache.get(key)
        if cached is not None:
            age = max(0.0, now_mono - cached.fetched_at_mono)
            if not fresh and age < self.ttl_seconds:
                self._cache.move_to_end(key)
                return replace(cached, source="cache", stale=False, cache_age_sec=int(age))
            if fresh and age < self.fresh_cooldown_seconds:
                self._cache.move_to_end(key)
                return replace(cached, source="cache", stale=False, cache_age_sec=int(age))

        lock = self._lock_for(key)
        async with lock:
            now_mono = time.monotonic()
            cached = self._cache.get(key)
            if cached is not None:
                age = max(0.0, now_mono - cached.fetched_at_mono)
                if not fresh and age < self.ttl_seconds:
                    self._cache.move_to_end(key)
                    return replace(cached, source="cache", stale=False, cache_age_sec=int(age))
                if fresh and age < self.fresh_cooldown_seconds:
                    self._cache.move_to_end(key)
                    return replace(cached, source="cache", stale=False, cache_age_sec=int(age))

            try:
                live = await self._fetch_live_snapshot(
                    event,
                    raw_platform=raw_plat,
                    platform_family=fam,
                    bot_id=bid,
                    group_id=gid,
                    fallback_group_name=group_name,
                )
            except Exception:
                live = None

            if live is not None:
                self._cache[key] = live
                self._cache.move_to_end(key)
                while len(self._cache) > self.max_groups:
                    self._cache.popitem(last=False)
                return live

            # Stale-While-Error up to 15 minutes
            if cached is not None:
                stale_age = max(0.0, time.monotonic() - cached.fetched_at_mono)
                if stale_age <= self.stale_max_age_seconds:
                    self._cache.move_to_end(key)
                    return replace(
                        cached,
                        source="stale_cache",
                        stale=True,
                        cache_age_sec=int(stale_age),
                    )

            # Tier-3 graceful observed-only fallback (never throws unsupported platform)
            return _build_snapshot_from_members(
                platform_family=fam,
                group_id=gid,
                group_name=group_name,
                member_count=None,
                max_member_count=None,
                members=[],
                completeness="observed_only",
                source="observed_fallback",
                platform_roster_supported=False,
            )

    async def probe_member(
        self,
        event: Any,
        *,
        platform: str = "",
        bot_id: str = "",
        group_id: str = "",
        user_id: str = "",
        fresh: bool = False,
    ) -> tuple[RosterMember | None, bool | None]:
        """O(1) single-member live probe for OneBot and Telegram without pulling full roster.

        Returns ``(member, in_group)`` where ``in_group`` is ``True``/``False`` when
        authoritatively confirmed by the platform, or ``None`` if probe is unavailable.
        """
        gid = clean_text(group_id, 120)
        uid = clean_text(user_id, 120)
        if not gid or not uid or event is None:
            return None, None

        # Tier-1 OneBot O(1) get_group_member_info
        ob_call = _detect_onebot_caller(event)
        if ob_call is not None:
            try:
                res = await _call_onebot(
                    ob_call,
                    "get_group_member_info",
                    self_id=bot_id,
                    timeout=self.api_timeout_seconds,
                    group_id=_maybe_int_id(gid),
                    user_id=_maybe_int_id(uid),
                    no_cache=bool(fresh),
                )
            except Exception as exc:
                msg = str(exc).lower()
                if any(tok in msg for tok in ("not found", "不存在", "not in group", "不在群")):
                    return None, False
                return None, None
            if isinstance(res, Mapping) and (res.get("user_id") or res.get("uid")):
                member = self._parse_onebot_member(res)
                if member is not None:
                    self._patch_single_member_in_cache(platform, bot_id, gid, member)
                    return member, True
            return None, False

        # Tier-1 Telegram O(1) get_chat_member
        tg_client = _detect_telegram_client(event)
        if tg_client is not None and callable(getattr(tg_client, "get_chat_member", None)):
            try:
                chat_member = await _await_with_timeout(
                    tg_client.get_chat_member(_maybe_int_id(gid), _maybe_int_id(uid)),
                    timeout=self.api_timeout_seconds,
                )
            except Exception:
                return None, None
            if chat_member is None:
                return None, None
            status = clean_text(getattr(chat_member, "status", ""), 32).casefold()
            if status in {"left", "kicked"}:
                return None, False
            member = self._parse_telegram_chat_member(chat_member)
            if member is not None:
                return member, True
            return None, True

        return None, None

    def _patch_single_member_in_cache(
        self, platform: str, bot_id: str, group_id: str, member: RosterMember
    ) -> None:
        key = self._cache_key(platform, bot_id, group_id)
        snap = self._cache.get(key)
        if snap is None:
            return
        existed = member.user_id in snap.by_id
        snap.by_id[member.user_id] = member
        if existed:
            snap.members = tuple(member if m.user_id == member.user_id else m for m in snap.members)
        else:
            snap.members = (*snap.members, member)

    @staticmethod
    def _parse_onebot_member(raw: Mapping[str, Any]) -> RosterMember | None:
        uid = clean_text(raw.get("user_id") or raw.get("uid"), 120)
        if not uid:
            return None
        return RosterMember(
            user_id=uid,
            card=sanitize_roster_text(raw.get("card") or "", 48),
            nickname=sanitize_roster_text(raw.get("nickname") or "", 48),
            role=_normalize_role(raw.get("role")),
            title=sanitize_roster_text(raw.get("title") or "", 32),
            level=sanitize_roster_text(raw.get("level") or "", 16),
            join_time=_safe_int(raw.get("join_time")),
            last_sent_time=_safe_int(raw.get("last_sent_time")),
            shut_up_until=_safe_int(raw.get("shut_up_timestamp") or raw.get("shut_up_until")),
            is_robot=bool(raw.get("is_robot", False)),
        )

    @staticmethod
    def _parse_telegram_chat_member(raw: Any) -> RosterMember | None:
        user = getattr(raw, "user", None)
        if user is None and isinstance(raw, Mapping):
            user = raw.get("user")
        if user is None:
            return None
        uid = clean_text(
            user.get("id") if isinstance(user, Mapping) else getattr(user, "id", ""),
            120,
        )
        if not uid:
            return None
        if isinstance(user, Mapping):
            first = sanitize_roster_text(user.get("first_name") or "", 24)
            last = sanitize_roster_text(user.get("last_name") or "", 24)
            uname = sanitize_roster_text(user.get("username") or "", 32)
            is_bot = bool(user.get("is_bot", False))
        else:
            first = sanitize_roster_text(getattr(user, "first_name", "") or "", 24)
            last = sanitize_roster_text(getattr(user, "last_name", "") or "", 24)
            uname = sanitize_roster_text(getattr(user, "username", "") or "", 32)
            is_bot = bool(getattr(user, "is_bot", False))
        full_name = sanitize_roster_text(f"{first} {last}".strip(), 48)
        status = (
            raw.get("status") if isinstance(raw, Mapping) else getattr(raw, "status", "")
        )
        custom_title = (
            raw.get("custom_title") if isinstance(raw, Mapping) else getattr(raw, "custom_title", "")
        )
        until_date = (
            raw.get("until_date") if isinstance(raw, Mapping) else getattr(raw, "until_date", 0)
        )
        status_cf = clean_text(status, 32).casefold()
        shut_up = _safe_int(until_date) if status_cf == "restricted" else 0
        return RosterMember(
            user_id=uid,
            card=full_name or uname,
            nickname=uname or full_name,
            role=_normalize_role(status),
            title=sanitize_roster_text(custom_title or "", 32),
            shut_up_until=shut_up,
            is_robot=is_bot,
        )

    async def _fetch_live_snapshot(
        self,
        event: Any,
        *,
        raw_platform: str,
        platform_family: str,
        bot_id: str,
        group_id: str,
        fallback_group_name: str,
    ) -> GroupRosterSnapshot | None:
        if event is None or not group_id:
            return None

        # Tier-1A: OneBot rich fast path (preserves card/nick/role/title/level/join/last_sent/muted/bot)
        ob_call = _detect_onebot_caller(event)
        if ob_call is not None:
            return await self._fetch_onebot_snapshot(
                ob_call,
                platform_family=platform_family,
                bot_id=bot_id,
                group_id=group_id,
                fallback_group_name=fallback_group_name,
            )

        # Tier-1B: Telegram rich fast path (admins with names/titles + member_count)
        tg_client = _detect_telegram_client(event)
        if tg_client is not None:
            return await self._fetch_telegram_snapshot(
                event,
                tg_client,
                platform_family=platform_family,
                group_id=group_id,
                fallback_group_name=fallback_group_name,
            )

        # Tier-1C: Discord guild cache rich fast path
        dc_guild = _detect_discord_guild(event)
        if dc_guild is not None:
            return await self._fetch_discord_snapshot(
                event,
                dc_guild,
                platform_family=platform_family,
                group_id=group_id,
                fallback_group_name=fallback_group_name,
            )

        # Tier-2: AstrBot standard `await event.get_group()` (Lark/Slack/KOOK/Satori/LINE/Mattermost/Misskey/QQOfficial)
        get_group = getattr(event, "get_group", None)
        if callable(get_group) and raw_platform not in _TIER3_OBSERVED_ONLY_PLATFORMS:
            return await self._fetch_astrbot_get_group_snapshot(
                event,
                get_group,
                raw_platform=raw_platform,
                platform_family=platform_family,
                group_id=group_id,
                fallback_group_name=fallback_group_name,
            )

        # Tier-3: Graceful observed-only degradation (Weixin / WeCom / DingTalk / WebChat / unknown)
        return _build_snapshot_from_members(
            platform_family=platform_family,
            group_id=group_id,
            group_name=fallback_group_name,
            member_count=None,
            max_member_count=None,
            members=[],
            completeness="observed_only",
            source="observed_fallback",
            platform_roster_supported=False,
        )

    async def _fetch_onebot_snapshot(
        self,
        ob_call: Any,
        *,
        platform_family: str,
        bot_id: str,
        group_id: str,
        fallback_group_name: str,
    ) -> GroupRosterSnapshot:
        gid_arg = _maybe_int_id(group_id)
        info_task = _call_onebot(
            ob_call,
            "get_group_info",
            self_id=bot_id,
            timeout=self.api_timeout_seconds,
            group_id=gid_arg,
        )
        list_task = _call_onebot(
            ob_call,
            "get_group_member_list",
            self_id=bot_id,
            timeout=self.api_timeout_seconds,
            group_id=gid_arg,
        )
        info_res, list_res = await asyncio.gather(info_task, list_task, return_exceptions=True)
        if isinstance(list_res, Exception):
            raise list_res
        group_name = fallback_group_name
        member_count: int | None = None
        max_member_count: int | None = None
        if isinstance(info_res, Mapping):
            group_name = sanitize_roster_text(info_res.get("group_name") or fallback_group_name, 48)
            member_count = _safe_optional_int(info_res.get("member_count"))
            max_member_count = _safe_optional_int(info_res.get("max_member_count"))
        raw_items = list_res if isinstance(list_res, Sequence) and not isinstance(list_res, (str, bytes)) else []
        members: list[RosterMember] = []
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            parsed = self._parse_onebot_member(entry)
            if parsed is not None:
                members.append(parsed)
        if member_count is None:
            member_count = len(members)
        return _build_snapshot_from_members(
            platform_family=platform_family,
            group_id=group_id,
            group_name=group_name,
            member_count=member_count,
            max_member_count=max_member_count,
            members=members,
            completeness="full",
            source="live",
            platform_roster_supported=True,
        )

    async def _fetch_telegram_snapshot(
        self,
        event: Any,
        tg_client: Any,
        *,
        platform_family: str,
        group_id: str,
        fallback_group_name: str,
    ) -> GroupRosterSnapshot:
        chat_id = _maybe_int_id(group_id)
        group_name = fallback_group_name
        member_count: int | None = None
        members: list[RosterMember] = []
        owner_id = ""
        admin_ids: list[str] = []

        get_group = getattr(event, "get_group", None)
        if callable(get_group):
            try:
                grp = await _await_with_timeout(get_group(), timeout=self.api_timeout_seconds)
                if grp is not None:
                    group_name = sanitize_roster_text(getattr(grp, "group_name", "") or group_name, 48)
                    member_count = _safe_optional_int(getattr(grp, "member_count", None))
                    owner_id = clean_text(getattr(grp, "group_owner", ""), 120)
            except Exception:
                pass

        if member_count is None and callable(getattr(tg_client, "get_chat_member_count", None)):
            try:
                cnt = await _await_with_timeout(
                    tg_client.get_chat_member_count(chat_id),
                    timeout=self.api_timeout_seconds,
                )
                member_count = _safe_optional_int(cnt)
            except Exception:
                pass

        if callable(getattr(tg_client, "get_chat_administrators", None)):
            admins = await _await_with_timeout(
                tg_client.get_chat_administrators(chat_id),
                timeout=self.api_timeout_seconds,
            )
            if isinstance(admins, Sequence):
                for entry in admins:
                    parsed = self._parse_telegram_chat_member(entry)
                    if parsed is None:
                        continue
                    members.append(parsed)
                    if parsed.role == "owner":
                        owner_id = parsed.user_id
                    elif parsed.role == "admin":
                        admin_ids.append(parsed.user_id)

        return _build_snapshot_from_members(
            platform_family=platform_family,
            group_id=group_id,
            group_name=group_name,
            member_count=member_count,
            max_member_count=None,
            members=members,
            owner_id=owner_id,
            admin_ids=admin_ids,
            completeness="admins_and_observed_only",
            source="live",
            platform_roster_supported=True,
        )

    async def _fetch_discord_snapshot(
        self,
        event: Any,
        guild: Any,
        *,
        platform_family: str,
        group_id: str,
        fallback_group_name: str,
    ) -> GroupRosterSnapshot:
        group_name = sanitize_roster_text(getattr(guild, "name", "") or fallback_group_name, 48)
        member_count = _safe_optional_int(getattr(guild, "member_count", None))
        owner_id = clean_text(getattr(guild, "owner_id", ""), 120)
        raw_members = getattr(guild, "members", None)
        members: list[RosterMember] = []
        if isinstance(raw_members, Iterable) and not isinstance(raw_members, (str, bytes, Mapping)):
            for m in raw_members:
                uid = clean_text(getattr(m, "id", ""), 120)
                if not uid:
                    continue
                nick = sanitize_roster_text(getattr(m, "nick", "") or "", 48)
                gname = sanitize_roster_text(
                    getattr(m, "global_name", "") or getattr(m, "name", "") or "",
                    48,
                )
                perms = getattr(m, "guild_permissions", None)
                is_admin = bool(getattr(perms, "administrator", False))
                role = "owner" if (owner_id and uid == owner_id) else ("admin" if is_admin else "member")
                top_role = getattr(m, "top_role", None)
                top_role_name = sanitize_roster_text(getattr(top_role, "name", "") or "", 32)
                if top_role_name == "@everyone":
                    top_role_name = ""
                members.append(
                    RosterMember(
                        user_id=uid,
                        card=nick,
                        nickname=gname,
                        role=role,
                        title=top_role_name,
                        join_time=_safe_int(getattr(m, "joined_at", 0)),
                        shut_up_until=_safe_int(getattr(m, "timed_out_until", 0)),
                        is_robot=bool(getattr(m, "bot", False)),
                    )
                )
        if not members:
            # Fallback to event.get_group() if guild.members cache is empty
            get_group = getattr(event, "get_group", None)
            if callable(get_group):
                return await self._fetch_astrbot_get_group_snapshot(
                    event,
                    get_group,
                    raw_platform="discord",
                    platform_family=platform_family,
                    group_id=group_id,
                    fallback_group_name=group_name,
                )
        is_chunked = getattr(guild, "chunked", None)
        completeness = "full" if (members and is_chunked is not False) else "metadata_and_observed_only"
        return _build_snapshot_from_members(
            platform_family=platform_family,
            group_id=group_id,
            group_name=group_name,
            member_count=member_count if member_count is not None else (len(members) or None),
            max_member_count=_safe_optional_int(getattr(guild, "max_members", None)),
            members=members,
            owner_id=owner_id,
            completeness=completeness,
            source="live",
            platform_roster_supported=True,
        )

    async def _fetch_astrbot_get_group_snapshot(
        self,
        event: Any,
        get_group: Any,
        *,
        raw_platform: str,
        platform_family: str,
        group_id: str,
        fallback_group_name: str,
    ) -> GroupRosterSnapshot:
        grp = await _await_with_timeout(get_group(), timeout=self.api_timeout_seconds)
        if grp is None:
            return _build_snapshot_from_members(
                platform_family=platform_family,
                group_id=group_id,
                group_name=fallback_group_name,
                member_count=None,
                max_member_count=None,
                members=[],
                completeness="observed_only",
                source="observed_fallback",
                platform_roster_supported=False,
            )
        group_name = sanitize_roster_text(getattr(grp, "group_name", "") or fallback_group_name, 48)
        owner_id = clean_text(getattr(grp, "group_owner", ""), 120)
        raw_admins = getattr(grp, "group_admins", None) or ()
        admin_ids = [
            clean_text(a, 120)
            for a in (raw_admins if isinstance(raw_admins, Sequence) and not isinstance(raw_admins, (str, bytes)) else ())
            if clean_text(a, 120)
        ]
        admin_set = set(admin_ids)
        raw_members = getattr(grp, "members", None) or ()
        members: list[RosterMember] = []
        if isinstance(raw_members, Sequence) and not isinstance(raw_members, (str, bytes)):
            for m in raw_members:
                uid = clean_text(
                    m.get("user_id") if isinstance(m, Mapping) else getattr(m, "user_id", ""),
                    120,
                )
                if not uid:
                    continue
                nick = sanitize_roster_text(
                    (m.get("nickname") if isinstance(m, Mapping) else getattr(m, "nickname", "")) or "",
                    48,
                )
                card = sanitize_roster_text(
                    (m.get("card") if isinstance(m, Mapping) else getattr(m, "card", "")) or "",
                    48,
                )
                role = "owner" if (owner_id and uid == owner_id) else ("admin" if uid in admin_set else "member")
                members.append(RosterMember(user_id=uid, card=card, nickname=nick, role=role))
        member_count = _safe_optional_int(getattr(grp, "member_count", None))
        if members:
            completeness = "full"
            supported = True
            source = "live"
        elif member_count is not None or owner_id or admin_ids:
            completeness = "metadata_and_observed_only"
            supported = True
            source = "live"
        else:
            completeness = "observed_only"
            supported = False
            source = "observed_fallback"
        return _build_snapshot_from_members(
            platform_family=platform_family,
            group_id=group_id,
            group_name=group_name,
            member_count=member_count,
            max_member_count=None,
            members=members,
            owner_id=owner_id,
            admin_ids=admin_ids,
            completeness=completeness,
            source=source,
            platform_roster_supported=supported,
        )


# ---------------------------------------------------------------------------
# Zero-wordlist 5-tier multi-signal fuzzy search
# ---------------------------------------------------------------------------


def normalize_search_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not text:
        return ""
    return " ".join(text.split()).casefold()


def strip_decorative_chars(value: Any) -> str:
    """Keep letters and digits (including CJK) only, stripping emoji/symbols/punctuation/space."""
    norm = normalize_search_text(value)
    if not norm:
        return ""
    kept: list[str] = []
    for ch in norm:
        cat = unicodedata.category(ch)
        if cat and cat[0] in ("L", "N"):
            kept.append(ch)
    return "".join(kept)


def _is_subsequence(needle: str, haystack: str) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    it = iter(haystack)
    return all(ch in it for ch in needle)


def _bigram_jaccard(a: str, b: str) -> float:
    if len(a) < 2 or len(b) < 2:
        return 0.0
    sa = {a[i : i + 2] for i in range(len(a) - 1)}
    sb = {b[i : i + 2] for i in range(len(b) - 1)}
    union = sa | sb
    if not union:
        return 0.0
    return len(sa & sb) / len(union)


def score_candidate_match(
    query: str,
    *,
    user_id: str,
    primary_names: Sequence[str],
    alias_names: Sequence[str] = (),
) -> int:
    """Zero-wordlist 5-tier multi-signal fuzzy matcher returning 0..100."""
    raw_q = clean_text(query, 120)
    if not raw_q:
        return 0
    # Tier 1: exact ID
    if user_id and raw_q == user_id:
        return 100
    q_norm = normalize_search_text(raw_q)
    q_strip = strip_decorative_chars(raw_q)
    if not q_norm and not q_strip:
        return 0

    best = 0
    if user_id and q_norm and q_norm in user_id.casefold():
        best = max(best, 74 if user_id.casefold().startswith(q_norm) else 62)

    def _score_pool(names: Sequence[str], *, is_primary: bool) -> int:
        pool_best = 0
        for raw_name in names:
            if not raw_name:
                continue
            n_norm = normalize_search_text(raw_name)
            n_strip = strip_decorative_chars(raw_name)
            if not n_norm and not n_strip:
                continue
            # Tier 2: exact normalized match
            if q_norm and n_norm == q_norm:
                pool_best = max(pool_best, 92 if is_primary else 88)
                continue
            # Tier 3: prefix or stripped-emoji exact / prefix
            if q_norm and n_norm.startswith(q_norm):
                pool_best = max(pool_best, 82 if is_primary else 78)
                continue
            if q_strip and n_strip == q_strip:
                pool_best = max(pool_best, 80 if is_primary else 77)
                continue
            if q_strip and len(q_strip) >= 2 and n_strip.startswith(q_strip):
                pool_best = max(pool_best, 76 if is_primary else 74)
                continue
            # Tier 4: substring match (normalized or stripped)
            if q_norm and q_norm in n_norm:
                pool_best = max(pool_best, 72 if is_primary else 66)
                continue
            if q_strip and len(q_strip) >= 2 and q_strip in n_strip:
                pool_best = max(pool_best, 64 if is_primary else 60)
                continue
            # Tier 5: ordered subsequence or 2-gram Jaccard >= 0.35
            if q_strip and len(q_strip) >= 2 and n_strip:
                if _is_subsequence(q_strip, n_strip) and len(q_strip) * 3 >= len(n_strip):
                    pool_best = max(pool_best, 50 if is_primary else 46)
                jac = _bigram_jaccard(q_strip, n_strip)
                if jac >= 0.35:
                    pool_best = max(pool_best, min(58, 40 + int(round(18.0 * jac))))
        return pool_best

    best = max(best, _score_pool(primary_names, is_primary=True))
    best = max(best, _score_pool(alias_names, is_primary=False))
    return best


def role_rank(role: str) -> int:
    return _ROLE_RANK.get(_normalize_role(role), 2)


# ---------------------------------------------------------------------------
# Fusion & Anti-Token-Bomb Shield (<= 25 items, <= 2,500 UTF-8 bytes)
# ---------------------------------------------------------------------------


def _compact_json_bytes(payload: Mapping[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def enforce_people_payload_budget(
    payload: dict[str, Any],
    *,
    max_bytes: int = MAX_PEOPLE_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Enforce hard UTF-8 byte ceiling (<= 2,500 bytes) by trimming list fields cleanly."""
    budget = max(512, int(max_bytes or MAX_PEOPLE_PAYLOAD_BYTES))
    if _compact_json_bytes(payload) <= budget:
        return payload

    # Trim primary list containers cleanly until payload strictly fits <= budget.
    list_keys = ("members", "items", "admins", "group_memories", "recent_renames")
    for key in list_keys:
        container = payload.get(key)
        if not isinstance(container, list) or not container:
            continue
        while container and _compact_json_bytes(payload) > budget:
            container.pop()
            payload["truncated"] = True
            if key in ("members", "items"):
                payload["has_more"] = True
        if _compact_json_bytes(payload) <= budget:
            return payload

    # Secondary cleanup if a single member record still exceeds budget due to long aliases/memories.
    for key in ("known_aliases", "aliases"):
        container = payload.get(key)
        if isinstance(container, list):
            while container and _compact_json_bytes(payload) > budget:
                container.pop()
                payload["truncated"] = True
            if _compact_json_bytes(payload) <= budget:
                return payload
    return payload


def compact_member_summary(
    *,
    user_id: str,
    roster: RosterMember | None,
    layer_b: Mapping[str, Any] | None,
    clue: Mapping[str, Any] | None,
    now_ts: int,
    include_known_flag: bool = False,
) -> dict[str, Any]:
    """Build a minimal, injection-safe member dict omitting empty/default fields."""
    card = sanitize_roster_text(
        (roster.card if roster else "")
        or (layer_b.get("group_card") if layer_b else "")
        or (clue.get("group_card") if clue else ""),
        48,
    )
    nick = sanitize_roster_text(
        (roster.nickname if roster else "")
        or (layer_b.get("platform_nickname") if layer_b else "")
        or (clue.get("platform_nickname") if clue else ""),
        48,
    )
    display = card or sanitize_roster_text(layer_b.get("display_name") if layer_b else "", 48) or nick or user_id
    out: dict[str, Any] = {"uid": user_id, "name": display}
    if nick and nick != display:
        out["nick"] = nick

    aliases: list[str] = []
    if clue:
        for cand in (clue.get("admin_nickname"), *(clue.get("known_names") or ())):
            cleaned = sanitize_roster_text(cand, 32)
            if cleaned and cleaned not in (display, nick) and cleaned not in aliases:
                aliases.append(cleaned)
    if layer_b:
        for cand in (layer_b.get("aliases") or ()):
            cleaned = sanitize_roster_text(cand, 32)
            if cleaned and cleaned not in (display, nick) and cleaned not in aliases:
                aliases.append(cleaned)
    if aliases:
        out["aliases"] = aliases[:3]

    if roster is not None:
        if roster.role != "member":
            out["role"] = roster.role
        if roster.title:
            out["title"] = roster.title
        if roster.shut_up_until > now_ts:
            out["muted"] = True
        if roster.is_robot:
            out["bot"] = True
        out["in_group"] = True
    else:
        out["in_group"] = False

    if layer_b:
        out["band"] = clean_text(layer_b.get("familiarity_label") or layer_b.get("familiarity_band"), 24)
        recent_status = clean_text(layer_b.get("recent_status"), 24)
        if recent_status:
            out["recent_status"] = recent_status
        if include_known_flag:
            out["known_in_this_group"] = True
    elif include_known_flag:
        out["known_in_this_group"] = False
    return out


def format_member_detail(
    *,
    user_id: str,
    roster: RosterMember | None,
    in_group: bool | None,
    layer_b: Mapping[str, Any] | None,
    clue: Mapping[str, Any] | None,
    group_memories: Sequence[Mapping[str, Any]],
    now_ts: int,
) -> dict[str, Any]:
    """Build a single-member panoramic view strictly scoped to group-public data."""
    card = sanitize_roster_text(
        (roster.card if roster else "")
        or (layer_b.get("group_card") if layer_b else "")
        or (clue.get("group_card") if clue else ""),
        48,
    )
    nick = sanitize_roster_text(
        (roster.nickname if roster else "")
        or (layer_b.get("platform_nickname") if layer_b else "")
        or (clue.get("platform_nickname") if clue else ""),
        48,
    )
    display = card or sanitize_roster_text(layer_b.get("display_name") if layer_b else "", 48) or nick or user_id
    known_in_group = bool(layer_b)
    detail: dict[str, Any] = {
        "uid": user_id,
        "name": display,
        "in_group": (True if roster is not None else False) if in_group is None else bool(in_group),
        "known_in_this_group": known_in_group,
    }
    if card:
        detail["card"] = card
    if nick:
        detail["nick"] = nick
    if roster is not None:
        detail["role"] = roster.role
        if roster.title:
            detail["title"] = roster.title
        if roster.level:
            detail["level"] = roster.level
        join_date = _format_unix_date(roster.join_time)
        if join_date:
            detail["join_date"] = join_date
        last_date = _format_unix_date(roster.last_sent_time)
        if last_date:
            detail["last_active_date"] = last_date
        if roster.shut_up_until > now_ts:
            detail["muted"] = True
            detail["muted_remaining_sec"] = max(1, roster.shut_up_until - now_ts)
        else:
            detail["muted"] = False
        if roster.is_robot:
            detail["bot"] = True

    aliases: list[str] = []
    if clue:
        for cand in (clue.get("admin_nickname"), *(clue.get("known_names") or ())):
            cleaned = sanitize_roster_text(cand, 32)
            if cleaned and cleaned != display and cleaned not in aliases:
                aliases.append(cleaned)
    if layer_b:
        for cand in (layer_b.get("aliases") or ()):
            cleaned = sanitize_roster_text(cand, 32)
            if cleaned and cleaned != display and cleaned not in aliases:
                aliases.append(cleaned)
    if aliases:
        detail["known_aliases"] = aliases[:6]

    if clue and isinstance(clue.get("recent_renames"), Sequence):
        renames: list[dict[str, str]] = []
        for r in clue["recent_renames"][:3]:
            if not isinstance(r, Mapping):
                continue
            old_n = sanitize_roster_text(r.get("old") or "", 32)
            new_n = sanitize_roster_text(r.get("new") or "", 32)
            if old_n or new_n:
                entry = {"old": old_n, "new": new_n}
                at_val = clean_text(r.get("at"), 24)[:10]
                if at_val:
                    entry["at"] = at_val
                renames.append(entry)
        if renames:
            detail["recent_renames"] = renames

    if layer_b:
        detail["familiarity_band"] = clean_text(
            layer_b.get("familiarity_label") or layer_b.get("familiarity_band"),
            24,
        )
        recent_status = clean_text(layer_b.get("recent_status"), 24)
        if recent_status:
            detail["recent_status"] = recent_status
    if group_memories:
        detail["group_memories"] = [
            {
                "date": clean_text(m.get("date"), 16),
                "content": sanitize_roster_text(m.get("content"), 120),
            }
            for m in group_memories[:3]
            if sanitize_roster_text(m.get("content"), 120)
        ]
    return detail

"""Cross-chat short-term context bridge helpers.

Provides:
1. Semantic coverage negotiation for ``companion_v2_dedup`` (never suppress
   ``<recent_cross_window_context>`` unless ``private_companion`` explicitly
   provides ``full_turns``).
2. Bounded O(1) per-scope recency cache so single-window chats incur zero
   extra SQLite queries even when ``skip_long_memory=True``.
3. Trusted-group private->group short-term bridging tied strictly to Memory
   Topology ``private -> group ALLOW`` rules, with explicitly user-configurable
   ``trusted_group_recent_private_mode``, ``trusted_group_recent_private_owner_only``,
   and ``trusted_group_recent_private_redact`` controls (safe defaults, zero
   over-defensiveness, zero keyword wordlists).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
import re
import threading
import time
from typing import Any

from .local_time import local_tz
from .models import clean_text

DEFAULT_CROSS_WINDOW_RECENT_MINUTES = 120
DEFAULT_CROSS_WINDOW_RECENT_EVENT_LIMIT = 6
DEFAULT_CROSS_WINDOW_GROUP_TO_GROUP_ENABLED = True

VALID_CROSS_WINDOW_COVERAGES: frozenset[str] = frozenset(
    {"none", "signal_only", "user_only_topics", "full_turns"}
)
TRUSTED_GROUP_PRIVATE_MODES: frozenset[str] = frozenset(
    {"off", "summary_only", "recent_turns"}
)
HIGH_SENSITIVITY_LEVELS: frozenset[str] = frozenset({"private", "restricted", "high"})

# Purely structural PII patterns (zero natural-language wordlists).
_CN_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def redact_private_bridge_pii(text: str) -> str:
    """Scrub structural PII (phone, ID number, email) before bridging private context into a group."""
    if not isinstance(text, str) or not text:
        return ""
    out = _CN_ID_CARD_RE.sub("[REDACTED_ID]", text)
    out = _CN_MOBILE_RE.sub("[REDACTED_PHONE]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    return out


def normalize_cross_window_coverage(value: Any) -> str:
    text = clean_text(value, 32).lower()
    return text if text in VALID_CROSS_WINDOW_COVERAGES else ""


def resolve_cross_window_coverage(
    companion_state: Mapping[str, Any] | None,
    scope: str = "",
) -> str:
    """Resolve effective ``private_companion`` cross-window coverage level.

    When an older ``private_companion`` build injects ``cross_window`` without
    setting ``_companion_v2_cross_window_coverage``, conservatively treat group
    injections as ``signal_only`` and private injections as ``user_only_topics``
    so ``memory_companion`` never drops full paired turns on a missing-reply snippet.
    """
    if not isinstance(companion_state, Mapping):
        return "none"
    explicit = normalize_cross_window_coverage(companion_state.get("cross_window_coverage"))
    if explicit:
        return explicit
    if not companion_state.get("has_cross_window"):
        return "none"
    norm_scope = clean_text(scope, 24).lower()
    if norm_scope == "group":
        return "signal_only"
    if norm_scope == "private":
        return "user_only_topics"
    return "signal_only"


def should_suppress_recent_cross_window(
    companion_state: Mapping[str, Any] | None,
    companion_memory_present: bool,
    scope: str = "",
) -> bool:
    """Suppress ``<recent_cross_window_context>`` ONLY when ``private_companion`` supplies ``full_turns``."""
    if not companion_memory_present:
        return False
    return resolve_cross_window_coverage(companion_state, scope) == "full_turns"


def merge_recent_and_completion_context(
    recent_context: str,
    completion_context: str,
    *,
    max_chars: int = 1200,
) -> str:
    """Append compact 12h cross-window completion facts without duplicating 30m recent turns."""
    base = clean_text(recent_context, max_chars)
    comp = clean_text(completion_context, 480)
    if not comp:
        return base
    if not base:
        return comp
    # Skip if all completion snippets already appear in base.
    comp_parts = [p.strip() for p in comp.split("|") if p.strip()]
    novel = [p for p in comp_parts[1:] if p and p not in base]
    if not novel:
        return base
    return clean_text(f"{base} | {' | '.join(novel)}", max_chars)


def normalize_trusted_group_private_mode(value: Any) -> str:
    text = clean_text(value, 32).lower()
    return text if text in TRUSTED_GROUP_PRIVATE_MODES else "off"


def resolve_trusted_group_private_config(config: Any) -> dict[str, Any]:
    """Read the three explicit trusted-group private->group short-term settings."""
    if config is None:
        return {"mode": "off", "owner_only": True, "redact": True}
    str_fn = getattr(config, "str", None)
    bool_fn = getattr(config, "bool", None)
    raw_mode = (
        str_fn("conversation_memory.trusted_group_recent_private_mode", "off")
        if callable(str_fn)
        else "off"
    )
    owner_only = (
        bool(bool_fn("conversation_memory.trusted_group_recent_private_owner_only", True))
        if callable(bool_fn)
        else True
    )
    redact = (
        bool(bool_fn("conversation_memory.trusted_group_recent_private_redact", True))
        if callable(bool_fn)
        else True
    )
    return {
        "mode": normalize_trusted_group_private_mode(raw_mode),
        "owner_only": owner_only,
        "redact": redact,
    }


def resolve_trusted_group_allowed_private_owners(
    acl_rules: Sequence[Mapping[str, Any]] | None,
    *,
    current_user_id: str,
    owner_only: bool,
    denied_owners: set[tuple[str, str]] | frozenset[tuple[str, str]] = frozenset(),
) -> list[str]:
    """Determine which private owners are authorized to bridge into the current trusted group.

    Requires an explicit enabled ``private:<owner_id> -> group:<gid> ALLOW`` rule
    in Memory Topology (not overridden by ``DENY``).
    - When ``owner_only=True`` (safe default): triggers ONLY when ``current_user_id``
      is that authorized private owner.
    - When ``owner_only=False`` (explicit user opt-out): honors the user's choice
      and allows bridging the authorized private owner(s) even when another trusted
      group member speaks.
    """
    uid = clean_text(current_user_id, 120)
    allowed: set[str] = set()
    denied_priv = {oid for scope, oid in denied_owners if scope == "private" and oid}
    for rule in acl_rules or ():
        if not isinstance(rule, Mapping):
            continue
        effect = clean_text(rule.get("effect"), 20).lower()
        o_scope = clean_text(rule.get("owner_scope"), 40).lower()
        o_id = clean_text(rule.get("owner_id"), 160)
        if o_scope != "private" or not o_id:
            continue
        if effect == "deny":
            denied_priv.add(o_id)
        elif effect == "allow":
            allowed.add(o_id)
    effective = allowed - denied_priv
    if not effective:
        return []
    if owner_only:
        return [uid] if uid and uid in effective else []
    if uid and uid in effective:
        return [uid]
    return sorted(effective)


def summarize_private_turn_topic(text: str, *, max_chars: int = 72) -> str:
    """Produce a compact, non-verbatim high-level cue for ``summary_only`` mode (zero wordlists)."""
    cleaned = " ".join(clean_text(text, 240).split())
    if not cleaned:
        return ""
    for sep in ("。", "！", "？", "\n", "!", "?"):
        idx = cleaned.find(sep)
        if 8 <= idx <= max_chars:
            cleaned = cleaned[:idx]
            break
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def format_trusted_group_private_bridge(
    selected: Sequence[Mapping[str, Any]],
    *,
    mode: str,
    ttl_minutes: int,
    owner_only: bool,
    redact: bool,
) -> str:
    """Format trusted-group private->group short-term context for Zone C injection."""
    if not selected or mode not in {"summary_only", "recent_turns"}:
        return ""
    tz = local_tz()
    guard_bits = [
        "信任群显式授权承接",
        "仅限本人触发" if owner_only else "已按配置放开群内触发",
        "已自动脱敏" if redact else "未开启脱敏",
    ]
    if mode == "summary_only":
        cues: list[str] = []
        seen: set[str] = set()
        for item in reversed(selected):
            if item.get("speaker") == "Bot":
                continue
            cue = summarize_private_turn_topic(str(item.get("text") or ""), max_chars=72)
            if not cue or cue in seen:
                continue
            seen.add(cue)
            local_time = item["occurred_at"].astimezone(tz).strftime("%H:%M")
            cues.append(f"{local_time} 讨论过：{cue}")
            if len(cues) >= 2:
                break
        if not cues:
            for item in reversed(selected):
                cue = summarize_private_turn_topic(str(item.get("text") or ""), max_chars=72)
                if cue:
                    local_time = item["occurred_at"].astimezone(tz).strftime("%H:%M")
                    cues.append(f"{local_time} 相关主题：{cue}")
                    break
        if not cues:
            return ""
        header = (
            f"方向：近期私聊高层主题线索到信任群（{'、'.join(guard_bits)}）；有效窗口：近 {ttl_minutes} 分钟；"
            "仅作高层话题衔接，不复述私聊原话与私密称呼。"
        )
        return clean_text(" | ".join([header, *cues]), 240)

    # recent_turns mode
    lines = [
        f"方向：近期私聊轮次到信任群（{'、'.join(guard_bits)}）；有效窗口：近 {ttl_minutes} 分钟；"
        "顺当前话头自然衔接，不主动报备私聊记录。"
    ]
    for item in reversed(selected[:4]):
        local_time = item["occurred_at"].astimezone(tz).strftime("%H:%M")
        lines.append(f"{local_time} {item['speaker']}：{clean_text(item.get('text'), 120)}")
    return clean_text(" | ".join(lines), 500)


class CrossScopeActivityCache:
    """Bounded O(1) per-scope recency tracker avoiding SQLite hits on single-window chats."""

    def __init__(self, *, max_entries: int = 2048, clock: Any = None) -> None:
        self._max_entries = max(32, int(max_entries))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        # key -> {"sessions": {(scope, session_id): ts}, "cold_checked": {(scope, session_id): ts}}
        self._entries: OrderedDict[tuple[str, str, str, str], dict[str, dict[tuple[str, str], float]]] = OrderedDict()

    @staticmethod
    def _key(bot_id: str, platform: str, persona_id: str, user_id: str) -> tuple[str, str, str, str]:
        return (
            clean_text(bot_id, 120),
            clean_text(platform, 80).lower(),
            clean_text(persona_id, 96),
            clean_text(user_id, 120),
        )

    def _get_or_create(self, key: tuple[str, str, str, str]) -> dict[str, dict[tuple[str, str], float]]:
        entry = self._entries.get(key)
        if entry is None:
            entry = {"sessions": {}, "cold_checked": {}}
            self._entries[key] = entry
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        else:
            self._entries.move_to_end(key)
        return entry

    def record(
        self,
        *,
        bot_id: str,
        platform: str,
        persona_id: str,
        user_id: str,
        scope: str,
        session_id: str,
    ) -> None:
        key = self._key(bot_id, platform, persona_id, user_id)
        norm_scope = clean_text(scope, 24).lower()
        sid = clean_text(session_id, 200)
        if not key[0] or not key[3] or norm_scope not in {"private", "group"} or not sid:
            return
        now = float(self._clock())
        with self._lock:
            entry = self._get_or_create(key)
            sessions = entry["sessions"]
            sessions[(norm_scope, sid)] = now
            # Invalidate cold_checked for other windows since a new cross-window event arrived.
            for ck in list(entry["cold_checked"].keys()):
                if ck != (norm_scope, sid):
                    entry["cold_checked"].pop(ck, None)
            if len(sessions) > 16:
                oldest = min(sessions.items(), key=lambda kv: kv[1])[0]
                sessions.pop(oldest, None)

    def mark_empty_check(
        self,
        *,
        bot_id: str,
        platform: str,
        persona_id: str,
        user_id: str,
        current_scope: str,
        current_session_id: str,
        write_seq: int = 0,
    ) -> None:
        key = self._key(bot_id, platform, persona_id, user_id)
        norm_scope = clean_text(current_scope, 24).lower()
        sid = clean_text(current_session_id, 200)
        if not key[0] or not key[3] or not sid:
            return
        now = float(self._clock())
        with self._lock:
            entry = self._get_or_create(key)
            entry["cold_checked"][(norm_scope, sid)] = (now, int(write_seq))

    def has_recent_other_window(
        self,
        *,
        bot_id: str,
        platform: str,
        persona_id: str,
        user_id: str,
        current_scope: str,
        current_session_id: str,
        ttl_seconds: float,
        write_seq: int = 0,
    ) -> bool | None:
        """Return True if another window was active within TTL, False if provably single-window, None if cold."""
        key = self._key(bot_id, platform, persona_id, user_id)
        norm_scope = clean_text(current_scope, 24).lower()
        sid = clean_text(current_session_id, 200)
        if not key[0] or not key[3] or not sid:
            return None
        now = float(self._clock())
        cutoff = now - max(1.0, float(ttl_seconds))
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            sessions = entry["sessions"]
            for (sc, other_sid), ts in list(sessions.items()):
                if ts < cutoff:
                    sessions.pop((sc, other_sid), None)
                    continue
                if other_sid != sid:
                    return True
            checked = entry["cold_checked"].get((norm_scope, sid))
            if isinstance(checked, tuple):
                checked_at, checked_seq = checked
                if checked_at >= cutoff and checked_seq == int(write_seq):
                    return False
            elif checked is not None and checked >= cutoff:
                return False
            return None


def get_cross_scope_activity_cache(service: Any) -> CrossScopeActivityCache:
    cache = getattr(service, "_cross_scope_activity_cache", None)
    if not isinstance(cache, CrossScopeActivityCache):
        cache = CrossScopeActivityCache()
        try:
            setattr(service, "_cross_scope_activity_cache", cache)
        except Exception:
            pass
    return cache

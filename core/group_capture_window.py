from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import threading
import time
from typing import Any, Callable

from .models import clean_text

GROUP_CAPTURE_MODE_ENGAGED_WINDOW = "engaged_window"
GROUP_CAPTURE_MODE_ALL_ACTIVE = "all_active"
GROUP_CAPTURE_MODE_DIRECTED_ONLY = "directed_only"

GROUP_CAPTURE_MODES: tuple[str, ...] = (
    GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
    GROUP_CAPTURE_MODE_ALL_ACTIVE,
    GROUP_CAPTURE_MODE_DIRECTED_ONLY,
)

DEFAULT_PRE_WINDOW_MAX_MESSAGES = 8
DEFAULT_PRE_WINDOW_TTL_SECONDS = 300.0
DEFAULT_TAIL_WINDOW_TTL_SECONDS = 180.0
DEFAULT_TAIL_WINDOW_MAX_MESSAGES = 6
DEFAULT_MAX_TRACKED_SESSIONS = 256

_UNSET = object()


def normalize_group_capture_mode(
    raw: Any,
    *,
    default: str = GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
) -> str:
    """Normalize a raw ``conversation_memory.group_capture_mode`` value."""
    text = clean_text(raw, 40).lower()
    if text in GROUP_CAPTURE_MODES:
        return text
    fallback = clean_text(default, 40).lower()
    return fallback if fallback in GROUP_CAPTURE_MODES else GROUP_CAPTURE_MODE_ENGAGED_WINDOW


def _read_exact_config(config: Any, dotted: str, default: Any = _UNSET) -> Any:
    if config is None:
        return default
    exact = getattr(config, "_get_exact", None)
    if callable(exact):
        return exact(dotted, default)
    if isinstance(config, dict):
        cur: Any = config
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur.get(part)
            if cur is None:
                return default
        return cur
    getter = getattr(config, "get", None)
    if callable(getter):
        return getter(dotted, default)
    return default


def resolve_group_capture_mode(config: Any) -> str:
    """Resolve effective group capture mode with full legacy boolean compatibility.

    Precedence:
    1. Explicit valid ``conversation_memory.group_capture_mode`` always wins.
    2. When unset (or invalid) and legacy ``conversation_memory.group_capture_engagement_only``
       is explicitly configured, map ``True -> directed_only`` and ``False -> all_active``.
    3. Otherwise default to ``engaged_window`` for fresh or unconfigured installs.
    """
    raw_mode = _read_exact_config(config, "conversation_memory.group_capture_mode", _UNSET)
    if raw_mode is not _UNSET:
        normalized = clean_text(raw_mode, 40).lower()
        if normalized in GROUP_CAPTURE_MODES:
            return normalized

    legacy_raw = _read_exact_config(
        config, "conversation_memory.group_capture_engagement_only", _UNSET
    )
    if legacy_raw is not _UNSET and legacy_raw is not None:
        bool_getter = getattr(config, "bool", None)
        if callable(bool_getter):
            engagement_only = bool(
                bool_getter("conversation_memory.group_capture_engagement_only", True)
            )
        elif isinstance(legacy_raw, str):
            engagement_only = legacy_raw.strip().lower() in {"1", "true", "yes", "on"}
        else:
            engagement_only = bool(legacy_raw)
        return (
            GROUP_CAPTURE_MODE_DIRECTED_ONLY
            if engagement_only
            else GROUP_CAPTURE_MODE_ALL_ACTIVE
        )

    return GROUP_CAPTURE_MODE_ENGAGED_WINDOW


@dataclass(frozen=True, slots=True)
class BufferedGroupMessage:
    """Lightweight plain-text snapshot buffered in RAM for silent group periods."""

    session_id: str
    platform: str
    bot_id: str
    group_id: str
    group_name: str
    user_id: str
    user_name: str
    message_id: str
    message_text: str
    observed_at: str
    recorded_monotonic: float
    persona_id: str = ""


@dataclass(slots=True)
class _TailWindowState:
    expires_monotonic: float
    remaining: int


class GroupCaptureWindow:
    """Bounded per-session pre-context ring buffer + post-engagement tail window.

    In ``engaged_window`` mode:
    - Silent group messages stay strictly in RAM (bounded deque per session,
      5-minute TTL, bounded total session LRU) with zero DB writes and zero LLM cost.
    - Upon any engagement signal (@Bot / reply / wake prefix / keyword, or
      ``on_llm_request``), the recent non-expired pre-window context is drained
      in chronological order with deduplication and a 3-minute / 6-message tail
      window opens to capture immediate follow-up replies.
    """

    def __init__(
        self,
        *,
        pre_max_messages: int = DEFAULT_PRE_WINDOW_MAX_MESSAGES,
        pre_ttl_seconds: float = DEFAULT_PRE_WINDOW_TTL_SECONDS,
        tail_ttl_seconds: float = DEFAULT_TAIL_WINDOW_TTL_SECONDS,
        tail_max_messages: int = DEFAULT_TAIL_WINDOW_MAX_MESSAGES,
        max_sessions: int = DEFAULT_MAX_TRACKED_SESSIONS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.pre_max_messages = max(1, int(pre_max_messages))
        self.pre_ttl_seconds = max(1.0, float(pre_ttl_seconds))
        self.tail_ttl_seconds = max(1.0, float(tail_ttl_seconds))
        self.tail_max_messages = max(0, int(tail_max_messages))
        self.max_sessions = max(1, int(max_sessions))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.RLock()
        self._pre_buffers: OrderedDict[tuple[str, str], deque[BufferedGroupMessage]] = OrderedDict()
        self._tail_windows: OrderedDict[tuple[str, str], _TailWindowState] = OrderedDict()

    def _now(self) -> float:
        return float(self._clock())

    def _prune_expired(self, now: float) -> None:
        pre_cutoff = now - self.pre_ttl_seconds
        empty_sessions: list[tuple[str, str]] = []
        for sid, buf in self._pre_buffers.items():
            while buf and buf[0].recorded_monotonic < pre_cutoff:
                buf.popleft()
            if not buf:
                empty_sessions.append(sid)
        for sid in empty_sessions:
            self._pre_buffers.pop(sid, None)

        expired_tails = [
            sid
            for sid, state in self._tail_windows.items()
            if state.remaining <= 0 or state.expires_monotonic < now
        ]
        for sid in expired_tails:
            self._tail_windows.pop(sid, None)

    def record_silent_message(
        self,
        *,
        session_id: str,
        platform: str,
        bot_id: str,
        group_id: str,
        group_name: str,
        user_id: str,
        user_name: str,
        message_id: str,
        message_text: str,
        observed_at: str,
        persona_id: str = "",
    ) -> bool:
        """Buffer a silent group message in memory without touching SQLite."""
        sid = clean_text(session_id, 200)
        key = (sid, clean_text(bot_id, 120))
        text = clean_text(message_text, 2000)
        if not sid or not text:
            return False
        now = self._now()
        mid = clean_text(message_id, 120)
        uid = clean_text(user_id, 120)
        with self._lock:
            self._prune_expired(now)

            buf = self._pre_buffers.get(key)
            if buf is None:
                buf = deque(maxlen=self.pre_max_messages)
                self._pre_buffers[key] = buf
            else:
                if mid and any(item.message_id == mid for item in buf):
                    self._pre_buffers.move_to_end(key)
                    return False

            buf.append(
                BufferedGroupMessage(
                    session_id=sid,
                    platform=clean_text(platform, 80),
                    bot_id=clean_text(bot_id, 120),
                    group_id=clean_text(group_id, 120),
                    group_name=clean_text(group_name, 160),
                    user_id=uid,
                    user_name=clean_text(user_name, 120),
                    message_id=mid,
                    message_text=text,
                    observed_at=clean_text(observed_at, 64),
                    recorded_monotonic=now,
                    persona_id=clean_text(persona_id, 96),
                )
            )
            self._pre_buffers.move_to_end(key)
            while len(self._pre_buffers) > self.max_sessions:
                self._pre_buffers.popitem(last=False)
            return True

    def engage(
        self,
        session_id: str,
        *,
        bot_id: str = "",
        exclude_message_id: str = "",
        exclude_user_id: str = "",
        exclude_text: str = "",
        self_dedupe_window_seconds: float = 3.0,
    ) -> list[BufferedGroupMessage]:
        """Drain non-expired pre-window messages and open/refresh the tail window."""
        sid = clean_text(session_id, 200)
        if not sid:
            return []
        now = self._now()
        key = (sid, clean_text(bot_id, 120))
        with self._lock:
            self._prune_expired(now)
            buf = self._pre_buffers.pop(key, None)
            drained: list[BufferedGroupMessage] = []
            if buf:
                pre_cutoff = now - self.pre_ttl_seconds
                excl_mid = clean_text(exclude_message_id, 120)
                excl_uid = clean_text(exclude_user_id, 120)
                excl_text = clean_text(exclude_text, 2000)
                seen_mids: set[str] = set()
                for entry in buf:
                    if entry.recorded_monotonic < pre_cutoff:
                        continue
                    if entry.message_id:
                        if excl_mid and entry.message_id == excl_mid:
                            continue
                        if entry.message_id in seen_mids:
                            continue
                        seen_mids.add(entry.message_id)
                    elif (
                        not excl_mid
                        and excl_uid
                        and excl_text
                        and entry.user_id == excl_uid
                        and entry.message_text == excl_text
                        and (now - entry.recorded_monotonic) <= max(0.0, float(self_dedupe_window_seconds))
                    ):
                        continue
                    drained.append(entry)

            if self.tail_max_messages > 0:
                self._tail_windows[key] = _TailWindowState(
                    expires_monotonic=now + self.tail_ttl_seconds,
                    remaining=self.tail_max_messages,
                )
                self._tail_windows.move_to_end(key)
                while len(self._tail_windows) > self.max_sessions:
                    self._tail_windows.popitem(last=False)

            return drained

    def extend_tail_window(self, session_id: str, *, bot_id: str = "") -> None:
        """Refresh tail window expiry when Bot delivers a group reply."""
        sid = clean_text(session_id, 200)
        if not sid or self.tail_max_messages <= 0:
            return
        key = (sid, clean_text(bot_id, 120))
        now = self._now()
        with self._lock:
            self._prune_expired(now)
            existing = self._tail_windows.get(key)
            next_expiry = now + self.tail_ttl_seconds
            if existing is not None:
                existing.expires_monotonic = max(existing.expires_monotonic, next_expiry)
                self._tail_windows.move_to_end(key)
                return
            self._tail_windows[key] = _TailWindowState(
                expires_monotonic=next_expiry,
                remaining=self.tail_max_messages,
            )
            self._tail_windows.move_to_end(key)
            while len(self._tail_windows) > self.max_sessions:
                self._tail_windows.popitem(last=False)

    def is_tail_active(self, session_id: str, *, bot_id: str = "") -> bool:
        """Return True if the session currently has an unexpired tail slot."""
        sid = clean_text(session_id, 200)
        if not sid:
            return False
        key = (sid, clean_text(bot_id, 120))
        now = self._now()
        with self._lock:
            state = self._tail_windows.get(key)
            if state is None:
                return False
            if state.remaining <= 0 or state.expires_monotonic < now:
                self._tail_windows.pop(key, None)
                return False
            return True

    def consume_tail_slot(self, session_id: str, *, bot_id: str = "") -> bool:
        """Consume one trailing-window capture slot if active."""
        sid = clean_text(session_id, 200)
        if not sid:
            return False
        key = (sid, clean_text(bot_id, 120))
        now = self._now()
        with self._lock:
            state = self._tail_windows.get(key)
            if state is None:
                return False
            if state.remaining <= 0 or state.expires_monotonic < now:
                self._tail_windows.pop(key, None)
                return False
            state.remaining -= 1
            if state.remaining <= 0:
                self._tail_windows.pop(key, None)
            else:
                self._tail_windows.move_to_end(key)
            return True

    def peek_recent_user_messages(
        self,
        user_id: str,
        *,
        bot_id: str = "",
        platform: str = "",
        persona_id: str = "",
        strict_persona: bool = False,
        max_age_seconds: float | None = None,
        excluded_group_ids: set[str] | frozenset[str] = frozenset(),
        denied_group_ids: set[str] | frozenset[str] = frozenset(),
        allowed_group_ids: set[str] | frozenset[str] | None = None,
        limit: int = 6,
    ) -> list[BufferedGroupMessage]:
        """Read-only peek into unexpired silent pre-buffers for one user (zero DB writes, zero mutation)."""
        uid = clean_text(user_id, 120)
        if not uid:
            return []
        bot_clean = clean_text(bot_id, 120)
        plat_norm = clean_text(platform, 80).casefold()
        persona_clean = clean_text(persona_id, 96)
        now = self._now()
        window_ttl = self.pre_ttl_seconds
        if max_age_seconds is not None:
            window_ttl = min(window_ttl, max(1.0, float(max_age_seconds)))
        cutoff = now - window_ttl
        blocked = {clean_text(g, 120) for g in (*excluded_group_ids, *denied_group_ids) if clean_text(g, 120)}
        allowed = (
            {clean_text(g, 120) for g in allowed_group_ids if clean_text(g, 120)}
            if allowed_group_ids is not None
            else None
        )
        matched: list[BufferedGroupMessage] = []
        with self._lock:
            snapshots = [tuple(buf) for buf in self._pre_buffers.values()]
        for entries in snapshots:
            for entry in entries:
                if entry.recorded_monotonic < cutoff:
                    continue
                if entry.user_id != uid:
                    continue
                if bot_clean and entry.bot_id != bot_clean:
                    continue
                if plat_norm and entry.platform.casefold() != plat_norm:
                    continue
                if strict_persona:
                    if entry.persona_id != persona_clean:
                        continue
                elif persona_clean and entry.persona_id != persona_clean:
                    continue
                if entry.group_id in blocked:
                    continue
                if allowed is not None and entry.group_id not in allowed:
                    continue
                matched.append(entry)
        matched.sort(key=lambda item: (item.recorded_monotonic, item.observed_at))
        cap = max(1, min(32, int(limit or 6)))
        return matched[-cap:]

    def discard_message(self, session_id: str, message_id: str) -> bool:
        """Remove a withdrawn message from the session's in-memory pre-buffer."""
        sid = clean_text(session_id, 200)
        mid = clean_text(message_id, 120)
        if not sid or not mid:
            return False
        removed = False
        with self._lock:
            for key, buf in list(self._pre_buffers.items()):
                if key[0] != sid:
                    continue
                kept = deque(
                    (item for item in buf if item.message_id != mid),
                    maxlen=self.pre_max_messages,
                )
                if len(kept) != len(buf):
                    removed = True
                    if kept:
                        self._pre_buffers[key] = kept
                    else:
                        self._pre_buffers.pop(key, None)
        return removed

    def clear_session(self, session_id: str) -> None:
        """Clear buffered pre-window and tail state for one session."""
        sid = clean_text(session_id, 200)
        if not sid:
            return
        with self._lock:
            for state in (self._pre_buffers, self._tail_windows):
                for key in list(state):
                    if key[0] == sid:
                        state.pop(key)

    def clear(self) -> None:
        """Release all buffered messages and active tail windows."""
        with self._lock:
            self._pre_buffers.clear()
            self._tail_windows.clear()

    def stats(self) -> dict[str, int]:
        """Return bounded-state counters after pruning expired entries."""
        now = self._now()
        with self._lock:
            self._prune_expired(now)
            return {
                "buffered_sessions": len(self._pre_buffers),
                "buffered_messages": sum(len(buf) for buf in self._pre_buffers.values()),
                "active_tail_sessions": len(self._tail_windows),
            }

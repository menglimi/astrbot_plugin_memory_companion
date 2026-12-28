"""Deterministic cross-day / long-gap summary window splitting and idle short-chat catch-up.

Ensures unrelated calendar days or conversations separated by a long silence
gap are summarized separately rather than blended into one muddy summary, and
allows short meaningful chats (2..min_events-1 turns) to be caught up once
idle without wasting LLM calls on pure small-talk (reusing ``worthiness_gate``).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .local_time import local_tz


def _parse_iso_timestamp(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _row_timestamp(row: Mapping[str, Any]) -> datetime | None:
    for key in ("occurred_at", "created_at", "timestamp"):
        raw = row.get(key)
        if not raw:
            continue
        dt = _parse_iso_timestamp(str(raw))
        if dt is not None:
            return dt
    return None


def find_cross_day_or_gap_split_index(
    rows: Sequence[Mapping[str, Any]],
    *,
    split_by_day: bool = True,
    gap_minutes: int = 180,
    min_segment_events: int = 2,
    tz: Any = None,
) -> int:
    """Return the first deterministic split index across calendar day or long silence gap.

    Returns ``0`` if no split is needed (the entire ``rows`` window belongs to
    one contiguous session segment). Calendar day boundaries split even when
    Day 1 had only 1 message (so Day 1 is never silently merged into all of
    Day 2); same-day silence gaps honor ``min_segment_events``.
    """
    n = len(rows)
    min_seg = max(1, int(min_segment_events or 1))
    if n < 2:
        return 0
    if not split_by_day and int(gap_minutes or 0) <= 0:
        return 0

    zone = tz if tz is not None else local_tz()
    gap_seconds = max(0, int(gap_minutes or 0)) * 60

    prev_dt: datetime | None = None
    prev_local_day: tuple[int, int, int] | None = None

    for idx, row in enumerate(rows):
        cur_dt = _row_timestamp(row)
        if cur_dt is None:
            continue
        cur_local = cur_dt.astimezone(zone)
        cur_day = (cur_local.year, cur_local.month, cur_local.day)
        if prev_dt is not None:
            crossed_day = bool(split_by_day and prev_local_day is not None and cur_day != prev_local_day)
            delta_s = (cur_dt - prev_dt).total_seconds()
            exceeded_gap = bool(gap_seconds > 0 and delta_s >= gap_seconds)
            if crossed_day and idx >= 1:
                return idx
            if exceeded_gap and idx >= min_seg:
                return idx
        prev_dt = cur_dt
        prev_local_day = cur_day
    return 0


def split_window_by_day_and_gap(
    rows: Sequence[Mapping[str, Any]],
    *,
    split_by_day: bool = True,
    gap_minutes: int = 180,
    min_segment_events: int = 2,
    tz: Any = None,
) -> list[list[dict[str, Any]]]:
    """Partition ``rows`` deterministically into day/gap-coherent segments."""
    items = [dict(r) for r in rows]
    if not items:
        return []
    segments: list[list[dict[str, Any]]] = []
    remaining = items
    while remaining:
        cut = find_cross_day_or_gap_split_index(
            remaining,
            split_by_day=split_by_day,
            gap_minutes=gap_minutes,
            min_segment_events=min_segment_events,
            tz=tz,
        )
        if cut <= 0 or cut >= len(remaining):
            segments.append(remaining)
            break
        segments.append(remaining[:cut])
        remaining = remaining[cut:]
    return segments


def is_idle_short_chat_ready(
    window: Mapping[str, Any],
    *,
    idle_flush_minutes: int = 90,
    min_events: int = 2,
    now: datetime | None = None,
) -> bool:
    """Return True when a short unsummarized window has been idle long enough for catch-up."""
    flush_min = int(idle_flush_minutes or 0)
    if flush_min <= 0:
        return False
    total = int(window.get("total") or 0)
    if total < max(1, int(min_events or 2)):
        return False

    last_raw = str(window.get("last_occurred_at") or "").strip()
    if not last_raw:
        rows = window.get("rows")
        if isinstance(rows, Sequence) and rows:
            tail = rows[-1]
            if isinstance(tail, Mapping):
                last_raw = str(tail.get("occurred_at") or tail.get("created_at") or "").strip()
    if not last_raw:
        last_raw = str(window.get("first_occurred_at") or "").strip()
    if not last_raw:
        return False

    last_dt = _parse_iso_timestamp(last_raw)
    if last_dt is None:
        return False
    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    elapsed_seconds = (ref_now - last_dt).total_seconds()
    return elapsed_seconds >= flush_min * 60

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import inspect
import json
import re
from typing import Any

from .local_time import local_tz
from .models import clean_text

# Shared Contract A (PC <-> MC): discrete Laya semantic temporal recall scopes.
# Natural-language temporal disambiguation (e.g. "morning" vs habitual
# "I usually drink Americano in the morning" vs future "what should I eat tonight")
# is delegated strictly to Laya TurnIntentBundle or optional structured LLM extraction.
TEMPORAL_RECALL_SCOPE_CHOICES: tuple[str, ...] = (
    "none",
    "recent_moments",
    "today_morning",
    "today_noon",
    "today_afternoon",
    "today_evening",
    "today_all",
    "yesterday",
    "recent_days",
    "specific_past",
)
VALID_TEMPORAL_RECALL_SCOPES: frozenset[str] = frozenset(TEMPORAL_RECALL_SCOPE_CHOICES)

# lexicon-guard: allow(A_CALENDAR, reason="Chinese numeral-to-integer map for calendar arithmetic")
_CN_DIGIT_MAP: dict[str, int] = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

# Pure calendar/numeric syntax patterns ONLY (zero semantic keyword lists).
_ISO_DATE_RE = re.compile(
    r"(?<!\d)(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:[日号])?(?!\d)"
)
_MONTH_DAY_RE = re.compile(
    r"(?<!\d)(\d{1,2})月(\d{1,2})[日号](?!\d)"
)
_REL_MINUTES_RE = re.compile(
    r"(\d{1,3}|[一二两三四五六七八九十]{1,3})\s*(?:分钟|分)前"
)
_REL_HOURS_RE = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*(?:个)?小时前"
)
_REL_DAYS_RE = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*天前"
)

_TEMPORAL_LLM_SYSTEM_PROMPT = (
    "You extract a structured past-memory temporal filter from a user message.\n"
    "Output strict JSON only with keys:\n"
    "- temporal_recall_scope: one of "
    + ", ".join(TEMPORAL_RECALL_SCOPE_CHOICES)
    + "\n"
    "- date_iso: 'YYYY-MM-DD' if a specific past calendar date is referenced, else ''\n"
    "- start_hour: integer 0..23 if a specific sub-day window applies, else null\n"
    "- end_hour: integer 1..24 if a specific sub-day window applies, else null\n"
    "- focus_query: concrete topic/entity keywords if any, else ''\n"
    "- summary_like: boolean (true for open-ended recap of what happened in that period)\n"
    "Rules: Use 'none' for ordinary chat, long-term habits/preferences, and future plans."
)


@dataclass(slots=True)
class TimeIntent:
    active: bool = False
    label: str = ""
    start_at: str = ""
    end_at: str = ""
    display_start: str = ""
    display_end: str = ""
    summary_like: bool = False
    source: str = ""
    # Extended G3 temporal recall metadata (all defaults backward-compatible)
    temporal_scope: str = "none"
    granularity: str = "none"  # none | relative_recent | subday | day | multi_day
    daypart: str = ""  # morning | noon | afternoon | evening | ""
    stripped_query: str = ""
    strict_window: bool = True
    buffer_start_at: str = ""
    buffer_end_at: str = ""
    widened_stage: str = ""  # "" | "buffer" | "same_day"
    decision_source: str = ""

    @property
    def display_range(self) -> str:
        if not self.active:
            return ""
        if self.display_start == self.display_end:
            return self.display_start
        return f"{self.display_start} 至 {self.display_end}"

    def with_window(
        self,
        *,
        start_at: str,
        end_at: str,
        display_start: str | None = None,
        display_end: str | None = None,
        widened_stage: str = "",
        label: str | None = None,
    ) -> TimeIntent:
        return TimeIntent(
            active=self.active,
            label=self.label if label is None else label,
            start_at=start_at,
            end_at=end_at,
            display_start=self.display_start if display_start is None else display_start,
            display_end=self.display_end if display_end is None else display_end,
            summary_like=self.summary_like,
            source=self.source,
            temporal_scope=self.temporal_scope,
            granularity=self.granularity,
            daypart=self.daypart,
            stripped_query=self.stripped_query,
            strict_window=self.strict_window,
            buffer_start_at=self.buffer_start_at,
            buffer_end_at=self.buffer_end_at,
            widened_stage=widened_stage,
            decision_source=self.decision_source,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": bool(self.active),
            "label": self.label,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "display_start": self.display_start,
            "display_end": self.display_end,
            "display_range": self.display_range,
            "summary_like": bool(self.summary_like),
            "source": self.source,
            "temporal_scope": self.temporal_scope,
            "granularity": self.granularity,
            "daypart": self.daypart,
            "stripped_query": self.stripped_query,
            "strict_window": bool(self.strict_window),
            "buffer_start_at": self.buffer_start_at,
            "buffer_end_at": self.buffer_end_at,
            "widened_stage": self.widened_stage,
            "decision_source": self.decision_source,
        }


def _now() -> datetime:
    return datetime.now(local_tz())


def _normalize_local_now(now: datetime | None = None) -> datetime:
    current = now or _now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=local_tz())
    return current.astimezone(local_tz())


def _to_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _format_local_span(start: datetime, end: datetime, *, subday: bool) -> tuple[str, str]:
    if subday:
        return start.strftime("%Y-%m-%d %H:%M"), end.strftime("%Y-%m-%d %H:%M")
    end_inclusive = end - timedelta(days=1) if (end.hour == 0 and end.minute == 0 and end.second == 0 and end > start) else end
    return start.date().isoformat(), end_inclusive.date().isoformat()


def _parse_cn_or_int(raw: str, *, low: int = 1, high: int = 180) -> int:
    token = (raw or "").strip()
    if not token:
        return 0
    if token.isdigit():
        val = int(token)
        return val if low <= val <= high else 0
    if token in _CN_DIGIT_MAP:
        val = _CN_DIGIT_MAP[token]
        return val if low <= val <= high else 0
    if "十" in token:
        parts = token.split("十", 1)
        tens = 1 if parts[0] == "" else _CN_DIGIT_MAP.get(parts[0], -1)
        ones = 0 if parts[1] == "" else _CN_DIGIT_MAP.get(parts[1], -1)
        if tens >= 0 and ones >= 0:
            val = tens * 10 + ones
            return val if low <= val <= high else 0
    return 0


def _safe_calendar_date(year: int, month: int, day: int, tz: Any) -> datetime | None:
    try:
        return datetime(year, month, day, 0, 0, 0, tzinfo=tz)
    except ValueError:
        return None


def _strip_span(raw_text: str, start: int, end: int) -> str:
    residual = (raw_text[:start] + " " + raw_text[end:]).strip()
    return re.sub(r"\s+", " ", residual).strip()


def parse_calendar_syntax_time_intent(
    text: str,
    *,
    now: datetime | None = None,
    decision_source: str = "calendar_syntax",
) -> TimeIntent:
    """Deterministic pure calendar/numeric syntax parser (zero semantic word lists).

    Supports strictly machine-formatted dates and numeric offsets:
      - ``YYYY-MM-DD`` / ``YYYY/MM/DD`` / ``YYYY.MM.DD`` / ``YYYY年M月D日(号)``
      - ``M月D日`` / ``M月D号`` (rolls back 1 year when date is ahead of today)
      - ``N分钟前`` / ``N小时前`` / ``N天前`` (Arabic or simple Chinese numerals)
    """
    raw = clean_text(text, 1000)
    if not raw:
        return TimeIntent()

    current = _normalize_local_now(now)
    tz = current.tzinfo or local_tz()
    today = current.replace(hour=0, minute=0, second=0, microsecond=0)

    # 1. Full calendar date: YYYY-MM-DD / YYYY年M月D日
    m = _ISO_DATE_RE.search(raw)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        start = _safe_calendar_date(year, month, day, tz)
        if start is not None:
            end = start + timedelta(days=1)
            ds, de = _format_local_span(start, end, subday=False)
            return TimeIntent(
                active=True,
                label=start.date().isoformat(),
                start_at=_to_utc_iso(start),
                end_at=_to_utc_iso(end),
                display_start=ds,
                display_end=de,
                summary_like=_summary_like(re.sub(r"\s+", "", raw).lower()),
                source=f"calendar_date:{start.date().isoformat()}",
                temporal_scope="specific_past",
                granularity="day",
                stripped_query=_strip_span(raw, m.start(), m.end()),
                strict_window=True,
                decision_source=decision_source,
            )

    # 2. Month-day calendar format: M月D日 / M月D号
    m = _MONTH_DAY_RE.search(raw)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        target_year = current.year
        candidate = _safe_calendar_date(target_year, month, day, tz)
        if candidate is None and month == 2 and day == 29:
            # Find most recent leap year <= current.year
            for y in range(target_year - 1, target_year - 8, -1):
                candidate = _safe_calendar_date(y, month, day, tz)
                if candidate is not None:
                    break
        elif candidate is not None and candidate > today:
            prev = _safe_calendar_date(target_year - 1, month, day, tz)
            if prev is not None:
                candidate = prev
            elif month == 2 and day == 29:
                for y in range(target_year - 1, target_year - 8, -1):
                    prev = _safe_calendar_date(y, month, day, tz)
                    if prev is not None:
                        candidate = prev
                        break
        if candidate is not None:
            end = candidate + timedelta(days=1)
            ds, de = _format_local_span(candidate, end, subday=False)
            return TimeIntent(
                active=True,
                label=candidate.date().isoformat(),
                start_at=_to_utc_iso(candidate),
                end_at=_to_utc_iso(end),
                display_start=ds,
                display_end=de,
                summary_like=_summary_like(re.sub(r"\s+", "", raw).lower()),
                source=f"calendar_month_day:{candidate.date().isoformat()}",
                temporal_scope="specific_past",
                granularity="day",
                stripped_query=_strip_span(raw, m.start(), m.end()),
                strict_window=True,
                decision_source=decision_source,
            )

    # 3. Numeric relative minutes: N分钟前
    m = _REL_MINUTES_RE.search(raw)
    if m:
        minutes = _parse_cn_or_int(m.group(1), low=1, high=180)
        if minutes > 0:
            strict_span = max(15, int(round(minutes * 1.5)) + 10)
            buf_span = min(240, max(strict_span + 30, minutes * 2 + 20))
            start = current - timedelta(minutes=strict_span)
            end = current
            buf_start = current - timedelta(minutes=buf_span)
            ds, de = _format_local_span(start, end, subday=True)
            return TimeIntent(
                active=True,
                label=f"{minutes}分钟前",
                start_at=_to_utc_iso(start),
                end_at=_to_utc_iso(end),
                display_start=ds,
                display_end=de,
                summary_like=False,
                source=f"relative_minutes:{minutes}",
                temporal_scope="recent_moments",
                granularity="relative_recent",
                stripped_query=_strip_span(raw, m.start(), m.end()),
                strict_window=True,
                buffer_start_at=_to_utc_iso(buf_start),
                buffer_end_at=_to_utc_iso(end),
                decision_source=decision_source,
            )

    # 4. Numeric relative hours: N小时前
    m = _REL_HOURS_RE.search(raw)
    if m:
        hours = _parse_cn_or_int(m.group(1), low=1, high=48)
        if hours > 0:
            start = current - timedelta(hours=hours + 1)
            end = current - timedelta(hours=max(0, hours - 1))
            buf_start = current - timedelta(hours=hours + 2)
            buf_end = current
            ds, de = _format_local_span(start, end, subday=True)
            return TimeIntent(
                active=True,
                label=f"{hours}小时前",
                start_at=_to_utc_iso(start),
                end_at=_to_utc_iso(end),
                display_start=ds,
                display_end=de,
                summary_like=False,
                source=f"relative_hours:{hours}",
                temporal_scope="recent_moments" if hours <= 2 else "specific_past",
                granularity="relative_recent",
                stripped_query=_strip_span(raw, m.start(), m.end()),
                strict_window=True,
                buffer_start_at=_to_utc_iso(buf_start),
                buffer_end_at=_to_utc_iso(buf_end),
                decision_source=decision_source,
            )

    # 5. Numeric relative days: N天前
    m = _REL_DAYS_RE.search(raw)
    if m:
        days = _parse_cn_or_int(m.group(1), low=1, high=60)
        if days > 0:
            start = today - timedelta(days=days)
            end = start + timedelta(days=1)
            ds, de = _format_local_span(start, end, subday=False)
            return TimeIntent(
                active=True,
                label=f"{days}天前",
                start_at=_to_utc_iso(start),
                end_at=_to_utc_iso(end),
                display_start=ds,
                display_end=de,
                summary_like=_summary_like(re.sub(r"\s+", "", raw).lower()),
                source=f"relative_days_ago:{days}",
                temporal_scope="specific_past",
                granularity="day",
                stripped_query=_strip_span(raw, m.start(), m.end()),
                strict_window=True,
                decision_source=decision_source,
            )

    return TimeIntent()


def time_intent_from_temporal_scope(
    scope: str,
    *,
    now: datetime | None = None,
    text: str = "",
    focus_query: str = "",
    summary_like: bool | None = None,
    decision_source: str = "laya_bundle",
) -> TimeIntent:
    """Resolve a Shared Contract A ``temporal_recall_scope`` into a ``TimeIntent``.

    Pure clock & calendar arithmetic over the 10 authoritative discrete scopes —
    zero handwritten natural-language keyword lists.
    """
    norm = clean_text(scope, 40).lower()
    if norm not in VALID_TEMPORAL_RECALL_SCOPES or norm == "none":
        return TimeIntent(
            active=False,
            temporal_scope="none",
            decision_source=decision_source if norm == "none" else "",
        )

    current = _normalize_local_now(now)
    today = current.replace(hour=0, minute=0, second=0, microsecond=0)
    clean_focus = clean_text(focus_query, 300)

    if norm == "specific_past":
        cal = parse_calendar_syntax_time_intent(
            text,
            now=current,
            decision_source=decision_source,
        )
        if cal.active:
            cal.temporal_scope = "specific_past"
            if clean_focus:
                cal.stripped_query = clean_focus
            if summary_like is not None:
                cal.summary_like = bool(summary_like)
            return cal
        return TimeIntent(
            active=False,
            temporal_scope="specific_past",
            stripped_query=clean_focus,
            summary_like=bool(summary_like) if summary_like is not None else False,
            decision_source=decision_source,
        )

    if norm == "recent_moments":
        start = current - timedelta(minutes=60)
        end = current
        buf_start = current - timedelta(minutes=120)
        buf_end = current
        ds, de = _format_local_span(start, end, subday=True)
        return TimeIntent(
            active=True,
            label="刚才",
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else (not bool(clean_focus)),
            source="temporal_scope:recent_moments",
            temporal_scope=norm,
            granularity="relative_recent",
            stripped_query=clean_focus,
            strict_window=True,
            buffer_start_at=_to_utc_iso(buf_start),
            buffer_end_at=_to_utc_iso(buf_end),
            decision_source=decision_source,
        )

    if norm == "today_morning":
        # Contract A: 05:00-12:00, buffer 04:00-13:00.
        # If current time is before 05:00, anchor yesterday morning so the window is past.
        anchor_day = today if current.hour >= 5 else (today - timedelta(days=1))
        start = anchor_day + timedelta(hours=5)
        end = anchor_day + timedelta(hours=12)
        buf_start = anchor_day + timedelta(hours=4)
        buf_end = anchor_day + timedelta(hours=13)
        ds, de = _format_local_span(start, end, subday=True)
        return TimeIntent(
            active=True,
            label="今天早上" if anchor_day == today else "昨天早上",
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else False,
            source="temporal_scope:today_morning",
            temporal_scope=norm,
            granularity="subday",
            daypart="morning",
            stripped_query=clean_focus,
            strict_window=True,
            buffer_start_at=_to_utc_iso(buf_start),
            buffer_end_at=_to_utc_iso(buf_end),
            decision_source=decision_source,
        )

    if norm == "today_noon":
        # Contract A: 11:00-14:30, buffer 10:00-15:30.
        anchor_day = today if current.hour >= 11 else (today - timedelta(days=1))
        start = anchor_day + timedelta(hours=11)
        end = anchor_day + timedelta(hours=14, minutes=30)
        buf_start = anchor_day + timedelta(hours=10)
        buf_end = anchor_day + timedelta(hours=15, minutes=30)
        ds, de = _format_local_span(start, end, subday=True)
        return TimeIntent(
            active=True,
            label="今天中午" if anchor_day == today else "昨天中午",
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else False,
            source="temporal_scope:today_noon",
            temporal_scope=norm,
            granularity="subday",
            daypart="noon",
            stripped_query=clean_focus,
            strict_window=True,
            buffer_start_at=_to_utc_iso(buf_start),
            buffer_end_at=_to_utc_iso(buf_end),
            decision_source=decision_source,
        )

    if norm == "today_afternoon":
        # Contract A: 12:30-18:30, buffer 11:30-19:30.
        anchor_day = today if (current.hour, current.minute) >= (12, 30) else (today - timedelta(days=1))
        start = anchor_day + timedelta(hours=12, minutes=30)
        end = anchor_day + timedelta(hours=18, minutes=30)
        buf_start = anchor_day + timedelta(hours=11, minutes=30)
        buf_end = anchor_day + timedelta(hours=19, minutes=30)
        ds, de = _format_local_span(start, end, subday=True)
        return TimeIntent(
            active=True,
            label="今天下午" if anchor_day == today else "昨天下午",
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else False,
            source="temporal_scope:today_afternoon",
            temporal_scope=norm,
            granularity="subday",
            daypart="afternoon",
            stripped_query=clean_focus,
            strict_window=True,
            buffer_start_at=_to_utc_iso(buf_start),
            buffer_end_at=_to_utc_iso(buf_end),
            decision_source=decision_source,
        )

    if norm == "today_evening":
        # Contract A: 17:00-24:00; if current < 17:00 and asking about past, anchor last night.
        if current.hour < 17:
            anchor_day = today - timedelta(days=1)
            start = anchor_day + timedelta(hours=17)
            end = today + timedelta(hours=2)
            buf_start = anchor_day + timedelta(hours=16)
            buf_end = today + timedelta(hours=3)
            label = "昨晚"
        else:
            start = today + timedelta(hours=17)
            end = today + timedelta(days=1)
            buf_start = today + timedelta(hours=16)
            buf_end = today + timedelta(days=1, hours=2)
            label = "今天晚上"
        ds, de = _format_local_span(start, end, subday=True)
        return TimeIntent(
            active=True,
            label=label,
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else False,
            source="temporal_scope:today_evening",
            temporal_scope=norm,
            granularity="subday",
            daypart="evening",
            stripped_query=clean_focus,
            strict_window=True,
            buffer_start_at=_to_utc_iso(buf_start),
            buffer_end_at=_to_utc_iso(buf_end),
            decision_source=decision_source,
        )

    if norm == "today_all":
        start = today
        end = today + timedelta(days=1)
        ds, de = _format_local_span(start, end, subday=False)
        return TimeIntent(
            active=True,
            label="今天",
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else False,
            source="temporal_scope:today_all",
            temporal_scope=norm,
            granularity="day",
            stripped_query=clean_focus,
            strict_window=True,
            decision_source=decision_source,
        )

    if norm == "yesterday":
        start = today - timedelta(days=1)
        end = today
        buf_start = start
        buf_end = today + timedelta(hours=2)
        ds, de = _format_local_span(start, end, subday=False)
        return TimeIntent(
            active=True,
            label="昨天",
            start_at=_to_utc_iso(start),
            end_at=_to_utc_iso(end),
            display_start=ds,
            display_end=de,
            summary_like=bool(summary_like) if summary_like is not None else False,
            source="temporal_scope:yesterday",
            temporal_scope=norm,
            granularity="day",
            stripped_query=clean_focus,
            strict_window=True,
            buffer_start_at=_to_utc_iso(buf_start),
            buffer_end_at=_to_utc_iso(buf_end),
            decision_source=decision_source,
        )

    # norm == "recent_days"
    start = today - timedelta(days=7)
    end = today + timedelta(days=1)
    ds, de = _format_local_span(start, end, subday=False)
    return TimeIntent(
        active=True,
        label="最近几天",
        start_at=_to_utc_iso(start),
        end_at=_to_utc_iso(end),
        display_start=ds,
        display_end=de,
        summary_like=bool(summary_like) if summary_like is not None else False,
        source="temporal_scope:recent_days",
        temporal_scope=norm,
        granularity="multi_day",
        stripped_query=clean_focus,
        strict_window=False,
        decision_source=decision_source,
    )


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


async def extract_temporal_intent_via_llm(
    text: str,
    provider: Any,
    *,
    now: datetime | None = None,
    timeout_seconds: float = 1.5,
) -> TimeIntent | None:
    """Optional lightweight LLM structured temporal extractor when Laya is unavailable.

    Fail-open: returns ``None`` on timeout, missing provider method, or invalid JSON.
    """
    raw = clean_text(text, 600)
    if not raw or provider is None:
        return None
    text_chat = getattr(provider, "text_chat", None)
    if not callable(text_chat):
        return None

    current = _normalize_local_now(now)
    user_prompt = (
        f"Current local time: {current.strftime('%Y-%m-%d %H:%M (%A)')}\n"
        f"User message: {raw}"
    )

    async def _call() -> Any:
        try:
            sig = inspect.signature(text_chat)
            kwargs: dict[str, Any] = {}
            if "prompt" in sig.parameters:
                kwargs["prompt"] = user_prompt
            if "system_prompt" in sig.parameters:
                kwargs["system_prompt"] = _TEMPORAL_LLM_SYSTEM_PROMPT
            if kwargs:
                res = text_chat(**kwargs)
            else:
                res = text_chat(user_prompt)
        except TypeError:
            res = text_chat(user_prompt)
        if inspect.isawaitable(res):
            return await res
        return res

    try:
        response = await asyncio.wait_for(_call(), timeout=max(0.2, float(timeout_seconds or 1.5)))
    except Exception:
        return None

    content = ""
    if isinstance(response, str):
        content = response
    elif isinstance(response, Mapping):
        content = str(response.get("completion_text") or response.get("text") or response.get("content") or "")
    else:
        content = str(
            getattr(response, "completion_text", None)
            or getattr(response, "text", None)
            or getattr(response, "content", None)
            or ""
        )

    parsed = _extract_json_object(content)
    if not parsed:
        return None

    scope = clean_text(parsed.get("temporal_recall_scope"), 40).lower()
    if scope not in VALID_TEMPORAL_RECALL_SCOPES:
        return None
    focus_query = clean_text(parsed.get("focus_query"), 200)
    raw_summary_like = parsed.get("summary_like")
    summary_like = bool(raw_summary_like) if isinstance(raw_summary_like, bool) else None

    if scope == "none":
        return TimeIntent(
            active=False,
            temporal_scope="none",
            decision_source="aux_llm",
        )

    date_iso = clean_text(parsed.get("date_iso"), 32)
    start_hour = parsed.get("start_hour")
    end_hour = parsed.get("end_hour")
    if scope == "specific_past" and date_iso:
        m = _ISO_DATE_RE.search(date_iso)
        if m:
            tz = current.tzinfo or local_tz()
            base_day = _safe_calendar_date(int(m.group(1)), int(m.group(2)), int(m.group(3)), tz)
            if base_day is not None:
                is_subday = False
                if (
                    isinstance(start_hour, int)
                    and not isinstance(start_hour, bool)
                    and isinstance(end_hour, int)
                    and not isinstance(end_hour, bool)
                    and 0 <= start_hour <= 23
                    and 1 <= end_hour <= 24
                    and end_hour > start_hour
                ):
                    start = base_day + timedelta(hours=start_hour)
                    end = base_day + timedelta(hours=end_hour)
                    buf_start = max(base_day, start - timedelta(hours=1))
                    buf_end = min(base_day + timedelta(days=1), end + timedelta(hours=1))
                    is_subday = True
                else:
                    start = base_day
                    end = base_day + timedelta(days=1)
                    buf_start = start
                    buf_end = end
                ds, de = _format_local_span(start, end, subday=is_subday)
                return TimeIntent(
                    active=True,
                    label=f"{base_day.date().isoformat()}" + (f" {start_hour:02d}:00-{end_hour:02d}:00" if is_subday else ""),
                    start_at=_to_utc_iso(start),
                    end_at=_to_utc_iso(end),
                    display_start=ds,
                    display_end=de,
                    summary_like=bool(summary_like) if summary_like is not None else (not bool(focus_query)),
                    source=f"aux_llm:{base_day.date().isoformat()}",
                    temporal_scope="specific_past",
                    granularity="subday" if is_subday else "day",
                    stripped_query=focus_query,
                    strict_window=True,
                    buffer_start_at=_to_utc_iso(buf_start) if is_subday else "",
                    buffer_end_at=_to_utc_iso(buf_end) if is_subday else "",
                    decision_source="aux_llm",
                )

    return time_intent_from_temporal_scope(
        scope,
        now=current,
        text=raw,
        focus_query=focus_query,
        summary_like=summary_like,
        decision_source="aux_llm",
    )


def parse_time_intent(
    text: str,
    *,
    now: datetime | None = None,
    temporal_recall_scope: str | None = None,
    focus_query: str = "",
    summary_like: bool | None = None,
    decision_source: str = "",
) -> TimeIntent:
    """Resolve a ``TimeIntent`` from Contract A scope or pure calendar syntax.

    Priority:
      1. Authoritative ``temporal_recall_scope`` (Contract A from Laya / aux LLM).
         When explicitly ``"none"``, returns inactive immediately so habits and
         future plans are never mis-filtered.
      2. Deterministic pure calendar/numeric syntax (``YYYY-MM-DD``, ``M月D日``,
         ``N分钟/小时/天前``).
      3. Backward-compatible calendar anchors already present on ``main``
         (no new handwritten Chinese semantic keyword lists).
    """
    current = _normalize_local_now(now)
    if temporal_recall_scope is not None:
        norm_scope = clean_text(temporal_recall_scope, 40).lower()
        if norm_scope in VALID_TEMPORAL_RECALL_SCOPES:
            return time_intent_from_temporal_scope(
                norm_scope,
                now=current,
                text=text,
                focus_query=focus_query,
                summary_like=summary_like,
                decision_source=decision_source or "laya_bundle",
            )

    raw = clean_text(text, 1000)
    compact = re.sub(r"\s+", "", raw).lower()
    if not compact:
        return TimeIntent()

    calendar_intent = parse_calendar_syntax_time_intent(raw, now=current)
    if calendar_intent.active:
        return calendar_intent

    today = current.replace(hour=0, minute=0, second=0, microsecond=0)
    is_summary_like = _summary_like(compact)

    start: datetime | None = None
    end: datetime | None = None
    source = ""
    temporal_scope = "none"
    granularity = "day"
    strict_window = True

    if "前天" in compact:
        start, end, source = today - timedelta(days=2), today - timedelta(days=1), "day_before_yesterday"
        temporal_scope = "recent_days"
    elif "昨天" in compact or "昨日" in compact:
        start, end, source = today - timedelta(days=1), today, "yesterday"
        temporal_scope = "yesterday"
    elif "今天" in compact or "今日" in compact:
        start, end, source = today, today + timedelta(days=1), "today"
        temporal_scope = "today_all"
    elif any(marker in compact for marker in ("上个月", "上月")):
        first_this_month = today.replace(day=1)
        last_prev_month = first_this_month - timedelta(days=1)
        start = last_prev_month.replace(day=1)
        end = first_this_month
        source = "previous_month"
        temporal_scope = "specific_past"
        granularity = "multi_day"
    elif any(marker in compact for marker in ("这个月", "本月", "这月")):
        start, end, source = today.replace(day=1), today + timedelta(days=1), "current_month"
        temporal_scope = "recent_days"
        granularity = "multi_day"
    elif any(marker in compact for marker in ("最近一个月", "近一个月", "过去一个月")):
        start, end, source = today - timedelta(days=30), today + timedelta(days=1), "recent_month"
        temporal_scope = "recent_days"
        granularity = "multi_day"
        strict_window = False
    elif "上周" in compact or "上一周" in compact:
        this_monday = today - timedelta(days=today.weekday())
        start, end, source = this_monday - timedelta(days=7), this_monday, "previous_week"
        temporal_scope = "specific_past"
        granularity = "multi_day"
    elif any(marker in compact for marker in ("本周", "这周", "这一周")):
        start, end, source = today - timedelta(days=today.weekday()), today + timedelta(days=1), "current_week"
        temporal_scope = "recent_days"
        granularity = "multi_day"
    elif any(marker in compact for marker in ("最近一周", "近一周", "过去一周", "最近7天", "最近七天", "过去7天", "过去七天")):
        start, end, source = today - timedelta(days=7), today + timedelta(days=1), "recent_week"
        temporal_scope = "recent_days"
        granularity = "multi_day"
        strict_window = False
    else:
        days = _relative_days(compact)
        if days:
            start, end, source = today - timedelta(days=days), today + timedelta(days=1), f"recent_{days}_days"
            temporal_scope = "recent_days"
            granularity = "multi_day"
            strict_window = False
        elif any(marker in compact for marker in ("这几天", "最近几天", "近几天")):
            start, end, source = today - timedelta(days=3), today + timedelta(days=1), "recent_few_days"
            temporal_scope = "recent_days"
            granularity = "multi_day"
            strict_window = False
        elif "最近" in compact and is_summary_like:
            start, end, source = today - timedelta(days=7), today + timedelta(days=1), "recent_default_summary"
            temporal_scope = "recent_days"
            granularity = "multi_day"
            strict_window = False

    if start is None or end is None:
        return TimeIntent(summary_like=is_summary_like)

    display_end = (end - timedelta(days=1)).date().isoformat()
    return TimeIntent(
        active=True,
        label=_label_for_source(source),
        start_at=_to_utc_iso(start),
        end_at=_to_utc_iso(end),
        display_start=start.date().isoformat(),
        display_end=display_end,
        summary_like=is_summary_like,
        source=source,
        temporal_scope=temporal_scope,
        granularity=granularity,
        strict_window=strict_window,
        decision_source="legacy_calendar",
    )


def _relative_days(compact: str) -> int:
    match = re.search(r"(最近|过去|近)(\d{1,2})天", compact)
    if match:
        return max(1, min(60, int(match.group(2))))
    match = re.search(r"(最近|过去|近)([一二两三四五六七八九十])天", compact)
    if match:
        return _CN_DIGIT_MAP.get(match.group(2), 0)
    return 0


def _summary_like(compact: str) -> bool:
    markers = (
        "怎么样",
        "如何",
        "总结",
        "概括",
        "回顾",
        "发生了什么",
        "聊了什么",
        "说了什么",
        "讲了什么",
        "问了什么",
        "做了什么",
        "有什么",
        "有哪些",
        "过得",
        "状态",
        "近况",
        "我最近",
        "最近我",
    )
    return any(marker in compact for marker in markers)


def _label_for_source(source: str) -> str:
    labels = {
        "today": "今天",
        "yesterday": "昨天",
        "day_before_yesterday": "前天",
        "recent_week": "最近一周",
        "current_week": "本周",
        "previous_week": "上周",
        "recent_month": "最近一个月",
        "current_month": "本月",
        "previous_month": "上个月",
        "recent_few_days": "最近几天",
        "recent_default_summary": "最近",
    }
    if source.startswith("recent_") and source.endswith("_days"):
        days = source.removeprefix("recent_").removesuffix("_days")
        return f"最近 {days} 天"
    return labels.get(source, source or "时间窗口")


__all__ = [
    "TEMPORAL_RECALL_SCOPE_CHOICES",
    "TimeIntent",
    "VALID_TEMPORAL_RECALL_SCOPES",
    "extract_temporal_intent_via_llm",
    "parse_calendar_syntax_time_intent",
    "parse_time_intent",
    "time_intent_from_temporal_scope",
]

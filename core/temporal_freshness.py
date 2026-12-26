"""Temporal freshness, granular situational TTLs, and cross-window completion helpers.

Pure-logic and bounded SQLite maintenance helpers shared across assertions,
retrieval slot gating, prompt rendering, and cross-window deduplication.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from .local_time import local_tz
from .models import MemoryRecord, SessionContext, clean_text, json_dumps, json_loads, utc_now
from .scope_envelope import ScopeEnvelope, extract_record_persona_id, normalize_persona_id

# ---------------------------------------------------------------------------
# Granular situational durability tiers
# ---------------------------------------------------------------------------

SITUATIONAL_TIER_EPHEMERAL_PROGRESS = "ephemeral_progress"
SITUATIONAL_TIER_SAME_DAY_ERRAND = "same_day_errand"
SITUATIONAL_TIER_MULTI_DAY = "multi_day_situational"

EPHEMERAL_PROGRESS_TTL_HOURS = 8
SAME_DAY_ERRAND_TTL_HOURS = 24
MULTI_DAY_SITUATIONAL_TTL_HOURS = 120  # 5 days (existing SITUATIONAL_ASSERTION_TTL_DAYS)

SITUATIONAL_TIERS: frozenset[str] = frozenset({
    SITUATIONAL_TIER_EPHEMERAL_PROGRESS,
    SITUATIONAL_TIER_SAME_DAY_ERRAND,
    SITUATIONAL_TIER_MULTI_DAY,
})

SITUATIONAL_TIER_TTL_HOURS: dict[str, int] = {
    SITUATIONAL_TIER_EPHEMERAL_PROGRESS: EPHEMERAL_PROGRESS_TTL_HOURS,
    SITUATIONAL_TIER_SAME_DAY_ERRAND: SAME_DAY_ERRAND_TTL_HOURS,
    SITUATIONAL_TIER_MULTI_DAY: MULTI_DAY_SITUATIONAL_TTL_HOURS,
}

# Slot freshness and open-loop guards
CURRENT_WINDOW_MAX_AGE_HOURS = 6.0
OPEN_LOOP_FORBIDDEN_MEMORY_TYPES: frozenset[str] = frozenset({
    "image_observation",
    "user_profile",
})

# Legacy image_observation retirement migration
LEGACY_IMAGE_OBSERVATION_MIGRATION_KEY = "maintenance.legacy_image_observation_retire_v1"
LEGACY_IMAGE_OBSERVATION_MIGRATION_VERSION = "v1"
LEGACY_IMAGE_OBSERVATION_MIN_AGE_HOURS = 24.0
LEGACY_IMAGE_OBSERVATION_TTL_DAYS = 7

# Rendered temporal staleness guard
SITUATIONAL_STALENESS_GUARD_HOURS = 12.0
LATE_NIGHT_START_HOUR = 0
LATE_NIGHT_END_HOUR = 6
DAYTIME_ERRAND_START_HOUR = 6
DAYTIME_ERRAND_END_HOUR = 22
TEMPORAL_STALENESS_GUARD = "[已过时效/历史进度，勿当作正在进行]"

# Cross-window completion passthrough under companion_v2_dedup
CROSS_WINDOW_COMPLETION_HOURS = 12
CROSS_WINDOW_COMPLETION_MAX_ITEMS = 3
CROSS_WINDOW_COMPLETION_MAX_CHARS = 360
COMPLETION_SUPERSESSION_LOOKBACK_HOURS = 72.0

# Concise structural aspectual regexes (each strictly <= 4 CJK branches).
_EPHEMERAL_PROGRESS_ASPECT_RE = re.compile(r"(?:正在|正赶|在等|在路上)")
_EPHEMERAL_PROGRESS_STATE_RE = re.compile(r"(?:赶着去|等叫号|排队中|乘车中)")
_EPHEMERAL_PROGRESS_EN_RE = re.compile(
    r"\b(?:on the way|in transit|waiting for|heading to|en route|in line)\b",
    re.IGNORECASE,
)

_MULTI_DAY_FUTURE_RE = re.compile(r"(?:明天|后天|下周|这几天)")
_MULTI_DAY_FUTURE_EN_RE = re.compile(
    r"\b(?:tomorrow|next week|next month|few days|in a few days)\b",
    re.IGNORECASE,
)

_SAME_DAY_ANCHOR_RE = re.compile(r"(?:今天|今晚|今早|今日)")
_SAME_DAY_ERRAND_RE = re.compile(r"(?:复诊|挂号|预约|门诊)")
_SAME_DAY_EN_RE = re.compile(
    r"\b(?:today|tonight|this morning|this afternoon|this evening|appointment)\b",
    re.IGNORECASE,
)

_COMPLETION_VERB_RE = re.compile(r"(?:办完|看完|拿完|做完)")
_COMPLETION_STATE_RE = re.compile(r"(?:已完成|已结束|回到家|到家了)")
_COMPLETION_ERRAND_RE = re.compile(r"(?:拿了药|取了药|续了[^，。；\n]{0,8}药|买完)")
_COMPLETION_EN_RE = re.compile(
    r"\b(?:finished|completed|done with|arrived home|got home|picked up|renewed)\b",
    re.IGNORECASE,
)

_ARRIVED_HOME_RE = re.compile(r"(?:回到家|到家了|在家呢|在家里)")
_ARRIVED_HOME_EN_RE = re.compile(
    r"\b(?:arrived home|got home|back home|at home)\b",
    re.IGNORECASE,
)
_TRANSIT_PROGRESS_RE = re.compile(r"(?:乘车|赶着去|在路上|在等车)")
_TRANSIT_PROGRESS_EN_RE = re.compile(
    r"\b(?:on the way|in transit|heading to|en route|commuting)\b",
    re.IGNORECASE,
)
_MEDICAL_RESOLUTION_RE = re.compile(r"(?:拿了药|取了药|续了[^，。；\n]{0,8}药|复诊完)")

# Structural non-domain filler stripped before bigram overlap checks.
_DAYPART_FILLER_RE = re.compile(r"(?:上午|中午|下午|晚上)")
_ASPECT_FILLER_RE = re.compile(r"(?:已经|刚才|现在|自己)")
_META_FILLER_RE = re.compile(r"(?:表示|进展|进度|时候)")

_LEGACY_IMAGE_PREFIX_RE = re.compile(r"^(?:用户本轮(?:图片|图像)视觉摘要|图片视觉摘要)\s*[:：]\s*")
_DATED_IMAGE_PREFIX_RE = re.compile(r"^\[(?:\d{4}-\d{2}-\d{2}\s+)?历史图片摘要\]")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_TOKEN_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_TOKEN_ALNUM_RE = re.compile(r"[a-z0-9]{3,}")


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or datetime into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = clean_text(value, 96)
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def memory_anchor_utc(
    memory: Any,
    *,
    allow_updated_fallback: bool = True,
) -> datetime | None:
    """Resolve the best chronological anchor timestamp for a memory record."""
    fields = ("occurred_at", "created_at", "updated_at") if allow_updated_fallback else ("occurred_at", "created_at")
    for field_name in fields:
        parsed = parse_utc_timestamp(getattr(memory, field_name, ""))
        if parsed is not None:
            return parsed
    return None


def normalize_situational_tier(raw: Any) -> str:
    text = clean_text(raw, 40).lower().replace("-", "_").replace(" ", "_")
    return text if text in SITUATIONAL_TIERS else ""


def is_ephemeral_progress_text(text: Any) -> bool:
    """Return True when text expresses a live in-progress transit/queue/on-the-way state."""
    cleaned = clean_text(text, 400)
    if not cleaned:
        return False
    return bool(
        _EPHEMERAL_PROGRESS_ASPECT_RE.search(cleaned)
        or _EPHEMERAL_PROGRESS_STATE_RE.search(cleaned)
        or _EPHEMERAL_PROGRESS_EN_RE.search(cleaned)
    )


def _has_future_iso_date(text: str, *, reference_local_date: date) -> bool:
    for match in _ISO_DATE_RE.finditer(text):
        try:
            parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            continue
        if parsed > reference_local_date:
            return True
    return False


def classify_situational_tier(
    assertion_or_text: Any,
    *,
    qualifier: str = "",
    now_utc: datetime | None = None,
    local_timezone: tzinfo | None = None,
) -> str:
    """Classify a situational assertion into ephemeral_progress (8h), same_day_errand (24h), or multi_day_situational (5d)."""
    explicit_tier = ""
    text = ""
    if isinstance(assertion_or_text, dict):
        explicit_tier = (
            normalize_situational_tier(assertion_or_text.get("situational_tier"))
            or normalize_situational_tier(assertion_or_text.get("durability"))
        )
        if explicit_tier:
            return explicit_tier
        val = clean_text(assertion_or_text.get("value") or assertion_or_text.get("content"), 320)
        qual = clean_text(qualifier or assertion_or_text.get("qualifier"), 120)
        text = f"{qual} {val}".strip()
    else:
        text = f"{clean_text(qualifier, 120)} {clean_text(assertion_or_text, 320)}".strip()

    if not text:
        return SITUATIONAL_TIER_MULTI_DAY

    if is_ephemeral_progress_text(text):
        return SITUATIONAL_TIER_EPHEMERAL_PROGRESS

    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = local_timezone or local_tz()
    ref_local_date = now.astimezone(tz).date()
    if (
        _MULTI_DAY_FUTURE_RE.search(text)
        or _MULTI_DAY_FUTURE_EN_RE.search(text)
        or _has_future_iso_date(text, reference_local_date=ref_local_date)
    ):
        return SITUATIONAL_TIER_MULTI_DAY

    if (
        _SAME_DAY_ANCHOR_RE.search(text)
        or _SAME_DAY_ERRAND_RE.search(text)
        or _SAME_DAY_EN_RE.search(text)
    ):
        return SITUATIONAL_TIER_SAME_DAY_ERRAND

    return SITUATIONAL_TIER_MULTI_DAY


def situational_ttl_hours_for_tier(tier: str) -> int:
    normalized = normalize_situational_tier(tier) or SITUATIONAL_TIER_MULTI_DAY
    return SITUATIONAL_TIER_TTL_HOURS[normalized]


def is_completion_fact(text: Any, *, metadata: dict[str, Any] | None = None) -> bool:
    """Return True when text reports a completed/resolved state rather than ongoing progress."""
    if isinstance(metadata, dict):
        res_state = clean_text(metadata.get("resolution_state"), 32).lower()
        if res_state in {"completed", "resolved"}:
            return True
    cleaned = clean_text(text, 500)
    if not cleaned:
        return False
    # Mixed clauses like "已完成签到并在等叫号" are still actively waiting/in-progress.
    if is_ephemeral_progress_text(cleaned):
        return False
    return bool(
        _COMPLETION_VERB_RE.search(cleaned)
        or _COMPLETION_STATE_RE.search(cleaned)
        or _COMPLETION_ERRAND_RE.search(cleaned)
        or _COMPLETION_EN_RE.search(cleaned)
    )


def _substantive_tokens(text: Any) -> set[str]:
    cleaned = clean_text(text, 500).lower()
    if not cleaned:
        return set()
    cleaned = _ISO_DATE_RE.sub(" ", cleaned)
    for pattern in (
        _DAYPART_FILLER_RE,
        _ASPECT_FILLER_RE,
        _META_FILLER_RE,
        _EPHEMERAL_PROGRESS_ASPECT_RE,
        _SAME_DAY_ANCHOR_RE,
        _MULTI_DAY_FUTURE_RE,
        _COMPLETION_VERB_RE,
        _COMPLETION_STATE_RE,
    ):
        cleaned = pattern.sub(" ", cleaned)
    tokens: set[str] = set()
    for run in _TOKEN_CJK_RUN_RE.findall(cleaned):
        if len(run) == 2:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    for word in _TOKEN_ALNUM_RE.findall(cleaned):
        if not word.isdigit():
            tokens.add(word)
    return tokens


def assertion_matches_completion(
    candidate: MemoryRecord,
    completion_text: str,
    *,
    completion_dimension: str = "",
    completion_occurred_at: datetime | None = None,
) -> bool:
    """Decide whether an active situational assertion is resolved by a later completion fact."""
    if clean_text(candidate.memory_type, 40).lower() != "assertion":
        return False
    if clean_text(candidate.lifecycle, 40).lower() == "stable_memory":
        return False
    meta = candidate.metadata if isinstance(candidate.metadata, dict) else {}
    tags = {clean_text(t, 64).lower() for t in (candidate.tags or [])}
    durability = clean_text(getattr(candidate, "durability", ""), 24).lower()
    is_situational = (
        clean_text(candidate.lifecycle, 40).lower() == "short_term_candidate"
        or "short_term_situational" in tags
        or clean_text(meta.get("assertion_durability"), 24).lower() == "situational"
        or durability in {"ephemeral", "short"}
    )
    if not is_situational:
        return False

    cand_text = clean_text(candidate.content, 400)
    comp_text = clean_text(completion_text, 400)
    if not cand_text or not comp_text:
        return False
    if not is_completion_fact(comp_text):
        return False

    cand_tier = (
        normalize_situational_tier(meta.get("situational_tier"))
        or classify_situational_tier(cand_text)
    )
    cand_is_in_progress = (
        cand_tier == SITUATIONAL_TIER_EPHEMERAL_PROGRESS or is_ephemeral_progress_text(cand_text)
    )
    # Never supersede an already-completed fact unless it was an active errand/progress row.
    if is_completion_fact(cand_text) and not cand_is_in_progress:
        return False

    cand_anchor = memory_anchor_utc(candidate, allow_updated_fallback=False)
    age_delta_hours: float | None = None
    if cand_anchor is not None and completion_occurred_at is not None:
        delta_sec = (completion_occurred_at - cand_anchor).total_seconds()
        # Only supersede earlier (or near-simultaneous within 5m skew) assertions within lookback.
        if delta_sec < -300.0:
            return False
        age_delta_hours = max(0.0, delta_sec / 3600.0)
        if age_delta_hours > COMPLETION_SUPERSESSION_LOOKBACK_HOURS:
            return False

    # 1. Substantive topic/domain token overlap (domain-agnostic via CJK bigrams & terms).
    cand_tokens = _substantive_tokens(cand_text)
    comp_tokens = _substantive_tokens(comp_text)
    if cand_tokens and comp_tokens and (cand_tokens & comp_tokens):
        return True

    # 2. Arrival home resolves active same-day transit progress ("正在乘车中"/"在路上").
    if cand_is_in_progress and (age_delta_hours is None or age_delta_hours <= 18.0):
        arrived_home = bool(_ARRIVED_HOME_RE.search(comp_text) or _ARRIVED_HOME_EN_RE.search(comp_text))
        is_transit = bool(_TRANSIT_PROGRESS_RE.search(cand_text) or _TRANSIT_PROGRESS_EN_RE.search(cand_text))
        if arrived_home and is_transit:
            return True

    # 3. Same health dimension / medical resolution resolves active same-day health queue/errand progress.
    cand_dim = clean_text(meta.get("profile_dimension"), 40).lower()
    comp_dim = clean_text(completion_dimension, 40).lower()
    if (
        cand_is_in_progress
        and (age_delta_hours is None or age_delta_hours <= 24.0)
        and cand_dim == "health"
        and (comp_dim == "health" or bool(_MEDICAL_RESOLUTION_RE.search(comp_text)))
    ):
        return True

    return False


# ---------------------------------------------------------------------------
# Slot freshness & open-loop type guards
# ---------------------------------------------------------------------------

def is_forbidden_open_loop_type(memory_type: Any) -> bool:
    return clean_text(memory_type, 80).lower() in OPEN_LOOP_FORBIDDEN_MEMORY_TYPES


def is_current_window_fresh(
    memory: Any,
    ctx: SessionContext | None = None,
    *,
    max_age_hours: float = CURRENT_WINDOW_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
) -> bool:
    """Hard recency gate for placing a memory into the ``current_window`` slot."""
    ctx_msg_id = clean_text(getattr(ctx, "message_id", ""), 120) if ctx is not None else ""
    mem_msg_id = clean_text(getattr(memory, "message_id", ""), 120)
    if ctx_msg_id and mem_msg_id and ctx_msg_id == mem_msg_id:
        return True

    anchor = memory_anchor_utc(memory, allow_updated_fallback=True)
    if anchor is None:
        # Image observations without a valid recent timestamp never enter current_window.
        mem_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
        if mem_type == "image_observation":
            return False
        return clean_text(getattr(memory, "lifecycle", ""), 40).lower() != "stable_memory"

    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age_hours = (now - anchor).total_seconds() / 3600.0
    return age_hours <= float(max_age_hours)


# ---------------------------------------------------------------------------
# Aged image_observation prefix rewrite & one-time retirement migration
# ---------------------------------------------------------------------------

def rewrite_aged_image_observation_text(
    text: Any,
    *,
    occurred_at: str = "",
    created_at: str = "",
    local_timezone: tzinfo | None = None,
) -> str:
    """Replace misleading '用户本轮图片视觉摘要：' prefix with dated '[YYYY-MM-DD 历史图片摘要]'."""
    raw = str(text or "")
    stripped = raw.strip()
    if not stripped or _DATED_IMAGE_PREFIX_RE.match(stripped):
        return raw
    match = _LEGACY_IMAGE_PREFIX_RE.match(stripped)
    if not match:
        return raw
    body = stripped[match.end() :].lstrip()
    anchor = parse_utc_timestamp(occurred_at) or parse_utc_timestamp(created_at)
    tz = local_timezone or local_tz()
    date_prefix = f"[{anchor.astimezone(tz).strftime('%Y-%m-%d')} 历史图片摘要]" if anchor is not None else "[历史图片摘要]"
    return f"{date_prefix} {body}".strip()


def should_rewrite_rendered_image_observation(
    memory: Any,
    *,
    min_age_hours: float = CURRENT_WINDOW_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
) -> bool:
    mem_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
    content = str(getattr(memory, "content", "") or "")
    if mem_type != "image_observation" and not _LEGACY_IMAGE_PREFIX_RE.match(content.strip()):
        return False
    anchor = memory_anchor_utc(memory, allow_updated_fallback=False)
    if anchor is None:
        return True
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return ((now - anchor).total_seconds() / 3600.0) >= float(min_age_hours)


# ---------------------------------------------------------------------------
# Rendered temporal staleness guard
# ---------------------------------------------------------------------------

def is_situational_progress_memory(memory: Any) -> bool:
    lifecycle = clean_text(getattr(memory, "lifecycle", ""), 40).lower()
    if lifecycle == "short_term_candidate":
        return True
    tags = {clean_text(t, 64).lower() for t in (getattr(memory, "tags", None) or [])}
    if tags & {
        "short_term_situational",
        SITUATIONAL_TIER_EPHEMERAL_PROGRESS,
        SITUATIONAL_TIER_SAME_DAY_ERRAND,
        SITUATIONAL_TIER_MULTI_DAY,
    }:
        return True
    meta = getattr(memory, "metadata", None)
    if isinstance(meta, dict):
        if clean_text(meta.get("profile_state"), 40).lower() == "short_term_active":
            return True
        if clean_text(meta.get("assertion_durability"), 24).lower() == "situational":
            return True
        if normalize_situational_tier(meta.get("situational_tier")):
            return True
    mem_type = clean_text(getattr(memory, "memory_type", ""), 40).lower()
    durability = clean_text(getattr(memory, "durability", ""), 24).lower()
    return mem_type == "assertion" and durability in {"ephemeral", "short"}


def temporal_staleness_guard(
    memory: Any,
    *,
    now_utc: datetime | None = None,
    local_timezone: tzinfo | None = None,
    max_fresh_hours: float = SITUATIONAL_STALENESS_GUARD_HOURS,
) -> str:
    """Return explicit staleness guard tag when rendering stale situational/daytime progress."""
    if not is_situational_progress_memory(memory):
        return ""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    valid_to = parse_utc_timestamp(getattr(memory, "valid_to", ""))
    if valid_to is not None and now >= valid_to:
        return TEMPORAL_STALENESS_GUARD
    anchor = memory_anchor_utc(memory, allow_updated_fallback=False)
    if anchor is None:
        return ""
    age_hours = (now - anchor).total_seconds() / 3600.0
    if age_hours >= float(max_fresh_hours):
        return TEMPORAL_STALENESS_GUARD
    tz = local_timezone or local_tz()
    now_local = now.astimezone(tz)
    anchor_local = anchor.astimezone(tz)
    is_late_night = LATE_NIGHT_START_HOUR <= now_local.hour < LATE_NIGHT_END_HOUR
    is_daytime_anchor = DAYTIME_ERRAND_START_HOUR <= anchor_local.hour < DAYTIME_ERRAND_END_HOUR
    if is_late_night and is_daytime_anchor and age_hours >= 2.0:
        return TEMPORAL_STALENESS_GUARD
    return ""


# ---------------------------------------------------------------------------
# Cross-window completion formatting
# ---------------------------------------------------------------------------

def format_cross_window_completion_context(
    entries: list[dict[str, Any]],
    *,
    hours: int = CROSS_WINDOW_COMPLETION_HOURS,
    max_items: int = CROSS_WINDOW_COMPLETION_MAX_ITEMS,
    max_chars: int = CROSS_WINDOW_COMPLETION_MAX_CHARS,
    local_timezone: tzinfo | None = None,
) -> str:
    """Format compact cross-window completion / state-resolution facts."""
    if not entries:
        return ""
    tz = local_timezone or local_tz()
    deduped: list[dict[str, Any]] = []
    seen_norms: list[str] = []
    for item in entries:
        text = clean_text(item.get("text"), 110)
        if not text:
            continue
        norm = re.sub(r"\s+", "", text).lower()
        if any(norm == prev or norm in prev or prev in norm for prev in seen_norms):
            continue
        seen_norms.append(norm)
        deduped.append(item)
        if len(deduped) >= max(1, int(max_items)):
            break
    if not deduped:
        return ""
    deduped.sort(key=lambda x: x.get("occurred_at") or datetime.min.replace(tzinfo=timezone.utc))
    header = (
        f"方向：近期群聊状态完结补充（近 {int(hours)} 小时）；"
        "仅含当前用户已确认完结/落地的状态事实，用于避免重复催促。"
    )
    parts = [header]
    for item in deduped:
        dt = item.get("occurred_at")
        time_prefix = dt.astimezone(tz).strftime("%H:%M") if isinstance(dt, datetime) else ""
        speaker = clean_text(item.get("speaker") or "当前用户", 24)
        snippet = clean_text(item.get("text"), 110)
        parts.append(f"{time_prefix} {speaker}：{snippet}".strip())
    return clean_text(" | ".join(parts), max_chars)


# ---------------------------------------------------------------------------
# Bounded SQLite helpers shared by MemoryStore (monolith & split storage)
# ---------------------------------------------------------------------------

def retire_legacy_image_observations_in_conn(
    store: Any,
    *,
    min_age_hours: float = LEGACY_IMAGE_OBSERVATION_MIN_AGE_HOURS,
    ttl_days: int = LEGACY_IMAGE_OBSERVATION_TTL_DAYS,
    force: bool = False,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """One-time idempotent maintenance pass demoting aged legacy image_observation rows."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")
    migrated = 0
    scanned = 0
    with store._lock:
        if not force:
            marker_row = store._conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?",
                (LEGACY_IMAGE_OBSERVATION_MIGRATION_KEY,),
            ).fetchone()
            if marker_row is not None and clean_text(marker_row["value"], 40) == LEGACY_IMAGE_OBSERVATION_MIGRATION_VERSION:
                return {
                    "ok": True,
                    "skipped": True,
                    "scanned": 0,
                    "migrated": 0,
                    "marker": LEGACY_IMAGE_OBSERVATION_MIGRATION_VERSION,
                }
        with store._transaction_sync():
            rows = store._conn.execute(
                """
                SELECT * FROM memories
                WHERE memory_type='image_observation'
                  AND lifecycle='current_window'
                """
            ).fetchall()
            scanned = len(rows)
            for row in rows:
                record = MemoryRecord.from_row(row)
                anchor = memory_anchor_utc(record, allow_updated_fallback=False)
                if anchor is None:
                    continue
                age_hours = (now - anchor).total_seconds() / 3600.0
                if age_hours <= float(min_age_hours):
                    continue
                meta = dict(record.metadata) if isinstance(record.metadata, dict) else {}
                meta["legacy_image_observation_retired"] = True
                meta["legacy_image_prev_lifecycle"] = record.lifecycle
                meta["legacy_image_retired_at"] = now_iso
                canonical = meta.get("canonical_summary")
                if isinstance(canonical, str) and canonical.strip():
                    meta["canonical_summary"] = rewrite_aged_image_observation_text(
                        canonical,
                        occurred_at=record.occurred_at,
                        created_at=record.created_at,
                    )
                record.lifecycle = "short_term_candidate"
                record.durability = "ephemeral"
                if not clean_text(record.valid_to, 80):
                    record.valid_to = (anchor + timedelta(days=max(1, int(ttl_days)))).isoformat(
                        timespec="seconds"
                    )
                record.content = rewrite_aged_image_observation_text(
                    record.content,
                    occurred_at=record.occurred_at,
                    created_at=record.created_at,
                )
                record.metadata = meta
                record.updated_at = now_iso
                record.content_fingerprint = ""
                record.ensure_defaults()
                store._conn.execute(
                    """
                    UPDATE memories
                    SET lifecycle=?, durability=?, valid_to=?, content=?, metadata=?,
                        content_fingerprint=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        record.lifecycle,
                        record.durability,
                        record.valid_to,
                        record.content,
                        json_dumps(record.metadata),
                        record.content_fingerprint,
                        record.updated_at,
                        record.id,
                    ),
                )
                store._conn.execute(
                    "DELETE FROM memory_embeddings WHERE memory_id=?",
                    (record.id,),
                )
                migrated += 1
            store._conn.execute(
                """
                INSERT INTO schema_metadata(key, value, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (
                    LEGACY_IMAGE_OBSERVATION_MIGRATION_KEY,
                    LEGACY_IMAGE_OBSERVATION_MIGRATION_VERSION,
                    now_iso,
                ),
            )
    if migrated:
        cache = getattr(store, "_embedding_candidate_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        if hasattr(store, "_embedding_candidate_cache_revision"):
            store._embedding_candidate_cache_revision = ""
    return {
        "ok": True,
        "skipped": False,
        "scanned": scanned,
        "migrated": migrated,
        "marker": LEGACY_IMAGE_OBSERVATION_MIGRATION_VERSION,
    }


def supersede_completed_situational_assertions_in_conn(
    store: Any,
    *,
    owner_bot_id: str,
    platform: str,
    subject_id: str,
    completion_text: str,
    persona_id: str = "",
    completion_dimension: str = "",
    completion_memory_id: str = "",
    completion_occurred_at: str = "",
    source_scope: str = "",
) -> list[str]:
    """Expire/supersede matching active situational assertions across private & group scopes."""
    owner_clean = clean_text(owner_bot_id, 120)
    platform_clean = clean_text(platform, 80).lower()
    subject_clean = clean_text(subject_id, 120)
    comp_text = clean_text(completion_text, 400)
    persona_clean = normalize_persona_id(persona_id)
    comp_mem_id = clean_text(completion_memory_id, 120)
    if not owner_clean or not platform_clean or not subject_clean or not comp_text:
        return []
    if not is_completion_fact(comp_text):
        return []

    comp_dt = parse_utc_timestamp(completion_occurred_at) or datetime.now(timezone.utc)
    now_iso = utc_now()
    env = ScopeEnvelope.from_fields(
        owner_bot_id=owner_clean,
        persona_id=persona_clean,
        scope=clean_text(source_scope, 32) or "private",
        platform=platform_clean,
    )
    superseded_ids: list[str] = []
    with store._lock:
        with store._transaction_sync():
            rows = store._conn.execute(
                """
                SELECT * FROM memories
                WHERE memory_type='assertion'
                  AND lifecycle='short_term_candidate'
                  AND validity_status='active'
                  AND owner_bot_id=?
                  AND lower(platform)=?
                  AND subject_kind='user'
                  AND subject_id=?
                  AND scope IN ('private', 'group')
                """,
                (owner_clean, platform_clean, subject_clean),
            ).fetchall()
            for row in rows:
                candidate = MemoryRecord.from_row(row)
                if comp_mem_id and candidate.id == comp_mem_id:
                    continue
                if not env.persona_matches(extract_record_persona_id(dict(row)), exact=True):
                    continue
                if not assertion_matches_completion(
                    candidate,
                    comp_text,
                    completion_dimension=completion_dimension,
                    completion_occurred_at=comp_dt,
                ):
                    continue
                cand_meta = dict(candidate.metadata) if isinstance(candidate.metadata, dict) else {}
                cand_meta["profile_state"] = "superseded"
                if comp_mem_id:
                    cand_meta["superseded_by"] = comp_mem_id
                    cand_meta["assertion_superseded_by"] = comp_mem_id
                cand_meta["assertion_superseded_at"] = now_iso
                cand_meta["assertion_superseded_reason"] = (
                    "cross_scope_completion"
                    if source_scope and clean_text(candidate.scope, 32).lower() != clean_text(source_scope, 32).lower()
                    else "completion_supersession"
                )
                candidate.metadata = cand_meta
                candidate.lifecycle = "archived"
                candidate.validity_status = "superseded"
                if not clean_text(candidate.valid_from, 80):
                    candidate.valid_from = (
                        clean_text(candidate.occurred_at, 80)
                        or clean_text(candidate.created_at, 80)
                        or now_iso
                    )
                candidate.valid_to = now_iso
                candidate.updated_at = now_iso
                store._write_memory_record_sync(candidate)
                store._conn.execute(
                    "DELETE FROM memory_embeddings WHERE memory_id=?",
                    (candidate.id,),
                )
                store._conn.execute(
                    "UPDATE review_queue SET status='superseded', updated_at=? "
                    "WHERE memory_id=? AND status='pending'",
                    (now_iso, candidate.id),
                )
                superseded_ids.append(candidate.id)
    if superseded_ids:
        cache = getattr(store, "_embedding_candidate_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        if hasattr(store, "_embedding_candidate_cache_revision"):
            store._embedding_candidate_cache_revision = ""
    return superseded_ids


def list_recent_group_completion_memories_in_conn(
    store: Any,
    *,
    owner_bot_id: str,
    platform: str,
    subject_id: str,
    since_at: str,
    persona_id: str = "",
    excluded_group_ids: tuple[str, ...] = (),
    denied_group_ids: set[str] | frozenset[str] = frozenset(),
    limit: int = 24,
) -> list[dict[str, Any]]:
    """List recent group-scope completion facts from memories for a user within the last N hours."""
    owner_clean = clean_text(owner_bot_id, 120)
    platform_clean = clean_text(platform, 80)
    subject_clean = clean_text(subject_id, 120)
    cutoff = parse_utc_timestamp(since_at)
    if not owner_clean or not platform_clean or not subject_clean or cutoff is None:
        return []
    persona_clean = normalize_persona_id(persona_id)
    env = ScopeEnvelope.from_fields(
        owner_bot_id=owner_clean,
        persona_id=persona_clean,
        scope="group",
        platform=platform_clean.lower(),
    )
    blocked_groups = {clean_text(g, 120) for g in (*excluded_group_ids, *denied_group_ids) if clean_text(g, 120)}
    bounded = max(1, min(64, int(limit or 24)))
    with store._lock:
        rows = store._conn.execute(
            """
            SELECT id, memory_type, scope, group_id, session_id, subject_kind, subject_id,
                   content, metadata, occurred_at, created_at
            FROM memories
            WHERE owner_bot_id=?
              AND platform=?
              AND scope='group'
              AND validity_status='active'
              AND lifecycle!='archived'
              AND review_status!='pending'
              AND visibility IN ('group_public', 'shareable')
              AND COALESCE(sensitivity, 'internal') NOT IN ('restricted', 'private', 'high')
              AND (COALESCE(valid_to, '')='' OR julianday(valid_to)>julianday('now'))
              AND memory_type IN ('assertion', 'conversation_summary')
            ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) DESC
            LIMIT ?
            """,
            (owner_clean, platform_clean, bounded),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        gid = clean_text(row["group_id"], 120)
        if not gid or gid in blocked_groups:
            continue
        meta = json_loads(row["metadata"], {})
        if not isinstance(meta, dict):
            meta = {}
        if not env.persona_matches(extract_record_persona_id(meta), allow_legacy_empty=False):
            continue
        anchor = parse_utc_timestamp(row["occurred_at"]) or parse_utc_timestamp(row["created_at"])
        if anchor is None or anchor < cutoff:
            continue
        mtype = clean_text(row["memory_type"], 40).lower()
        if mtype == "assertion":
            if clean_text(row["subject_kind"], 24).lower() != "user" or clean_text(row["subject_id"], 120) != subject_clean:
                continue
            text = clean_text(row["content"], 160)
            if is_completion_fact(text, metadata=meta):
                out.append({"occurred_at": anchor, "speaker": "当前用户", "text": text, "group_id": gid, "session_id": clean_text(row["session_id"], 200)})
            continue
        # For group conversation_summary, extract only facts explicitly attributed to subject_clean.
        key_facts_refs = meta.get("key_facts_with_refs")
        matched_fact = False
        if isinstance(key_facts_refs, list):
            for kf in key_facts_refs:
                if not isinstance(kf, dict):
                    continue
                sids = {clean_text(s, 120) for s in (kf.get("subject_ids") or []) if clean_text(s, 120)}
                if sids != {subject_clean}:
                    continue
                fact_text = clean_text(kf.get("fact"), 160)
                if fact_text and is_completion_fact(fact_text):
                    out.append({"occurred_at": anchor, "speaker": "当前用户", "text": fact_text, "group_id": gid, "session_id": clean_text(row["session_id"], 200)})
                    matched_fact = True
        if not matched_fact and clean_text(row["subject_kind"], 24).lower() == "user" and clean_text(row["subject_id"], 120) == subject_clean:
            summary_text = clean_text(meta.get("canonical_summary") or row["content"], 160)
            if summary_text and is_completion_fact(summary_text):
                out.append({"occurred_at": anchor, "speaker": "当前用户", "text": summary_text, "group_id": gid, "session_id": clean_text(row["session_id"], 200)})
    return out


__all__ = [
    "COMPLETION_SUPERSESSION_LOOKBACK_HOURS",
    "CROSS_WINDOW_COMPLETION_HOURS",
    "CROSS_WINDOW_COMPLETION_MAX_CHARS",
    "CROSS_WINDOW_COMPLETION_MAX_ITEMS",
    "CURRENT_WINDOW_MAX_AGE_HOURS",
    "EPHEMERAL_PROGRESS_TTL_HOURS",
    "LEGACY_IMAGE_OBSERVATION_MIGRATION_KEY",
    "LEGACY_IMAGE_OBSERVATION_MIGRATION_VERSION",
    "LEGACY_IMAGE_OBSERVATION_MIN_AGE_HOURS",
    "LEGACY_IMAGE_OBSERVATION_TTL_DAYS",
    "MULTI_DAY_SITUATIONAL_TTL_HOURS",
    "OPEN_LOOP_FORBIDDEN_MEMORY_TYPES",
    "SAME_DAY_ERRAND_TTL_HOURS",
    "SITUATIONAL_STALENESS_GUARD_HOURS",
    "SITUATIONAL_TIERS",
    "SITUATIONAL_TIER_EPHEMERAL_PROGRESS",
    "SITUATIONAL_TIER_MULTI_DAY",
    "SITUATIONAL_TIER_SAME_DAY_ERRAND",
    "SITUATIONAL_TIER_TTL_HOURS",
    "TEMPORAL_STALENESS_GUARD",
    "assertion_matches_completion",
    "classify_situational_tier",
    "format_cross_window_completion_context",
    "is_completion_fact",
    "is_current_window_fresh",
    "is_ephemeral_progress_text",
    "is_forbidden_open_loop_type",
    "is_situational_progress_memory",
    "list_recent_group_completion_memories_in_conn",
    "memory_anchor_utc",
    "normalize_situational_tier",
    "parse_utc_timestamp",
    "retire_legacy_image_observations_in_conn",
    "rewrite_aged_image_observation_text",
    "should_rewrite_rendered_image_observation",
    "situational_ttl_hours_for_tier",
    "supersede_completed_situational_assertions_in_conn",
    "temporal_staleness_guard",
]

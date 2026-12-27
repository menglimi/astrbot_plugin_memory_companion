"""Pure-domain prospective open-loop & organic relational glossary helpers.

Zero ``astrbot`` imports, zero new SQLite tables, zero keyword/regex wordlists.
All state lives cleanly inside existing ``memories.metadata`` JSON and
window-stable private ``core_memory`` blocks.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .local_time import local_tz
from .models import MemoryRecord, SessionContext, clean_text, json_dumps, utc_now
from .scope_envelope import ScopeEnvelope, extract_record_persona_id, normalize_persona_id
from .sensitive_data import redact_sensitive_text


PLAYFUL_SEED_DEFAULT_TTL = timedelta(days=7)
SOFT_MISS_RETIRE_THRESHOLD = 2
PROACTIVE_OPEN_LOOP_LIMIT = 2
MAX_RELATIONAL_GLOSSARY_ENTRIES = 8
RELATIONAL_GLOSSARY_CORE_LABEL = "双人默契"

OPEN_LOOP_CLOSED_STATUSES = frozenset(
    {"resolved", "closed", "completed", "cancelled", "retired", "superseded", "faded"}
)
ALLOWED_OPEN_LOOP_KINDS = frozenset(
    {"promise", "unfinished_topic", "todo", "emotional_debt"}
)
ALLOWED_OPEN_LOOP_OWNERS = frozenset({"user", "bot", "both"})
ALLOWED_OPEN_LOOP_RECURRENCES = frozenset(
    {"", "once", "daily", "weekly", "situational"}
)
ALLOWED_RELATIONAL_GLOSS_KINDS = frozenset({"shared_code", "warm_wish"})

_ACTION_ALIASES: dict[str, str] = {
    "fulfilled": "resolved",
    "resolved": "resolved",
    "done": "resolved",
    "completed": "resolved",
    "complete": "resolved",
    "soft_miss": "soft_miss",
    "missed": "soft_miss",
    "miss": "soft_miss",
    "skip": "soft_miss",
    "skipped": "soft_miss",
    "cancelled": "cancelled",
    "cancel": "cancelled",
    "veto": "cancelled",
    "vetoed": "cancelled",
    "forget": "cancelled",
    "forgotten": "cancelled",
    "dismiss": "cancelled",
    "dismissed": "cancelled",
    "retired": "retired",
    "retire": "retired",
    "fade": "retired",
    "faded": "retired",
    "superseded": "superseded",
    "supersede": "superseded",
    "replaced": "superseded",
}

_RECURRENCE_DISPLAY: dict[str, str] = {
    "daily": "日常小习惯",
    "weekly": "每周",
    "situational": "看时机",
}


def _record_metadata(record_or_meta: Any) -> dict[str, Any]:
    if isinstance(record_or_meta, Mapping):
        return dict(record_or_meta)
    meta = getattr(record_or_meta, "metadata", None)
    return dict(meta) if isinstance(meta, Mapping) else {}


def parse_iso_moment(value: Any, *, tz=None) -> datetime | None:
    """Parse ISO-8601 date or datetime into timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        target_tz = tz or local_tz()
        parsed = datetime(value.year, value.month, value.day, tzinfo=target_tz)
    else:
        text = clean_text(value, 96)
        if not text:
            return None
        if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
            try:
                day = date.fromisoformat(text)
            except ValueError:
                return None
            target_tz = tz or local_tz()
            parsed = datetime(day.year, day.month, day.day, tzinfo=target_tz)
        else:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz or timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_due_at(value: Any, *, tz=None) -> tuple[date | None, datetime | None]:
    """Parse optional ``due_at`` (``YYYY-MM-DD`` or ISO datetime) in ``tz``."""
    target_tz = tz or local_tz()
    text = clean_text(value, 64)
    if not text:
        return None, None
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None, None
        return day, datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=target_tz)
    # Handle "YYYY-MM-DD HH:MM" / "YYYY-MM-DDTHH:MM..." / with timezone
    candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
            try:
                day = date.fromisoformat(text[:10])
                return day, datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=target_tz)
            except ValueError:
                return None, None
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=target_tz)
    local_dt = dt.astimezone(target_tz)
    return local_dt.date(), local_dt


def parse_open_loop_valid_to(value: Any, *, tz=None) -> datetime | None:
    """Parse an ISO-8601 date or datetime ``valid_to`` into UTC, treating ``YYYY-MM-DD`` as local end-of-day."""
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz or local_tz())
        return dt.astimezone(timezone.utc)
    if isinstance(value, date):
        target_tz = tz or local_tz()
        return datetime(value.year, value.month, value.day, 23, 59, 59, tzinfo=target_tz).astimezone(timezone.utc)
    text = clean_text(value, 96)
    if not text:
        return None
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None
        target_tz = tz or local_tz()
        return datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=target_tz).astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz or local_tz())
    return parsed.astimezone(timezone.utc)


def normalize_open_loop_valid_to(value: Any) -> str:
    """Return cleaned ISO ``valid_to`` string when parseable, else ``""`` (drops malformed text)."""
    text = clean_text(value, 64)
    if not text or parse_open_loop_valid_to(text) is None:
        return ""
    return text


def compute_record_open_loop_valid_to(open_loops: Any) -> str:
    """Compute record-level ``open_loop_valid_to`` only when EVERY open loop carries a valid ISO ``valid_to``."""
    if not isinstance(open_loops, list) or not open_loops:
        return ""
    parsed_pairs: list[tuple[datetime, str]] = []
    for item in open_loops:
        if not isinstance(item, Mapping):
            return ""
        raw_vt = normalize_open_loop_valid_to(item.get("valid_to"))
        dt = parse_open_loop_valid_to(raw_vt) if raw_vt else None
        if dt is None:
            return ""
        parsed_pairs.append((dt, raw_vt))
    if not parsed_pairs:
        return ""
    return max(parsed_pairs, key=lambda pair: pair[0])[1]


def reconcile_preserved_relational_glossary(
    existing_entries: Any,
    new_content: str,
    *,
    existing_content: str = "",
) -> list[dict[str, Any]]:
    """Keep prior structured glossary entries still reflected in edited core-block content."""
    if not isinstance(existing_entries, list):
        return []
    cleaned_new = clean_text(new_content, 4000)
    cleaned_old = clean_text(existing_content, 4000)
    if not cleaned_new or (cleaned_old and cleaned_old == cleaned_new):
        return [dict(item) for item in existing_entries if isinstance(item, Mapping)]
    kept: list[dict[str, Any]] = []
    folded_new = cleaned_new.casefold()
    for item in existing_entries:
        if not isinstance(item, Mapping):
            continue
        sp = clean_text(item.get("surface_phrase"), 60)
        tm = clean_text(item.get("true_meaning"), 120)
        if (sp and sp.casefold() in folded_new) or (tm and tm.casefold() in folded_new):
            kept.append(dict(item))
    return kept


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no", ""}:
            return False
    return default


def canonicalize_open_loop_action(action: Any) -> str:
    """Normalize a lifecycle action name; returns empty string if invalid."""
    raw = clean_text(action, 40).lower().replace("-", "_").replace(" ", "_")
    return _ACTION_ALIASES.get(raw, "")


def get_soft_miss_count(record_or_meta: Any) -> int:
    """Return the effective non-negative soft_miss_count for an open-loop memory."""
    meta = _record_metadata(record_or_meta)
    count = _safe_nonneg_int(meta.get("soft_miss_count"), 0)
    structured = meta.get("open_loops")
    if isinstance(structured, list):
        for item in structured:
            if isinstance(item, Mapping):
                count = max(count, _safe_nonneg_int(item.get("soft_miss_count"), 0))
    return count


def is_playful_seed_open_loop(record_or_meta: Any) -> bool:
    """Return True when an open-loop record represents a 7-day organic playful seed."""
    meta = _record_metadata(record_or_meta)
    if meta.get("playful_seed") is True:
        return True
    structured = meta.get("open_loops")
    if isinstance(structured, list) and structured:
        dict_items = [item for item in structured if isinstance(item, Mapping)]
        if dict_items and all(_safe_bool(item.get("playful_seed"), False) for item in dict_items):
            return True
    return False


def _collect_open_loop_due_values(record_or_meta: Any) -> list[str]:
    meta = _record_metadata(record_or_meta)
    values: list[str] = []
    top_due = clean_text(meta.get("due_at"), 64)
    if top_due:
        values.append(top_due)
    structured = meta.get("open_loops")
    if isinstance(structured, list):
        for item in structured:
            if isinstance(item, Mapping):
                item_due = clean_text(item.get("due_at"), 64)
                if item_due and item_due not in values:
                    values.append(item_due)
    return values


def has_today_or_future_due_at(
    record_or_meta: Any,
    *,
    now: datetime | None = None,
    tz=None,
) -> bool:
    """Return True when the open loop carries a valid today or future ``due_at``."""
    target_tz = tz or local_tz()
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_today = current_utc.astimezone(target_tz).date()
    for raw_due in _collect_open_loop_due_values(record_or_meta):
        due_day, _due_dt = parse_due_at(raw_due, tz=target_tz)
        if due_day is not None and due_day >= local_today:
            return True
    return False


def should_surface_open_loop_for_recency(
    memory: MemoryRecord,
    *,
    now: datetime | None = None,
    tz=None,
    min_age_days: float = 0.5,
) -> bool:
    """Enforce the 0.5-day recency floor EXCEPT on future/today ``due_at`` or overnight crossover.

    Keeps same-day casual unfinished topics from prematurely resurfacing within
    12 hours, while ensuring cross-day/overnight promises (e.g. 23:30 -> 08:00)
    and future-dated commitments (e.g. next week) are never dropped!
    """
    target_tz = tz or local_tz()
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    occurred = clean_text(getattr(memory, "occurred_at", "") or getattr(memory, "created_at", ""), 80)
    if not occurred:
        return True
    occ_utc = parse_iso_moment(occurred, tz=target_tz)
    if occ_utc is None:
        return True
    age_days = (current_utc - occ_utc).total_seconds() / 86400.0
    if age_days >= float(min_age_days):
        return True
    if has_today_or_future_due_at(memory, now=current_utc, tz=target_tz):
        return True
    occ_local_date = occ_utc.astimezone(target_tz).date()
    now_local_date = current_utc.astimezone(target_tz).date()
    return occ_local_date < now_local_date


def normalize_open_loop_entry(
    raw: Mapping[str, Any],
    *,
    allowed_supersedes_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Normalize a single structured open_loop entry with optional Phase A/B fields.

    Preserves lean backward-compatible shape for sparse/weaker-model outputs by
    attaching optional keys only when populated.
    """
    topic = clean_text(raw.get("topic") or raw.get("summary") or raw.get("content"), 120)
    kind = clean_text(raw.get("kind"), 32).lower()
    if kind not in ALLOWED_OPEN_LOOP_KINDS:
        kind = "unfinished_topic"
    owner = clean_text(raw.get("owner"), 24).lower()
    if owner not in ALLOWED_OPEN_LOOP_OWNERS:
        owner = "both"
    due_at = clean_text(raw.get("due_at"), 40)
    surface_phrase = clean_text(raw.get("surface_phrase"), 60)
    true_meaning = clean_text(raw.get("true_meaning"), 120)
    recurrence = clean_text(raw.get("recurrence"), 24).lower()
    if recurrence not in ALLOWED_OPEN_LOOP_RECURRENCES:
        recurrence = ""
    playful_seed = _safe_bool(raw.get("playful_seed"), False)
    valid_to = normalize_open_loop_valid_to(raw.get("valid_to"))
    raw_supersedes = clean_text(raw.get("supersedes_id") or raw.get("supersedes"), 120)
    if allowed_supersedes_ids is not None and raw_supersedes not in allowed_supersedes_ids:
        raw_supersedes = ""
    soft_miss_count = _safe_nonneg_int(raw.get("soft_miss_count"), 0)
    raw_refs = raw.get("refs")
    if isinstance(raw_refs, str):
        raw_refs = [raw_refs]
    refs = (
        list(dict.fromkeys(clean_text(ref, 160) for ref in raw_refs if clean_text(ref, 160)))[:4]
        if isinstance(raw_refs, list)
        else []
    )
    entry: dict[str, Any] = {
        "topic": topic,
        "kind": kind,
        "owner": owner,
        "due_at": due_at,
        "refs": refs,
    }
    if surface_phrase:
        entry["surface_phrase"] = surface_phrase
    if true_meaning:
        entry["true_meaning"] = true_meaning
    if recurrence:
        entry["recurrence"] = recurrence
    if playful_seed:
        entry["playful_seed"] = True
    if raw_supersedes:
        entry["supersedes_id"] = raw_supersedes
    if valid_to:
        entry["valid_to"] = valid_to
    if soft_miss_count > 0:
        entry["soft_miss_count"] = soft_miss_count
    return entry


def normalize_relational_glossary_entry(raw: Any) -> dict[str, Any] | None:
    """Normalize one private relational glossary item (shared code or warm wish)."""
    if not isinstance(raw, Mapping):
        return None
    kind = clean_text(raw.get("kind"), 32).lower()
    if kind not in ALLOWED_RELATIONAL_GLOSS_KINDS:
        kind = "shared_code" if (raw.get("surface_phrase") and raw.get("true_meaning")) else "warm_wish"
    surface_phrase = clean_text(raw.get("surface_phrase"), 60)
    true_meaning = clean_text(raw.get("true_meaning"), 120)
    playful_seed = _safe_bool(raw.get("playful_seed"), False)
    if kind == "shared_code":
        if not surface_phrase or not true_meaning:
            return None
        if surface_phrase.casefold() == true_meaning.casefold():
            return None
    else:
        if not true_meaning and not surface_phrase:
            return None
        if not true_meaning:
            true_meaning = surface_phrase
    raw_refs = raw.get("refs")
    if isinstance(raw_refs, str):
        raw_refs = [raw_refs]
    refs = (
        list(dict.fromkeys(clean_text(ref, 160) for ref in raw_refs if clean_text(ref, 160)))[:4]
        if isinstance(raw_refs, list)
        else []
    )
    out: dict[str, Any] = {
        "surface_phrase": surface_phrase,
        "true_meaning": true_meaning,
        "kind": kind,
        "playful_seed": playful_seed,
        "refs": refs,
    }
    valid_to = normalize_open_loop_valid_to(raw.get("valid_to"))
    if valid_to:
        out["valid_to"] = valid_to
    return out


def extract_structured_open_loop_payload(
    record: MemoryRecord,
    *,
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build canonical structured open-loop payload from a MemoryRecord."""
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    prov = provenance if isinstance(provenance, Mapping) else {}
    raw_loops = meta.get("open_loops")
    normalized_entries: list[dict[str, Any]] = []
    topics: list[str] = []
    if isinstance(raw_loops, list):
        for item in raw_loops[:6]:
            if isinstance(item, Mapping):
                norm = normalize_open_loop_entry(item)
                if norm["topic"]:
                    norm["topic"] = redact_sensitive_text(norm["topic"])
                    if norm.get("surface_phrase"):
                        norm["surface_phrase"] = redact_sensitive_text(norm["surface_phrase"])
                    if norm.get("true_meaning"):
                        norm["true_meaning"] = redact_sensitive_text(norm["true_meaning"])
                    normalized_entries.append(norm)
                    if norm["topic"] not in topics:
                        topics.append(norm["topic"])
            else:
                text = clean_text(redact_sensitive_text(str(item or "")), 100)
                if text and text not in topics:
                    topics.append(text)
    safe_content = clean_text(redact_sensitive_text(str(record.content or "")), 300)
    topic_summary = clean_text("；".join(topics), 160) if topics else clean_text(safe_content, 160)

    primary = normalized_entries[0] if normalized_entries else {}
    kind = clean_text(primary.get("kind") or meta.get("open_loop_kind"), 32).lower()
    if kind not in ALLOWED_OPEN_LOOP_KINDS:
        kind = "promise" if clean_text(record.memory_type, 40).lower() == "promise" else "unfinished_topic"
    owner = clean_text(primary.get("owner") or meta.get("open_loop_owner"), 24).lower()
    if owner not in ALLOWED_OPEN_LOOP_OWNERS:
        owner = "both"
    due_at = clean_text(primary.get("due_at") or meta.get("due_at"), 40)
    surface_phrase = clean_text(
        redact_sensitive_text(str(primary.get("surface_phrase") or meta.get("surface_phrase") or "")),
        60,
    )
    true_meaning = clean_text(
        redact_sensitive_text(str(primary.get("true_meaning") or meta.get("true_meaning") or "")),
        120,
    )
    recurrence = clean_text(primary.get("recurrence") or meta.get("recurrence"), 24).lower()
    if recurrence not in ALLOWED_OPEN_LOOP_RECURRENCES:
        recurrence = ""
    playful_seed = is_playful_seed_open_loop(record)
    soft_miss_count = get_soft_miss_count(record)
    valid_to = clean_text(
        primary.get("valid_to")
        or meta.get("open_loop_valid_to")
        or getattr(record, "valid_to", "")
        or meta.get("expires_at"),
        64,
    )
    supersedes_id = clean_text(
        primary.get("supersedes_id")
        or meta.get("supersedes_id")
        or getattr(record, "supersedes_id", ""),
        120,
    )
    subject = getattr(record, "subject", None)
    obj = getattr(record, "object", None)
    fallback_user = (
        getattr(subject, "id", "")
        if getattr(subject, "kind", "") == "user"
        else (getattr(obj, "id", "") if getattr(obj, "kind", "") == "user" else "")
    )
    owner_bot = clean_text(getattr(record, "owner_bot_id", ""), 120)
    occurred_at = clean_text(record.occurred_at or record.created_at, 40)

    return {
        "memory_id": clean_text(record.id, 120),
        "topic": topic_summary,
        "kind": kind,
        "owner": owner,
        "due_at": due_at,
        "surface_phrase": surface_phrase,
        "true_meaning": true_meaning,
        "recurrence": recurrence,
        "playful_seed": playful_seed,
        "soft_miss_count": soft_miss_count,
        "valid_to": valid_to,
        "supersedes_id": supersedes_id,
        "occurred_at": occurred_at,
        "session_id": clean_text(record.session_id, 200),
        "source_user_id": clean_text(prov.get("user_id") or fallback_user, 120),
        "source_bot_id": clean_text(prov.get("owner_bot_id", owner_bot), 120),
        "source_original_bot_id": owner_bot,
        "content": safe_content,
        "open_loops": normalized_entries,
    }


def format_open_loop_linkage_text(
    payload: Mapping[str, Any],
    *,
    max_chars: int = 360,
) -> str:
    """Format a warm, backward-compatible text summary for linkage ``items``."""
    playful_seed = bool(payload.get("playful_seed"))
    tag = "[随口小念头]" if playful_seed else "[未完约定]"
    topic = clean_text(payload.get("topic") or payload.get("content"), 180)
    if not topic:
        return ""
    parts: list[str] = [f"{tag} {topic}"]
    surface = clean_text(payload.get("surface_phrase"), 60)
    meaning = clean_text(payload.get("true_meaning"), 120)
    if surface and meaning:
        parts.append(f"（暗号「{surface}」↔「{meaning}」，可直说也可顺口玩梗）")
    due_at = clean_text(payload.get("due_at"), 40)
    if due_at:
        parts.append(f"时间：{due_at}")
    recurrence = clean_text(payload.get("recurrence"), 24).lower()
    rec_label = _RECURRENCE_DISPLAY.get(recurrence, "")
    if rec_label:
        parts.append(f"节奏：{rec_label}")
    misses = _safe_nonneg_int(payload.get("soft_miss_count"), 0)
    if misses > 0:
        parts.append(f"已顺其自然跳过{misses}次")
    text = "；".join(parts)
    return text[:max_chars] if max_chars > 0 else text


def rank_open_loops_for_proactive(
    items: list[tuple[MemoryRecord, dict[str, Any]]],
    *,
    now: datetime | None = None,
    tz=None,
    limit: int = PROACTIVE_OPEN_LOOP_LIMIT,
) -> list[tuple[MemoryRecord, dict[str, Any]]]:
    """Rank eligible open loops (upcoming ``due_at`` first, confirmed before seed) and cap."""
    if not items or limit <= 0:
        return []
    target_tz = tz or local_tz()
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_today = current_utc.astimezone(target_tz).date()

    def _sort_key(pair: tuple[MemoryRecord, dict[str, Any]]) -> tuple[int, int, int, float, str]:
        rec, payload = pair
        due_day, _due_dt = parse_due_at(payload.get("due_at"), tz=target_tz)
        if due_day is not None and due_day >= local_today:
            due_bucket = 0
            days_until = (due_day - local_today).days
        else:
            due_bucket = 1
            days_until = 99999
        seed_rank = 1 if payload.get("playful_seed") else 0
        occ = parse_iso_moment(payload.get("occurred_at"), tz=target_tz)
        occ_ts = -(occ.timestamp()) if occ is not None else 0.0
        return (due_bucket, days_until, seed_rank, occ_ts, clean_text(rec.id, 120))

    ordered = sorted(items, key=_sort_key)
    return ordered[: max(1, int(limit))]


def apply_open_loop_soft_miss(
    metadata: Mapping[str, Any] | None,
    *,
    now_iso: str = "",
    reason: str = "",
    max_misses: int = SOFT_MISS_RETIRE_THRESHOLD,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Increment ``soft_miss_count`` and organically retire once ``>= max_misses``."""
    updated = dict(metadata) if isinstance(metadata, Mapping) else {}
    ts = clean_text(now_iso, 80) or utc_now()
    threshold = max(1, int(max_misses or SOFT_MISS_RETIRE_THRESHOLD))
    new_count = get_soft_miss_count(updated) + 1
    updated["soft_miss_count"] = new_count
    updated["last_soft_miss_at"] = ts
    clean_reason = clean_text(reason, 160)
    if clean_reason:
        updated["last_soft_miss_reason"] = clean_reason

    raw_loops = updated.get("open_loops")
    if isinstance(raw_loops, list):
        mirrored: list[Any] = []
        for entry in raw_loops:
            if isinstance(entry, Mapping):
                copy_entry = dict(entry)
                copy_entry["soft_miss_count"] = new_count
                mirrored.append(copy_entry)
            else:
                mirrored.append(entry)
        updated["open_loops"] = mirrored

    retired = new_count >= threshold
    final_status = "retired" if retired else clean_text(updated.get("open_loop_status"), 32).lower() or "active"
    if retired:
        updated["open_loop_status"] = "retired"
        updated["resolved_at"] = ts
        updated["retired_reason"] = clean_reason or "soft_miss_fade"
    outcome = {
        "action": "soft_miss",
        "status": final_status,
        "soft_miss_count": new_count,
        "retired": retired,
        "resolved_at": clean_text(updated.get("resolved_at"), 80),
        "valid_to": clean_text(updated.get("open_loop_valid_to"), 80),
    }
    return updated, outcome


def apply_open_loop_closure(
    metadata: Mapping[str, Any] | None,
    *,
    status: str = "resolved",
    now_iso: str = "",
    reason: str = "",
    refs: list[str] | None = None,
    superseded_by: str = "",
    valid_to: str = "",
    batch_id: str = "",
    summary_memory_id: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Soft-close, veto/cancel, retire, or supersede an open loop without deleting memory."""
    updated = dict(metadata) if isinstance(metadata, Mapping) else {}
    ts = clean_text(now_iso, 80) or utc_now()
    canonical_status = clean_text(status, 32).lower()
    if canonical_status not in {"resolved", "cancelled", "retired", "superseded"}:
        canonical_status = "resolved"
    updated["resolved_at"] = ts
    updated["open_loop_status"] = canonical_status
    clean_reason = clean_text(reason, 160)
    if clean_reason:
        updated["resolved_reason"] = clean_reason
    clean_sup = clean_text(superseded_by, 120)
    if clean_sup:
        updated["superseded_by"] = clean_sup
    clean_valid_to = normalize_open_loop_valid_to(valid_to)
    if clean_valid_to:
        updated["open_loop_valid_to"] = clean_valid_to
    elif canonical_status in {"cancelled", "superseded", "retired"} and not clean_text(
        updated.get("open_loop_valid_to"), 80
    ):
        updated["open_loop_valid_to"] = ts
    clean_batch = clean_text(batch_id, 120)
    if clean_batch:
        updated["resolved_by_batch_id"] = clean_batch
    clean_summary = clean_text(summary_memory_id, 120)
    if clean_summary:
        updated["resolved_by_memory_id"] = clean_summary
    if refs:
        clean_refs = list(dict.fromkeys(clean_text(r, 160) for r in refs if clean_text(r, 160)))[:6]
        if clean_refs:
            updated["resolved_refs"] = clean_refs
    outcome = {
        "action": canonical_status,
        "status": canonical_status,
        "soft_miss_count": get_soft_miss_count(updated),
        "retired": canonical_status in {"retired", "cancelled", "superseded"},
        "resolved_at": ts,
        "valid_to": clean_text(updated.get("open_loop_valid_to"), 80),
    }
    return updated, outcome


def _glossary_entry_key(entry: Mapping[str, Any]) -> str:
    surface = clean_text(entry.get("surface_phrase"), 60).casefold()
    if surface:
        return f"surface:{surface}"
    meaning = clean_text(entry.get("true_meaning"), 120).casefold()
    return f"meaning:{meaning}"


def render_relational_glossary_block_content(entries: list[dict[str, Any]]) -> str:
    """Render natural, playful, zero-ban lines for a window-stable ``<core_memory>`` block."""
    lines: list[str] = []
    for entry in entries[:MAX_RELATIONAL_GLOSSARY_ENTRIES]:
        kind = clean_text(entry.get("kind"), 32).lower()
        surface = redact_sensitive_text(clean_text(entry.get("surface_phrase"), 60))
        meaning = redact_sensitive_text(clean_text(entry.get("true_meaning"), 120))
        playful_seed = bool(entry.get("playful_seed"))
        if kind == "shared_code" and surface and meaning:
            prefix = "暗号（试探中）" if playful_seed else "暗号"
            lines.append(f"{prefix}「{surface}」↔「{meaning}」（可直说也可顺口玩梗）")
        elif meaning:
            if surface and surface.casefold() != meaning.casefold():
                label = f"「{surface}」↔「{meaning}」"
            else:
                label = f"「{meaning}」"
            if playful_seed:
                lines.append(f"小念头（试探中）：{label}（随心情自然互动）")
            else:
                lines.append(f"小习惯：{label}（随心情自然互动，不打卡）")
    return "\n".join(lines)


def merge_relational_glossary_entries(
    existing_entries: list[dict[str, Any]] | None,
    incoming_entries: list[dict[str, Any]] | None,
    *,
    now_utc: datetime | None = None,
    max_entries: int = MAX_RELATIONAL_GLOSSARY_ENTRIES,
) -> tuple[list[dict[str, Any]], str, str]:
    """Merge relational glossary entries with 7-day organic trial TTL for ``playful_seed``.

    Returns ``(merged_entries, rendered_content, block_valid_to)`` where
    ``block_valid_to`` is ``""`` whenever at least one confirmed durable entry
    exists, or the latest 7-day trial end date when only ``playful_seed`` items
    are present.
    """
    current = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    default_seed_end = (current + PLAYFUL_SEED_DEFAULT_TTL).isoformat(timespec="seconds")

    merged_by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _is_expired_entry(item: Mapping[str, Any]) -> bool:
        raw_vt = clean_text(item.get("valid_to"), 64)
        if not raw_vt:
            return False
        vt_dt = parse_open_loop_valid_to(raw_vt)
        return vt_dt is not None and current >= vt_dt

    for raw in existing_entries or ():
        norm = normalize_relational_glossary_entry(raw)
        if norm is None or _is_expired_entry(norm):
            continue
        key = _glossary_entry_key(norm)
        merged_by_key[key] = norm
        if key not in order:
            order.append(key)

    for raw in incoming_entries or ():
        norm = normalize_relational_glossary_entry(raw)
        if norm is None:
            continue
        if norm["playful_seed"] and not norm.get("valid_to"):
            norm["valid_to"] = default_seed_end
        elif not norm["playful_seed"]:
            norm.pop("valid_to", None)
        key = _glossary_entry_key(norm)
        prev = merged_by_key.get(key)
        # Confirmed entry always upgrades/preserves durability over an older seed.
        if prev is not None and not prev.get("playful_seed") and norm.get("playful_seed"):
            continue
        merged_by_key[key] = norm
        if key in order:
            order.remove(key)
        order.append(key)

    kept_keys = order[-max(1, int(max_entries)) :]
    merged_list = [merged_by_key[key] for key in kept_keys if key in merged_by_key]
    content = render_relational_glossary_block_content(merged_list)

    if not merged_list:
        return [], "", ""
    if any(not item.get("playful_seed") for item in merged_list):
        block_valid_to = ""
    else:
        parsed_ends: list[tuple[datetime, str]] = []
        for item in merged_list:
            raw_end = normalize_open_loop_valid_to(item.get("valid_to"))
            end_dt = parse_open_loop_valid_to(raw_end) if raw_end else None
            if end_dt is not None:
                parsed_ends.append((end_dt, raw_end))
        block_valid_to = max(parsed_ends, key=lambda pair: pair[0])[1] if parsed_ends else default_seed_end
    return merged_list, content, block_valid_to


def record_matches_open_loop_scope_envelope(
    record: MemoryRecord,
    env: ScopeEnvelope,
    *,
    include_legacy_persona: bool = False,
) -> bool:
    """Verify strict ScopeEnvelope bot, conflict, scope, and persona alignment."""
    rec_env = ScopeEnvelope.from_record(record)
    if rec_env.has_attribution_conflict:
        return False
    if env.owner_bot_id and rec_env.owner_bot_id and rec_env.owner_bot_id != env.owner_bot_id:
        return False
    if env.scope and rec_env.scope and rec_env.scope != env.scope:
        return False
    return env.persona_matches(
        extract_record_persona_id(record),
        allow_legacy_empty=include_legacy_persona,
    )


def extract_open_loop_owner_users(record: MemoryRecord) -> tuple[str, ...]:
    """Extract owning private user IDs from entities and summary/record metadata."""
    owners: list[str] = []

    def _add(raw: Any) -> None:
        uid = clean_text(raw, 120)
        if uid and uid not in owners:
            owners.append(uid)

    if getattr(record.subject, "kind", "") == "user":
        _add(getattr(record.subject, "id", ""))
    if getattr(record.object, "kind", "") == "user":
        _add(getattr(record.object, "id", ""))
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    for key in ("user_id", "participant_user_id", "owner_user_id"):
        _add(meta.get(key))
    raw_participants = meta.get("participant_user_ids")
    if isinstance(raw_participants, (list, tuple, set)):
        items = sorted(raw_participants, key=str) if isinstance(raw_participants, set) else raw_participants
        for item in items:
            _add(item)
    return tuple(owners)


def _extract_private_session_user(session_id: str) -> str:
    """Extract private target user ID from a canonical ``<inst>:FriendMessage:<uid>`` UMO."""
    _, sep, tail = clean_text(session_id, 240).partition(":FriendMessage:")
    return clean_text(tail, 120) if sep else ""


def update_open_loop_lifecycle_sync(
    store: Any,
    *,
    memory_id: str,
    action: str,
    session_id: str,
    owner_bot_id: str,
    persona_id: str = "",
    user_id: str = "",
    include_legacy_persona: bool = False,
    allow_legacy_owner: bool = False,
    reason: str = "",
    refs: list[str] | None = None,
    superseded_by: str = "",
    valid_to: str = "",
    max_misses: int = SOFT_MISS_RETIRE_THRESHOLD,
) -> dict[str, Any]:
    """Strictly scoped sync open-loop lifecycle transition on ``MemoryStore``."""
    from .memory_lifecycle import is_open_loop_candidate, is_open_loop_resolved

    canonical_action = canonicalize_open_loop_action(action)
    if not canonical_action:
        return {"ok": False, "code": "invalid_action"}
    clean_mid = clean_text(memory_id, 120)
    clean_sid = clean_text(session_id, 200)
    clean_bot = clean_text(owner_bot_id, 120)
    clean_user = clean_text(user_id, 120)
    clean_persona = normalize_persona_id(persona_id)
    if not clean_mid or not clean_sid or not clean_bot or clean_bot == "self" or not clean_user:
        return {"ok": False, "code": "unauthorized_scope"}

    env = ScopeEnvelope.from_fields(
        owner_bot_id=clean_bot,
        persona_id=clean_persona,
        scope="private",
        session_id=clean_sid,
    )
    now = utc_now()
    outcome: dict[str, Any] = {}
    owner_clause = "owner_bot_id IN (?, '', 'self')" if allow_legacy_owner else "owner_bot_id=?"
    with store._lock:
        with store._transaction_sync():
            row = store._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE id=? AND session_id=? AND {owner_clause}
                  AND scope='private'
                  AND lifecycle!='archived' AND validity_status='active'
                """,
                (clean_mid, clean_sid, clean_bot),
            ).fetchone()
            if row is None:
                return {"ok": False, "code": "not_found", "memory_id": clean_mid}
            record = MemoryRecord.from_row(row)
            if not record_matches_open_loop_scope_envelope(
                record, env, include_legacy_persona=include_legacy_persona
            ):
                return {"ok": False, "code": "unauthorized_scope", "memory_id": clean_mid}
            owner_users = extract_open_loop_owner_users(record)
            if not owner_users:
                rec_session_user = _extract_private_session_user(record.session_id or clean_sid)
                if rec_session_user:
                    owner_users = (rec_session_user,)
            meta_map = record.metadata if isinstance(record.metadata, Mapping) else {}
            explicit_single_owners = tuple(
                uid
                for uid in (
                    record.subject.id if record.subject.kind == "user" else "",
                    record.object.id if record.object.kind == "user" else "",
                    clean_text(meta_map.get("user_id"), 120),
                    clean_text(meta_map.get("participant_user_id"), 120),
                    clean_text(meta_map.get("owner_user_id"), 120),
                )
                if uid
            )
            if any(uid != clean_user for uid in explicit_single_owners):
                return {"ok": False, "code": "unauthorized_scope", "memory_id": clean_mid}
            if owner_users and clean_user not in owner_users:
                return {"ok": False, "code": "unauthorized_scope", "memory_id": clean_mid}
            acl_owner_users = owner_users or (clean_user,)
            for owner_user in acl_owner_users:
                denied = store._conn.execute(
                    """
                    SELECT 1 FROM memory_acl_rules
                    WHERE enabled=1 AND effect='deny'
                      AND owner_scope='private' AND reader_scope='private'
                      AND owner_id=? AND reader_id IN (?, ?)
                    LIMIT 1
                    """,
                    (owner_user, clean_user, owner_user),
                ).fetchone()
                if denied is not None:
                    return {"ok": False, "code": "acl_denied", "memory_id": clean_mid}
            if not is_open_loop_candidate(record):
                return {"ok": False, "code": "not_open_loop", "memory_id": clean_mid}
            if is_open_loop_resolved(record):
                existing_meta = record.metadata if isinstance(record.metadata, dict) else {}
                return {
                    "ok": False,
                    "code": "already_closed",
                    "memory_id": clean_mid,
                    "status": clean_text(existing_meta.get("open_loop_status"), 32) or "resolved",
                    "soft_miss_count": get_soft_miss_count(existing_meta),
                }
            if canonical_action == "soft_miss":
                updated_meta, outcome = apply_open_loop_soft_miss(
                    record.metadata,
                    now_iso=now,
                    reason=reason,
                    max_misses=max_misses,
                )
            else:
                updated_meta, outcome = apply_open_loop_closure(
                    record.metadata,
                    status=canonical_action,
                    now_iso=now,
                    reason=reason,
                    refs=refs,
                    superseded_by=superseded_by,
                    valid_to=valid_to,
                )
            store._conn.execute(
                "UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                (json_dumps(updated_meta), now, clean_mid),
            )
    light_lock = getattr(store, "_record_light_cache_lock", None)
    light_cache = store.__dict__.get("_record_light_cache")
    if light_cache is not None and light_lock is not None:
        with light_lock:
            light_cache.pop(clean_mid, None)
    emb_cache = getattr(store, "_embedding_candidate_cache", None)
    if isinstance(emb_cache, dict):
        emb_cache.clear()
    if hasattr(store, "_embedding_candidate_cache_revision"):
        store._embedding_candidate_cache_revision = ""
    return {"ok": True, "memory_id": clean_mid, **outcome}


async def collect_authorized_open_loop_candidate_ids(
    store: Any,
    scope: Mapping[str, Any],
    *,
    per_member_limit: int = 6,
) -> list[str]:
    """Collect active open-loop candidate IDs across authorized private scope members."""
    lister = getattr(store, "list_active_open_loops", None)
    if not callable(lister) or not isinstance(scope, Mapping):
        return []
    members = scope.get("members")
    persona_id = clean_text(scope.get("persona_id"), 96)
    if not isinstance(members, (list, tuple)) or not persona_id:
        return []
    candidate_ids: list[str] = []
    seen_ids: set[str] = set()
    seen_sessions: set[str] = set()
    for member in members[:8]:
        if not isinstance(member, Mapping):
            continue
        session_id = clean_text(member.get("session_id"), 200)
        identity = member.get("memory_identity") if isinstance(member.get("memory_identity"), Mapping) else {}
        owner_bot_id = clean_text(
            identity.get("owner_bot_id") or member.get("account_id") or member.get("bot_id"),
            120,
        )
        if not session_id or session_id in seen_sessions or not owner_bot_id or owner_bot_id == "self":
            continue
        seen_sessions.add(session_id)
        try:
            rows = await lister(
                session_id=session_id,
                owner_bot_id=owner_bot_id,
                scope="private",
                persona_id=persona_id,
                limit=max(1, min(8, int(per_member_limit))),
            )
        except Exception:
            continue
        for item in rows or ():
            if not isinstance(item, Mapping):
                continue
            mid = clean_text(item.get("memory_id") or item.get("id"), 120)
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                candidate_ids.append(mid)
    return candidate_ids


def select_authorized_open_loop_records(
    records: list[MemoryRecord],
    *,
    provenance_map: Mapping[str, Mapping[str, Any]],
    now: datetime | None = None,
    limit: int = PROACTIVE_OPEN_LOOP_LIMIT,
) -> tuple[list[MemoryRecord], list[dict[str, Any]]]:
    """Filter authorized records to recency-eligible active open loops, capped to ``<= limit``."""
    from .memory_lifecycle import (
        is_open_loop_candidate,
        is_open_loop_resolved,
        open_loop_expired,
    )

    if not records or limit <= 0:
        return [], []
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    eligible: list[tuple[MemoryRecord, dict[str, Any]]] = []
    seen: set[str] = set()
    for rec in records:
        rid = clean_text(getattr(rec, "id", ""), 120)
        if not rid or rid in seen or getattr(rec, "memory_type", "") == "core_memory":
            continue
        if ScopeEnvelope.from_record(rec).has_attribution_conflict:
            continue
        if not is_open_loop_candidate(rec) or is_open_loop_resolved(rec) or open_loop_expired(rec, now=current):
            continue
        if not should_surface_open_loop_for_recency(rec, now=current):
            continue
        payload = extract_structured_open_loop_payload(rec, provenance=provenance_map.get(rid))
        if not payload.get("topic"):
            continue
        seen.add(rid)
        eligible.append((rec, payload))
    ranked = rank_open_loops_for_proactive(eligible, now=current, limit=limit)
    return [pair[0] for pair in ranked], [pair[1] for pair in ranked]


def build_open_loop_linkage_item(
    record: MemoryRecord,
    payload: Mapping[str, Any],
) -> dict[str, str] | None:
    """Build backward-compatible 8-key linkage item dict for an active open loop."""
    content = format_open_loop_linkage_text(payload)
    if not content:
        return None
    return {
        "id": clean_text(payload.get("memory_id") or getattr(record, "id", ""), 120),
        "content": content,
        "occurred_at": clean_text(payload.get("occurred_at"), 40),
        "source": "memory_companion",
        "source_session_id": clean_text(payload.get("session_id"), 200),
        "source_user_id": clean_text(payload.get("source_user_id"), 120),
        "source_bot_id": clean_text(payload.get("source_bot_id"), 120),
        "source_original_bot_id": clean_text(payload.get("source_original_bot_id"), 120),
    }


def collect_summary_open_loop_resolutions(
    payload: Mapping[str, Any] | None,
    active_open_loops: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    summary_memory_id: str = "",
) -> list[dict[str, Any]]:
    """Combine explicit ``resolved_open_loop_ids`` and verified ``supersedes_id`` closures."""
    if not isinstance(payload, Mapping) or not active_open_loops:
        return []
    allowed_loop_ids = {
        clean_text(item.get("memory_id") or item.get("id"), 120)
        for item in active_open_loops
        if isinstance(item, Mapping) and clean_text(item.get("memory_id") or item.get("id"), 120)
    }
    valid_row_ids = {
        clean_text(row.get("id"), 160)
        for row in rows
        if isinstance(row, Mapping) and clean_text(row.get("id"), 160)
    }
    if not allowed_loop_ids or not valid_row_ids:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload.get("resolved_open_loop_ids") or ():
        if not isinstance(item, Mapping):
            continue
        mid = clean_text(item.get("memory_id"), 120)
        refs = item.get("refs")
        if (
            not mid
            or mid in seen
            or mid not in allowed_loop_ids
            or not isinstance(refs, list)
            or not refs
            or not all(clean_text(ref, 160) in valid_row_ids for ref in refs)
        ):
            continue
        seen.add(mid)
        out.append(dict(item))
    for loop in payload.get("open_loops") or ():
        if not isinstance(loop, Mapping):
            continue
        sup_id = clean_text(loop.get("supersedes_id"), 120)
        refs = loop.get("refs")
        if (
            not sup_id
            or sup_id in seen
            or sup_id not in allowed_loop_ids
            or not isinstance(refs, list)
            or not refs
            or not all(clean_text(ref, 160) in valid_row_ids for ref in refs)
        ):
            continue
        seen.add(sup_id)
        out.append(
            {
                "memory_id": sup_id,
                "status": "superseded",
                "superseded_by": clean_text(summary_memory_id, 120),
                "refs": [clean_text(ref, 160) for ref in refs if clean_text(ref, 160)],
            }
        )
    return out


async def consolidate_summary_relational_glossary(
    service: Any,
    ctx: SessionContext,
    entries: list[dict[str, Any]],
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Consolidate verified private shared codes & warm wishes into window-stable ``<core_memory>``."""
    if getattr(ctx, "scope", "") != "private" or not entries:
        return {"ok": False, "code": "empty"}
    cfg = getattr(service, "config", None)
    if cfg is not None and callable(getattr(cfg, "bool", None)):
        if not cfg.bool("core_memory.enabled", True):
            return {"ok": False, "code": "core_memory_disabled"}
    saver = getattr(service, "save_core_memory_block", None)
    store = getattr(service, "store", None)
    if not callable(saver) or store is None:
        return {"ok": False, "code": "unavailable"}
    user_id = clean_text(getattr(ctx, "user_id", ""), 160)
    bot_id = clean_text(
        service._bot_subject_id(ctx) if callable(getattr(service, "_bot_subject_id", None)) else getattr(ctx, "bot_id", ""),
        120,
    ) or "self"
    persona_id = clean_text(getattr(ctx, "persona_id", ""), 120)
    if not user_id:
        return {"ok": False, "code": "missing_user"}
    try:
        try:
            blocks = await store.list_core_memories(limit=1000, include_expired=True)
        except TypeError:
            blocks = await store.list_core_memories(limit=1000)
    except Exception:
        blocks = []
    existing: MemoryRecord | None = None
    for block in blocks or ():
        meta = block.metadata if isinstance(block.metadata, Mapping) else {}
        if (
            clean_text(meta.get("core_label"), 80).casefold() == RELATIONAL_GLOSSARY_CORE_LABEL.casefold()
            and clean_text(meta.get("core_scope"), 24).lower() == "private"
            and clean_text(meta.get("target_id"), 160) == user_id
            and clean_text(meta.get("owner_bot_id") or block.owner_bot_id, 120) == bot_id
            and clean_text(meta.get("persona_id"), 120) == persona_id
        ):
            existing = block
            break
    existing_meta = existing.metadata if (existing is not None and isinstance(existing.metadata, Mapping)) else {}
    if clean_text(existing_meta.get("core_kind"), 32).lower() in {"rule", "boundary"}:
        return {"ok": False, "code": "protected_kind"}
    existing_entries = (
        list(existing_meta.get("relational_glossary") or [])
        if isinstance(existing_meta.get("relational_glossary"), list)
        else []
    )
    merged_entries, content, block_valid_to = merge_relational_glossary_entries(
        existing_entries,
        entries,
        now_utc=now_utc,
    )
    if not merged_entries or not content:
        return {"ok": False, "code": "no_entries"}
    expected_rev = _safe_nonneg_int(existing_meta.get("core_revision"), 0) if existing is not None else 0
    all_seed = all(bool(item.get("playful_seed")) for item in merged_entries)
    return await saver(
        {
            "id": existing.id if existing is not None else "",
            "expected_revision": expected_rev,
            "label": RELATIONAL_GLOSSARY_CORE_LABEL,
            "content": content,
            "kind": "preference",
            "priority": _safe_nonneg_int(existing_meta.get("core_priority"), 72) if existing is not None else 72,
            "enabled": True,
            "scope": "private",
            "target_id": user_id,
            "target_name": clean_text(getattr(ctx, "user_name", ""), 80),
            "bot_id": bot_id,
            "persona_id": persona_id,
            "platform": clean_text(getattr(ctx, "platform", ""), 80),
            "session_id": "",
            "valid_from": "",
            "valid_to": block_valid_to,
            "managed_by": "relational_glossary",
            "extra_metadata": {
                "relational_glossary": merged_entries,
                "playful_seed": all_seed,
            },
        }
    )


async def execute_linkage_open_loop_lifecycle(
    linkage: Any,
    request: Any,
) -> dict[str, Any]:
    """Execute a strictly ACL-scoped open-loop lifecycle action over companion linkage."""
    from .companion_linkage import _extract_write_context_fields

    service = getattr(linkage, "_service", None)
    config = getattr(service, "config", None)
    if config is None or not config.bool("private_companion_bridge.enabled", True):
        return {"ok": False, "code": "bridge_disabled"}
    store = getattr(service, "store", None)
    updater = getattr(store, "update_open_loop_lifecycle", None)
    if not callable(updater):
        return {"ok": False, "code": "unsupported"}
    payload = request if isinstance(request, Mapping) else {}
    raw_meta = payload.get("metadata")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    memory_id = clean_text(payload.get("memory_id") or meta.get("memory_id") or payload.get("id"), 120)
    action = canonicalize_open_loop_action(payload.get("action") or meta.get("action"))
    if not memory_id or not action:
        return {"ok": False, "code": "invalid_request"}
    reason = clean_text(payload.get("reason") or meta.get("reason"), 160)
    superseded_by = clean_text(
        payload.get("superseded_by") or payload.get("supersedes_id") or meta.get("superseded_by"),
        120,
    )
    valid_to = clean_text(payload.get("valid_to") or meta.get("valid_to"), 80)
    raw_refs = payload.get("refs") if isinstance(payload.get("refs"), list) else meta.get("refs")
    refs = [clean_text(r, 160) for r in raw_refs if clean_text(r, 160)] if isinstance(raw_refs, list) else None
    raw_max_misses = payload.get("max_misses", meta.get("max_misses", SOFT_MISS_RETIRE_THRESHOLD))
    max_misses = max(1, _safe_nonneg_int(raw_max_misses, SOFT_MISS_RETIRE_THRESHOLD) or SOFT_MISS_RETIRE_THRESHOLD)

    if "_memory_read_lease" in payload:
        try:
            authorize, cfg_now, scope = linkage._authorize_scope(payload)
            by_ids = getattr(store, "read_authorized_linked_memories_by_ids", None)
            if not callable(by_ids):
                return {"ok": False, "code": "unauthorized_scope"}
            checked = await by_ids(scope, [memory_id], include_core_limit=0)
            rev = await store.memory_revision()
            src_rev = await store.source_revision()
            if (
                str(checked.get("memory_revision")) != str(rev)
                or checked.get("source_revision") != src_rev
                or not cfg_now.bool("private_companion_bridge.enabled", True)
                or authorize(payload) != scope
            ):
                return {"ok": False, "code": "authorization_changed"}
        except Exception:
            return {"ok": False, "code": "unauthorized_scope"}
        matched = list(checked.get("records") or ())
        if not matched:
            return {"ok": False, "code": "not_found", "memory_id": memory_id}
        target_rec = matched[0]
        prov = (checked.get("provenance") or {}).get(target_rec.id, {})
        target_bot = clean_text(prov.get("owner_bot_id") or target_rec.owner_bot_id, 120)
        target_user = clean_text(
            prov.get("user_id")
            or scope.get("reader_user_id")
            or _extract_private_session_user(target_rec.session_id),
            120,
        )
        target_persona = clean_text(scope.get("persona_id"), 96)
        return await updater(
            memory_id=target_rec.id,
            action=action,
            session_id=clean_text(target_rec.session_id, 200),
            owner_bot_id=target_bot,
            persona_id=target_persona,
            user_id=target_user,
            include_legacy_persona=True,
            allow_legacy_owner=clean_text(getattr(target_rec, "owner_bot_id", ""), 120) in {"", "self"},
            reason=reason,
            refs=refs,
            superseded_by=superseded_by,
            valid_to=valid_to,
            max_misses=max_misses,
        )

    scope_kind = clean_text(payload.get("scope"), 40).lower()
    ctx_fields = _extract_write_context_fields(payload)
    if scope_kind and scope_kind != "private":
        return {"ok": False, "code": "private_scope_required"}
    if ctx_fields.get("scope_kind") and ctx_fields["scope_kind"] != "private":
        return {"ok": False, "code": "private_scope_required"}

    ctx_doc = payload.get("context") if isinstance(payload.get("context"), Mapping) else {}
    ctx_scope = ctx_doc.get("scope") if isinstance(ctx_doc.get("scope"), Mapping) else {}
    ctx_user = clean_text(
        ctx_scope.get("native_scope_id") or ctx_scope.get("target_id") or ctx_scope.get("scope_id"),
        120,
    )
    if not ctx_user and isinstance(ctx_doc.get("user"), Mapping):
        ctx_user = clean_text(ctx_doc["user"].get("id"), 120)
    session_id = clean_text(payload.get("session_id") or ctx_fields.get("session_id"), 200)
    user_id = clean_text(
        payload.get("user_id") or meta.get("user_id") or ctx_user or ctx_fields.get("user_id"),
        120,
    )
    raw_bot = clean_text(
        payload.get("owner_bot_id") or meta.get("owner_bot_id") or payload.get("bot_id")
        or meta.get("bot_id") or ctx_fields.get("owner_bot_id") or ctx_scope.get("bot_id"),
        120,
    )
    resolved_bot = "" if raw_bot == "self" else raw_bot
    if resolved_bot and resolved_bot.startswith("bot-") and session_id:
        run_sync = getattr(store, "_run_sync", None)
        if callable(run_sync):
            try:
                from .companion_identity import qq_chat_identity

                def _resolve_native_bot() -> str:
                    with store._read_conn_sync() as conn:
                        owner, _plat = qq_chat_identity(conn, session_id, resolved_bot)
                        return owner

                native_owner = await run_sync(_resolve_native_bot)
                if native_owner:
                    resolved_bot = native_owner
            except Exception:
                pass
    persona_id = clean_text(
        payload.get("persona_id") or meta.get("persona_id") or ctx_fields.get("persona_id"),
        96,
    )
    if not session_id or not resolved_bot or resolved_bot == "self" or not user_id:
        return {"ok": False, "code": "unauthorized_scope"}
    return await updater(
        memory_id=memory_id,
        action=action,
        session_id=session_id,
        owner_bot_id=resolved_bot,
        persona_id=persona_id,
        user_id=user_id,
        reason=reason,
        refs=refs,
        superseded_by=superseded_by,
        valid_to=valid_to,
        max_misses=max_misses,
    )


def normalize_summary_open_loops(
    value: Any,
    rows: list[dict[str, Any]],
    *,
    active_open_loops: list[dict[str, Any]] | None = None,
    summary_epistemic_stance: str = "",
    sentiment: str = "",
    sanitize_fn: Any,
    normalize_time_fn: Any,
    citation_check_fn: Any,
    looks_like_injection_fn: Any,
) -> list[dict[str, Any]]:
    """Validate structured open_loops (rich or sparse) against cited transcript rows."""
    import re as _re

    if not isinstance(value, list):
        return []
    row_by_id = {clean_text(row.get("id"), 160): row for row in rows if clean_text(row.get("id"), 160)}
    allowed_supersedes = {
        clean_text(item.get("memory_id") or item.get("id"), 120)
        for item in (active_open_loops or ())
        if isinstance(item, Mapping) and clean_text(item.get("memory_id") or item.get("id"), 120)
    }
    negative_sarcasm = summary_epistemic_stance == "joke_or_sarcasm" and sentiment == "negative"
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value[:12]:
        if not isinstance(item, Mapping):
            continue
        raw_topic = clean_text(item.get("topic") or item.get("summary") or item.get("content"), 120)
        if len(raw_topic) < 3 or looks_like_injection_fn(raw_topic):
            continue
        topic = normalize_time_fn(sanitize_fn(raw_topic, 100), rows)
        if len(topic) < 3:
            continue
        raw_refs = item.get("refs")
        raw_refs = [raw_refs] if isinstance(raw_refs, str) else raw_refs
        if not isinstance(raw_refs, list):
            continue
        cleaned_refs = [clean_text(ref, 160) for ref in raw_refs if clean_text(ref, 160)]
        if not cleaned_refs or any(ref not in row_by_id for ref in cleaned_refs):
            continue
        refs = list(dict.fromkeys(cleaned_refs))[:4]
        cited = [row_by_id[ref] for ref in refs]
        surface_phrase = clean_text(item.get("surface_phrase"), 60)
        if surface_phrase and looks_like_injection_fn(surface_phrase):
            surface_phrase = ""
        true_meaning = clean_text(item.get("true_meaning"), 120)
        if true_meaning and looks_like_injection_fn(true_meaning):
            true_meaning = ""
        supported = citation_check_fn(topic, cited)[0] == "supported" or (
            len(surface_phrase) >= 2 and citation_check_fn(surface_phrase, cited)[0] == "supported"
        )
        if not supported:
            continue
        dedupe_key = _re.sub(r"\s+", "", topic).casefold()
        if dedupe_key in seen:
            continue
        due_at = clean_text(item.get("due_at"), 40)
        if due_at and looks_like_injection_fn(due_at):
            due_at = ""
        valid_to = clean_text(item.get("valid_to"), 40)
        if valid_to and looks_like_injection_fn(valid_to):
            valid_to = ""
        entry = normalize_open_loop_entry(
            {
                **item,
                "topic": topic,
                "due_at": due_at,
                "surface_phrase": surface_phrase,
                "true_meaning": true_meaning,
                "valid_to": valid_to,
                "refs": refs,
            },
            allowed_supersedes_ids=allowed_supersedes,
        )
        if entry.get("playful_seed") and negative_sarcasm:
            continue
        seen.add(dedupe_key)
        normalized.append(entry)
        if len(normalized) >= 6:
            break
    return normalized


def normalize_summary_relational_glossary(
    value: Any,
    rows: list[dict[str, Any]],
    *,
    summary_epistemic_stance: str = "",
    sentiment: str = "",
    citation_check_fn: Any,
    looks_like_injection_fn: Any,
) -> list[dict[str, Any]]:
    """Validate optional private shared-code / warm-wish glossary entries against cited rows."""
    if not isinstance(value, list) or (summary_epistemic_stance == "joke_or_sarcasm" and sentiment == "negative"):
        return []
    row_by_id = {clean_text(row.get("id"), 160): row for row in rows if clean_text(row.get("id"), 160)}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in value[:8]:
        entry = normalize_relational_glossary_entry(raw)
        if entry is None or not entry["refs"] or any(ref not in row_by_id for ref in entry["refs"]):
            continue
        sp, tm = entry["surface_phrase"], entry["true_meaning"]
        if (sp and looks_like_injection_fn(sp)) or (tm and looks_like_injection_fn(tm)):
            continue
        cited = [row_by_id[ref] for ref in entry["refs"]]
        if not (
            (len(sp) >= 2 and citation_check_fn(sp, cited)[0] == "supported")
            or (len(tm) >= 2 and citation_check_fn(tm, cited)[0] == "supported")
        ):
            continue
        key = (sp.casefold(), tm.casefold())
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
        if len(out) >= 4:
            break
    return out


def format_active_open_loop_prompt_line(item: Mapping[str, Any]) -> str:
    """Format one ``<active_open_loops>`` reference line for Summarizer prompt injection."""
    mid = clean_text(item.get("memory_id") or item.get("id"), 120)
    topic = clean_text(item.get("topic") or item.get("content"), 120)
    if not mid or not topic:
        return ""
    extras: list[str] = []
    sp = clean_text(item.get("surface_phrase"), 40)
    tm = clean_text(item.get("true_meaning"), 60)
    if sp and tm:
        extras.append(f"暗号:{sp}↔{tm}")
    due = clean_text(item.get("due_at"), 32)
    if due:
        extras.append(f"due:{due}")
    if item.get("playful_seed") is True:
        extras.append("小念头")
    suffix = f" | {' / '.join(extras)}" if extras else ""
    return f"{mid} | {topic}{suffix}"


def append_open_loop_linkage_items(
    raw: Mapping[str, Any],
    items: list[dict[str, str]],
    seen_item_ids: set[str],
    *,
    used: int,
    limit: int,
    max_chars: int,
    size_fn: Any,
) -> tuple[list[dict[str, Any]], int]:
    """Append up to ``PROACTIVE_OPEN_LOOP_LIMIT`` open-loop items & return ``(payloads, used)``."""
    payloads: list[dict[str, Any]] = []
    for loop_rec, loop_payload in zip(
        raw.get("open_loop_records") or (),
        raw.get("open_loop_payloads") or (),
    ):
        if len(payloads) >= PROACTIVE_OPEN_LOOP_LIMIT:
            break
        payloads.append(loop_payload)
        if len(items) < limit:
            loop_item = build_open_loop_linkage_item(loop_rec, loop_payload)
            if loop_item is not None:
                item_size = size_fn(loop_item)
                if used + item_size <= max_chars:
                    used += item_size
                    items.append(loop_item)
                    seen_item_ids.add(loop_item["id"])
    return payloads, used


__all__ = [
    "ALLOWED_OPEN_LOOP_KINDS",
    "ALLOWED_OPEN_LOOP_OWNERS",
    "ALLOWED_OPEN_LOOP_RECURRENCES",
    "ALLOWED_RELATIONAL_GLOSS_KINDS",
    "MAX_RELATIONAL_GLOSSARY_ENTRIES",
    "OPEN_LOOP_CLOSED_STATUSES",
    "PLAYFUL_SEED_DEFAULT_TTL",
    "PROACTIVE_OPEN_LOOP_LIMIT",
    "RELATIONAL_GLOSSARY_CORE_LABEL",
    "SOFT_MISS_RETIRE_THRESHOLD",
    "apply_open_loop_closure",
    "apply_open_loop_soft_miss",
    "append_open_loop_linkage_items",
    "build_open_loop_linkage_item",
    "canonicalize_open_loop_action",
    "collect_authorized_open_loop_candidate_ids",
    "collect_summary_open_loop_resolutions",
    "consolidate_summary_relational_glossary",
    "execute_linkage_open_loop_lifecycle",
    "extract_structured_open_loop_payload",
    "format_active_open_loop_prompt_line",
    "format_open_loop_linkage_text",
    "get_soft_miss_count",
    "has_today_or_future_due_at",
    "is_playful_seed_open_loop",
    "merge_relational_glossary_entries",
    "normalize_open_loop_entry",
    "normalize_relational_glossary_entry",
    "normalize_summary_open_loops",
    "normalize_summary_relational_glossary",
    "parse_due_at",
    "parse_iso_moment",
    "rank_open_loops_for_proactive",
    "render_relational_glossary_block_content",
    "select_authorized_open_loop_records",
    "should_surface_open_loop_for_recency",
    "update_open_loop_lifecycle_sync",
]

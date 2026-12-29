from __future__ import annotations

"""Deterministic retrieval lifecycle policy for Memory Atom v2.

This module deliberately has no store dependency.  It can evaluate both v2
rows and legacy rows whose governance values still live in metadata.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import MemoryRecord, SessionContext, clean_text, clamp_float
from .prospective_loops import (
    OPEN_LOOP_CLOSED_STATUSES,
    PLAYFUL_SEED_DEFAULT_TTL,
    SOFT_MISS_RETIRE_THRESHOLD,
    get_soft_miss_count,
    is_playful_seed_open_loop,
)


ACTIVE_STATUSES = frozenset({"active"})
NON_RETRIEVABLE_STATUSES = frozenset(
    {"superseded", "expired", "archived", "deleted", "quarantined"}
)
HALF_LIFE_DAYS = {
    "ephemeral": 1.0,
    "short": 14.0,
    "normal": 120.0,
    "durable": 730.0,
    "pinned": math.inf,
}
OPEN_LOOP_DEFAULT_TTL = timedelta(days=30)
OPEN_LOOP_MEMORY_TYPES = frozenset({"open_loop", "promise", "todo_memory", "emotional_debt"})
OPEN_LOOP_TAGS = frozenset({"open_loop", "promise", "todo", "unfinished", "emotional_debt"})
REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS = 30.0
REINFORCEMENT_HEAT_ZERO_EPSILON = 0.001
TRANSIENT_TOOL_CLAIM_HALF_LIFE_DAYS = 3.0
_SPECULATIVE_LIFECYCLE_STANCES = frozenset({
    "hypothetical",
    "speculative",
    "speculation",
    "uncertain",
    "unverified",
    "guess",
    "conjecture",
    "suspicion",
})


def is_transient_tool_claim(memory: MemoryRecord) -> bool:
    """Return True when a memory records a transient tool/plugin failure or unavailability claim."""
    metadata = _metadata(memory)
    if metadata.get("transient_tool_failure") is True or metadata.get("tool_availability_claim") is True:
        return True
    tags = {clean_text(tag, 64).lower() for tag in (getattr(memory, "tags", None) or [])}
    return "transient_tool_failure" in tags


def is_speculative_memory(memory: MemoryRecord) -> bool:
    """Return True when a memory is marked speculative/hypothetical rather than a verified fact."""
    metadata = _metadata(memory)
    for key in ("summary_epistemic_stance", "epistemic_stance"):
        stance = clean_text(metadata.get(key), 40).lower().replace("-", "_").replace(" ", "_")
        if stance in _SPECULATIVE_LIFECYCLE_STANCES:
            return True
    tags = {clean_text(tag, 64).lower() for tag in (getattr(memory, "tags", None) or [])}
    return "speculative" in tags


def compute_decayed_reinforcement(
    score: Any,
    *,
    elapsed_days: float,
    half_life_days: float = REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
    zero_epsilon: float = REINFORCEMENT_HEAT_ZERO_EPSILON,
) -> float:
    """Apply smooth exponential half-life decay to a reinforcement score.

    Pure helper shared by maintenance heat-decay cycles so repeated daily runs
    and coarser periodic runs converge to the same half-life (``× 0.5`` per
    ``half_life_days``).
    """
    try:
        raw_base = float(score)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(raw_base) or raw_base <= 0.0:
        return 0.0
    base = min(1.0, raw_base)
    try:
        elapsed = float(elapsed_days)
        half_life = float(half_life_days)
        epsilon = max(0.0, float(zero_epsilon))
    except (TypeError, ValueError):
        return round(base, 6)
    if not math.isfinite(elapsed) or elapsed <= 0.0:
        return 0.0 if base < epsilon else round(base, 6)
    if not math.isfinite(half_life) or half_life <= 0.0:
        return 0.0 if base < epsilon else round(base, 6)
    decayed = base * (0.5 ** (elapsed / half_life))
    if not math.isfinite(decayed) or decayed < epsilon:
        return 0.0
    return round(min(1.0, max(0.0, decayed)), 6)


@dataclass(frozen=True, slots=True)
class LifecycleScore:
    eligible: bool
    reason: str
    decay_factor: float
    salience: float
    reinforcement: float
    salience_is_copy: bool = False


def _metadata(memory: MemoryRecord) -> dict[str, Any]:
    value = getattr(memory, "metadata", {})
    return value if isinstance(value, dict) else {}


def _field(memory: MemoryRecord, name: str, default: Any = "") -> Any:
    value = getattr(memory, name, None)
    if value not in (None, ""):
        return value
    return _metadata(memory).get(name, default)


def is_open_loop_resolved(memory: MemoryRecord) -> bool:
    """Return True when an open loop has been softly resolved, cancelled, retired, or superseded."""
    metadata = _metadata(memory)
    if clean_text(metadata.get("resolved_at"), 80):
        return True
    if clean_text(metadata.get("superseded_by"), 120):
        return True
    status = clean_text(
        metadata.get("open_loop_status") or metadata.get("status"), 40
    ).lower()
    if status in OPEN_LOOP_CLOSED_STATUSES:
        return True
    return get_soft_miss_count(metadata) >= SOFT_MISS_RETIRE_THRESHOLD


def is_open_loop_candidate(memory: MemoryRecord) -> bool:
    if clean_text(getattr(memory, "memory_type", ""), 80).lower() in OPEN_LOOP_MEMORY_TYPES:
        return True
    metadata = _metadata(memory)
    structured_loops = metadata.get("open_loops")
    if isinstance(structured_loops, list) and any(structured_loops):
        return True
    tags = {clean_text(tag, 64).lower() for tag in (getattr(memory, "tags", None) or [])}
    if tags & OPEN_LOOP_TAGS:
        return True
    for key in ("open_loop_weight", "promise_weight", "emotional_debt_weight"):
        try:
            if float(metadata.get(key) or 0.0) >= 0.30:
                return True
        except (TypeError, ValueError):
            continue
    return False


def open_loop_expired(memory: MemoryRecord, *, now: datetime | None = None) -> bool:
    if not is_open_loop_candidate(memory):
        return False
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    metadata = _metadata(memory)
    explicit_ends = [
        clean_text(_field(memory, "valid_to", ""), 96),
        clean_text(metadata.get("open_loop_valid_to"), 96),
        clean_text(metadata.get("expires_at"), 96),
    ]
    explicit_ends = [value for value in explicit_ends if value]
    if explicit_ends:
        from .prospective_loops import parse_open_loop_valid_to

        parsed = [dt for value in explicit_ends if (dt := parse_open_loop_valid_to(value)) is not None]
        if parsed:
            return current >= min(parsed)
    created = _moment(getattr(memory, "created_at", ""))
    occurred = _moment(getattr(memory, "occurred_at", ""))
    updated = _moment(getattr(memory, "updated_at", ""))
    base = created or occurred or updated
    ttl = PLAYFUL_SEED_DEFAULT_TTL if is_playful_seed_open_loop(metadata) else OPEN_LOOP_DEFAULT_TTL
    return base is not None and current >= base + ttl


def _is_dedicated_open_loop(memory: MemoryRecord) -> bool:
    if clean_text(getattr(memory, "memory_type", ""), 80).lower() in OPEN_LOOP_MEMORY_TYPES:
        return True
    tags = {clean_text(tag, 64).lower() for tag in (getattr(memory, "tags", None) or [])}
    return bool(tags & OPEN_LOOP_TAGS)


def _moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = clean_text(value, 96)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _durability(memory: MemoryRecord) -> str:
    value = clean_text(_field(memory, "durability", ""), 32).lower()
    if value in HALF_LIFE_DAYS:
        return value
    metadata = _metadata(memory)
    mode = clean_text(metadata.get("decay_mode"), 48).lower()
    tags = {clean_text(tag, 64).lower() for tag in (memory.tags or [])}
    if mode == "no_decay" or tags & {"pinned", "manual_keep", "never_forget"}:
        return "pinned"
    if mode in {"scar_slow_decay", "creative_milestone", "slow_decay"}:
        return "durable"
    if memory.memory_type in {
        "user_profile", "user_preference", "relationship_claim", "manual_memory",
        "explicit_memory", "promise", "open_loop",
    }:
        return "durable"
    if memory.memory_type in {"emotion_state", "current_state", "schedule_fragment", "bot_detail_fragment"}:
        return "short"
    return "normal"


def is_memory_lifecycle_eligible(
    memory: MemoryRecord,
    ctx: SessionContext,
    *,
    now: datetime | None = None,
    admin_read_all: bool = False,
    historical_window: tuple[datetime, datetime] | None = None,
    context_bot_id: str | None = None,
    context_persona_id: str | None = None,
) -> bool:
    """Exact boolean eligibility gate matching ``evaluate_memory_lifecycle(...).eligible``.

    Skips decay half-life, tag-set parsing, and salience math when the caller only
    needs the boolean eligibility filter (e.g. corpus-wide vector selection).
    """
    current = now if isinstance(now, datetime) and now.tzinfo is not None else (_moment(now) if now is not None else datetime.now(timezone.utc))
    if current is None:
        current = datetime.now(timezone.utc)
    raw_status = _field(memory, "validity_status", "active")
    status = raw_status if (isinstance(raw_status, str) and raw_status in ACTIVE_STATUSES) else (clean_text(raw_status, 32).lower() or "active")
    raw_vf = _field(memory, "valid_from", "")
    raw_vt = _field(memory, "valid_to", "")
    valid_from = _moment(raw_vf) if raw_vf else None
    valid_to = _moment(raw_vt) if raw_vt else None
    historical_superseded = False
    if status == "superseded" and historical_window is not None:
        raw_start, raw_end = historical_window
        win_start = _moment(raw_start)
        win_end = _moment(raw_end)
        eff_start = valid_from or _moment(getattr(memory, "occurred_at", "")) or _moment(getattr(memory, "created_at", ""))
        eff_end = valid_to
        if (
            win_start is not None
            and win_end is not None
            and win_start <= win_end
            and eff_start is not None
            and eff_end is not None
            and eff_start <= eff_end
            and eff_start < win_end
            and eff_end > win_start
        ):
            historical_superseded = True
    if not historical_superseded and (status in NON_RETRIEVABLE_STATUSES or status not in ACTIVE_STATUSES):
        return False

    if not historical_superseded:
        if valid_from is not None and current < valid_from:
            return False
        if valid_to is not None and current >= valid_to:
            return False
        raw_expires_at = _metadata(memory).get("expires_at")
        if raw_expires_at:
            exp_clean = clean_text(raw_expires_at, 96)
            if exp_clean:
                expires_at = _moment(exp_clean)
                if expires_at is None or current >= expires_at:
                    return False
        if _is_dedicated_open_loop(memory) and open_loop_expired(memory, now=current):
            return False

    raw_sens = _field(memory, "sensitivity", "internal")
    if raw_sens == "restricted" or (
        isinstance(raw_sens, str) and raw_sens != "internal" and clean_text(raw_sens, 32).lower() == "restricted"
    ):
        return False

    owner_bot_id = clean_text(_field(memory, "owner_bot_id", ""), 160)
    if owner_bot_id and owner_bot_id != "self":
        platform_id = clean_text(_field(memory, "platform", ""), 160)
        if platform_id and owner_bot_id.casefold() == platform_id.casefold() and platform_id.casefold() != "webchat":
            owner_bot_id = ""
        if owner_bot_id:
            ctx_bot = context_bot_id if context_bot_id is not None else clean_text(getattr(ctx, "bot_id", ""), 160)
            if not ctx_bot:
                if not admin_read_all:
                    return False
            elif owner_bot_id != ctx_bot:
                return False
    raw_persona = _field(memory, "persona_id", "")
    if raw_persona:
        persona_id = clean_text(raw_persona, 96)
        if persona_id and persona_id != "legacy":
            ctx_persona = context_persona_id if context_persona_id is not None else clean_text(getattr(ctx, "persona_id", ""), 96)
            if not ctx_persona:
                if not admin_read_all:
                    return False
            elif persona_id != ctx_persona:
                return False
    return True


def evaluate_memory_lifecycle(
    memory: MemoryRecord,
    ctx: SessionContext,
    *,
    now: datetime | None = None,
    admin_read_all: bool = False,
    historical_window: tuple[datetime, datetime] | None = None,
) -> LifecycleScore:
    current = _moment(now) if now is not None else datetime.now(timezone.utc)
    if current is None:
        current = datetime.now(timezone.utc)
    status = clean_text(_field(memory, "validity_status", "active"), 32).lower() or "active"
    valid_from = _moment(_field(memory, "valid_from", ""))
    valid_to = _moment(_field(memory, "valid_to", ""))
    historical_superseded = False
    if status == "superseded" and historical_window is not None:
        raw_start, raw_end = historical_window
        win_start = _moment(raw_start)
        win_end = _moment(raw_end)
        eff_start = valid_from or _moment(getattr(memory, "occurred_at", "")) or _moment(getattr(memory, "created_at", ""))
        eff_end = valid_to
        if (
            win_start is not None
            and win_end is not None
            and win_start <= win_end
            and eff_start is not None
            and eff_end is not None
            and eff_start <= eff_end
            and eff_start < win_end
            and eff_end > win_start
        ):
            historical_superseded = True
    if not historical_superseded and (status in NON_RETRIEVABLE_STATUSES or status not in ACTIVE_STATUSES):
        return LifecycleScore(False, f"validity={status}", 0.0, 0.0, 0.0)
    if (
        not historical_superseded
        and _metadata(memory).get("stale") is True
        and clean_text(_metadata(memory).get("stale_reason"), 48) == "fuzzy_correction_cascade"
    ):
        return LifecycleScore(False, "validity=stale_correction_cascade", 0.0, 0.0, 0.0)

    if not historical_superseded:
        if valid_from is not None and current < valid_from:
            return LifecycleScore(False, "validity=not_started", 0.0, 0.0, 0.0)
        if valid_to is not None and current >= valid_to:
            return LifecycleScore(False, "validity=expired", 0.0, 0.0, 0.0)
        raw_expires_at = clean_text(_metadata(memory).get("expires_at"), 96)
        if raw_expires_at:
            expires_at = _moment(raw_expires_at)
            if expires_at is None:
                return LifecycleScore(False, "validity=invalid_expires_at", 0.0, 0.0, 0.0)
            if current >= expires_at:
                return LifecycleScore(False, "validity=expired", 0.0, 0.0, 0.0)
        if _is_dedicated_open_loop(memory) and open_loop_expired(memory, now=current):
            return LifecycleScore(False, "validity=open_loop_expired", 0.0, 0.0, 0.0)

    sensitivity = clean_text(_field(memory, "sensitivity", "internal"), 32).lower() or "internal"
    if sensitivity == "restricted":
        return LifecycleScore(False, "sensitivity=restricted", 0.0, 0.0, 0.0)

    owner_bot_id = clean_text(_field(memory, "owner_bot_id", ""), 160)
    platform_id = clean_text(_field(memory, "platform", ""), 160)
    if owner_bot_id and platform_id and owner_bot_id.casefold() == platform_id.casefold() and platform_id.casefold() != "webchat":
        owner_bot_id = ""
    context_bot_id = clean_text(getattr(ctx, "bot_id", ""), 160)
    # Empty, ``self``, or a platform label does not identify a specific bot.
    if owner_bot_id and owner_bot_id != "self":
        if not context_bot_id:
            if not admin_read_all:
                return LifecycleScore(False, "owner_bot_context_missing", 0.0, 0.0, 0.0)
        elif owner_bot_id != context_bot_id:
            return LifecycleScore(False, "owner_bot_mismatch", 0.0, 0.0, 0.0)
    persona_id = clean_text(_field(memory, "persona_id", ""), 96)
    context_persona_id = clean_text(getattr(ctx, "persona_id", ""), 96)
    if persona_id and persona_id != "legacy":
        if not context_persona_id:
            if not admin_read_all:
                return LifecycleScore(False, "persona_context_missing", 0.0, 0.0, 0.0)
        elif persona_id != context_persona_id:
            return LifecycleScore(False, "persona_mismatch", 0.0, 0.0, 0.0)

    durability = _durability(memory)
    half_life = HALF_LIFE_DAYS[durability]
    meta_dict = _metadata(memory)
    tag_set = {clean_text(tag, 64).lower() for tag in (getattr(memory, "tags", None) or [])}
    manually_protected = bool(meta_dict.get("memory_tier_manual")) or bool(
        tag_set & {"pinned", "manual_keep", "never_forget"}
    )
    is_transient_tool = is_transient_tool_claim(memory)
    is_speculative = is_speculative_memory(memory)
    if not manually_protected:
        if is_transient_tool:
            half_life = min(half_life, TRANSIENT_TOOL_CLAIM_HALF_LIFE_DAYS)
        elif is_speculative:
            half_life = min(half_life, HALF_LIFE_DAYS["short"])
    occurred = _moment(memory.occurred_at or memory.updated_at or memory.created_at)
    age_days = max(0.0, (current - occurred).total_seconds() / 86400.0) if occurred else 0.0
    decay_factor = 1.0 if math.isinf(half_life) else math.exp(-math.log(2.0) * age_days / half_life)
    # Soft decay may lower rank but never silently delete an otherwise active
    # fact.  Archive/expiration decisions live in the maintenance pipeline.
    decay_factor = max(0.05, min(1.0, decay_factor))
    importance = clamp_float(getattr(memory, "importance", 0.0), default=0.0)
    raw_salience = _field(memory, "salience", None)
    if raw_salience in (None, ""):
        # 没有单独记过 salience（旧行）就沿用 importance，但调用方要能看出
        # 「这条 salience 只是 importance 的副本」，避免同一个信号被加两次。
        salience = importance
        salience_is_copy = True
    else:
        salience = clamp_float(raw_salience, default=importance)
        # 只有「本来就没人记过 salience、于是拿 importance 顶上」才算副本。
        # 数值恰好相等不算：MemoryRecord 的默认 salience 可能正好等于 importance。
        salience_is_copy = False
    reinforcement = clamp_float(_field(memory, "reinforcement_score", 0.0), default=0.0)
    if not manually_protected:
        if is_transient_tool:
            salience = min(salience, 0.35)
            reinforcement = min(reinforcement, 0.20)
        elif is_speculative:
            salience = min(salience, 0.45)
    status_tag = "superseded_historical" if historical_superseded else "active"
    return LifecycleScore(
        True,
        f"validity={status_tag};durability={durability};sensitivity={sensitivity}",
        decay_factor,
        salience,
        reinforcement,
        salience_is_copy,
    )


def apply_lifecycle_score(base_score: float, lifecycle: LifecycleScore) -> float:
    if not lifecycle.eligible:
        return 0.0
    # 时间真的会磨掉一些：刚发生的事排前面，很久以前又没再被想起的事，
    # 分数会一路掉下去，而不是只打八折。半衰期到了约打七折，两三个半衰期后
    # 只剩三成左右，自然排不进上下文。
    freshness_multiplier = 0.22 + (0.78 * lifecycle.decay_factor)
    # salience 和 importance 是同一个数时只算一次，不重复加分。
    salience_bonus = 0.0 if lifecycle.salience_is_copy else lifecycle.salience * 0.12 * (
        0.35 + 0.65 * lifecycle.decay_factor
    )
    reinforcement_bonus = min(0.12, lifecycle.reinforcement * 0.12)
    return max(0.0, (float(base_score) * freshness_multiplier) + salience_bonus + reinforcement_bonus)


__all__ = [
    "ACTIVE_STATUSES",
    "HALF_LIFE_DAYS",
    "LifecycleScore",
    "NON_RETRIEVABLE_STATUSES",
    "OPEN_LOOP_CLOSED_STATUSES",
    "OPEN_LOOP_DEFAULT_TTL",
    "REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS",
    "REINFORCEMENT_HEAT_ZERO_EPSILON",
    "apply_lifecycle_score",
    "compute_decayed_reinforcement",
    "evaluate_memory_lifecycle",
    "is_open_loop_candidate",
    "is_open_loop_resolved",
    "open_loop_expired",
]

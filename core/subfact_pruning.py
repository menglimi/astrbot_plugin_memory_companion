"""Structured sub-fact dynamic expiry pruning and bot_self epistemic boundary framing.

Zero keyword wordlists: expiry and invalidation rely strictly on structured
``assertions`` metadata (``valid_to``, ``status``/``validity_status``,
``situational_tier``) attached to parent summary records.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .models import clean_text

# Concise 26-char epistemic boundary framing for undisclosed bot_self memories.
UNDISCLOSED_BOT_SELF_NOTICE = "（你自己私下经历的，还没跟对方提过，别当成已经聊过）"

_INACTIVE_ASSERTION_STATUSES: frozenset[str] = frozenset(
    {"superseded", "expired", "retracted", "rejected", "archived", "deleted", "revoked"}
)
_SHORT_TERM_TIERS: frozenset[str] = frozenset(
    {"ephemeral", "short", "immediate", "in_progress", "planned", "situational"}
)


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


def _norm_claim_key(text: Any) -> str:
    return "".join(str(text or "").split()).lower()


def _is_expired_iso(valid_to: Any, *, now: datetime) -> bool:
    raw = clean_text(valid_to, 80)
    if not raw:
        return False
    dt = _parse_iso_timestamp(raw)
    if dt is None:
        return False
    return now >= dt


def _claims_match_safely(norm_fact: str, norm_expired: str) -> bool:
    """Exact match or high-overlap containment (prevents 6-char shared CJK entity false positives)."""
    if not norm_fact or not norm_expired:
        return False
    if norm_fact == norm_expired:
        return True
    shorter, longer = (
        (norm_fact, norm_expired) if len(norm_fact) <= len(norm_expired) else (norm_expired, norm_fact)
    )
    if len(shorter) < 10:
        return False
    if shorter not in longer:
        return False
    return (len(shorter) / len(longer)) >= 0.70


def build_linked_assertion_refs(
    assertions: Sequence[Mapping[str, Any]],
    *,
    max_refs: int = 16,
) -> list[dict[str, Any]]:
    """Build compact structured assertion refs to store in parent summary metadata."""
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in assertions or ():
        if not isinstance(item, Mapping):
            continue
        aid = clean_text(item.get("id") or item.get("assertion_id"), 120)
        claim = clean_text(item.get("claim") or item.get("content") or item.get("text"), 180)
        if not aid and not claim:
            continue
        dedupe_key = aid or _norm_claim_key(claim)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        refs.append(
            {
                "assertion_id": aid,
                "claim": claim,
                "valid_to": clean_text(item.get("valid_to") or item.get("expires_at"), 80),
                "situational_tier": clean_text(
                    item.get("situational_tier") or item.get("durability") or item.get("tier"),
                    32,
                ).lower(),
                "status": clean_text(
                    item.get("validity_status") or item.get("status") or "active",
                    32,
                ).lower(),
            }
        )
        if len(refs) >= max(1, int(max_refs or 16)):
            break
    return refs


def collect_linked_assertion_ids(results: Sequence[Any], *, limit: int = 120) -> list[str]:
    """Extract distinct ``assertion_id``s referenced by ``linked_assertion_refs`` across memories."""
    out: list[str] = []
    seen: set[str] = set()
    for item in results or ():
        memory = getattr(item, "memory", item)
        meta = getattr(memory, "metadata", None)
        if not isinstance(meta, Mapping):
            continue
        refs = meta.get("linked_assertion_refs")
        if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
            continue
        for ref in refs:
            if not isinstance(ref, Mapping):
                continue
            aid = clean_text(ref.get("assertion_id"), 120)
            if aid and aid not in seen:
                seen.add(aid)
                out.append(aid)
                if len(out) >= limit:
                    return out
    return out


def prune_expired_subfacts(
    memory: Any,
    key_facts: Sequence[Any],
    *,
    now: datetime | None = None,
    assertion_status_map: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[str], bool]:
    """Deterministically prune expired/superseded sub-facts from a parent summary.

    Returns ``(active_key_facts, all_short_term_expired)``.
    ``all_short_term_expired`` is True only when linked assertion refs exist,
    every one of them is a short-term/situational fact, and every one has
    expired or been invalidated.
    """
    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    raw_facts = [
        clean_text(v, 180)
        for v in (key_facts or ())
        if isinstance(v, str) and clean_text(v, 180)
    ]
    meta = getattr(memory, "metadata", None)
    if not isinstance(meta, Mapping):
        if isinstance(memory, Mapping):
            meta = memory.get("metadata") if isinstance(memory.get("metadata"), Mapping) else memory
        else:
            meta = {}
    linked_refs = meta.get("linked_assertion_refs")
    if not isinstance(linked_refs, Sequence) or isinstance(linked_refs, (str, bytes)) or not linked_refs:
        return raw_facts, False

    status_map = assertion_status_map or {}
    expired_claims: set[str] = set()
    expired_ids: set[str] = set()
    total_refs = 0
    expired_refs = 0
    short_term_refs = 0

    for ref in linked_refs:
        if not isinstance(ref, Mapping):
            continue
        total_refs += 1
        aid = clean_text(ref.get("assertion_id"), 120)
        claim = clean_text(ref.get("claim"), 180)
        live = status_map.get(aid) if aid and aid in status_map else None

        valid_to = (
            live.get("valid_to")
            if isinstance(live, Mapping) and live.get("valid_to") is not None
            else ref.get("valid_to")
        )
        status = clean_text(
            (live.get("validity_status") or live.get("status"))
            if isinstance(live, Mapping) and (live.get("validity_status") or live.get("status"))
            else ref.get("status") or "active",
            32,
        ).lower()
        tier = clean_text(
            (live.get("situational_tier") or live.get("durability"))
            if isinstance(live, Mapping) and (live.get("situational_tier") or live.get("durability"))
            else ref.get("situational_tier"),
            32,
        ).lower()

        is_short = tier in _SHORT_TERM_TIERS or bool(clean_text(valid_to, 80))
        if is_short:
            short_term_refs += 1

        is_dead = status in _INACTIVE_ASSERTION_STATUSES or _is_expired_iso(valid_to, now=ref_now)
        if is_dead:
            expired_refs += 1
            if aid:
                expired_ids.add(aid)
            if claim:
                expired_claims.add(_norm_claim_key(claim))

    # Prefer explicit assertion_id linkage via key_facts_with_refs when present.
    kf_refs = meta.get("key_facts_with_refs")
    explicit_expired_facts: set[str] = set()
    if isinstance(kf_refs, Sequence) and not isinstance(kf_refs, (str, bytes)):
        for entry in kf_refs:
            if not isinstance(entry, Mapping):
                continue
            aid = clean_text(entry.get("assertion_id"), 120)
            fact_text = clean_text(entry.get("fact") or entry.get("claim") or entry.get("text"), 180)
            if not fact_text:
                continue
            if (aid and aid in expired_ids) or _is_expired_iso(entry.get("valid_to"), now=ref_now):
                explicit_expired_facts.add(_norm_claim_key(fact_text))

    kept: list[str] = []
    for fact in raw_facts:
        norm = _norm_claim_key(fact)
        if not norm:
            continue
        if norm in explicit_expired_facts:
            continue
        if any(_claims_match_safely(norm, exp) for exp in expired_claims):
            continue
        kept.append(fact)

    all_short_term_expired = bool(
        total_refs > 0 and short_term_refs == total_refs and expired_refs == total_refs
    )
    return kept, all_short_term_expired


def is_undisclosed_bot_self(memory: Any) -> bool:
    """Return True strictly when ``visibility == 'bot_self'`` and ``metadata['disclosed'] is False``."""
    if memory is None:
        return False
    if isinstance(memory, Mapping):
        visibility = clean_text(memory.get("visibility"), 40).lower()
        meta = memory.get("metadata") if isinstance(memory.get("metadata"), Mapping) else {}
    else:
        visibility = clean_text(getattr(memory, "visibility", ""), 40).lower()
        raw_meta = getattr(memory, "metadata", None)
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
    if visibility != "bot_self":
        return False
    return meta.get("disclosed") is False


def format_epistemic_boundary_notice(memory: Any) -> str:
    """Return the 26-char epistemic boundary framing for undisclosed ``bot_self`` memories."""
    if is_undisclosed_bot_self(memory):
        return UNDISCLOSED_BOT_SELF_NOTICE
    return ""

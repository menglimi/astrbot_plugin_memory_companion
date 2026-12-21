from __future__ import annotations

"""Microscope excluded-item classification, payload projection, and reversible remediation."""

import copy
from datetime import datetime, timezone
from typing import Any

from .identity import session_target_id
from .memory_atom import (
    DURABILITY_LEVELS,
    SENSITIVITY_LEVELS,
    VALIDITY_STATUSES,
    clamp_score,
    normalize_durability,
    normalize_sensitivity,
    normalize_validity_status,
)
from .memory_lifecycle import OPEN_LOOP_DEFAULT_TTL, is_open_loop_candidate, open_loop_expired
from .models import MemoryRecord, clean_text
from .profile_quality import PROFILE_MEMORY_TYPES, profile_quality_decision

REMEDIATION_ACTIONS = frozenset(
    {"reactivate", "promote_important", "allow_direct_mention", "revert"}
)
SAYABILITY_LEVELS = frozenset({"direct", "indirect"})

_CONTEXT_PREFIXES = (
    "owner_bot_",
    "other_bot_owner",
    "ambiguous_bot_owner",
    "persona_",
    "acl_",
    "topology_disabled",
    "private_pair_",
    "other_private_pair",
    "other_person",
    "other_group_public",
    "other_group_audience",
    "cross_window_sensitive",
    "group_private_memory_actor_not_current_sender",
    "other_platform",
    "other_legacy_together_session",
    "strict_session",
    "scope_",
    "time_window_filtered",
    "target_person_filtered",
    "profile_intent_not_requested",
    "not_visible",
    "bot_self",
)

_LIFECYCLE_PREFIXES = (
    "validity=",
    "archived",
    "superseded",
    "inactive",
    "pending_review",
    "raw_event_disabled",
    "internal",
    "sensitivity=",
    "profile_state_",
    "profile_review_",
    "profile_quality_",
    "profile_dimension_",
    "profile_value_",
    "profile_normalized_",
    "profile_evidence_",
    "profile_extraction_",
    "profile_conflict",
    "mention_policy",
    "avoid_unless_asked",
    "tone_only",
    "lifecycle_",
)

_ACL_PREFIXES = (
    "acl_",
    "topology_disabled",
    "private_pair_",
    "other_private_pair",
    "other_person",
    "other_group_public",
    "other_group_audience",
    "group_private_memory_actor_not_current_sender",
)

_PROFILE_CODES = (
    "profile_state_",
    "profile_review_",
    "profile_quality_",
    "profile_dimension_",
    "profile_value_",
    "profile_normalized_",
    "profile_evidence_",
    "profile_extraction_",
    "profile_conflict",
)

_OPEN_LOOP_EXPIRY_KEYS = (
    "expires_at",
    "deadline_at",
    "due_at",
    "resolved_at",
    "closed_at",
    "archived_at",
)


def _memory_metadata(memory: MemoryRecord | None) -> dict[str, Any]:
    if memory is None:
        return {}
    meta = getattr(memory, "metadata", None)
    return dict(meta) if isinstance(meta, dict) else {}


def _memory_owner_bot(memory: MemoryRecord | None) -> str:
    if memory is None:
        return ""
    meta = _memory_metadata(memory)
    raw = clean_text(getattr(memory, "owner_bot_id", "") or meta.get("owner_bot_id"), 120)
    if not raw or raw == "self":
        return ""
    platform = clean_text(getattr(memory, "platform", ""), 120)
    if platform and raw.casefold() == platform.casefold():
        return ""
    return raw


def _memory_persona_id(memory: MemoryRecord | None) -> str:
    if memory is None:
        return ""
    meta = _memory_metadata(memory)
    raw = clean_text(meta.get("persona_id"), 96)
    return "" if raw == "legacy" else raw


def _memory_user_id(memory: MemoryRecord | None) -> str:
    if memory is None:
        return ""
    scope = clean_text(getattr(memory, "scope", ""), 40).lower()
    if scope == "private":
        target = clean_text(session_target_id(getattr(memory, "session_id", ""), "private"), 120)
        if target:
            return target
    subject = getattr(memory, "subject", None)
    if subject is not None and clean_text(getattr(subject, "kind", ""), 20).lower() == "user":
        uid = clean_text(getattr(subject, "id", ""), 120)
        if uid:
            return uid
    obj = getattr(memory, "object", None)
    if obj is not None and clean_text(getattr(obj, "kind", ""), 20).lower() == "user":
        uid = clean_text(getattr(obj, "id", ""), 120)
        if uid:
            return uid
    return ""


def _memory_group_id(memory: MemoryRecord | None) -> str:
    if memory is None:
        return ""
    gid = clean_text(getattr(memory, "group_id", ""), 120)
    if gid:
        return gid
    scope = clean_text(getattr(memory, "scope", ""), 40).lower()
    if scope == "group":
        return clean_text(session_target_id(getattr(memory, "session_id", ""), "group"), 120)
    return ""


def _config_target_for_rule(rule_code: str) -> dict[str, str] | None:
    lower = clean_text(rule_code, 180).lower()
    if not lower:
        return None
    if lower.startswith("other_group_public"):
        return {
            "module_id": "visibility",
            "field_key": "allow_group_public_in_private",
            "label": "查看群聊可见性策略",
        }
    if lower.startswith("topology_disabled"):
        return {
            "module_id": "scope_control",
            "field_key": "group_topology_enabled",
            "label": "前往跨窗拓扑开关",
        }
    if lower.startswith("other_platform"):
        return {
            "module_id": "identity",
            "field_key": "merge_platform_accounts",
            "label": "前往跨平台账号合并",
        }
    if lower.startswith("bot_self"):
        return {
            "module_id": "visibility",
            "field_key": "allow_self_timeline_everywhere",
            "label": "查看自我时间线策略",
        }
    if lower.startswith("pending_review"):
        return {
            "module_id": "visibility",
            "field_key": "hide_pending_review",
            "label": "查看待审阅拦截设置",
        }
    if lower.startswith("raw_event_disabled"):
        return {
            "module_id": "memory_injection",
            "field_key": "include_raw_events",
            "label": "查看原始事件注入配置",
        }
    if lower.startswith("slot_capped") or lower.startswith("slot_cap"):
        slot_field = "stable_memory_limit"
        if "self_timeline" in lower:
            slot_field = "self_timeline_limit"
        elif "user_profile" in lower:
            slot_field = "user_profile_limit"
        elif "current_window" in lower:
            slot_field = "current_window_limit"
        elif "conversation_summary" in lower:
            slot_field = "conversation_summary_limit"
        return {
            "module_id": "context_orchestration_advanced",
            "field_key": slot_field,
            "label": "前往分槽配额配置",
        }
    if lower.startswith("budget_trimmed"):
        return {
            "module_id": "memory_injection",
            "field_key": "max_chars",
            "label": "前往注入预算配置",
        }
    if lower.startswith(("keyword_hit_too_weak", "low_score", "below_threshold", "no_query_terms")):
        return {
            "module_id": "retrieval",
            "field_key": "embedding_enabled",
            "label": "前往检索阈值与向量配置",
        }
    if lower.startswith(("dedup", "redundant", "mutable")):
        return {
            "module_id": "retrieval_advanced",
            "field_key": "mmr_redundancy_weight",
            "label": "前往去重与多样性配置",
        }
    return None


def classify_remediation(
    rule_code: str,
    memory: MemoryRecord | None = None,
    *,
    stage: str = "",
) -> dict[str, Any]:
    """Classify an exclusion reason into Category A/B/C and build actionable remediation options."""
    code = clean_text(rule_code, 180)
    lower = code.lower()
    stage_lower = clean_text(stage, 60).lower()

    if any(lower.startswith(prefix) for prefix in _CONTEXT_PREFIXES):
        category = "context"
    elif any(lower.startswith(prefix) for prefix in _LIFECYCLE_PREFIXES):
        category = "lifecycle"
    elif stage_lower in {"visibility", "acl"}:
        category = "context"
    elif stage_lower == "lifecycle":
        category = "lifecycle"
    else:
        category = "ranking"

    meta = _memory_metadata(memory)
    owner_bot = _memory_owner_bot(memory)
    persona_id = _memory_persona_id(memory)
    scope = clean_text(getattr(memory, "scope", ""), 40).lower() if memory else ""
    user_id = _memory_user_id(memory)
    group_id = _memory_group_id(memory)
    validity = clean_text(getattr(memory, "validity_status", ""), 32).lower() if memory else ""
    lifecycle = clean_text(getattr(memory, "lifecycle", ""), 32).lower() if memory else ""
    visibility = clean_text(getattr(memory, "visibility", ""), 32).lower() if memory else ""
    sensitivity = clean_text(getattr(memory, "sensitivity", ""), 32).lower() if memory else ""
    mention_policy = clean_text(meta.get("mention_policy"), 60).lower()
    profile_state = clean_text(meta.get("profile_state"), 40).lower()
    review_status = clean_text(getattr(memory, "review_status", ""), 32).lower() if memory else ""
    durability = clean_text(getattr(memory, "durability", ""), 32).lower() if memory else ""

    actions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def add_action(item: dict[str, Any]) -> None:
        key = clean_text(item.get("kind"), 60)
        if not key or key in seen_ids:
            return
        seen_ids.add(key)
        actions.append(item)

    can_simulate_context = bool(
        memory is not None
        and (
            owner_bot
            or persona_id
            or (scope == "private" and user_id)
            or (scope == "group" and group_id)
        )
    )
    if category == "context":
        if can_simulate_context:
            add_action(
                {
                    "kind": "simulate_context",
                    "label": "按此记忆上下文重新模拟",
                    "tone": "primary",
                    "context": {
                        "scope": scope if scope in {"private", "group"} else "all",
                        "user_id": user_id if scope == "private" else "",
                        "group_id": group_id if scope == "group" else "",
                        "bot_id": owner_bot,
                        "persona_id": persona_id,
                    },
                }
            )
        if any(lower.startswith(prefix) for prefix in _ACL_PREFIXES):
            add_action(
                {
                    "kind": "open_acl",
                    "label": "前往权限拓扑 (ACL)",
                    "tone": "ghost",
                    "view": "acl",
                }
            )
        cfg = _config_target_for_rule(lower)
        if cfg:
            add_action(
                {
                    "kind": "open_config",
                    "label": cfg["label"],
                    "tone": "ghost",
                    "module_id": cfg["module_id"],
                    "field_key": cfg["field_key"],
                }
            )
    elif category == "lifecycle":
        is_profile_issue = any(lower.startswith(prefix) for prefix in _PROFILE_CODES)
        is_mention_only = lower.startswith(("mention_policy", "avoid_unless_asked", "tone_only"))
        is_sensitivity_only = lower.startswith("sensitivity=restricted")
        if is_mention_only or is_sensitivity_only:
            add_action(
                {
                    "kind": "allow_direct_mention",
                    "label": "允许正常提及",
                    "tone": "primary",
                }
            )
            add_action(
                {
                    "kind": "reactivate",
                    "label": "恢复有效",
                    "tone": "ghost",
                }
            )
        else:
            reactivate_label = (
                "激活画像并恢复"
                if is_profile_issue
                else "通过审阅并恢复"
                if lower.startswith("pending_review")
                else "恢复有效"
            )
            add_action(
                {
                    "kind": "reactivate",
                    "label": reactivate_label,
                    "tone": "primary",
                }
            )
        if durability != "pinned":
            add_action(
                {
                    "kind": "promote_important",
                    "label": "提升为重要记忆（免衰减）",
                    "tone": "ghost",
                }
            )
        if (
            not is_mention_only
            and not is_sensitivity_only
            and (
                sensitivity == "restricted"
                or visibility == "internal"
                or mention_policy in {"avoid_unless_asked", "tone_only"}
            )
        ):
            add_action(
                {
                    "kind": "allow_direct_mention",
                    "label": "允许正常提及",
                    "tone": "ghost",
                }
            )
        cfg = _config_target_for_rule(lower)
        if cfg:
            add_action(
                {
                    "kind": "open_config",
                    "label": cfg["label"],
                    "tone": "ghost",
                    "module_id": cfg["module_id"],
                    "field_key": cfg["field_key"],
                }
            )
    else:
        add_action(
            {
                "kind": "promote_important",
                "label": "提升重要度 / 钉选",
                "tone": "primary",
            }
        )
        cfg = _config_target_for_rule(lower) or {
            "module_id": "retrieval",
            "field_key": "embedding_enabled",
            "label": "前往检索阈值与预算配置",
        }
        add_action(
            {
                "kind": "open_config",
                "label": cfg["label"],
                "tone": "ghost",
                "module_id": cfg["module_id"],
                "field_key": cfg["field_key"],
            }
        )
        if can_simulate_context and (owner_bot or persona_id):
            add_action(
                {
                    "kind": "simulate_context",
                    "label": "按此记忆上下文重新模拟",
                    "tone": "ghost",
                    "context": {
                        "scope": scope if scope in {"private", "group"} else "all",
                        "user_id": user_id if scope == "private" else "",
                        "group_id": group_id if scope == "group" else "",
                        "bot_id": owner_bot,
                        "persona_id": persona_id,
                    },
                }
            )

    # Secondary repair hint when inspecting a memory that also has lifecycle defects.
    if memory is not None and category != "lifecycle":
        if (
            validity in {"expired", "archived", "superseded", "quarantined"}
            or lifecycle == "archived"
            or review_status in {"pending", "rejected"}
            or profile_state in {"candidate", "pending", "rejected", "superseded", "archived"}
        ):
            add_action({"kind": "reactivate", "label": "恢复有效", "tone": "ghost"})
        if sensitivity == "restricted" or mention_policy in {"avoid_unless_asked", "tone_only"}:
            add_action({"kind": "allow_direct_mention", "label": "允许正常提及", "tone": "ghost"})

    return {
        "category": category,
        "actions": actions,
    }


def build_blocked_item_payload(
    memory: MemoryRecord,
    *,
    rule_code: str,
    reason: str = "",
    stage: str = "",
) -> dict[str, Any]:
    """Serialize an excluded memory record for lazy-loaded Microscope drill-down."""
    meta = _memory_metadata(memory)
    code = clean_text(rule_code, 180)
    detail_reason = clean_text(reason or code, 280)
    remediation = classify_remediation(code, memory, stage=stage)
    subject = getattr(memory, "subject", None)
    return {
        "id": clean_text(memory.id, 120),
        "content": clean_text(memory.content, 320),
        "memory_type": clean_text(memory.memory_type, 80),
        "scope": clean_text(memory.scope, 40),
        "session_id": clean_text(memory.session_id, 200),
        "user_id": _memory_user_id(memory),
        "group_id": _memory_group_id(memory),
        "subject_name": clean_text(getattr(subject, "name", ""), 80),
        "owner_bot_id": _memory_owner_bot(memory),
        "persona_id": _memory_persona_id(memory),
        "visibility": clean_text(memory.visibility, 40),
        "sayability": clean_text(getattr(memory, "sayability", ""), 40),
        "lifecycle": clean_text(memory.lifecycle, 40),
        "validity_status": clean_text(memory.validity_status, 32),
        "valid_from": clean_text(memory.valid_from, 80),
        "valid_to": clean_text(memory.valid_to, 80),
        "durability": clean_text(memory.durability, 32),
        "importance": round(float(memory.importance or 0.0), 4),
        "salience": round(float(memory.salience or 0.0), 4),
        "sensitivity": clean_text(memory.sensitivity, 32),
        "review_status": clean_text(memory.review_status, 32),
        "mention_policy": clean_text(meta.get("mention_policy"), 60),
        "profile_state": clean_text(meta.get("profile_state"), 40),
        "occurred_at": clean_text(memory.occurred_at or memory.created_at, 80),
        "created_at": clean_text(memory.created_at, 80),
        "rule_code": code,
        "reason": detail_reason,
        "stage": clean_text(stage, 40),
        "remediation_category": remediation["category"],
        "suggested_actions": remediation["actions"],
    }


def matches_blocked_item_query(memory: MemoryRecord, query: str) -> bool:
    """Fast case-insensitive filter for paginated excluded-memory drill-down."""
    needle = clean_text(query, 120).casefold()
    if not needle:
        return True
    meta = _memory_metadata(memory)
    subject = getattr(memory, "subject", None)
    haystacks = (
        getattr(memory, "content", ""),
        getattr(memory, "id", ""),
        getattr(memory, "memory_type", ""),
        getattr(memory, "owner_bot_id", ""),
        meta.get("owner_bot_id", ""),
        meta.get("persona_id", ""),
        getattr(memory, "session_id", ""),
        getattr(memory, "group_id", ""),
        getattr(subject, "name", "") if subject is not None else "",
        getattr(subject, "id", "") if subject is not None else "",
        " ".join(str(tag) for tag in (getattr(memory, "tags", None) or ())),
    )
    for text in haystacks:
        if text and needle in str(text).casefold():
            return True
    return False


def capture_remediation_state(memory: MemoryRecord) -> dict[str, Any]:
    """Capture a lossless snapshot of remediation-mutable fields for safe undo."""
    return {
        "validity_status": clean_text(memory.validity_status, 32) or "active",
        "valid_from": clean_text(memory.valid_from, 80),
        "valid_to": clean_text(memory.valid_to, 80),
        "lifecycle": clean_text(memory.lifecycle, 40) or "stable_memory",
        "visibility": clean_text(memory.visibility, 40) or "internal",
        "sayability": clean_text(getattr(memory, "sayability", ""), 40) or "indirect",
        "durability": clean_text(memory.durability, 32) or "normal",
        "importance": round(clamp_score(memory.importance, 0.3), 4),
        "salience": round(clamp_score(memory.salience, 0.3), 4),
        "sensitivity": clean_text(memory.sensitivity, 32) or "private",
        "review_status": clean_text(memory.review_status, 32) or "auto",
        "metadata": copy.deepcopy(memory.metadata if isinstance(memory.metadata, dict) else {}),
    }


def _default_visible_for_scope(scope: str) -> str:
    normalized = clean_text(scope, 40).lower()
    if normalized == "private":
        return "private_pair"
    if normalized == "group":
        return "group_public"
    return "shareable"


def _parse_iso_utc(value: str) -> datetime | None:
    raw = clean_text(value, 80)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def plan_memory_remediation(
    memory: MemoryRecord,
    action: str,
    *,
    previous_state: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Build atomic store update kwargs, undo snapshot, and Chinese summary for one remediation action."""
    normalized_action = clean_text(action, 40).lower()
    if normalized_action not in REMEDIATION_ACTIONS:
        raise ValueError(f"unsupported remediation action: {action}")

    captured = capture_remediation_state(memory)
    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    if normalized_action == "revert":
        if not isinstance(previous_state, dict) or not previous_state:
            raise ValueError("missing previous_state for revert")
        prev_meta = previous_state.get("metadata")
        if not isinstance(prev_meta, dict):
            prev_meta = captured["metadata"]
        prev_validity = normalize_validity_status(
            previous_state.get("validity_status"), captured["validity_status"]
        )
        prev_durability = normalize_durability(
            previous_state.get("durability"), captured["durability"]
        )
        prev_sensitivity = normalize_sensitivity(
            previous_state.get("sensitivity"), captured["sensitivity"]
        )
        prev_sayability = clean_text(previous_state.get("sayability"), 40).lower()
        if prev_sayability not in SAYABILITY_LEVELS:
            prev_sayability = captured["sayability"]
        update_kwargs: dict[str, Any] = {
            "validity_status": prev_validity,
            "valid_from": clean_text(previous_state.get("valid_from"), 80),
            "valid_to": clean_text(previous_state.get("valid_to"), 80),
            "lifecycle": clean_text(previous_state.get("lifecycle"), 40) or captured["lifecycle"],
            "visibility": clean_text(previous_state.get("visibility"), 40) or captured["visibility"],
            "sayability": prev_sayability,
            "durability": prev_durability,
            "importance": clamp_score(previous_state.get("importance"), captured["importance"]),
            "salience": clamp_score(previous_state.get("salience"), captured["salience"]),
            "sensitivity": prev_sensitivity,
            "review_status": clean_text(previous_state.get("review_status"), 32) or captured["review_status"],
            "metadata": copy.deepcopy(prev_meta),
        }
        return update_kwargs, captured, "已撤销刚才的修复，记忆已恢复至修改前状态"

    next_meta = copy.deepcopy(captured["metadata"])
    now_iso = current_time.isoformat()

    if normalized_action == "reactivate":
        next_lifecycle = captured["lifecycle"]
        if next_lifecycle in {"archived", "raw_event", "expired", "superseded"}:
            next_lifecycle = "stable_memory"
        next_valid_to = captured["valid_to"]
        valid_to_dt = _parse_iso_utc(next_valid_to)
        if valid_to_dt is not None and current_time >= valid_to_dt:
            next_valid_to = ""
        elif captured["validity_status"] == "expired":
            next_valid_to = ""
        if is_open_loop_candidate(memory) and open_loop_expired(memory, now=current_time):
            # Dedicated open-loop memories expire after OPEN_LOOP_DEFAULT_TTL from creation
            # when valid_to is empty; renew the active window by +30d so reactivation takes effect.
            next_valid_to = (current_time + OPEN_LOOP_DEFAULT_TTL).isoformat()
        next_valid_from = captured["valid_from"]
        valid_from_dt = _parse_iso_utc(next_valid_from)
        if valid_from_dt is not None and current_time < valid_from_dt:
            next_valid_from = ""
        next_review = captured["review_status"]
        if next_review in {"pending", "rejected"}:
            next_review = "approved"
        next_visibility = captured["visibility"]
        if next_visibility == "internal":
            next_visibility = _default_visible_for_scope(memory.scope)
        next_sensitivity = captured["sensitivity"]
        if next_sensitivity == "restricted":
            next_sensitivity = "private"

        for expiry_key in _OPEN_LOOP_EXPIRY_KEYS:
            next_meta.pop(expiry_key, None)
        if clean_text(next_meta.get("status"), 32).lower() in {"expired", "closed", "resolved", "archived"}:
            next_meta["status"] = "open"
        if clean_text(next_meta.get("validity_status"), 32).lower() in VALIDITY_STATUSES - {"active"}:
            next_meta["validity_status"] = "active"
        if "valid_to" in next_meta:
            next_meta["valid_to"] = next_valid_to
        if "valid_from" in next_meta:
            next_meta["valid_from"] = next_valid_from

        memory_type = clean_text(memory.memory_type, 80).lower()
        extractor = clean_text(next_meta.get("extractor"), 80).lower()
        producer_kind = clean_text(next_meta.get("producer_kind"), 80).lower()
        is_profile_like = (
            memory_type in PROFILE_MEMORY_TYPES
            or "profile_state" in next_meta
            or extractor.startswith("rule_")
            or producer_kind.startswith("rule_")
        )
        if is_profile_like:
            next_meta["profile_state"] = "active"
            next_meta["profile_status"] = "active"
            probe_ok, _probe_reason = profile_quality_decision(
                {"memory_type": memory.memory_type, "metadata": next_meta},
                require_active=True,
            )
            if not probe_ok:
                # Admin explicitly verified this profile record; detach rule-only gate while
                # preserving full original metadata inside previous_state for lossless revert.
                next_meta["extractor"] = "manual_verified"
                next_meta["producer_kind"] = "manual_verified"
                next_meta["admin_verified"] = True
                next_meta["quality_gate_passed"] = True

        next_meta["last_remediation"] = {"action": "reactivate", "at": now_iso}
        update_kwargs = {
            "validity_status": "active",
            "valid_from": next_valid_from,
            "valid_to": next_valid_to,
            "lifecycle": next_lifecycle,
            "visibility": next_visibility,
            "review_status": next_review,
            "sensitivity": next_sensitivity,
            "metadata": next_meta,
        }
        return update_kwargs, captured, "已恢复为有效可召回状态"

    if normalized_action == "promote_important":
        next_importance = round(max(captured["importance"], 0.90), 4)
        next_salience = round(max(captured["salience"], 0.90), 4)
        next_lifecycle = (
            "stable_memory"
            if captured["lifecycle"] in {"archived", "raw_event", "expired"}
            else captured["lifecycle"]
        )
        next_valid_to = captured["valid_to"]
        valid_to_dt = _parse_iso_utc(next_valid_to)
        expired_by_time = valid_to_dt is not None and current_time >= valid_to_dt
        if expired_by_time or captured["validity_status"] == "expired":
            next_valid_to = ""
        if is_open_loop_candidate(memory) and open_loop_expired(memory, now=current_time):
            next_valid_to = (current_time + OPEN_LOOP_DEFAULT_TTL).isoformat()
        next_validity = (
            "active"
            if expired_by_time
            or captured["validity_status"] in {"expired", "archived", "superseded", "quarantined"}
            else captured["validity_status"]
        )
        if "valid_to" in next_meta:
            next_meta["valid_to"] = next_valid_to
        if expired_by_time or clean_text(next_meta.get("validity_status"), 32).lower() in VALIDITY_STATUSES - {"active"}:
            next_meta["validity_status"] = "active"
        next_meta["memory_tier"] = "important"
        next_meta["memory_tier_manual"] = True
        next_meta["microscope_pinned"] = True
        next_meta["decay_mode"] = "no_decay"
        next_meta["last_remediation"] = {"action": "promote_important", "at": now_iso}
        update_kwargs = {
            "durability": "pinned",
            "importance": next_importance,
            "salience": next_salience,
            "lifecycle": next_lifecycle,
            "validity_status": next_validity,
            "valid_to": next_valid_to,
            "metadata": next_meta,
        }
        return update_kwargs, captured, "已提升为重要记忆并钉选（免衰减，重要性 ≥ 0.90）"

    # allow_direct_mention
    next_sensitivity = "private" if captured["sensitivity"] == "restricted" else captured["sensitivity"]
    next_visibility = (
        _default_visible_for_scope(memory.scope)
        if captured["visibility"] == "internal"
        else captured["visibility"]
    )
    next_meta["mention_policy"] = "direct"
    next_meta["mention_policy_source"] = "admin_remediation"
    next_meta["last_remediation"] = {"action": "allow_direct_mention", "at": now_iso}
    update_kwargs = {
        "sayability": "direct",
        "sensitivity": next_sensitivity,
        "visibility": next_visibility,
        "metadata": next_meta,
    }
    return update_kwargs, captured, "已放宽提及策略为允许正常提及"


__all__ = [
    "REMEDIATION_ACTIONS",
    "SAYABILITY_LEVELS",
    "build_blocked_item_payload",
    "capture_remediation_state",
    "classify_remediation",
    "matches_blocked_item_query",
    "plan_memory_remediation",
]

"""记忆的轻重分层：刻骨的留住原文，日常的到时候模糊。

这一层只回答一个问题——"这条记忆，她该记多久"。
答案不看时间，看它在两个人的关系里有多重：
  imprint   刻骨的（亲密、承诺、第一次、吵过又和好）——原文留着，永不归档
  important 要紧的（她明确说喜欢/在意/发生过什么）——留得久，慢慢模糊
  normal    日常的——照常衰减

落库时算一次（写入漏斗唯一），归档时再看一眼（归档 SQL 豁免）。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

TIER_IMPRINT = "imprint"
TIER_IMPORTANT = "important"
TIER_NORMAL = "normal"
TIER_CHOICES = (TIER_IMPRINT, TIER_IMPORTANT, TIER_NORMAL)

DURABILITY_BY_TIER = {
    TIER_IMPRINT: "pinned",
    TIER_IMPORTANT: "durable",
    TIER_NORMAL: "normal",
}

TIER_BY_DURABILITY = {
    "pinned": TIER_IMPRINT,
    "durable": TIER_IMPORTANT,
    "normal": TIER_NORMAL,
    "short": TIER_NORMAL,
    "ephemeral": TIER_NORMAL,
}

PROTECTED_TAGS = frozenset({"manual", "protected", "keep", "no_decay"})

MEMORABLE_GEO_EVENT_KINDS = frozenset(
    {"journey_milestone", "co_build_milestone", "milestone", "manual_pin"}
)


def is_memorable_metadata(metadata: Any) -> bool:
    """Return True when metadata carries durable milestone / visited-wishlist / memorable markers."""
    if not isinstance(metadata, Mapping):
        return False
    geo_kind = str(metadata.get("geo_event_kind") or "").strip().lower()
    if geo_kind in MEMORABLE_GEO_EVENT_KINDS:
        return True
    capsule_kind = str(metadata.get("capsule_kind") or "").strip().lower()
    if capsule_kind in MEMORABLE_GEO_EVENT_KINDS:
        return True
    if str(metadata.get("wishlist_status") or "").strip().lower() == "visited":
        return True
    if metadata.get("memorable") is True:
        return True
    return False


# 这些类型的记忆本身就是"她自己决定要记住的"，在缺省 LLM 档位时给 important 兜底。
STRONG_MEMORY_TYPES = frozenset(
    {
        "manual_memory",
        "explicit_memory",
        "assertion",
        "user_preference",
        "relationship_claim",
        "core_memory",
    }
)


def compact(text: Any, limit: int = 4000) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    return value[: max(1, int(limit or 4000))]


def normalize_llm_tier(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in TIER_CHOICES else ""


def classify_tier(
    content: Any,
    *,
    memory_type: str = "",
    durability: str = "normal",
    importance: float = 0.0,
    tags: Iterable[Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    scope: str = "",
    confidence: float | None = None,
    summary_quality: str = "",
) -> str:
    """定这条记忆的档位。已经被人为标高的不往回降。"""
    declared = str(durability or "").strip().lower()
    meta = metadata if isinstance(metadata, Mapping) else {}
    recorded = str(meta.get("memory_tier") or "").strip().lower()
    memory_type_key = str(memory_type or "").strip().lower()
    scope_key = str(scope or meta.get("scope") or "").strip().lower()
    # 只有「人手动定的档」才不可推翻（S10）。自动算出来的档位每次都重算，
    # 这样规则改严以后，以前的误判能被改回来，而不是永久钉死。
    # 人工痕迹：管理端钉的核心记忆、显式加的保护标签、或此前被标记 manual。
    manual_mark = bool(meta.get("memory_tier_manual"))
    if str(meta.get("managed_by") or "").strip().lower() in {"memory_panel", "panel", "user"}:
        manual_mark = True
    if memory_type_key == "core_memory":
        manual_mark = True
    if recorded in TIER_CHOICES and manual_mark:
        return recorded
    # 记过档位（哪怕是 pinned 这种物化结果）说明它当初是按内容判出来的，
    # 允许按新规则重算；只有「从没记过档位」的记录才拿 durability 兜底。
    if recorded not in TIER_CHOICES and declared in {"pinned", "durable"}:
        return TIER_BY_DURABILITY[declared]

    tag_set = {str(tag).strip().casefold() for tag in (tags or []) if str(tag).strip()}
    if tag_set & PROTECTED_TAGS:
        return TIER_IMPRINT

    # 降级为候选的单轮正则抽取不得被 strong_type 抬档。
    if meta.get("hybrid_regex_demoted"):
        return TIER_NORMAL

    memorable_floor = is_memorable_metadata(meta) and not bool(meta.get("degraded_summary"))

    # 优先采信总结 LLM 顺路给出的语义档位，并叠加确定性护栏：
    #   * 未通过证据门禁或已降级的候选摘要（含 degraded_summary）一律封死在 normal；
    #   * 群聊摘要最高封顶 important（绝不自动 imprint/pinned）；
    #   * 自动 imprint 必须满足 summary_quality == "normal" 且 confidence >= 0.7。
    llm_tier = normalize_llm_tier(meta.get("llm_memory_tier"))
    if not llm_tier and bool(meta.get("llm_structured_authoritative")):
        llm_tier = normalize_llm_tier(meta.get("memory_tier"))
    if llm_tier:
        effective_quality = str(summary_quality or meta.get("summary_quality") or "").strip().lower()
        evidence_ok = (
            meta.get("evidence_gate_passed") is not False
            and not bool(meta.get("degraded_summary"))
            and (not effective_quality or effective_quality == "normal")
        )
        if not evidence_ok:
            return TIER_IMPORTANT if memorable_floor else TIER_NORMAL
        conf_ok = True
        if confidence is not None:
            try:
                conf_ok = float(confidence) >= 0.7
            except (TypeError, ValueError):
                conf_ok = False
        if scope_key == "group" and llm_tier == TIER_IMPRINT:
            llm_tier = TIER_IMPORTANT
        if llm_tier == TIER_IMPRINT and not conf_ok:
            llm_tier = TIER_IMPORTANT
        if memorable_floor and llm_tier == TIER_NORMAL:
            return TIER_IMPORTANT
        return llm_tier

    # 无结构化 llm_memory_tier 时的确定性无词表兜底：
    # 强语义记忆类型或可纪念地理里程碑归 important，其余归 normal（绝不靠中文子串盲钉 imprint）。
    if not compact(content):
        return TIER_IMPORTANT if memorable_floor else TIER_NORMAL
    if memory_type_key in STRONG_MEMORY_TYPES or memorable_floor:
        return TIER_IMPORTANT
    return TIER_NORMAL


def durability_for_tier(tier: str) -> str:
    return DURABILITY_BY_TIER.get(str(tier or "").strip().lower(), "normal")


def tier_of(memory: Mapping[str, Any] | None) -> str:
    """从一行记忆里读出档位。"""
    if not isinstance(memory, Mapping):
        return TIER_NORMAL
    metadata = memory.get("metadata")
    if isinstance(metadata, str):
        try:
            import json as _json

            metadata = _json.loads(metadata)
        except Exception:
            metadata = None
    if isinstance(metadata, Mapping):
        recorded = str(metadata.get("memory_tier") or "").strip().lower()
        if recorded in TIER_CHOICES:
            return recorded
    return TIER_BY_DURABILITY.get(str(memory.get("durability") or "").strip().lower(), TIER_NORMAL)


def tier_rank(tier: str) -> int:
    order = {TIER_NORMAL: 1, TIER_IMPORTANT: 2, TIER_IMPRINT: 3}
    return order.get(str(tier or "").strip().lower(), 1)


def is_protected_from_retention(
    *,
    durability: Any = "",
    tags: Iterable[Any] | None = None,
    metadata: Any = None,
) -> bool:
    """这条记忆能不能被清理掉（归档/过期）。"""
    if str(durability or "").strip().lower() in {"pinned", "durable"}:
        return True
    tag_set = {str(tag).strip().casefold() for tag in (tags or []) if str(tag).strip()}
    if tag_set & PROTECTED_TAGS:
        return True
    if isinstance(metadata, Mapping):
        tier = str(metadata.get("memory_tier") or "").strip().lower()
        if tier in {TIER_IMPRINT, TIER_IMPORTANT}:
            return True
        if metadata.get("keep_forever"):
            return True
        if is_memorable_metadata(metadata):
            return True
    return False


def apply_tier_to_record(record: Any) -> str:
    """在写入漏斗里给记录定档：只升不降，并记下档位。"""
    raw_meta = getattr(record, "metadata", None)
    meta_map = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_conf = getattr(record, "confidence", None)
    try:
        conf_value: float | None = float(raw_conf) if raw_conf is not None else None
    except (TypeError, ValueError):
        conf_value = None
    try:
        tier = classify_tier(
            getattr(record, "content", ""),
            memory_type=str(getattr(record, "memory_type", "") or ""),
            durability=str(getattr(record, "durability", "normal") or "normal"),
            importance=float(getattr(record, "importance", 0.0) or 0.0),
            tags=getattr(record, "tags", None),
            metadata=meta_map,
            scope=str(getattr(record, "scope", "") or ""),
            confidence=conf_value,
            summary_quality=str(meta_map.get("summary_quality") or ""),
        )
    except Exception:
        return TIER_NORMAL

    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, dict):
        metadata = {}
        try:
            record.metadata = metadata
        except Exception:
            return tier
    metadata["memory_tier"] = tier
    # 人手动定的档打个记号，之后不再被自动重算推翻；自动档位不记号，允许修正。
    protected = bool(metadata.get("memory_tier_manual"))
    try:
        tag_set = {str(tag).strip().casefold() for tag in (getattr(record, "tags", None) or [])}
    except Exception:
        tag_set = set()
    if tier == TIER_IMPRINT and (tag_set & PROTECTED_TAGS):
        metadata["memory_tier_manual"] = True
        protected = True
    if (
        protected
        or str(metadata.get("managed_by") or "").strip().lower() in {"memory_panel", "panel", "user"}
        or str(getattr(record, "memory_type", "") or "").strip().lower() == "core_memory"
    ):
        metadata["memory_tier_source"] = "manual"
    elif metadata.get("hybrid_regex_demoted"):
        metadata["memory_tier_source"] = "hybrid_regex_demoted"
    elif normalize_llm_tier(metadata.get("llm_memory_tier")) or (
        bool(metadata.get("llm_structured_authoritative"))
        and normalize_llm_tier(metadata.get("memory_tier"))
    ):
        metadata["memory_tier_source"] = "llm_authoritative"
    else:
        metadata["memory_tier_source"] = "lexicon_fallback"

    current = str(getattr(record, "durability", "normal") or "normal").strip().lower()
    if (
        not protected
        and current in {"short", "ephemeral"}
        and (
            metadata.get("hybrid_regex_demoted")
            or (
                tier == TIER_NORMAL
                and (
                    bool(metadata.get("degraded_summary"))
                    or metadata.get("evidence_gate_passed") is False
                )
            )
        )
    ):
        return tier
    wanted = durability_for_tier(tier)
    rank = {"ephemeral": 0, "short": 1, "normal": 2, "durable": 3, "pinned": 4}
    # 升档永远允许；降档只允许「自动算的档位」——手动钉住的不动（S10）。
    if rank.get(wanted, 2) > rank.get(current, 2):
        try:
            record.durability = wanted
        except Exception:
            pass
    elif rank.get(wanted, 2) < rank.get(current, 2) and not protected:
        try:
            record.durability = wanted
        except Exception:
            pass
    return tier

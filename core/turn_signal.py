from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .models import clean_text


@dataclass(slots=True)
class TurnSignal:
    kind: str = "normal"
    low_information: bool = False
    reason: str = ""
    terms: list[str] | None = None
    context_dependent: bool = False
    standalone_request: bool = False
    emotional_tone: str = "neutral"
    intimacy_level: float = 0.0
    turn_posture: str = ""
    memory_recall_need: str = ""
    signal_source: str = "rules"


AFFECTION_CHARS = "摸贴抱蹭亲揉拍戳"
AFFECTION_UNITS = (
    "摸摸",
    "贴贴",
    "抱抱",
    "蹭蹭",
    "亲亲",
    "揉揉",
    "拍拍",
    "戳戳",
    "rua",
)
AFFECTION_TARGETS = {
    "你",
    "你呀",
    "你哦",
    "宝宝",
    "宝贝",
    "老婆",
    "姐姐",
    "妹妹",
    "头",
    "脑袋",
}
AFFECTION_TARGET_SUFFIXES = ("酱", "宝", "宝宝", "宝贝", "老婆", "亲", "达令", "亲爱的")
REACTION_TOKENS = {
    "嗯",
    "嗯嗯",
    "啊",
    "哦",
    "噢",
    "好",
    "好的",
    "行",
    "草",
    "乐",
    "哈",
    "哈哈",
    "哈哈哈",
    "？",
    "?",
    "什么",
    "啥",
    "对",
    "是",
    "收到",
    "了解",
    "明白",
    "知道啦",
    "没错",
    "好嘞",
    "好滴",
    "嗯呢",
    "嗯哼",
}
CORRECTION_TOKENS = {
    "不对",
    "不是",
    "错了",
    "不对吧",
    "不是吧",
    "不对啊",
    "不是啊",
    "不对呀",
    "不是呀",
    "并不是",
}
CORRECTION_MARKERS = (
    "你说错",
    "说错了",
    "答错了",
    "不是这个",
    "不是这样",
    "不对劲",
    "理解错",
    "搞错了",
    "记错了",
)
CONTEXT_DEPENDENT_MARKERS = (
    "刚才",
    "上面",
    "前面",
    "上一",
    "这",
    "那",
    "它",
    "他",
    "她",
    "继续",
    "接着",
    "再来",
    "再发",
    "再画",
    "也来",
    "同样",
    "换个",
    "还有",
    "为什么",
    "咋回事",
    "怎么回事",
    "啥意思",
)
STANDALONE_REQUEST_MARKERS = (
    "发一张",
    "来一张",
    "给我来",
    "给我发",
    "查一下",
    "搜一下",
    "搜索一下",
    "查询一下",
    "上传一下",
    "生成一张",
    "画一张",
    "总结一下",
    "解释一下",
    "修一下",
    "改一下",
)
TERM_STOPWORDS = {
    "给我",
    "你的",
    "一张",
    "一下",
    "这个",
    "那个",
    "什么",
    "怎么",
    "为什么",
    "可以",
    "是不是",
    "有没有",
    "知道",
    "当前",
    "用户",
}

# --- 情绪基调检测标记 ---
WARM_MARKERS = (
    "早点休息",
    "注意身体",
    "别太累",
    "照顾好自己",
    "你还好吗",
    "没事吧",
    "别担心",
    "别怕",
    "有我在",
    "陪你",
    "心疼",
    "乖",
    "摸摸头",
    "抱一下",
    "别着凉",
    "好好吃饭",
    "早点睡",
    "别熬夜",
    "注意安全",
    "慢慢来",
    "不着急",
    "没关系",
    "不要紧",
    "辛苦了",
    "谢谢你",
    "感谢",
    "你在就好了",
    "有你在",
)
PLAYFUL_MARKERS = (
    "哈哈哈",
    "你真逗",
    "笑死",
    "逗比",
    "好可爱",
    "太逗了",
    "笑不活了",
    "乐死",
    "你可真",
    "调皮",
    "捣蛋",
    "坏蛋",
    "小笨蛋",
    "笨蛋",
    "憨憨",
    "傻乎乎",
    "可爱的",
    "好玩",
    "有趣",
    "有意思",
    "嘿嘿",
    "嘻嘻",
    "略略",
    "嘤嘤",
    "汪汪",
    "喵喵",
    "哼",
    "哼唧",
    "嘚瑟",
    "得瑟",
)
SERIOUS_MARKERS = (
    "我需要",
    "认真说",
    "说真的",
    "重要",
    "正经",
    "说实话",
    "认真",
    "严肃",
    "正式",
    "必须",
    "一定要",
    "关键",
    "认真地问",
    "有个事",
    "有件事",
    "跟你说",
    "说一下",
    "讨论",
    "商量",
)
VULNERABLE_MARKERS = (
    "我好累",
    "不开心",
    "想哭",
    "害怕",
    "孤独",
    "难过",
    "撑不住",
    "好难过",
    "好累",
    "好难过",
    "心里难受",
    "心里不好受",
    "不知道怎么办",
    "好迷茫",
    "好无助",
    "好委屈",
    "好想哭",
    "崩溃",
    "抑郁",
    "焦虑",
    "睡不着",
    "做噩梦",
    "没安全感",
    "好孤单",
    "好寂寞",
    "没人理",
    "没人懂",
    "好压抑",
    "好窒息",
    "想消失",
    "没意义",
    "好绝望",
)
DISTRESSED_MARKERS = (
    "气死",
    "烦死了",
    "受不了",
    "太烦了",
    "烦透了",
    "气死我了",
    "气炸了",
    "被气到",
    "好生气",
    "好气",
    "烦人",
    "恶心",
    "无语",
    "服了",
    "醉了",
    "离谱",
    "太过分",
    "不可理喻",
    "岂有此理",
    "受不了了",
    "要疯了",
    "要崩溃",
)
NOSTALGIC_MARKERS = (
    "还记得",
    "以前",
    "那时候",
    "怀念",
    "好想念",
    "从前",
    "过去",
    "当初",
    "原来",
    "曾经",
    "那年",
    "那天",
    "好想念以前",
    "好怀念",
    "忆当年",
    "回忆起",
    "想起",
    "记起",
    "印象中",
    "依稀记得",
)
INTIMACY_MARKERS = (
    "我想你",
    "好想你",
    "喜欢你",
    "爱你",
    "好喜欢",
    "舍不得",
    "不想分开",
    "依赖你",
    "离不开你",
    "你是我的",
    "只对你",
    "只有你",
    "特别的人",
    "最重要",
    "最信任",
    "最亲近",
    "说心里话",
    "心里话",
    "跟你讲个秘密",
    "偷偷告诉你",
    "没跟别人说过",
    "只跟你说过",
    "你是第一个",
    "你是唯一",
    "我好在意",
    "真的很在乎",
    "怕失去你",
    "怕你不要我",
    "不想让你失望",
    "怕你生气",
)


_VALID_RECALL_NEEDS = frozenset({"none", "light", "deep"})
_VALID_TONES = frozenset({
    "neutral",
    "warm",
    "playful",
    "serious",
    "vulnerable",
    "distressed",
    "nostalgic",
    "stressed",
    "upset",
    "distant",
})
_TONE_DEFAULT_INTIMACY = {
    "vulnerable": 0.65,
    "warm": 0.55,
    "nostalgic": 0.45,
    "playful": 0.35,
    "distressed": 0.3,
    "upset": 0.3,
    "stressed": 0.25,
    "serious": 0.15,
    "distant": 0.0,
    "neutral": 0.0,
}


def _extract_bundle_fields(raw_bundle: Any) -> dict[str, Any] | None:
    """Normalize an optional shared Laya/turn-intent bundle without extra module coupling."""
    if raw_bundle is None:
        return None
    if getattr(raw_bundle, "is_laya_bundle", None) is False:
        return None
    if isinstance(raw_bundle, Mapping):
        if raw_bundle.get("is_laya_bundle") is False:
            return None
        getter = raw_bundle.get
    else:
        getter = lambda key, default="": getattr(raw_bundle, key, default)
    raw_source = getter("source", "")
    if raw_source is not None and not isinstance(raw_source, str):
        return None
    source = clean_text(raw_source, 48).lower() if isinstance(raw_source, str) else ""
    # Align strictly with #197 HybridRecallGate: reject non-authoritative sources
    # such as "rules_only", "fallback", "heuristic", "degraded", etc.
    if source and source != "laya_bundle":
        return None
    source = "laya_bundle"

    raw_recall = getter("memory_recall_need", "")
    recall_need = clean_text(raw_recall, 24).lower() if isinstance(raw_recall, str) else ""
    if recall_need not in _VALID_RECALL_NEEDS:
        recall_need = ""
    if recall_need:
        has_head = getattr(raw_bundle, "has_head", None) if not isinstance(raw_bundle, Mapping) else None
        if callable(has_head):
            try:
                if not has_head("memory_recall_need"):
                    recall_need = ""
            except Exception:
                recall_need = ""
        else:
            raw_heads = getter("evaluated_heads", None)
            if isinstance(raw_heads, (list, tuple, set, frozenset)) and raw_heads:
                if "memory_recall_need" not in raw_heads:
                    recall_need = ""
    raw_tone = getter("turn_tone", "")
    if not (isinstance(raw_tone, str) and raw_tone.strip()):
        raw_tone = getter("emotional_tone", "")
    turn_tone = clean_text(raw_tone, 24).lower() if isinstance(raw_tone, str) else ""
    if turn_tone not in _VALID_TONES:
        turn_tone = ""
    raw_posture = getter("turn_posture", "")
    turn_posture = clean_text(raw_posture, 32).lower() if isinstance(raw_posture, str) else ""
    if not (recall_need or turn_tone or turn_posture):
        return None
    raw_intimacy = getter("intimacy_level", None)
    try:
        intimacy = max(0.0, min(1.0, float(raw_intimacy))) if raw_intimacy is not None else None
    except (TypeError, ValueError):
        intimacy = None
    return {
        "memory_recall_need": recall_need,
        "turn_tone": turn_tone,
        "turn_posture": turn_posture,
        "intimacy_level": intimacy,
        "source": source,
    }


def analyze_turn_signal(
    text: str,
    *,
    laya_turn_bundle: Any = None,
    turn_intent_bundle: Any = None,
    role_aliases: Iterable[str] | None = None,
) -> TurnSignal:
    compact = _compact_message(text)
    terms = message_terms(text)
    normalized_role_aliases = _normalize_role_aliases(role_aliases)
    bundle = _extract_bundle_fields(
        laya_turn_bundle if laya_turn_bundle is not None else turn_intent_bundle
    )
    if bundle is not None:
        emotional_tone = bundle["turn_tone"] or _detect_emotional_tone(compact)
        intimacy_level = (
            bundle["intimacy_level"]
            if bundle["intimacy_level"] is not None
            else (
                _TONE_DEFAULT_INTIMACY.get(bundle["turn_tone"], 0.0)
                if bundle["turn_tone"]
                else _detect_intimacy_level(compact)
            )
        )
        recall_need = bundle["memory_recall_need"]
        turn_posture = bundle["turn_posture"]
        signal_source = bundle["source"]
        if not compact:
            return TurnSignal(
                kind="empty",
                low_information=True,
                reason="empty_message",
                terms=terms,
                emotional_tone="neutral",
                intimacy_level=0.0,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        # Do NOT fold recall_need == "none" into low_information=True here:
        # TurnSignal only passes through the Laya recall hint alongside local
        # linguistic signals so downstream configurable recall_gate.mode
        # (off / rules_only / laya_only / auto) retains sole gating authority.
        context_dependent = (
            False if recall_need == "deep" else _has_context_dependent_marker(compact)
        )
        standalone_request = _has_standalone_request_marker(compact)
        if recall_need in {"light", "deep"}:
            return TurnSignal(
                kind="normal",
                low_information=False,
                reason=f"laya_bundle:memory_recall_need={recall_need}",
                terms=terms,
                context_dependent=context_dependent,
                standalone_request=standalone_request,
                emotional_tone=emotional_tone,
                intimacy_level=intimacy_level,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        if _is_reaction_only(compact):
            return TurnSignal(
                kind="reaction",
                low_information=True,
                reason="reaction_only",
                terms=terms,
                emotional_tone=emotional_tone,
                intimacy_level=intimacy_level,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        if _is_affection_only(compact, role_aliases=normalized_role_aliases):
            return TurnSignal(
                kind="affection",
                low_information=True,
                reason="affection_only",
                terms=terms,
                emotional_tone=emotional_tone,
                intimacy_level=max(intimacy_level, 0.72),
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        if _is_correction_only(compact):
            return TurnSignal(
                kind="correction",
                low_information=True,
                context_dependent=True,
                reason="correction_only",
                terms=terms,
                emotional_tone=emotional_tone,
                intimacy_level=intimacy_level,
                turn_posture=turn_posture,
                memory_recall_need=recall_need,
                signal_source=signal_source,
            )
        return TurnSignal(
            terms=terms,
            context_dependent=context_dependent,
            standalone_request=standalone_request,
            emotional_tone=emotional_tone,
            intimacy_level=intimacy_level,
            turn_posture=turn_posture,
            memory_recall_need=recall_need,
            signal_source=signal_source,
        )

    context_dependent = _has_context_dependent_marker(compact)
    standalone_request = _has_standalone_request_marker(compact)
    emotional_tone = _detect_emotional_tone(compact)
    intimacy_level = _detect_intimacy_level(compact)
    if not compact:
        return TurnSignal(
            kind="empty",
            low_information=True,
            reason="empty_message",
            terms=terms,
            emotional_tone="neutral",
            intimacy_level=0.0,
        )
    if _is_reaction_only(compact):
        return TurnSignal(
            kind="reaction",
            low_information=True,
            reason="reaction_only",
            terms=terms,
            emotional_tone="playful" if any(m in compact for m in ("哈", "嘻", "嘿", "草", "乐")) else "neutral",
            intimacy_level=intimacy_level,
        )
    if _is_affection_only(compact, role_aliases=normalized_role_aliases):
        return TurnSignal(
            kind="affection",
            low_information=True,
            reason="affection_only",
            terms=terms,
            emotional_tone="warm",
            intimacy_level=max(intimacy_level, 0.72),
        )
    if _is_correction_only(compact):
        return TurnSignal(
            kind="correction",
            low_information=True,
            context_dependent=True,
            reason="correction_only",
            terms=terms,
            emotional_tone="serious",
            intimacy_level=intimacy_level,
        )
    return TurnSignal(
        terms=terms,
        context_dependent=context_dependent,
        standalone_request=standalone_request,
        emotional_tone=emotional_tone,
        intimacy_level=intimacy_level,
    )


def _compact_message(text: str) -> str:
    value = clean_text(text, 1200)
    value = re.sub(r"\[At:\d+\]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"@\S+", "", value)
    value = re.sub(r"[\s,，。.!！~～…、:：;；\"'“”‘’()（）\[\]【】<>《》]+", "", value)
    return value.lower()


def _normalize_role_aliases(role_aliases: Iterable[str] | None) -> frozenset[str]:
    if not role_aliases:
        return frozenset()
    if isinstance(role_aliases, str):
        items: Iterable[str] = (role_aliases,)
    else:
        items = role_aliases
    normalized: set[str] = set()
    for item in items:
        compact = _compact_message(clean_text(item, 40))
        if compact and len(compact) <= 16:
            normalized.add(compact)
    return frozenset(normalized)


def _is_affection_only(compact: str, *, role_aliases: frozenset[str] = frozenset()) -> bool:
    if not compact:
        return False
    rest = compact
    for unit in AFFECTION_UNITS:
        rest = rest.replace(unit, "")
    if not rest:
        return True
    if _is_affection_target(rest, role_aliases=role_aliases):
        return True
    if len(compact) >= 2 and all(ch in AFFECTION_CHARS for ch in compact):
        return True
    return False


def _is_affection_target(rest: str, *, role_aliases: frozenset[str] = frozenset()) -> bool:
    if not rest:
        return True
    if rest in AFFECTION_TARGETS or (role_aliases and rest in role_aliases):
        return True
    if len(rest) <= 4 and re.fullmatch(r"[\u4e00-\u9fff]+", rest):
        if len(rest) == 2 and rest[0] == rest[1]:
            return True
        if any(rest.endswith(suffix) for suffix in AFFECTION_TARGET_SUFFIXES):
            return True
    return False


def _is_reaction_only(compact: str) -> bool:
    if compact in REACTION_TOKENS:
        return True
    if len(compact) <= 12 and re.fullmatch(r"(哈|呵|嘿|嘻|嗯|啊|哦|噢|唔|哇|草|乐)+", compact):
        return True
    return False


def _is_correction_only(compact: str) -> bool:
    if compact in CORRECTION_TOKENS:
        return True
    return len(compact) <= 12 and any(marker in compact for marker in CORRECTION_MARKERS)


def message_terms(text: str, *, limit: int = 40) -> list[str]:
    compact = _compact_message(text)
    if not compact:
        return []
    terms: list[str] = []
    terms.extend(re.findall(r"[a-z0-9_]{2,}", compact))
    chinese = re.findall(r"[\u4e00-\u9fff]+", compact)
    for block in chinese:
        if len(block) <= 1:
            continue
        if len(block) <= 4:
            terms.append(block)
        for size in (2, 3, 4):
            if len(block) < size:
                continue
            terms.extend(block[index : index + size] for index in range(0, len(block) - size + 1))
    filtered = [
        term
        for term in terms
        if len(term) >= 2 and term not in TERM_STOPWORDS and not _is_stopword_like(term)
    ]
    return list(dict.fromkeys(filtered))[:limit]


def _has_context_dependent_marker(compact: str) -> bool:
    return any(marker in compact for marker in CONTEXT_DEPENDENT_MARKERS)


def _has_standalone_request_marker(compact: str) -> bool:
    if any(marker in compact for marker in STANDALONE_REQUEST_MARKERS):
        return True
    if re.search(r"(?:请|帮我|给我|能不能|可以帮我)(?:上传|生成|画|搜索|查询|查|总结|解释|修复|修改|优化|改)", compact):
        return True
    if re.match(r"(?:上传|生成|画|搜索|查询|查|总结|解释|修复|修改|优化|改)(?:一下|一张|一个|个)", compact):
        return True
    return bool(
        re.search(
            r"(?:给我|请|能不能|可以|来)?(?:讲|说|编|写|来)(?:一个|个|一段|段|一则|则|一篇|篇)?"
            r"(?:冷笑话|笑话|故事|段子|谜语|脑筋急转弯)",
            compact,
        )
    )


def _is_stopword_like(term: str) -> bool:
    if term in TERM_STOPWORDS:
        return True
    if re.fullmatch(r"[的是了嘛吗呢吧呀哦啊]+", term):
        return True
    return False


def _detect_emotional_tone(compact: str) -> str:
    """Detect the emotional tone of a message for persona-aware injection."""
    if not compact:
        return "neutral"
    scores = {
        "vulnerable": sum(1 for m in VULNERABLE_MARKERS if m in compact),
        "distressed": sum(1 for m in DISTRESSED_MARKERS if m in compact),
        "nostalgic": sum(1 for m in NOSTALGIC_MARKERS if m in compact),
        "warm": sum(1 for m in WARM_MARKERS if m in compact),
        "playful": sum(1 for m in PLAYFUL_MARKERS if m in compact),
        "serious": sum(1 for m in SERIOUS_MARKERS if m in compact),
    }
    best_tone = max(scores, key=scores.get)
    if scores[best_tone] <= 0:
        return "neutral"
    return best_tone


def _detect_intimacy_level(compact: str) -> float:
    """Estimate intimacy level (0.0-1.0) based on vulnerability and closeness markers."""
    if not compact:
        return 0.0
    intimacy_hits = sum(1 for m in INTIMACY_MARKERS if m in compact)
    vulnerable_hits = sum(1 for m in VULNERABLE_MARKERS if m in compact)
    warm_hits = sum(1 for m in WARM_MARKERS if m in compact)
    playful_hits = sum(1 for m in PLAYFUL_MARKERS if m in compact)
    affection_hits = sum(1 for unit in AFFECTION_UNITS if unit in compact)
    level = 0.0
    level += min(0.45, intimacy_hits * 0.22)
    level += min(0.25, vulnerable_hits * 0.12)
    level += min(0.18, warm_hits * 0.09)
    level += min(0.12, affection_hits * 0.10)
    level += min(0.08, playful_hits * 0.04)
    return max(0.0, min(1.0, round(level, 3)))

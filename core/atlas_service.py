"""Clean-room MIT Memory Atlas backend service.

Provides read-only, zero-write-contention vector-space projection (pure-NumPy
Randomized SVD + 24D kNN manifold refinement + automatic Chinese cluster
labeling), 3-tier progressive LOD knowledge & relationship graph aggregation,
real-time semantic query probing with offline FTS fallback, and an isolated
sidecar SQLite cache (``atlas_cache.db``).

100% clean-room original MIT implementation.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from typing import Any, Awaitable, Callable
import weakref
import zlib

from .models import SessionContext, clean_text, json_loads
from .performance_tuning import (
    ATLAS_TIER_DEFAULTS,
    ATLAS_TIER_SENTINEL,
    CONCRETE_PERFORMANCE_TIERS,
    PERFORMANCE_TIER_BY_ID,
    resolve_performance_plan,
)
from .store import _normalize_embedding_vector_values, _unpack_embedding_vector
from .vector_search import (
    get_shared_query_embedding,
    parse_iso_timestamp,
    put_shared_query_embedding,
)

ATLAS_CACHE_FILENAME = "atlas_cache.db"
ATLAS_SCHEMA_VERSION = 3


@dataclass(frozen=True)
class AtlasTierPolicy:
    """Memory Atlas runtime policy aligned natively with plugin performance tiers."""

    profile: str
    effective_tier: str
    label: str
    max_stars: int
    max_knn_links: int
    edge_density: str
    swr_vector_delta: int
    swr_graph_delta: int
    swr_max_age_seconds: float
    prewarm_policy: str
    render_quality: str
    svd_power_iters: int
    graph_macro_nodes: int
    graph_macro_edges: int
    graph_full_nodes: int
    graph_full_edges: int
    max_clusters: int = 20
    background_prewarm_enabled: bool = True
    atlas_perf_tier: str = ATLAS_TIER_SENTINEL
    policy_fingerprint: str = ""
    sqlite_cache_size_kib: int = -32768
    sqlite_mmap_size_bytes: int = 256 * 1024 * 1024

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "atlas_perf_tier": self.atlas_perf_tier,
            "effective_tier": self.effective_tier,
            "label": self.label,
            "max_stars": self.max_stars,
            "max_clusters": self.max_clusters,
            "max_knn_links": self.max_knn_links,
            "edge_density": self.edge_density,
            "swr_vector_delta": self.swr_vector_delta,
            "swr_graph_delta": self.swr_graph_delta,
            "swr_max_age_seconds": int(self.swr_max_age_seconds),
            "prewarm_policy": self.prewarm_policy,
            "background_prewarm_enabled": self.background_prewarm_enabled,
            "render_quality": self.render_quality,
            "graph_macro_nodes": self.graph_macro_nodes,
            "graph_full_nodes": self.graph_full_nodes,
            "policy_fingerprint": self.policy_fingerprint,
        }


_ATLAS_TIER_DEFAULTS: dict[str, dict[str, Any]] = {
    "eco": {
        "max_stars": 4000,
        "max_knn_links": 2500,
        "edge_density": "focus",
        "swr_vector_delta": 120,
        "swr_graph_delta": 240,
        "swr_max_age_seconds": 1800.0,
        "prewarm_policy": "on_demand",
        "render_quality": "eco",
        "svd_power_iters": 0,
        "graph_macro_nodes": 220,
        "graph_macro_edges": 600,
        "graph_full_nodes": 2000,
        "graph_full_edges": 6000,
    },
    "compat": {
        "max_stars": 6000,
        "max_knn_links": 4000,
        "edge_density": "backbone",
        "swr_vector_delta": 90,
        "swr_graph_delta": 180,
        "swr_max_age_seconds": 1200.0,
        "prewarm_policy": "on_demand",
        "render_quality": "balanced",
        "svd_power_iters": 0,
        "graph_macro_nodes": 280,
        "graph_macro_edges": 750,
        "graph_full_nodes": 2800,
        "graph_full_edges": 8500,
    },
    "balanced": {
        "max_stars": 12000,
        "max_knn_links": 6000,
        "edge_density": "backbone",
        "swr_vector_delta": 36,
        "swr_graph_delta": 80,
        "swr_max_age_seconds": 600.0,
        "prewarm_policy": "idle",
        "render_quality": "balanced",
        "svd_power_iters": 1,
        "graph_macro_nodes": 350,
        "graph_macro_edges": 900,
        "graph_full_nodes": 4000,
        "graph_full_edges": 12000,
    },
    "turbo": {
        "max_stars": 25000,
        "max_knn_links": 7500,
        "edge_density": "backbone",
        "swr_vector_delta": 16,
        "swr_graph_delta": 40,
        "swr_max_age_seconds": 300.0,
        "prewarm_policy": "eager",
        "render_quality": "high",
        "svd_power_iters": 1,
        "graph_macro_nodes": 420,
        "graph_macro_edges": 1100,
        "graph_full_nodes": 6000,
        "graph_full_edges": 18000,
    },
}


def resolve_atlas_tier_policy(service: Any = None, *, tier_override: str = "") -> AtlasTierPolicy:
    """Resolve Atlas performance policy purely read-only from global + atlas.* performance settings."""
    profile = "auto"
    atlas_perf_tier = ATLAS_TIER_SENTINEL
    effective_tier = "balanced"
    cache_kib = -32768
    mmap_bytes = 256 * 1024 * 1024
    plan = None

    forced = clean_text(tier_override, 24).lower()
    if forced in CONCRETE_PERFORMANCE_TIERS:
        profile = forced
        atlas_perf_tier = forced
        effective_tier = forced
    else:
        if service is not None:
            plan_fn = getattr(service, "performance_plan", None)
            if callable(plan_fn):
                try:
                    plan = plan_fn()
                except Exception:
                    plan = None
            if plan is None:
                cfg = getattr(service, "config", None)
                raw_cfg = getattr(cfg, "raw", None) if cfg is not None else None
                if isinstance(raw_cfg, dict):
                    try:
                        plan = resolve_performance_plan(raw_cfg)
                    except Exception:
                        plan = None
        if plan is None:
            try:
                plan = resolve_performance_plan({})
            except Exception:
                plan = None

        if plan is not None:
            profile = str(getattr(plan, "requested_profile", "auto") or "auto")
            atlas_perf_tier = str(getattr(plan, "atlas_perf_tier", ATLAS_TIER_SENTINEL) or ATLAS_TIER_SENTINEL).lower()
            cand = str(
                getattr(plan, "effective_atlas_tier", None)
                or getattr(plan, "effective_tier", "balanced")
                or "balanced"
            ).lower()
            effective_tier = cand if cand in CONCRETE_PERFORMANCE_TIERS else "balanced"
            try:
                cache_kib = int(plan.sqlite_cache_size_kib)
                mmap_bytes = int(plan.sqlite_mmap_size_bytes)
            except Exception:
                pass

    base = _ATLAS_TIER_DEFAULTS.get(effective_tier, _ATLAS_TIER_DEFAULTS["balanced"])
    tier_atlas_defaults = ATLAS_TIER_DEFAULTS.get(effective_tier, ATLAS_TIER_DEFAULTS["balanced"])

    if plan is not None and forced not in CONCRETE_PERFORMANCE_TIERS:
        max_stars = max(500, min(50000, int(getattr(plan, "atlas_max_vector_points", base["max_stars"]))))
        max_clusters = max(4, min(48, int(getattr(plan, "atlas_max_clusters", tier_atlas_defaults["max_clusters"]))))
        graph_macro_nodes = max(80, min(2000, int(getattr(plan, "atlas_core_graph_max_nodes", base["graph_macro_nodes"]))))
        graph_full_nodes = max(500, min(20000, int(getattr(plan, "atlas_full_graph_max_nodes", base["graph_full_nodes"]))))
        swr_max_age_seconds = float(max(30, min(86400, int(getattr(plan, "atlas_cache_ttl_seconds", base["swr_max_age_seconds"])))))
        bg_prewarm_enabled = bool(getattr(plan, "atlas_background_prewarm_enabled", tier_atlas_defaults["background_prewarm_enabled"]))
    else:
        max_stars = int(base["max_stars"])
        max_clusters = int(tier_atlas_defaults["max_clusters"])
        graph_macro_nodes = int(base["graph_macro_nodes"])
        graph_full_nodes = int(base["graph_full_nodes"])
        swr_max_age_seconds = float(base["swr_max_age_seconds"])
        bg_prewarm_enabled = bool(tier_atlas_defaults["background_prewarm_enabled"])

    base_prewarm = str(base["prewarm_policy"])
    if not bg_prewarm_enabled:
        prewarm_policy = "on_demand"
    else:
        prewarm_policy = base_prewarm if base_prewarm != "on_demand" else "idle"

    graph_macro_edges = max(
        200,
        min(6000, max(int(base["graph_macro_edges"]), int(round(graph_macro_nodes * 2.6)))),
    )
    graph_full_edges = max(
        1500,
        min(60000, max(int(base["graph_full_edges"]), int(round(graph_full_nodes * 3.0)))),
    )
    fingerprint = (
        f"t={effective_tier}:m={max_stars}:k={max_clusters}:"
        f"cm={graph_macro_nodes}:fm={graph_full_nodes}:ttl={int(swr_max_age_seconds)}:pw={int(bg_prewarm_enabled)}"
    )
    spec = PERFORMANCE_TIER_BY_ID.get(effective_tier)
    return AtlasTierPolicy(
        profile=profile,
        effective_tier=effective_tier,
        label=spec.label if spec else effective_tier,
        max_stars=max_stars,
        max_knn_links=int(base["max_knn_links"]),
        edge_density=str(base["edge_density"]),
        swr_vector_delta=int(base["swr_vector_delta"]),
        swr_graph_delta=int(base["swr_graph_delta"]),
        swr_max_age_seconds=swr_max_age_seconds,
        prewarm_policy=prewarm_policy,
        render_quality=str(base["render_quality"]),
        svd_power_iters=int(base["svd_power_iters"]),
        graph_macro_nodes=graph_macro_nodes,
        graph_macro_edges=graph_macro_edges,
        graph_full_nodes=graph_full_nodes,
        graph_full_edges=graph_full_edges,
        max_clusters=max_clusters,
        background_prewarm_enabled=bg_prewarm_enabled,
        atlas_perf_tier=atlas_perf_tier,
        policy_fingerprint=fingerprint,
        sqlite_cache_size_kib=cache_kib,
        sqlite_mmap_size_bytes=mmap_bytes,
    )

DURABILITY_ORDER = ("ephemeral", "short", "normal", "durable", "pinned")
DURABILITY_INDEX = {name: idx for idx, name in enumerate(DURABILITY_ORDER)}

EMOTION_DICT = ("none", "warm", "scar", "vulnerable", "other")
_EMOTION_WARM = frozenset({"warm_memory", "comfort", "gratitude", "affection", "joy", "happy", "warm"})
_EMOTION_SCAR = frozenset({"scar_touched", "hurt", "conflict", "sad", "grief", "scar", "pain"})
_EMOTION_VULNERABLE = frozenset({"vulnerable", "anxious", "lonely", "fear", "worry", "stress"})

RELATION_LABELS: dict[str, str] = {
    "participated_in": "参与",
    "mentioned_fact": "提及事实",
    "has_topic": "关联主题",
    "has_fact": "包含事实",
    "contains_memory": "包含记忆",
    "about_topic": "关于主题",
    "member_of_group": "群成员",
    "co_topic": "共同话题",
    "co_memory": "共同记忆",
    "related_to": "相关",
    "knows": "认识",
    "friend_of": "朋友",
    "family_of": "家人",
    "colleague_of": "同事",
    "semantic_neighbor": "语义近邻",
    "focus_link": "焦点关联",
}

MEMORY_TYPE_ZH: dict[str, str] = {
    "conversation_summary": "会话摘要",
    "self_action": "自身行为",
    "assertion": "明确断言",
    "fact": "事实",
    "stable_fact": "稳定事实",
    "user_fact": "用户事实",
    "manual_memory": "手动记忆",
    "explicit_memory": "显式记忆",
    "profile": "画像",
    "user_profile": "用户画像",
    "user_habit": "习惯",
    "preference": "偏好",
    "user_preference": "用户偏好",
    "relationship": "关系",
    "relationship_claim": "关系认知",
    "relationship_phase_summary": "关系阶段",
    "event": "事件",
    "conversation_event": "对话事件",
    "important_event": "重要事件",
    "timeline_event": "时间线事件",
    "state": "状态",
    "current_state": "当前状态",
    "stable_state": "稳定状态",
    "promise": "约定",
    "promise_memory": "承诺记忆",
    "schedule": "日程",
    "schedule_fragment": "日程片段",
    "daily_digest": "每日摘要",
    "thought": "思绪",
    "companion_note": "陪伴笔记",
    "internal_note": "内部笔记",
    "emotion": "情绪",
}

BAND_LABELS: dict[str, str] = {
    "imprint": "刻骨的人",
    "important": "很重要的人",
    "close": "亲近的人",
    "familiar": "熟人",
    "acquaintance": "认识的人",
    "stranger": "路过的人",
}

_CLUSTER_STOPWORDS = frozenset(
    {
        "的", "了", "是", "在", "我", "你", "他", "她", "它", "们", "这", "那", "就", "都",
        "也", "和", "与", "或", "但", "而", "对", "把", "被", "让", "给", "到", "从", "去",
        "来", "说", "看", "想", "做", "有", "没有", "不是", "可以", "因为", "所以", "如果",
        "虽然", "但是", "然后", "随后", "接着", "后来", "不过", "于是", "其实", "应该", "可能",
        "就是", "只是", "或者", "而且", "这个", "那个", "这么", "那么", "这样", "那样", "一点",
        "有些", "有点", "时候", "时间", "事情", "问题", "地方", "方面", "情况", "今天", "昨天",
        "明天", "现在", "最近", "平时", "经常", "总是", "偶尔", "突然", "终于", "已经", "一直",
        "一起", "一下", "一些", "一个", "一样", "非常", "比较", "还是", "觉得", "感觉", "发现",
        "以为", "想要", "希望", "知道", "记得", "忘记", "表示", "提到", "说起", "聊到", "讨论",
        "聊天", "对话", "消息", "回复", "内容", "记录", "记忆", "提醒", "主动", "用户", "群聊",
        "私聊", "自己", "对方", "大家", "我们", "你们", "他们", "她们", "别人", "什么", "怎么",
        "为什么", "这里", "那里", "关于", "相关", "以及", "同时", "另外", "此外", "进行",
        "我在", "你在", "他在", "她在", "我是", "你是", "他是", "她是", "我有", "你有", "我也",
        "你也", "我都", "我就", "我觉", "我感", "我说", "我想", "我看",
        "凌晨", "上午", "下午", "晚上", "早上", "中午", "深夜", "昨晚", "今晚", "前天", "刚才",
        "此时", "当时", "之后", "之前", "其中", "开始", "结束", "继续", "准备", "打算", "认为",
        "主动向", "发送", "发送了", "发了", "分享", "分享了", "近况", "日常", "私聊中", "群聊里",
        "群聊中", "私聊里", "询问", "交流", "交流了", "进行了", "聊天中", "对话中", "消息中",
        "问候了", "向其", "对方发", "对方聊", "一次", "一条", "一段", "一些事", "这个事",
        "the", "and", "for", "with", "that", "this", "from", "have", "were", "been", "about",
        "summary", "memory", "memories", "chat", "chats", "user", "users", "bot", "group",
        "groups", "private", "unknown", "none", "null", "other", "general", "default",
    }
)

_TECHNICAL_TERMS = frozenset(
    {
        "long_term", "short_term", "short_term_candidate", "private_companion",
        "together_companion", "bot_action", "bot_self_fact", "bot_self", "group_origin",
        "self_experience", "self_action", "assertion", "relation", "positive", "negative",
        "neutral", "stable_memory", "stable_fact", "stable_state", "current_state",
        "conversation_summary", "conversation_event", "important_event", "timeline_event",
        "daily_digest", "companion_note", "internal_note", "manual_memory", "explicit_memory",
        "user_fact", "user_profile", "user_habit", "user_preference", "relationship_claim",
        "relationship_phase_summary", "promise_memory", "schedule_fragment",
        "pinned", "durable", "normal", "short", "ephemeral", "active", "archived",
        "deleted", "quarantined", "pending", "internal", "public", "private", "group",
        "groups", "self", "user", "users", "bot", "assistant", "agent", "system", "memory",
        "memories", "fact", "facts", "topic", "topics", "tag", "tags", "cue", "profile",
        "event", "events", "state", "status", "context", "session", "window", "emotion",
        "mood", "feeling", "preference", "preferences", "habit", "habits", "opinion", "intent",
        "promise", "commitment", "commitments", "schedule", "thought", "relationship", "contact", "person", "people",
        "entity", "entities", "action", "actions", "proactive", "like", "likes", "dislike",
        "dislikes", "document", "documents", "doc", "docs", "reply", "replies", "response",
        "prompt", "model", "trigger", "task", "tasks", "webchat", "qq", "onebot", "aiocqhttp",
        "napcat", "astrbot", "default", "null", "none", "unknown", "other", "true", "false",
        "general", "misc", "auto", "manual", "enabled", "disabled", "done", "summary", "digest",
        "note", "notes", "log", "record", "records", "item", "items", "entry", "entries",
        "data", "info", "detail", "details", "text", "content", "title", "label", "type",
        "kind", "mode", "level", "score", "count", "index", "value", "msg", "message",
        "messages", "chat", "chats", "friend", "friendmessage", "groupmessage",
        "private_pair", "group_public", "bot_personal_bridge",
    }
)

_FALLBACK_CLUSTER_TITLES = (
    "日常交流",
    "生活点滴",
    "共同回忆",
    "灵感随笔",
    "趣闻闲聊",
    "心事札记",
)

# Natural Chinese equivalents for common English category/topic tokens so
# cluster labels never leak raw English words like "food · 加餐".
_ENGLISH_CLUSTER_TOKEN_ZH: dict[str, str] = {
    "food": "美食",
    "foods": "美食",
    "meal": "餐饮",
    "meals": "餐饮",
    "diet": "饮食",
    "eat": "饮食",
    "eating": "饮食",
    "dining": "餐饮",
    "cuisine": "美食",
    "cooking": "下厨",
    "cook": "下厨",
    "recipe": "食谱",
    "drink": "饮品",
    "drinks": "饮品",
    "coffee": "咖啡",
    "tea": "茶饮",
    "snack": "零食",
    "snacks": "零食",
    "dessert": "甜品",
    "desserts": "甜品",
    "work": "工作",
    "job": "职场",
    "career": "职业",
    "office": "办公",
    "project": "项目",
    "projects": "项目",
    "coding": "编程",
    "code": "编程",
    "programming": "编程",
    "dev": "开发",
    "tech": "技术",
    "software": "软件",
    "hardware": "硬件",
    "game": "游戏",
    "games": "游戏",
    "gaming": "游戏",
    "esports": "电竞",
    "music": "音乐",
    "song": "音乐",
    "songs": "音乐",
    "sing": "唱歌",
    "singing": "唱歌",
    "band": "乐队",
    "concert": "演出",
    "study": "学习",
    "studying": "学习",
    "learn": "学习",
    "learning": "学习",
    "school": "校园",
    "college": "校园",
    "university": "校园",
    "class": "课程",
    "course": "课程",
    "exam": "考试",
    "exams": "考试",
    "homework": "作业",
    "reading": "阅读",
    "book": "阅读",
    "books": "阅读",
    "novel": "小说",
    "sleep": "睡眠",
    "sleeping": "睡眠",
    "rest": "休息",
    "nap": "午休",
    "dream": "梦境",
    "dreams": "梦境",
    "night": "深夜",
    "midnight": "深夜",
    "health": "健康",
    "medical": "健康",
    "medicine": "用药",
    "hospital": "就医",
    "fitness": "健身",
    "exercise": "运动",
    "workout": "运动",
    "sport": "运动",
    "sports": "运动",
    "running": "跑步",
    "travel": "旅行",
    "trip": "出游",
    "trips": "出游",
    "vacation": "假期",
    "holiday": "假期",
    "holidays": "假期",
    "outing": "出游",
    "movie": "电影",
    "movies": "电影",
    "film": "电影",
    "films": "电影",
    "cinema": "观影",
    "drama": "剧集",
    "series": "剧集",
    "video": "视频",
    "videos": "视频",
    "show": "节目",
    "anime": "动漫",
    "manga": "漫画",
    "comic": "漫画",
    "comics": "漫画",
    "acg": "二次元",
    "cosplay": "漫展",
    "daily": "日常",
    "life": "生活",
    "lifestyle": "生活",
    "routine": "日常",
    "everyday": "日常",
    "living": "生活",
    "family": "家庭",
    "home": "居家",
    "house": "居家",
    "friends": "朋友",
    "social": "社交",
    "party": "聚会",
    "pet": "宠物",
    "pets": "宠物",
    "cat": "猫咪",
    "cats": "猫咪",
    "dog": "小狗",
    "dogs": "小狗",
    "shopping": "购物",
    "shop": "购物",
    "fashion": "穿搭",
    "clothes": "穿搭",
    "clothing": "穿搭",
    "beauty": "美妆",
    "makeup": "美妆",
    "art": "艺术",
    "draw": "绘画",
    "drawing": "绘画",
    "paint": "绘画",
    "painting": "绘画",
    "photo": "摄影",
    "photos": "摄影",
    "photography": "摄影",
    "design": "设计",
    "craft": "手作",
    "weather": "天气",
    "season": "季节",
    "rain": "雨天",
    "snow": "雪景",
    "flower": "花卉",
    "nature": "自然",
    "hobby": "爱好",
    "hobbies": "爱好",
    "interest": "兴趣",
    "interests": "兴趣",
    "finance": "理财",
    "money": "财务",
    "budget": "预算",
    "plan": "计划",
    "plans": "计划",
    "planning": "计划",
    "goal": "目标",
    "goals": "目标",
    "todo": "待办",
    "reminder": "提醒",
    "milestone": "纪念",
    "birthday": "生日",
    "festival": "节日",
    "boundary": "边界",
    "boundaries": "边界",
    "privacy": "隐私",
    "safety": "安全",
    "trust": "信任",
    "care": "关心",
    "comfort": "安慰",
    "support": "支持",
    "warmth": "温暖",
    "conflict": "分歧",
    "apology": "致歉",
    "gratitude": "感谢",
    # Also map legacy cached category words so existing v3 caches localize cleanly
    "chat": "闲聊",
    "chats": "闲聊",
    "emotion": "情绪",
    "mood": "心情",
    "feeling": "感受",
    "relationship": "关系",
    "commitment": "约定",
    "commitments": "约定",
    "preference": "偏好",
    "preferences": "偏好",
    "habit": "习惯",
    "habits": "习惯",
    "schedule": "日程",
}


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _translate_cluster_token(term: str) -> str:
    """Normalize a candidate cluster term, translating English category tokens into natural Chinese."""
    cleaned = _strip_leading_datetime(term).strip()
    if not cleaned:
        return ""
    if _is_technical_term(cleaned):
        return ""
    if cleaned.isascii():
        mapped = _ENGLISH_CLUSTER_TOKEN_ZH.get(cleaned.lower())
        if mapped:
            return mapped
    return cleaned


_TEMPLATE_NOISE_SEGMENTS = frozenset(
    {
        "主动向", "主动", "发送", "发送了", "分享", "分享了", "近况", "日常",
        "私聊中", "群聊里", "群聊中", "私聊里", "提到", "进行", "表示", "认为",
        "觉得", "时候", "一些", "什么", "今天", "昨天", "凌晨", "上午", "下午",
        "晚上", "对话", "聊天", "消息", "记录", "回复", "询问",
    }
)


def _restore_sliced_person_name(token: str, known_names: tuple[str, ...] | list[str] | set[str]) -> str:
    """Restore a broken 2-char CJK prefix/suffix back to its unique full person display name."""
    if not token or not known_names or len(token) != 2 or not _has_cjk(token):
        return token
    if token in known_names:
        return token
    prefix_hits = [name for name in known_names if len(name) >= 3 and name.startswith(token)]
    if len(prefix_hits) == 1:
        return prefix_hits[0]
    suffix_hits = [name for name in known_names if len(name) >= 3 and name.endswith(token)]
    if len(suffix_hits) == 1:
        return suffix_hits[0]
    return token


def _humanize_cluster_label(
    label: str,
    fallback: str = "日常交流星团",
    *,
    known_names: tuple[str, ...] | list[str] | set[str] | None = None,
) -> str:
    """Ensure any cluster label (fresh or v3-cached) renders as harmonious pure Chinese without template noise or sliced names."""
    raw = clean_text(label, 80).strip()
    if not raw:
        return fallback
    parts = [p.strip() for p in re.split(r"\s*[·•|/]\s*", raw) if p.strip()]
    if not parts:
        return fallback
    names = tuple(n for n in (known_names or ()) if isinstance(n, str) and len(n) >= 2 and not _is_numeric_like_id(n))
    out: list[str] = []
    for part in parts:
        tok = part
        if tok.isascii():
            mapped = _ENGLISH_CLUSTER_TOKEN_ZH.get(tok.lower())
            if mapped:
                tok = mapped
            elif _is_technical_term(tok):
                continue
        else:
            if tok in _TEMPLATE_NOISE_SEGMENTS:
                continue
            if names:
                tok = _restore_sliced_person_name(tok, names)
        if any(tok in prev or prev in tok for prev in out):
            continue
        out.append(tok)
    if not out:
        return fallback
    # If Chinese parts exist alongside untranslated generic lowercase ASCII tokens, prefer the Chinese parts
    cjk_parts = [p for p in out if _has_cjk(p)]
    if cjk_parts:
        filtered = [p for p in out if _has_cjk(p) or (len(p) >= 2 and any(ch.isupper() for ch in p))]
        out = filtered or cjk_parts
    return " · ".join(out[:2])

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,6}|[A-Za-z][A-Za-z0-9_-]{2,20}")
_SNAKE_TECH_RE = re.compile(r"^[a-z0-9]+(?:[_:-][a-z0-9]+)+$")
_NUMERIC_ID_RE = re.compile(r"^(?:(?:qq|user|group|bot|uid|gid)[:_-]?)?\d{4,}$", re.IGNORECASE)
_DATE_TOKEN_RE = re.compile(
    r"^(?:\d{2,4}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?|\d{1,2}月\d{1,2}[日号]?|\d{1,2}[点时分秒]+|"
    r"星期[一二三四五六日天]|周[一二三四五六日天])$"
)
_LEADING_DATETIME_RE = re.compile(
    r"^(?:[\[\(【]?\s*(?:在\s*)?"
    r"(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)"
    r"(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?"
    r"(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?"
    r"\s*[\]\)】]?[\s,，:：、\-—]+)+"
)


def _is_numeric_like_id(value: str) -> bool:
    s = clean_text(value, 120)
    if not s:
        return False
    return bool(_NUMERIC_ID_RE.match(s))


def _is_technical_term(term: str) -> bool:
    cleaned = clean_text(term, 80).strip()
    if len(cleaned) < 2:
        return True
    lower = cleaned.lower()
    if lower in _CLUSTER_STOPWORDS or lower in _TECHNICAL_TERMS:
        return True
    if _SNAKE_TECH_RE.match(lower):
        return True
    if _NUMERIC_ID_RE.match(cleaned):
        return True
    if _DATE_TOKEN_RE.match(cleaned):
        return True
    # Filter pure ASCII uppercase/lowercase internal tags like BOT_SELF or v1
    if cleaned.isascii() and (len(cleaned) <= 2 or cleaned.isdigit()):
        return True
    return False


def _strip_leading_datetime(text: str) -> str:
    cleaned = clean_text(text, 400)
    if not cleaned:
        return ""
    stripped = _LEADING_DATETIME_RE.sub("", cleaned).strip()
    return stripped if len(stripped) >= 2 else cleaned


@lru_cache(maxsize=1)
def _numpy() -> Any:
    try:
        import numpy

        return numpy
    except ImportError:
        return None


def _relation_label(relation_type: str) -> str:
    key = clean_text(relation_type, 80).lower()
    if key in RELATION_LABELS:
        return RELATION_LABELS[key]
    if key.startswith("routes_to_"):
        return "检索路由"
    return clean_text(relation_type, 40) or "关联"


def _classify_emotion_flag(event_type: str) -> int:
    key = clean_text(event_type, 60).lower()
    if not key or key == "neutral":
        return 0
    if key in _EMOTION_WARM:
        return 1
    if key in _EMOTION_SCAR:
        return 2
    if key in _EMOTION_VULNERABLE:
        return 3
    return 4


def _compact_label(text: str, max_chars: int = 28) -> str:
    cleaned = _strip_leading_datetime(text)
    cleaned = clean_text(cleaned, max_chars * 2)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)].rstrip() + "…"


def _deterministic_unit_vec(seed_key: str) -> tuple[float, float, float]:
    digest = hashlib.blake2b(seed_key.encode("utf-8", errors="ignore"), digest_size=12).digest()
    a, b, c = struct.unpack("<III", digest)
    u = (a / 0xFFFFFFFF) * 2.0 - 1.0
    v = (b / 0xFFFFFFFF) * 2.0 - 1.0
    w = (c / 0xFFFFFFFF) * 2.0 - 1.0
    norm = math.sqrt(u * u + v * v + w * w) or 1.0
    return (u / norm, v / norm, w / norm)


def _convex_hull_2d(points: list[tuple[float, float]]) -> list[list[float]]:
    """Standard Andrew monotone-chain 2D convex hull returning rounded [x, y] vertices."""
    uniq = sorted({(round(p[0], 4), round(p[1], 4)) for p in points})
    if len(uniq) <= 2:
        return [[p[0], p[1]] for p in uniq]

    def cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in uniq:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)

    upper: list[tuple[float, float]] = []
    for p in reversed(uniq):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)

    hull = lower[:-1] + upper[:-1]
    return [[round(p[0], 4), round(p[1], 4)] for p in hull]


def _build_sliced_name_fragments(known_names: set[str]) -> set[str]:
    """Collect proper 2-char prefix/suffix fragments of >=3-char person names so tokenization never emits sliced names."""
    frags: set[str] = set()
    for name in known_names:
        if len(name) >= 3 and _has_cjk(name):
            head = name[:2]
            tail = name[-2:]
            if head not in known_names:
                frags.add(head)
            if tail not in known_names:
                frags.add(tail)
    return frags


def _extract_tokens(
    text: str,
    *,
    known_names: list[str] | tuple[str, ...] | None = None,
    sliced_fragments: set[str] | None = None,
) -> list[str]:
    if not text:
        return []
    cleaned = _strip_leading_datetime(text)
    tokens: list[str] = []
    masked = cleaned
    if known_names:
        # Match full known person display names FIRST so long CJK spans never chop a person's name in half
        for name in known_names:
            if name in masked:
                tokens.append(name)
                masked = masked.replace(name, " ")
    blocked_frags = sliced_fragments or set()
    for match in _TOKEN_RE.findall(masked):
        if _is_technical_term(match) or match in blocked_frags:
            continue
        if len(match) > 4 and all("\u4e00" <= ch <= "\u9fff" for ch in match):
            # Split long CJK spans into 2-char informative grams (skipping sliced person-name fragments)
            head = match[:2]
            tail = match[-2:]
            if not _is_technical_term(head) and head not in blocked_frags:
                tokens.append(head)
            if tail != head and not _is_technical_term(tail) and tail not in blocked_frags:
                tokens.append(tail)
        else:
            tokens.append(match)
    return tokens


def _pack_basis_blob(
    *,
    mean: Any,
    v_basis: Any,
    pca_scale: tuple[float, float, float],
    provider_id: str,
    dimension: int,
) -> bytes:
    """Serialize projection basis (mean + V_basis + scale) into compressed binary."""
    np = _numpy()
    if np is None or mean is None or v_basis is None:
        return b""
    mean_f32 = np.ascontiguousarray(mean, dtype="<f4")
    v_f32 = np.ascontiguousarray(v_basis, dtype="<f4")
    rank = int(v_f32.shape[1]) if v_f32.ndim == 2 else 0
    header = json.dumps(
        {
            "v": 1,
            "provider_id": provider_id,
            "dimension": int(dimension),
            "rank": rank,
            "pca_scale": [float(s) for s in pca_scale],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    raw = struct.pack("<I", len(header)) + header + mean_f32.tobytes() + v_f32.tobytes()
    return zlib.compress(raw, level=3)


def _unpack_basis_blob(blob: bytes | None) -> dict[str, Any] | None:
    np = _numpy()
    if np is None or not blob:
        return None
    try:
        raw = zlib.decompress(blob)
        if len(raw) < 4:
            return None
        header_len = struct.unpack("<I", raw[:4])[0]
        header = json.loads(raw[4 : 4 + header_len].decode("utf-8"))
        dim = int(header.get("dimension") or 0)
        rank = int(header.get("rank") or 0)
        if dim <= 0 or rank <= 0:
            return None
        offset = 4 + header_len
        mean_bytes = dim * 4
        v_bytes = dim * rank * 4
        if len(raw) < offset + mean_bytes + v_bytes:
            return None
        mean = np.frombuffer(raw, dtype="<f4", count=dim, offset=offset).copy()
        v_basis = (
            np.frombuffer(raw, dtype="<f4", count=dim * rank, offset=offset + mean_bytes)
            .reshape((dim, rank))
            .copy()
        )
        pca_scale = tuple(float(x) for x in (header.get("pca_scale") or [1.0, 1.0, 1.0])[:3])
        if len(pca_scale) < 3:
            pca_scale = pca_scale + (1.0,) * (3 - len(pca_scale))
        return {
            "provider_id": str(header.get("provider_id") or ""),
            "dimension": dim,
            "rank": rank,
            "mean": mean,
            "v_basis": v_basis,
            "pca_scale": pca_scale,
        }
    except Exception:
        return None


class _AtlasSidecarCache:
    """Dedicated sidecar SQLite cache (`atlas_cache.db`) with reused thread-safe connection."""

    def __init__(self, cache_path: Path) -> None:
        self.cache_path = Path(cache_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._initialized = False
        self._closed = False

    def _connect(self) -> sqlite3.Connection:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.cache_path),
            timeout=3.0,
            check_same_thread=False,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA busy_timeout=3000")
        conn.execute("PRAGMA wal_autocheckpoint=500")
        try:
            conn.execute("PRAGMA analysis_limit=400")
        except sqlite3.OperationalError:
            pass
        return conn

    def _get_conn(self, *, create: bool = True) -> sqlite3.Connection | None:
        """Return the thread-safe reused SQLite connection, validating file integrity."""
        if self._closed:
            return None
        exists = self.cache_path.exists()
        if not exists:
            if self._conn is not None:
                self.close(permanent=False)
            if not create:
                return None
        elif self._conn is not None:
            try:
                if self.cache_path.stat().st_size < 100:
                    self._reset_corrupt_file()
                    if not create:
                        return None
            except OSError:
                self.close(permanent=False)
                if not create:
                    return None
        if self._conn is None:
            self._conn = self._connect()
            self._initialized = False
        self._ensure_schema(self._conn)
        return self._conn

    def close(self, *, permanent: bool = True) -> None:
        with self._lock:
            if permanent:
                self._closed = True
            conn = self._conn
            self._conn = None
            self._initialized = False
            if conn is not None:
                try:
                    if not conn.in_transaction:
                        conn.execute("PRAGMA analysis_limit=400")
                        conn.execute("PRAGMA optimize")
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS atlas_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vector_projections (
                cache_key TEXT PRIMARY KEY,
                vector_revision INTEGER NOT NULL,
                provider_id TEXT NOT NULL,
                payload_zlib BLOB NOT NULL,
                basis_blob BLOB NOT NULL DEFAULT X'',
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS graph_snapshots (
                cache_key TEXT PRIMARY KEY,
                knowledge_revision INTEGER NOT NULL,
                payload_zlib BLOB NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        prev_ver = 0
        try:
            ver_row = conn.execute(
                "SELECT value FROM atlas_meta WHERE key='schema_version'"
            ).fetchone()
            if ver_row is not None:
                prev_ver = int(ver_row[0] or 0)
        except (sqlite3.DatabaseError, ValueError):
            prev_ver = 0
        if prev_ver < ATLAS_SCHEMA_VERSION:
            conn.execute("DELETE FROM vector_projections")
            conn.execute("DELETE FROM graph_snapshots")
        conn.execute(
            "INSERT OR REPLACE INTO atlas_meta(key, value) VALUES('schema_version', ?)",
            (str(ATLAS_SCHEMA_VERSION),),
        )
        conn.commit()
        self._initialized = True

    def _reset_corrupt_file(self) -> None:
        self.close(permanent=False)
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.cache_path}{suffix}")
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass

    def get_vector(self, cache_key: str, expected_revision: int) -> tuple[dict[str, Any], bytes] | None:
        with self._lock:
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT vector_revision, payload_zlib, basis_blob FROM vector_projections WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
                if row is None or int(row[0]) != int(expected_revision):
                    return None
                payload = json.loads(zlib.decompress(row[1]).decode("utf-8"))
                basis = bytes(row[2] or b"")
                return payload, basis
            except (sqlite3.DatabaseError, zlib.error, ValueError):
                self._reset_corrupt_file()
                return None

    def peek_vector_meta(self, cache_key: str) -> tuple[int, float, str] | None:
        """Read vector cache revision/timestamp without decompressing payload blobs (<0.5ms)."""
        with self._lock:
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT vector_revision, updated_at, provider_id FROM vector_projections WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
                if row is None:
                    return None
                return int(row[0] or 0), float(row[1] or 0.0), str(row[2] or "")
            except (sqlite3.DatabaseError, ValueError):
                return None

    def get_latest_vector_entry(
        self, cache_key: str
    ) -> tuple[int, dict[str, Any], bytes, float] | None:
        with self._lock:
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT vector_revision, payload_zlib, basis_blob, updated_at FROM vector_projections WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
                if row is None:
                    return None
                payload = json.loads(zlib.decompress(row[1]).decode("utf-8"))
                return int(row[0]), payload, bytes(row[2] or b""), float(row[3] or 0.0)
            except (sqlite3.DatabaseError, zlib.error, ValueError):
                self._reset_corrupt_file()
                return None

    def get_latest_vector_any_revision(self, cache_key: str) -> tuple[int, dict[str, Any], bytes] | None:
        entry = self.get_latest_vector_entry(cache_key)
        if entry is None:
            return None
        return entry[0], entry[1], entry[2]

    def put_vector(
        self,
        cache_key: str,
        vector_revision: int,
        provider_id: str,
        payload: dict[str, Any],
        basis_blob: bytes,
    ) -> None:
        if self._closed:
            return
        raw_zlib = zlib.compress(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            level=3,
        )
        with self._lock:
            if self._closed:
                return
            try:
                conn = self._get_conn(create=True)
                if conn is None:
                    return
                conn.execute(
                    """
                    INSERT OR REPLACE INTO vector_projections(
                        cache_key, vector_revision, provider_id, payload_zlib, basis_blob, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (cache_key, int(vector_revision), provider_id, raw_zlib, basis_blob or b"", time.time()),
                )
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()

    def peek_graph_meta(self, cache_key: str) -> tuple[int, float] | None:
        """Read graph cache revision/timestamp without decompressing payload blobs (<0.5ms)."""
        with self._lock:
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT knowledge_revision, updated_at FROM graph_snapshots WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
                if row is None:
                    return None
                return int(row[0] or 0), float(row[1] or 0.0)
            except (sqlite3.DatabaseError, ValueError):
                return None

    def get_latest_graph_entry(self, cache_key: str) -> tuple[int, dict[str, Any], float] | None:
        with self._lock:
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT knowledge_revision, payload_zlib, updated_at FROM graph_snapshots WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
                if row is None:
                    return None
                payload = json.loads(zlib.decompress(row[1]).decode("utf-8"))
                return int(row[0]), payload, float(row[2] or 0.0)
            except (sqlite3.DatabaseError, zlib.error, ValueError):
                self._reset_corrupt_file()
                return None

    def get_graph(self, cache_key: str, expected_revision: int) -> dict[str, Any] | None:
        entry = self.get_latest_graph_entry(cache_key)
        if entry is None or int(entry[0]) != int(expected_revision):
            return None
        return entry[1]

    def put_graph(self, cache_key: str, knowledge_revision: int, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        raw_zlib = zlib.compress(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            level=3,
        )
        with self._lock:
            if self._closed:
                return
            try:
                conn = self._get_conn(create=True)
                if conn is None:
                    return
                conn.execute(
                    """
                    INSERT OR REPLACE INTO graph_snapshots(
                        cache_key, knowledge_revision, payload_zlib, updated_at
                    ) VALUES(?, ?, ?, ?)
                    """,
                    (cache_key, int(knowledge_revision), raw_zlib, time.time()),
                )
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()

    def clear(self) -> None:
        with self._lock:
            if self._closed or not self.cache_path.exists():
                return
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return
                conn.execute("DELETE FROM vector_projections")
                conn.execute("DELETE FROM graph_snapshots")
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()


class AtlasService:
    """Read-only Memory Atlas projection, graph aggregation, and semantic probe service."""

    def __init__(
        self,
        store: Any,
        *,
        service: Any = None,
        cache_path: Path | str | None = None,
        embed_query_fn: Callable[[str], Awaitable[list[float]]] | None = None,
        tier_override: str = "",
    ) -> None:
        self.store = store
        self.service = service
        self._embed_query_fn = embed_query_fn
        self._tier_override = clean_text(tier_override, 24).lower()

        if cache_path is not None:
            resolved_cache = Path(cache_path)
        else:
            db_path = getattr(store, "db_path", None)
            if db_path is not None and str(db_path) != ":memory:":
                resolved_cache = Path(db_path).parent / ATLAS_CACHE_FILENAME
            else:
                data_dir = getattr(service, "data_dir", None)
                resolved_cache = (Path(data_dir) if data_dir else Path.cwd()) / ATLAS_CACHE_FILENAME
        self.cache_path = resolved_cache
        self._sidecar = _AtlasSidecarCache(resolved_cache)

        # Hot in-memory caches keyed by cache_key -> (revision, payload, basis_dict, updated_at)
        self._mem_lock = threading.RLock()
        self._vector_mem: dict[str, tuple[int, dict[str, Any], dict[str, Any] | None, float]] = {}
        self._graph_mem: dict[str, tuple[int, dict[str, Any], float]] = {}
        self._overview_counts_cache: tuple[int, int, dict[str, Any]] | None = None

        # Single-flight build & background SWR coordination
        self._build_lock = threading.Lock()
        self._bg_lock = threading.Lock()
        self._bg_rebuilding: set[str] = set()
        self._bg_threads: set[threading.Thread] = set()
        self._building = False
        self._build_stage = "idle"
        self._build_percent = 0
        self._build_message = ""
        self._cancel_event = threading.Event()
        register_close = getattr(store, "register_close_callback", None)
        if callable(register_close):
            self_ref = weakref.ref(self)

            def _close_on_store_shutdown() -> None:
                inst = self_ref()
                if inst is not None:
                    inst.shutdown()

            register_close(_close_on_store_shutdown)
        if service is not None:
            try:
                setattr(service, "_atlas_service_instance", self)
            except Exception:
                pass

    def shutdown(self) -> None:
        """Signal any background SWR tasks to stop cleanly without touching main DB."""
        self._cancel_event.set()
        current = threading.current_thread()
        with self._bg_lock:
            active_threads = [t for t in self._bg_threads if t.is_alive() and t is not current]
        deadline = time.monotonic() + 2.0
        for worker in active_threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                worker.join(timeout=remaining)
            except Exception:
                pass
        self._sidecar.close()

    def invalidate_policy_cache(self) -> None:
        """Flush in-memory Atlas snapshot caches so updated atlas/performance settings take effect immediately."""
        with self._mem_lock:
            self._vector_mem.clear()
            self._graph_mem.clear()
            self._overview_counts_cache = None

    def maybe_schedule_prewarm(self) -> bool:
        """Trigger non-blocking background prewarm when active performance tier allows it."""
        policy = self.tier_policy()
        if policy.prewarm_policy == "on_demand" or self._cancel_event.is_set():
            return False
        default_vec_key = self._vector_cache_key(
            scope="",
            bot_id="",
            provider_id="",
            include_archived=False,
            max_stars=policy.max_stars,
            max_clusters=policy.max_clusters,
        )
        if self._building or self._is_revalidating(default_vec_key):
            return False
        conn, close_after = self._open_ro_conn()
        try:
            vec_rev, _kg_rev = self._read_revisions_sync(conn)
        finally:
            if close_after:
                conn.close()
        meta = self._sidecar.peek_vector_meta(default_vec_key)
        if meta is None:
            if policy.prewarm_policy != "eager":
                return False
            return self._schedule_bg_vector_rebuild(
                cache_key=default_vec_key,
                scope="",
                bot_id="",
                provider_id="",
                include_archived=False,
                policy=policy,
            )
        cached_rev, updated_at, _prov = meta
        delta = abs(vec_rev - cached_rev)
        if delta >= policy.swr_vector_delta or (
            delta > 0 and (time.time() - updated_at) >= policy.swr_max_age_seconds
        ):
            return self._schedule_bg_vector_rebuild(
                cache_key=default_vec_key,
                scope="",
                bot_id="",
                provider_id="",
                include_archived=False,
                policy=policy,
            )
        return False

    def tier_policy(self) -> AtlasTierPolicy:
        """Resolve active Atlas runtime policy from the plugin's performance tier (read-only)."""
        return resolve_atlas_tier_policy(self.service, tier_override=self._tier_override)

    def _is_revalidating(self, cache_key: str = "") -> bool:
        with self._bg_lock:
            if cache_key:
                return cache_key in self._bg_rebuilding
            return bool(self._bg_rebuilding)

    # ------------------------------------------------------------------
    # Read-only DB access helpers (NEVER write to memory_companion.db)
    # ------------------------------------------------------------------

    def _open_ro_conn(self) -> tuple[sqlite3.Connection, bool]:
        """Return ``(conn, should_close)`` opened strictly read-only against main DB."""
        if self._cancel_event.is_set():
            raise sqlite3.OperationalError("atlas service is shutting down")
        is_closing = getattr(self.store, "_is_closing", None)
        if callable(is_closing) and is_closing():
            raise sqlite3.OperationalError("database is closing")
        if bool(getattr(self.store, "_maintenance_ro_barrier", False)):
            raise sqlite3.OperationalError("database maintenance barrier active")
        db_path = getattr(self.store, "db_path", None)
        if db_path is not None and str(db_path) != ":memory:":
            path_obj = Path(db_path)
            if path_obj.exists():
                conn = sqlite3.connect(
                    f"{path_obj.resolve().as_uri()}?mode=ro",
                    timeout=2.0,
                    check_same_thread=False,
                    uri=True,
                )
                conn.row_factory = sqlite3.Row
                policy = self.tier_policy()
                try:
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("PRAGMA busy_timeout=2000")
                    conn.execute("PRAGMA temp_store=MEMORY")
                    conn.execute(f"PRAGMA cache_size={int(policy.sqlite_cache_size_kib)}")
                    if os.name == "nt":
                        conn.execute("PRAGMA mmap_size=0")
                    else:
                        conn.execute(f"PRAGMA mmap_size={max(0, int(policy.sqlite_mmap_size_bytes))}")
                except sqlite3.OperationalError:
                    pass
                return conn, True
        getter = getattr(self.store, "_vector_read_connection", None)
        if callable(getter):
            conn, _lock = getter()
            return conn, False
        conn = getattr(self.store, "_conn", None)
        if conn is None:
            raise RuntimeError("MemoryStore connection unavailable for AtlasService")
        return conn, False

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name=? LIMIT 1",
            (name,),
        ).fetchone()
        return row is not None

    def _read_revisions_sync(self, conn: sqlite3.Connection) -> tuple[int, int]:
        vec_rev = 0
        kg_rev = 0
        try:
            row = conn.execute("SELECT revision FROM vector_corpus_revision WHERE singleton=1").fetchone()
            if row is not None:
                vec_rev = int(row[0] or 0)
        except sqlite3.OperationalError:
            try:
                row = conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()
                vec_rev = int(row[0] or 0) if row else 0
            except sqlite3.OperationalError:
                vec_rev = 0
        try:
            row = conn.execute("SELECT revision FROM knowledge_revision WHERE singleton=1").fetchone()
            if row is not None:
                kg_rev = int(row[0] or 0)
        except sqlite3.OperationalError:
            try:
                row = conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()
                kg_rev = int(row[0] or 0) if row else 0
            except sqlite3.OperationalError:
                kg_rev = 0
        return vec_rev, kg_rev

    def _embedding_enabled_flag(self) -> bool:
        cfg = getattr(self.service, "config", None)
        if cfg is None:
            return False
        bool_fn = getattr(cfg, "bool", None)
        if callable(bool_fn):
            try:
                return bool(bool_fn("retrieval.embedding_enabled", False))
            except Exception:
                return False
        return False

    def _set_progress(self, stage: str, percent: int, message: str) -> None:
        self._build_stage = stage
        self._build_percent = max(0, min(100, int(percent)))
        self._build_message = message

    # ------------------------------------------------------------------
    # Public async API
    # ------------------------------------------------------------------

    async def get_overview(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_overview_sync)

    def _get_overview_sync(self) -> dict[str, Any]:
        conn, close_after = self._open_ro_conn()
        try:
            vec_rev, kg_rev = self._read_revisions_sync(conn)
            cached_counts: dict[str, Any] | None = None
            with self._mem_lock:
                ov_cache = self._overview_counts_cache
                if ov_cache is not None and ov_cache[0] == vec_rev and ov_cache[1] == kg_rev:
                    cached_counts = ov_cache[2]

            if cached_counts is not None:
                recallable_count = cached_counts["recallable_count"]
                total_memories = cached_counts["total_memories"]
                embedding_count = cached_counts["embedding_count"]
                provider_counts = dict(cached_counts["provider_counts"])
                dim_counts = dict(cached_counts["dim_counts"])
                active_dim = cached_counts["active_dim"]
                node_counts = dict(cached_counts["node_counts"])
                cue_node_count = cached_counts["cue_node_count"]
                edge_counts = dict(cached_counts["edge_counts"])
                route_edge_count = cached_counts["route_edge_count"]
                rel_edge_count = cached_counts["rel_edge_count"]
                person_count = cached_counts["person_count"]
                emotion_event_count = cached_counts["emotion_event_count"]
            else:
                recallable_table = (
                    "recallable_memories" if self._table_exists(conn, "recallable_memories") else "memories"
                )
                recallable_count = int(
                    (conn.execute(f"SELECT COUNT(*) FROM {recallable_table}").fetchone() or [0])[0] or 0
                )
                total_memories = int(
                    (
                        conn.execute(
                            "SELECT COUNT(*) FROM memories WHERE validity_status NOT IN ('deleted','quarantined')"
                        ).fetchone()
                        or [0]
                    )[0]
                    or 0
                )
                embedding_count = 0
                provider_counts = {}
                dim_counts = {}
                active_dim = 0
                if self._table_exists(conn, "memory_embeddings"):
                    dim_totals: dict[int, int] = {}
                    # Single covering-index scan over idx_memory_embeddings_provider_dim(provider_id, dimension)
                    # avoids reading large vector BLOBs from memory_embeddings table pages.
                    for row in conn.execute(
                        "SELECT provider_id, dimension, COUNT(*) AS cnt FROM memory_embeddings GROUP BY provider_id, dimension"
                    ):
                        prov = str(row[0] or "")
                        d_val = int(row[1] or 0)
                        cnt = int(row[2] or 0)
                        if cnt <= 0:
                            continue
                        embedding_count += cnt
                        provider_counts[prov] = provider_counts.get(prov, 0) + cnt
                        if d_val > 0:
                            dim_totals[d_val] = dim_totals.get(d_val, 0) + cnt
                    best_dim_cnt = -1
                    for d_val, cnt in sorted(dim_totals.items(), key=lambda item: (-item[1], item[0])):
                        dim_counts[str(d_val)] = cnt
                        if cnt > best_dim_cnt:
                            best_dim_cnt = cnt
                            active_dim = d_val

                node_counts = {}
                cue_node_count = 0
                if self._table_exists(conn, "knowledge_nodes"):
                    for row in conn.execute(
                        "SELECT node_type, COUNT(*) AS cnt FROM knowledge_nodes GROUP BY node_type"
                    ):
                        ntype = clean_text(row[0], 40) or "other"
                        cnt = int(row[1] or 0)
                        node_counts[ntype] = cnt
                        if ntype == "cue":
                            cue_node_count = cnt

                edge_counts = {}
                route_edge_count = 0
                if self._table_exists(conn, "knowledge_edges"):
                    for row in conn.execute(
                        "SELECT relation_type, COUNT(*) AS cnt FROM knowledge_edges GROUP BY relation_type"
                    ):
                        rtype = clean_text(row[0], 80) or "related_to"
                        cnt = int(row[1] or 0)
                        if rtype.startswith("routes_to_"):
                            route_edge_count += cnt
                        else:
                            edge_counts[rtype] = cnt

                rel_edge_count = 0
                if self._table_exists(conn, "relationship_edges"):
                    rel_edge_count = int(
                        (conn.execute("SELECT COUNT(*) FROM relationship_edges").fetchone() or [0])[0] or 0
                    )

                person_count = 0
                if self._table_exists(conn, "person_weights"):
                    person_count = int(
                        (conn.execute("SELECT COUNT(DISTINCT user_id) FROM person_weights").fetchone() or [0])[0]
                        or 0
                    )

                emotion_event_count = 0
                if self._table_exists(conn, "emotion_events"):
                    emotion_event_count = int(
                        (conn.execute("SELECT COUNT(*) FROM emotion_events").fetchone() or [0])[0] or 0
                    )

                with self._mem_lock:
                    self._overview_counts_cache = (
                        vec_rev,
                        kg_rev,
                        {
                            "recallable_count": recallable_count,
                            "total_memories": total_memories,
                            "embedding_count": embedding_count,
                            "provider_counts": dict(provider_counts),
                            "dim_counts": dict(dim_counts),
                            "active_dim": active_dim,
                            "node_counts": dict(node_counts),
                            "cue_node_count": cue_node_count,
                            "edge_counts": dict(edge_counts),
                            "route_edge_count": route_edge_count,
                            "rel_edge_count": rel_edge_count,
                            "person_count": person_count,
                            "emotion_event_count": emotion_event_count,
                        },
                    )

            embedding_enabled = self._embedding_enabled_flag()
            policy = self.tier_policy()
            default_vec_key = self._vector_cache_key(
                scope="",
                bot_id="",
                provider_id="",
                include_archived=False,
                max_stars=policy.max_stars,
                max_clusters=policy.max_clusters,
            )
            default_graph_key = (
                f"graph:t=macro:s=*:b=*:d=2:c=0:"
                f"n={policy.graph_macro_nodes}:e={policy.graph_macro_edges}:lv=2"
            )
            cache_rev = 0
            with self._mem_lock:
                mem_vec = self._vector_mem.get(default_vec_key)
                if mem_vec is not None:
                    cache_rev = int(mem_vec[0])
                mem_graph = self._graph_mem.get(default_graph_key)
                graph_cache_rev = int(mem_graph[0]) if mem_graph is not None else 0
            if cache_rev <= 0:
                vec_meta = self._sidecar.peek_vector_meta(default_vec_key)
                if vec_meta is not None:
                    cache_rev = int(vec_meta[0])
            if graph_cache_rev <= 0:
                graph_meta = self._sidecar.peek_graph_meta(default_graph_key)
                if graph_meta is not None:
                    graph_cache_rev = int(graph_meta[0])

            revalidating = self._is_revalidating()
            if self._building or revalidating:
                cache_state = "building"
            elif cache_rev > 0 and cache_rev == vec_rev:
                cache_state = "ready"
            elif cache_rev > 0:
                cache_state = "stale"
            else:
                cache_state = "cold"

            effective_nodes = sum(cnt for ntype, cnt in node_counts.items() if ntype != "cue")
            effective_edges = sum(edge_counts.values())

            return {
                "vector_corpus_revision": vec_rev,
                "knowledge_revision": kg_rev,
                "cache_revision": cache_rev,
                "graph_cache_revision": graph_cache_rev,
                "revalidating": revalidating,
                "perf_tier": policy.to_dict(),
                "total_memories": total_memories,
                "recallable_count": recallable_count,
                "embedding_count": embedding_count,
                "embedding_coverage": round(
                    min(1.0, embedding_count / max(1, recallable_count)) if recallable_count else 0.0,
                    4,
                ),
                "embedding_enabled": embedding_enabled,
                "using_cached_embeddings": (not embedding_enabled) and embedding_count > 0,
                "embedding_providers": provider_counts,
                "embedding_dim": active_dim,
                "embedding_dimensions": dim_counts,
                "has_mixed_dimensions": len(dim_counts) > 1,
                "node_counts": node_counts,
                "effective_node_count": effective_nodes,
                "cue_node_count": cue_node_count,
                "edge_counts": edge_counts,
                "effective_edge_count": effective_edges,
                "route_noise_edge_count": route_edge_count,
                "relationship_edge_count": rel_edge_count,
                "person_count": person_count,
                "emotion_event_count": emotion_event_count,
                "cache_state": cache_state,
                "build_progress": {
                    "building": self._building or revalidating,
                    "stage": self._build_stage,
                    "percent": self._build_percent,
                    "message": self._build_message,
                },
                "numpy_available": _numpy() is not None,
            }
        finally:
            if close_after:
                conn.close()

    @staticmethod
    def _vector_cache_key(
        *,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        max_stars: int | None = None,
        max_clusters: int | None = None,
    ) -> str:
        base = f"vec:s={scope or '*'}:b={bot_id or '*'}:p={provider_id or '*'}:a={int(bool(include_archived))}"
        if max_stars is not None:
            base = f"{base}:m={int(max_stars)}"
        if max_clusters is not None and int(max_clusters) != 20:
            base = f"{base}:k={int(max_clusters)}"
        return base

    @staticmethod
    def _vector_entry_needs_tier_resync(payload: dict[str, Any], policy: AtlasTierPolicy) -> bool:
        count = int(payload.get("count") or 0)
        if bool(payload.get("truncated")) and count < policy.max_stars:
            return True
        if count > policy.max_stars:
            return True
        clusters = payload.get("clusters")
        if isinstance(clusters, list) and len(clusters) > policy.max_clusters:
            return True
        return False

    def _schedule_bg_vector_rebuild(
        self,
        *,
        cache_key: str,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        policy: AtlasTierPolicy,
    ) -> bool:
        """Launch a single-flight daemon thread to refresh a stale vector snapshot without blocking UI."""
        if self._cancel_event.is_set():
            return False
        with self._bg_lock:
            if cache_key in self._bg_rebuilding:
                return True
            self._bg_rebuilding.add(cache_key)

        def _worker() -> None:
            try:
                if self._cancel_event.is_set():
                    return
                with self._build_lock:
                    if self._cancel_event.is_set():
                        return
                    conn, close_after = self._open_ro_conn()
                    try:
                        live_rev, _kg = self._read_revisions_sync(conn)
                    finally:
                        if close_after:
                            conn.close()
                    with self._mem_lock:
                        cur = self._vector_mem.get(cache_key)
                        if (
                            cur is not None
                            and cur[0] == live_rev
                            and not self._vector_entry_needs_tier_resync(cur[1], policy)
                        ):
                            return
                    self._building = True
                    started = time.monotonic()
                    try:
                        payload, basis_blob, basis_dict = self._build_vector_space_sync(
                            vec_rev=live_rev,
                            scope=scope,
                            bot_id=bot_id,
                            provider_id=provider_id,
                            include_archived=include_archived,
                            cache_key=cache_key,
                            force_rebuild=False,
                            policy=policy,
                        )
                        payload["build_ms"] = round((time.monotonic() - started) * 1000.0, 2)
                        self._sidecar.put_vector(
                            cache_key,
                            live_rev,
                            str(payload.get("provider_id") or ""),
                            payload,
                            basis_blob,
                        )
                        with self._mem_lock:
                            self._vector_mem[cache_key] = (live_rev, payload, basis_dict, time.time())
                        self._set_progress("ready", 100, "记忆星图后台更新完成")
                    finally:
                        self._building = False
            except Exception:
                pass
            finally:
                with self._bg_lock:
                    self._bg_rebuilding.discard(cache_key)
                    self._bg_threads.discard(threading.current_thread())

        t = threading.Thread(target=_worker, name=f"atlas-swr-{cache_key[:24]}", daemon=True)
        with self._bg_lock:
            self._bg_threads.add(t)
        t.start()
        return True

    def _schedule_bg_graph_rebuild(
        self,
        *,
        cache_key: str,
        tier: str,
        scope: str,
        bot_id: str,
        min_degree: int,
        include_cues: bool,
        node_cap: int,
        edge_cap: int,
    ) -> bool:
        """Single-flight background graph snapshot refresh for non-blocking SWR."""
        if self._cancel_event.is_set():
            return False
        with self._bg_lock:
            if cache_key in self._bg_rebuilding:
                return True
            self._bg_rebuilding.add(cache_key)

        def _worker() -> None:
            try:
                if self._cancel_event.is_set():
                    return
                conn, close_after = self._open_ro_conn()
                try:
                    _vec_rev, live_kg_rev = self._read_revisions_sync(conn)
                    with self._mem_lock:
                        cur = self._graph_mem.get(cache_key)
                        if cur is not None and cur[0] == live_kg_rev:
                            return
                    if tier == "macro":
                        payload = self._build_graph_macro_sync(
                            conn,
                            kg_rev=live_kg_rev,
                            scope=scope,
                            bot_id=bot_id,
                            include_cues=include_cues,
                            max_nodes=node_cap,
                            max_edges=edge_cap,
                        )
                    else:
                        payload = self._build_graph_full_sync(
                            conn,
                            kg_rev=live_kg_rev,
                            scope=scope,
                            bot_id=bot_id,
                            min_degree=min_degree,
                            include_cues=include_cues,
                            max_nodes=node_cap,
                            max_edges=edge_cap,
                        )
                finally:
                    if close_after:
                        conn.close()
                self._sidecar.put_graph(cache_key, live_kg_rev, payload)
                with self._mem_lock:
                    self._graph_mem[cache_key] = (live_kg_rev, payload, time.time())
            except Exception:
                pass
            finally:
                with self._bg_lock:
                    self._bg_rebuilding.discard(cache_key)
                    self._bg_threads.discard(threading.current_thread())

        t = threading.Thread(target=_worker, name=f"atlas-gswr-{cache_key[:24]}", daemon=True)
        with self._bg_lock:
            self._bg_threads.add(t)
        t.start()
        return True

    async def get_vector_space(
        self,
        *,
        mode: str = "manifold",
        scope: str = "",
        bot_id: str = "",
        provider_id: str = "",
        include_archived: bool = False,
        force_rebuild: bool = False,
        known_revision: int | None = None,
        known_policy: str = "",
        allow_stale: bool = False,
        compact: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._get_vector_space_sync,
            mode=mode,
            scope=scope,
            bot_id=bot_id,
            provider_id=provider_id,
            include_archived=include_archived,
            force_rebuild=force_rebuild,
            known_revision=known_revision,
            known_policy=known_policy,
            allow_stale=allow_stale,
            compact=compact,
        )

    def _get_vector_space_sync(
        self,
        *,
        mode: str = "manifold",
        scope: str = "",
        bot_id: str = "",
        provider_id: str = "",
        include_archived: bool = False,
        force_rebuild: bool = False,
        known_revision: int | None = None,
        known_policy: str = "",
        allow_stale: bool = False,
        compact: bool = False,
    ) -> dict[str, Any]:
        resolved_mode = "pca" if clean_text(mode, 20).lower() == "pca" else "manifold"
        scope_clean = clean_text(scope, 40).lower()
        bot_clean = clean_text(bot_id, 120)
        provider_clean = clean_text(provider_id, 120)
        known_policy_clean = clean_text(known_policy, 128)
        policy = self.tier_policy()
        policy_matches = (not known_policy_clean) or (known_policy_clean == policy.policy_fingerprint)
        cache_key = self._vector_cache_key(
            scope=scope_clean,
            bot_id=bot_clean,
            provider_id=provider_clean,
            include_archived=include_archived,
            max_stars=policy.max_stars,
            max_clusters=policy.max_clusters,
        )
        legacy_cache_key = self._vector_cache_key(
            scope=scope_clean,
            bot_id=bot_clean,
            provider_id=provider_clean,
            include_archived=include_archived,
        )

        conn, close_after = self._open_ro_conn()
        try:
            vec_rev, _kg_rev = self._read_revisions_sync(conn)
        finally:
            if close_after:
                conn.close()

        if not force_rebuild:
            cached_rev: int | None = None
            cached_payload: dict[str, Any] | None = None
            cached_updated_at = 0.0

            with self._mem_lock:
                mem_hit = self._vector_mem.get(cache_key)
                if mem_hit is not None:
                    cached_rev, cached_payload, _basis, cached_updated_at = mem_hit

            # Fast not-modified check straight from SQLite metadata (zero blob decompression!)
            if cached_payload is None and known_revision is not None and policy_matches:
                meta = self._sidecar.peek_vector_meta(cache_key)
                if meta is not None:
                    disk_rev, disk_updated_at, _disk_prov = meta
                    delta = abs(vec_rev - disk_rev)
                    if int(known_revision) == int(disk_rev) and (delta == 0 or allow_stale):
                        revalidating = self._is_revalidating(cache_key)
                        if delta > 0 and (
                            delta >= policy.swr_vector_delta
                            or (time.time() - disk_updated_at) >= policy.swr_max_age_seconds
                        ):
                            revalidating = self._schedule_bg_vector_rebuild(
                                cache_key=cache_key,
                                scope=scope_clean,
                                bot_id=bot_clean,
                                provider_id=provider_clean,
                                include_archived=include_archived,
                                policy=policy,
                            )
                        return self._not_modified_vector_response(
                            mode=resolved_mode,
                            revision=disk_rev,
                            live_revision=vec_rev,
                            stale=delta > 0,
                            stale_delta=delta,
                            revalidating=revalidating,
                            policy=policy,
                        )

            if cached_payload is None:
                disk = self._sidecar.get_latest_vector_entry(cache_key)
                if disk is not None:
                    d_rev, d_payload, d_basis_blob, d_updated_at = disk
                    d_basis = _unpack_basis_blob(d_basis_blob)
                    with self._mem_lock:
                        self._vector_mem[cache_key] = (d_rev, d_payload, d_basis, d_updated_at)
                    cached_rev, cached_payload, cached_updated_at = d_rev, d_payload, d_updated_at
                elif allow_stale and known_revision is None:
                    # Seamless first-boot adoption of pre-tier-scoped legacy sidecar snapshots
                    legacy_disk = self._sidecar.get_latest_vector_entry(legacy_cache_key)
                    if legacy_disk is not None:
                        l_rev, l_payload, l_basis_blob, l_updated_at = legacy_disk
                        if not self._vector_entry_needs_tier_resync(l_payload, policy):
                            l_basis = _unpack_basis_blob(l_basis_blob)
                            with self._mem_lock:
                                self._vector_mem[cache_key] = (l_rev, l_payload, l_basis, l_updated_at)
                            cached_rev, cached_payload, cached_updated_at = l_rev, l_payload, l_updated_at

            if cached_payload is not None and cached_rev is not None:
                delta = abs(vec_rev - cached_rev)
                needs_tier_resync = self._vector_entry_needs_tier_resync(cached_payload, policy)

                if (delta == 0 and not needs_tier_resync) or allow_stale:
                    revalidating = self._is_revalidating(cache_key)
                    should_bg_refresh = needs_tier_resync or (
                        delta > 0
                        and (
                            delta >= policy.swr_vector_delta
                            or (time.time() - cached_updated_at) >= policy.swr_max_age_seconds
                        )
                    )
                    if should_bg_refresh:
                        revalidating = self._schedule_bg_vector_rebuild(
                            cache_key=cache_key,
                            scope=scope_clean,
                            bot_id=bot_clean,
                            provider_id=provider_clean,
                            include_archived=include_archived,
                            policy=policy,
                        )
                    if (
                        known_revision is not None
                        and policy_matches
                        and int(known_revision) == int(cached_rev)
                        and not needs_tier_resync
                    ):
                        return self._not_modified_vector_response(
                            mode=resolved_mode,
                            revision=cached_rev,
                            live_revision=vec_rev,
                            stale=delta > 0,
                            stale_delta=delta,
                            revalidating=revalidating,
                            policy=policy,
                        )
                    return self._format_vector_response(
                        cached_payload,
                        mode=resolved_mode,
                        cache_hit=True,
                        compact=compact,
                        stale=(delta > 0 or needs_tier_resync),
                        stale_delta=delta,
                        live_revision=vec_rev,
                        revalidating=revalidating,
                        policy=policy,
                    )

        with self._build_lock:
            # Double-check after acquiring single-flight lock (must also verify tier budget fit)
            if not force_rebuild:
                with self._mem_lock:
                    cached = self._vector_mem.get(cache_key)
                    if (
                        cached is not None
                        and cached[0] == vec_rev
                        and not self._vector_entry_needs_tier_resync(cached[1], policy)
                    ):
                        return self._format_vector_response(
                            cached[1],
                            mode=resolved_mode,
                            cache_hit=True,
                            compact=compact,
                            stale=False,
                            stale_delta=0,
                            live_revision=vec_rev,
                            revalidating=False,
                            policy=policy,
                        )
            self._cancel_event.clear()
            self._building = True
            started = time.monotonic()
            try:
                payload, basis_blob, basis_dict = self._build_vector_space_sync(
                    vec_rev=vec_rev,
                    scope=scope_clean,
                    bot_id=bot_clean,
                    provider_id=provider_clean,
                    include_archived=include_archived,
                    cache_key=cache_key,
                    force_rebuild=force_rebuild,
                    policy=policy,
                )
                payload["build_ms"] = round((time.monotonic() - started) * 1000.0, 2)
                self._set_progress("saving_cache", 94, "写入独立星图缓存")
                self._sidecar.put_vector(
                    cache_key,
                    vec_rev,
                    str(payload.get("provider_id") or ""),
                    payload,
                    basis_blob,
                )
                with self._mem_lock:
                    self._vector_mem[cache_key] = (vec_rev, payload, basis_dict, time.time())
                self._set_progress("ready", 100, "记忆星图构建完成")
                return self._format_vector_response(
                    payload,
                    mode=resolved_mode,
                    cache_hit=False,
                    compact=compact,
                    stale=False,
                    stale_delta=0,
                    live_revision=vec_rev,
                    revalidating=False,
                    policy=policy,
                )
            finally:
                self._building = False

    def _not_modified_vector_response(
        self,
        *,
        mode: str,
        revision: int,
        live_revision: int,
        stale: bool,
        stale_delta: int,
        revalidating: bool,
        policy: AtlasTierPolicy,
    ) -> dict[str, Any]:
        return {
            "not_modified": True,
            "revision": int(revision),
            "live_revision": int(live_revision),
            "mode": mode,
            "cache_hit": True,
            "is_stale": bool(stale),
            "stale_delta": int(stale_delta),
            "revalidating": bool(revalidating),
            "perf_tier": policy.to_dict(),
        }

    def _format_vector_response(
        self,
        stored: dict[str, Any],
        *,
        mode: str,
        cache_hit: bool,
        compact: bool = False,
        stale: bool = False,
        stale_delta: int = 0,
        live_revision: int | None = None,
        revalidating: bool = False,
        policy: AtlasTierPolicy | None = None,
    ) -> dict[str, Any]:
        # Produce a clean shallow view choosing either manifold or PCA coords as primary x/y/z
        cols = stored.get("columns") or {}
        active_cols = dict(cols)
        if mode == "pca" and "px" in cols:
            active_cols["x"] = cols["px"]
            active_cols["y"] = cols["py"]
            active_cols["z"] = cols["pz"]
        if compact:
            # Strip inactive alternate coordinate arrays on the wire (~228 KB saved on 10k stars)
            active_cols.pop("px", None)
            active_cols.pop("py", None)
            active_cols.pop("pz", None)

        resolved_policy = policy if policy is not None else self.tier_policy()
        out = dict(stored)
        out["not_modified"] = False
        out["mode"] = mode
        out["cache_hit"] = bool(cache_hit)
        out["is_stale"] = bool(stale)
        out["stale_delta"] = int(stale_delta)
        out["live_revision"] = int(live_revision if live_revision is not None else (stored.get("revision") or 0))
        out["revalidating"] = bool(revalidating)
        out["sampled_total"] = int(stored.get("sampled_total") or stored.get("count") or 0)
        out["truncated"] = bool(stored.get("truncated", False))
        out["perf_tier"] = resolved_policy.to_dict()
        out["columns"] = active_cols
        raw_clusters = stored.get("clusters")
        if isinstance(raw_clusters, list) and raw_clusters:
            known_person_names = tuple(
                str(p.get("name") or "").strip()
                for p in (stored.get("person_dict") or ())
                if isinstance(p, dict) and str(p.get("name") or "").strip()
            )
            clean_clusters: list[dict[str, Any]] = []
            changed = False
            for idx, cl in enumerate(raw_clusters):
                if not isinstance(cl, dict):
                    clean_clusters.append(cl)
                    continue
                orig_lbl = str(cl.get("label") or "")
                dom_type = str(cl.get("dominant_type") or "")
                zh_type = MEMORY_TYPE_ZH.get(dom_type)
                fb_base = zh_type if zh_type else _FALLBACK_CLUSTER_TITLES[idx % len(_FALLBACK_CLUSTER_TITLES)]
                fb = f"{fb_base}星团"
                clean_lbl = _humanize_cluster_label(orig_lbl, fallback=fb, known_names=known_person_names)
                if clean_lbl != orig_lbl:
                    cl_copy = dict(cl)
                    cl_copy["label"] = clean_lbl
                    clean_clusters.append(cl_copy)
                    changed = True
                else:
                    clean_clusters.append(cl)
            if changed:
                out["clusters"] = clean_clusters
        out["embedding_enabled"] = self._embedding_enabled_flag()
        out["using_cached_embeddings"] = (not out["embedding_enabled"]) and (
            out.get("layout_source") == "embeddings"
        )
        return out

    # ------------------------------------------------------------------
    # Lock-free / short-lock Vector Borrowing & Projection Computation
    # ------------------------------------------------------------------

    def _try_borrow_vector_corpus(
        self,
        expected_rev: int,
        provider_id: str,
    ) -> tuple[list[str], Any, str, int] | None:
        """Short-lock (<1 ms) zero-copy borrow of read-only VectorBlock matrices."""
        np = _numpy()
        if np is None:
            return None
        lock = getattr(self.store, "_vector_search_lock", None)
        corpus_cache = getattr(self.store, "_vector_corpus_cache", None)
        if lock is None or not isinstance(corpus_cache, dict) or not corpus_cache:
            return None

        borrowed_blocks: list[tuple[tuple[Any, ...], Any, int]] = []
        chosen_provider = ""
        chosen_dim = 0

        acquired = lock.acquire(blocking=False)
        if not acquired:
            return None
        try:
            best_corpus = None
            best_count = 0
            for key, corpus in corpus_cache.items():
                c_rev = getattr(corpus, "corpus_revision", None)
                if c_rev is None or int(c_rev) != int(expected_rev):
                    continue
                if getattr(corpus, "partial_evicted", False):
                    continue
                c_prov = str(key[0]) if isinstance(key, tuple) and key else ""
                if provider_id and c_prov != provider_id:
                    continue
                blocks = getattr(corpus, "vector_blocks", None) or []
                total_rows = sum(len(getattr(b, "refs", ())) for b in blocks)
                if total_rows > best_count:
                    best_count = total_rows
                    best_corpus = corpus
                    chosen_provider = c_prov
            if best_corpus is None or best_count == 0:
                return None
            # Pick the dominant dimension across blocks so mixed-dim caches never fail np.vstack
            dim_row_counts: Counter[int] = Counter()
            valid_candidates: list[tuple[tuple[Any, ...], Any, int]] = []
            for block in best_corpus.vector_blocks:
                mat = getattr(block, "matrix", None)
                refs = getattr(block, "refs", ())
                dim = int(getattr(block, "dimension", 0) or 0)
                if mat is None or not refs or dim <= 0:
                    continue
                shape = getattr(mat, "shape", None)
                if not shape or len(shape) != 2 or int(shape[1]) != dim or int(shape[0]) != len(refs):
                    continue
                dim_row_counts[dim] += len(refs)
                valid_candidates.append((refs, mat, dim))
            if not dim_row_counts:
                return None
            chosen_dim = dim_row_counts.most_common(1)[0][0]
            for refs, mat, dim in valid_candidates:
                if dim == chosen_dim:
                    borrowed_blocks.append((refs, mat, dim))
        finally:
            lock.release()

        if not borrowed_blocks or chosen_dim <= 0:
            return None

        ids: list[str] = []
        mats: list[Any] = []
        for refs, mat, _dim in borrowed_blocks:
            for ref in refs:
                ids.append(str(ref.memory_id))
            arr = mat if mat.dtype == np.float32 else mat.astype(np.float32, copy=False)
            mats.append(arr)
        if not mats:
            return None
        combined = mats[0] if len(mats) == 1 else np.vstack(mats)
        return ids, combined, chosen_provider, chosen_dim

    def _read_vectors_from_ro_db(
        self,
        conn: sqlite3.Connection,
        *,
        allowed_ids: set[str],
        provider_id: str,
    ) -> tuple[list[str], Any, str, int]:
        """Read normalized embeddings strictly via read-only connection."""
        np = _numpy()
        if not self._table_exists(conn, "memory_embeddings") or not allowed_ids:
            return [], None, "", 0

        chosen_provider = provider_id
        if not chosen_provider:
            row = conn.execute(
                """
                SELECT provider_id, dimension, COUNT(*) AS cnt
                FROM memory_embeddings
                WHERE dimension > 0
                GROUP BY provider_id, dimension
                ORDER BY cnt DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return [], None, "", 0
            chosen_provider = str(row[0] or "")
            chosen_dim = int(row[1] or 0)
        else:
            row = conn.execute(
                """
                SELECT dimension, COUNT(*) AS cnt
                FROM memory_embeddings
                WHERE provider_id = ? AND dimension > 0
                GROUP BY dimension
                ORDER BY cnt DESC
                LIMIT 1
                """,
                (chosen_provider,),
            ).fetchone()
            if row is None:
                return [], None, chosen_provider, 0
            chosen_dim = int(row[0] or 0)

        if chosen_dim <= 0:
            return [], None, chosen_provider, 0

        ids: list[str] = []
        cursor = conn.execute(
            """
            SELECT memory_id, dimension, vector
            FROM memory_embeddings
            WHERE provider_id = ? AND dimension = ?
            ORDER BY memory_id ASC
            """,
            (chosen_provider, chosen_dim),
        )
        if np is not None:
            # Pre-allocate chunked contiguous float32 slabs to avoid 10k tiny allocs + full vstack copies
            slab_size = min(2048, max(64, len(allowed_ids)))
            slabs: list[Any] = []
            cur_slab = np.empty((slab_size, chosen_dim), dtype=np.float32)
            cur_pos = 0
            f4_bytes = chosen_dim * 4
            f8_bytes = chosen_dim * 8
            f2_bytes = chosen_dim * 2

            for row in cursor:
                mid = str(row[0] or "")
                if mid not in allowed_ids:
                    continue
                raw_vec = row[2]
                if isinstance(raw_vec, (bytes, bytearray, memoryview)):
                    b_len = len(raw_vec)
                    if b_len == f4_bytes:
                        vec_view = np.frombuffer(raw_vec, dtype="<f4")
                    elif b_len == f2_bytes:
                        vec_view = np.frombuffer(raw_vec, dtype="<f2")
                    elif b_len == f8_bytes:
                        vec_view = np.frombuffer(raw_vec, dtype="<f8")
                    else:
                        unpacked = _unpack_embedding_vector(raw_vec, dimension=chosen_dim)
                        if len(unpacked) != chosen_dim:
                            continue
                        vec_view = np.asarray(unpacked, dtype=np.float32)
                else:
                    unpacked = _unpack_embedding_vector(raw_vec, dimension=chosen_dim)
                    if len(unpacked) != chosen_dim:
                        continue
                    vec_view = np.asarray(unpacked, dtype=np.float32)

                if cur_pos >= slab_size:
                    slabs.append(cur_slab)
                    cur_slab = np.empty((slab_size, chosen_dim), dtype=np.float32)
                    cur_pos = 0
                cur_slab[cur_pos] = vec_view
                cur_pos += 1
                ids.append(mid)

            if not ids:
                return [], None, chosen_provider, chosen_dim
            if cur_pos > 0:
                slabs.append(cur_slab[:cur_pos])
            matrix = slabs[0] if len(slabs) == 1 else np.concatenate(slabs, axis=0)
            # Single vectorized SIMD norm + finiteness check (NaN/Inf propagates cleanly into norm)
            norms = np.linalg.norm(matrix, axis=1)
            valid_mask = np.isfinite(norms) & (norms > 0.0)
            if not bool(valid_mask.all()):
                valid_idx = np.flatnonzero(valid_mask)
                if valid_idx.size == 0:
                    return [], None, chosen_provider, chosen_dim
                ids = [ids[int(i)] for i in valid_idx]
                matrix = np.ascontiguousarray(matrix[valid_idx], dtype=np.float32)
                norms = norms[valid_idx]
            matrix /= norms[:, None]
            return ids, matrix, chosen_provider, chosen_dim

        rows_list: list[Any] = []
        for row in cursor:
            mid = str(row[0] or "")
            if mid not in allowed_ids:
                continue
            unpacked = _unpack_embedding_vector(row[2], dimension=chosen_dim)
            if len(unpacked) != chosen_dim:
                continue
            normalized = _normalize_embedding_vector_values(unpacked)
            if not normalized:
                continue
            ids.append(mid)
            rows_list.append(normalized)

        if not ids:
            return [], None, chosen_provider, chosen_dim
        return ids, rows_list, chosen_provider, chosen_dim

    def _recallable_memory_sql(self, conn: sqlite3.Connection | None = None, alias: str = "") -> str:
        """Reuse MemoryStore's canonical S4 recallable-memory SQL predicate."""
        helper = getattr(self.store, "_recallable_memory_sql", None)
        if callable(helper):
            return str(helper(alias))
        normalized_alias = clean_text(alias, 40)
        prefix = f"{normalized_alias}." if normalized_alias else ""
        has_col = False
        if conn is not None:
            try:
                has_col = bool(
                    conn.execute(
                        "SELECT 1 FROM pragma_table_xinfo('memories') WHERE name='is_archive_ref'"
                    ).fetchone()
                )
            except sqlite3.Error:
                has_col = False
        if has_col:
            return f"{prefix}source_plugin != 'bot_personal_bridge' AND {prefix}is_archive_ref = 0"
        return f"{prefix}source_plugin != 'bot_personal_bridge'"

    def _load_memory_metadata_sync(
        self,
        conn: sqlite3.Connection,
        *,
        scope: str,
        bot_id: str,
        include_archived: bool,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], dict[str, int]]:
        """Load compact scalar metadata, linked topics, and emotion flags read-only."""
        where = [
            "validity_status NOT IN ('deleted', 'quarantined')",
            self._recallable_memory_sql(conn),
        ]
        params: list[Any] = []
        if not include_archived:
            where.append("validity_status = 'active'")
            where.append("lifecycle != 'archived'")
            where.append("review_status != 'pending'")
            where.append("visibility != 'internal'")
        if scope:
            where.append("LOWER(scope) = ?")
            params.append(scope)
        if bot_id:
            where.append("owner_bot_id = ?")
            params.append(bot_id)

        sql = (
            "SELECT id, memory_type, scope, session_id, group_id, subject_id, subject_name, "
            "owner_bot_id, durability, importance, salience, validity_status, lifecycle, "
            "occurred_at, created_at, tags, content "
            f"FROM memories WHERE {' AND '.join(where)} ORDER BY id ASC"
        )
        meta_map: dict[str, dict[str, Any]] = {}
        for row in conn.execute(sql, params):
            mid = str(row["id"])
            raw_tags_str = row["tags"]
            if not raw_tags_str or raw_tags_str == "[]":
                tags = []
            else:
                raw_tags = json_loads(raw_tags_str, [])
                tags = [clean_text(t, 40) for t in raw_tags if clean_text(t, 40)] if isinstance(raw_tags, list) else []
            ts = parse_iso_timestamp(row["occurred_at"]) or parse_iso_timestamp(row["created_at"]) or 0.0
            meta_map[mid] = {
                "id": mid,
                "memory_type": clean_text(row["memory_type"], 60) or "fact",
                "scope": clean_text(row["scope"], 40).lower() or "unknown",
                "session_id": clean_text(row["session_id"], 160),
                "group_id": clean_text(row["group_id"], 120),
                "subject_id": clean_text(row["subject_id"], 120),
                "subject_name": clean_text(row["subject_name"], 60),
                "owner_bot_id": clean_text(row["owner_bot_id"], 120),
                "durability": clean_text(row["durability"], 20).lower() or "normal",
                "importance": float(row["importance"] or 0.3),
                "salience": float(row["salience"] or 0.3),
                "archived": 1 if (row["validity_status"] == "archived" or row["lifecycle"] == "archived") else 0,
                "ts": int(ts) if ts > 0 else 0,
                "tags": tags[:10],
                "label": _compact_label(str(row["content"] or ""), 28),
                "content_snippet": clean_text(row["content"], 160),
            }

        # Map memory_id -> linked topic labels from knowledge_edges + knowledge_nodes
        topic_map: dict[str, list[str]] = defaultdict(list)
        if meta_map and self._table_exists(conn, "knowledge_edges") and self._table_exists(conn, "knowledge_nodes"):
            try:
                for row in conn.execute(
                    """
                    SELECT ke.source_memory_id, kn.label
                    FROM knowledge_edges ke
                    JOIN knowledge_nodes kn ON kn.id = ke.target_node_id
                    WHERE ke.source_memory_id != ''
                      AND kn.node_type = 'topic'
                      AND ke.relation_type NOT LIKE 'routes_to_%'
                    """
                ):
                    mid = str(row[0] or "")
                    lbl = clean_text(row[1], 40)
                    if mid in meta_map and lbl and len(topic_map[mid]) < 6:
                        topic_map[mid].append(lbl)
            except sqlite3.OperationalError:
                pass

        # Map session_id / approximate timestamp -> emotion flag from emotion_events
        emotion_by_session: dict[str, list[tuple[int, int]]] = defaultdict(list)
        if meta_map and self._table_exists(conn, "emotion_events"):
            try:
                for row in conn.execute(
                    "SELECT session_id, event_type, occurred_at, created_at FROM emotion_events"
                ):
                    flag = _classify_emotion_flag(str(row[1] or ""))
                    if flag == 0:
                        continue
                    sess = clean_text(row[0], 160)
                    ets = int(parse_iso_timestamp(row[2]) or parse_iso_timestamp(row[3]) or 0.0)
                    if sess:
                        emotion_by_session[sess].append((ets, flag))
            except sqlite3.OperationalError:
                pass

        emotion_flags: dict[str, int] = {}
        if emotion_by_session:
            for mid, info in meta_map.items():
                events = emotion_by_session.get(info["session_id"])
                if not events:
                    continue
                mts = info["ts"]
                if mts <= 0:
                    emotion_flags[mid] = events[0][1]
                    continue
                best_flag = 0
                best_gap = 1800  # 30 min window correlation
                for ets, flag in events:
                    gap = abs(mts - ets)
                    if gap <= best_gap:
                        best_gap = gap
                        best_flag = flag
                if best_flag:
                    emotion_flags[mid] = best_flag

        return meta_map, topic_map, emotion_flags

    def _build_vector_space_sync(
        self,
        *,
        vec_rev: int,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        cache_key: str,
        force_rebuild: bool,
        policy: AtlasTierPolicy | None = None,
    ) -> tuple[dict[str, Any], bytes, dict[str, Any] | None]:
        active_policy = policy if policy is not None else self.tier_policy()
        self._set_progress("reading_vectors", 12, "读取记忆与向量快照")
        conn, close_after = self._open_ro_conn()
        owned_matrix = False
        try:
            _person_weights, identity_names = self._load_person_enrichment(conn, bot_id=bot_id)
            meta_map, topic_map, emotion_flags = self._load_memory_metadata_sync(
                conn,
                scope=scope,
                bot_id=bot_id,
                include_archived=include_archived,
            )
            total_eligible = len(meta_map)
            if total_eligible == 0:
                return self._empty_vector_payload(vec_rev), b"", None

            truncated = False
            if total_eligible > active_policy.max_stars:
                # Tier budget capping (e.g. eco/compat): prioritize pinned, durable, high-importance & recent stars
                truncated = True
                ranked_ids = sorted(
                    meta_map.keys(),
                    key=lambda mid: (
                        -DURABILITY_INDEX.get(meta_map[mid].get("durability") or "normal", 2),
                        -float(meta_map[mid].get("importance") or 0.0),
                        -float(meta_map[mid].get("salience") or 0.0),
                        -int(meta_map[mid].get("ts") or 0),
                        mid,
                    ),
                )[: active_policy.max_stars]
                allowed_ids = set(ranked_ids)
            else:
                allowed_ids = set(meta_map.keys())

            borrowed = None
            if not scope and not bot_id and not include_archived:
                borrowed = self._try_borrow_vector_corpus(vec_rev, provider_id)
            if borrowed is not None:
                b_ids, b_mat, chosen_provider, chosen_dim = borrowed
                # Filter borrowed rows to allowed_ids cleanly without mutating parent read-only matrix
                keep_idx = [i for i, mid in enumerate(b_ids) if mid in allowed_ids]
                if keep_idx:
                    ids = [b_ids[i] for i in keep_idx]
                    np = _numpy()
                    if len(keep_idx) != len(b_ids):
                        matrix = b_mat[keep_idx]
                        owned_matrix = True
                    else:
                        matrix = b_mat
                        owned_matrix = False
                    if np is not None:
                        matrix = np.asarray(matrix, dtype=np.float32)
                else:
                    ids, matrix, chosen_provider, chosen_dim = [], None, "", 0
            else:
                ids, matrix, chosen_provider, chosen_dim = self._read_vectors_from_ro_db(
                    conn,
                    allowed_ids=allowed_ids,
                    provider_id=provider_id,
                )
                owned_matrix = True
        finally:
            if close_after:
                conn.close()

        np = _numpy()
        # Fallback when there are zero embeddings or NumPy is unavailable
        if not ids or matrix is None or np is None:
            self._set_progress("computing_svd", 55, "生成轻量主题语义布局")
            layout_ids = ids if ids else sorted(allowed_ids)
            payload, b_blob, b_dict = self._build_metadata_fallback_vector_space(
                vec_rev=vec_rev,
                ids=layout_ids,
                meta_map=meta_map,
                topic_map=topic_map,
                emotion_flags=emotion_flags,
                identity_names=identity_names,
                provider_id=chosen_provider,
                dimension=chosen_dim,
                reason="no_embeddings" if not ids else "numpy_unavailable",
                max_clusters=active_policy.max_clusters,
            )
            payload["sampled_total"] = total_eligible
            payload["truncated"] = truncated
            return payload, b_blob, b_dict

        # Check whether incremental basis projection can reuse prior SVD basis
        prev_disk = None if force_rebuild else self._sidecar.get_latest_vector_any_revision(cache_key)
        basis_dict: dict[str, Any] | None = None
        basis_blob = b""
        reused_basis = False

        n = len(ids)
        self._set_progress("computing_svd", 38, f"计算高维语义投影（{n} 条）")

        if prev_disk is not None and n >= 8:
            prev_rev, prev_payload, prev_blob = prev_disk
            prev_basis = _unpack_basis_blob(prev_blob)
            prev_ids = (prev_payload.get("columns") or {}).get("id") or []
            if (
                prev_basis is not None
                and prev_basis["dimension"] == chosen_dim
                and prev_basis["provider_id"] == chosen_provider
                and prev_ids
            ):
                diff_count = len(set(ids).symmetric_difference(prev_ids))
                if 0 < diff_count <= max(20, int(0.05 * len(prev_ids))):
                    mean = prev_basis["mean"]
                    v_basis = prev_basis["v_basis"]
                    pca_scale = prev_basis["pca_scale"]
                    if owned_matrix and getattr(matrix, "flags", None) and matrix.flags.writeable:
                        matrix -= mean
                        z_proj = matrix @ v_basis
                    else:
                        z_proj = (matrix - mean) @ v_basis
                    pca_coords = np.zeros((n, 3), dtype=np.float32)
                    k3 = min(3, z_proj.shape[1])
                    for c_idx in range(k3):
                        pca_coords[:, c_idx] = z_proj[:, c_idx] / (pca_scale[c_idx] or 1.0)
                    pca_coords = np.clip(pca_coords, -1.35, 1.35)
                    basis_dict = prev_basis
                    basis_blob = prev_blob
                    reused_basis = True

        if not reused_basis:
            pca_coords, z_proj, mean, v_basis, pca_scale = self._randomized_svd_projection(
                matrix,
                power_iters=active_policy.svd_power_iters,
                in_place_ok=bool(owned_matrix and getattr(matrix, "flags", None) and matrix.flags.writeable),
            )
            basis_blob = _pack_basis_blob(
                mean=mean,
                v_basis=v_basis,
                pca_scale=pca_scale,
                provider_id=chosen_provider,
                dimension=chosen_dim,
            )
            basis_dict = {
                "provider_id": chosen_provider,
                "dimension": chosen_dim,
                "rank": int(v_basis.shape[1]) if v_basis is not None and v_basis.ndim == 2 else 0,
                "mean": mean,
                "v_basis": v_basis,
                "pca_scale": pca_scale,
            }

        self._set_progress("refining_manifold", 62, "构建语义近邻图与星系聚簇")
        knn_idx, knn_sim = self._compute_24d_knn(z_proj, k=min(10, max(1, n - 1)))
        cluster_ids = self._label_propagation_clusters(
            n,
            knn_idx,
            knn_sim,
            max_clusters=active_policy.max_clusters,
        )
        manifold_coords = self._layout_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )

        self._set_progress("labeling_clusters", 82, "自动识别语义星团并命名")
        clusters, knn_links = self._summarize_clusters_and_links(
            ids=ids,
            coords=manifold_coords,
            cluster_ids=cluster_ids,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            meta_map=meta_map,
            topic_map=topic_map,
            identity_names=identity_names,
            max_links=active_policy.max_knn_links,
        )

        payload = self._assemble_vector_payload(
            vec_rev=vec_rev,
            ids=ids,
            manifold_coords=manifold_coords.tolist(),
            pca_coords=pca_coords.tolist(),
            cluster_ids=cluster_ids,
            clusters=clusters,
            knn_links=knn_links,
            meta_map=meta_map,
            emotion_flags=emotion_flags,
            identity_names=identity_names,
            provider_id=chosen_provider,
            dimension=chosen_dim,
            layout_source="embeddings",
            incremental_basis=reused_basis,
            sampled_total=total_eligible,
            truncated=truncated,
        )
        return payload, basis_blob, basis_dict

    @staticmethod
    def _randomized_svd_projection(
        matrix: Any,
        *,
        power_iters: int = 1,
        in_place_ok: bool = False,
    ) -> tuple[Any, Any, Any, Any, tuple[float, float, float]]:
        """Pure-NumPy deterministic Randomized SVD (Halko-Martinsson-Tropp)."""
        np = _numpy()
        assert np is not None
        n, d = matrix.shape
        mean = matrix.mean(axis=0, dtype=np.float64).astype(np.float32)
        if n <= 1:
            pca = np.zeros((n, 3), dtype=np.float32)
            v_basis = np.eye(d, min(d, 3), dtype=np.float32)
            z_proj = np.zeros((n, v_basis.shape[1]), dtype=np.float32)
            return pca, z_proj, mean, v_basis, (1.0, 1.0, 1.0)

        if in_place_ok and getattr(matrix, "flags", None) and matrix.flags.writeable:
            matrix -= mean
            xc = matrix
        else:
            xc = matrix - mean
        rank = min(24, n - 1, d)
        if rank <= 0:
            pca = np.zeros((n, 3), dtype=np.float32)
            v_basis = np.zeros((d, 1), dtype=np.float32)
            return pca, np.zeros((n, 1), dtype=np.float32), mean, v_basis, (1.0, 1.0, 1.0)

        if min(n, d) <= 48:
            u, s, vt = np.linalg.svd(xc, full_matrices=False)
            u_k = u[:, :rank]
            s_k = s[:rank]
            vt_k = vt[:rank, :]
        else:
            rng = np.random.default_rng(42)
            oversample = min(8, max(0, min(n, d) - rank))
            proj_k = min(rank + oversample, n, d)
            omega = rng.standard_normal((d, proj_k), dtype=np.float32)
            y = xc @ omega
            q_mat, _ = np.linalg.qr(y, mode="reduced")
            for _ in range(max(0, int(power_iters))):
                z_mat = xc.T @ q_mat
                qz, _ = np.linalg.qr(z_mat, mode="reduced")
                y = xc @ qz
                q_mat, _ = np.linalg.qr(y, mode="reduced")
            b_mat = q_mat.T @ xc
            ub, s, vt = np.linalg.svd(b_mat, full_matrices=False)
            u_k = q_mat @ ub[:, :rank]
            s_k = s[:rank]
            vt_k = vt[:rank, :]

        # Deterministic sign canonicalization so coordinates never mirror-flip across runs
        for j in range(vt_k.shape[0]):
            pivot = int(np.argmax(np.abs(vt_k[j])))
            if vt_k[j, pivot] < 0.0:
                vt_k[j] = -vt_k[j]
                u_k[:, j] = -u_k[:, j]

        v_basis = np.ascontiguousarray(vt_k.T, dtype=np.float32)
        z_proj = np.ascontiguousarray(u_k * s_k, dtype=np.float32)

        pca = np.zeros((n, 3), dtype=np.float32)
        scales = [1.0, 1.0, 1.0]
        for axis in range(min(3, z_proj.shape[1])):
            col = z_proj[:, axis]
            scale = float(np.percentile(np.abs(col), 98)) if n >= 16 else float(np.max(np.abs(col)))
            if not math.isfinite(scale) or scale < 1e-6:
                scale = float(np.max(np.abs(col)))
            if not math.isfinite(scale) or scale < 1e-6:
                scale = 1.0
            scales[axis] = scale
            # Smooth monotonic radial compression avoids outlier box-wall piling while preserving core spread
            pca[:, axis] = 1.22 * np.tanh(col / (scale * 1.15))

        # If all vectors were identical (zero variance), spread deterministically on small circle
        if float(np.max(np.abs(pca))) < 1e-6 and n > 1:
            angles = np.linspace(0.0, 2.0 * math.pi, n, endpoint=False, dtype=np.float32)
            pca[:, 0] = 0.25 * np.cos(angles)
            pca[:, 1] = 0.25 * np.sin(angles)

        return pca, z_proj, mean, v_basis, (scales[0], scales[1], scales[2])

    @staticmethod
    def _compute_24d_knn(z_proj: Any, *, k: int) -> tuple[Any, Any]:
        """Exact chunked cosine kNN in the compact 24D SVD subspace."""
        np = _numpy()
        assert np is not None
        n = int(z_proj.shape[0])
        if n <= 1 or k <= 0:
            return np.zeros((n, 0), dtype=np.int32), np.zeros((n, 0), dtype=np.float32)

        k_eff = min(k, n - 1)
        norms = np.linalg.norm(z_proj, axis=1, keepdims=True)
        norms = np.where(norms > 1e-6, norms, 1.0)
        z_norm = np.ascontiguousarray(z_proj / norms, dtype=np.float32)
        neg_zt = np.ascontiguousarray(-z_norm.T, dtype=np.float32)

        nbr_idx = np.empty((n, k_eff), dtype=np.int32)
        nbr_sim = np.empty((n, k_eff), dtype=np.float32)

        # L3-cache-friendly chunk size with negated matmul avoiding full-chunk negation copies
        chunk = 512
        for start in range(0, n, chunk):
            end = min(n, start + chunk)
            neg_sims = z_norm[start:end] @ neg_zt  # (b, n), smallest values = highest cosine similarity
            rows = np.arange(end - start)
            neg_sims[rows, start + rows] = 2.0  # Exclude self
            if k_eff < n - 1:
                top_part = np.argpartition(neg_sims, k_eff, axis=1)[:, :k_eff]
                top_neg = np.take_along_axis(neg_sims, top_part, axis=1)
                order = np.argsort(top_neg, axis=1)
                nbr_idx[start:end] = np.take_along_axis(top_part, order, axis=1)
                nbr_sim[start:end] = -np.take_along_axis(top_neg, order, axis=1)
            else:
                order = np.argsort(neg_sims, axis=1)[:, :k_eff]
                nbr_idx[start:end] = order
                nbr_sim[start:end] = -np.take_along_axis(neg_sims, order, axis=1)

        return nbr_idx, nbr_sim

    @staticmethod
    def _layout_galaxy_manifold_3d(
        *,
        pca_coords: Any,
        z_proj: Any,
        knn_idx: Any,
        knn_sim: Any,
        cluster_ids: list[int],
        ids: list[str],
        meta_map: dict[str, dict[str, Any]],
    ) -> Any:
        """Organic semantic galaxy-cluster 3D layout preserving real high-D proximity.

        Places semantic clusters cleanly in 3D with generous cosmic breathing space
        between distinct galaxies, while arranging stars inside each galaxy from its
        luminous core outward into graceful spiral/nebula streams guided by cosine
        similarity to the cluster centroid and local 3D SVD geometry.
        """
        np = _numpy()
        assert np is not None
        n = int(pca_coords.shape[0])
        if n <= 4:
            return pca_coords.astype(np.float32, copy=True)

        # Normalize SVD subspace rows for exact cluster-centroid cosine centrality
        z_norms = np.linalg.norm(z_proj, axis=1, keepdims=True)
        z_norms = np.where(z_norms > 1e-6, z_norms, 1.0)
        z_norm = np.ascontiguousarray(z_proj / z_norms, dtype=np.float32)

        members_by_cid: dict[int, list[int]] = defaultdict(list)
        for idx, cid in enumerate(cluster_ids):
            members_by_cid[cid].append(idx)

        cids = sorted(members_by_cid.keys())
        num_c = len(cids)
        cid_to_pos = {cid: pos for pos, cid in enumerate(cids)}
        max_cluster_size = max(len(members_by_cid[c]) for c in cids)

        c_z = np.zeros((num_c, z_norm.shape[1]), dtype=np.float32)
        c_pca = np.zeros((num_c, 3), dtype=np.float32)
        c_rad = np.zeros(num_c, dtype=np.float32)

        for pos, cid in enumerate(cids):
            arr_idx = np.asarray(members_by_cid[cid], dtype=np.int32)
            mean_z = z_norm[arr_idx].mean(axis=0)
            mz_norm = float(np.linalg.norm(mean_z))
            c_z[pos] = mean_z / mz_norm if mz_norm > 1e-6 else mean_z
            c_pca[pos] = pca_coords[arr_idx].mean(axis=0)
            size_ratio = math.sqrt(len(arr_idx) / max(1.0, float(max_cluster_size)))
            if num_c == 1:
                c_rad[pos] = 0.94
            else:
                c_rad[pos] = float(0.16 + 0.25 * size_ratio)

        # Step 1: Compute cleanly separated 3D galaxy centers respecting semantic orientation
        c_centers = np.zeros((num_c, 3), dtype=np.float32)
        if num_c == 1:
            c_centers[0] = np.array([0.0, 0.0, 0.0], dtype=np.float32)
        else:
            # Blend quantile-spread PCA positions with Fibonacci-sphere 3D depth so no clusters crush
            pca_centered = c_pca - c_pca.mean(axis=0, keepdims=True)
            golden_angle = math.pi * (3.0 - math.sqrt(5.0))
            for pos in range(num_c):
                # Fibonacci sphere seed gives balanced 3D depth on every viewing angle
                y_fib = 1.0 - (2.0 * (pos + 0.5) / num_c)
                r_fib = math.sqrt(max(0.0, 1.0 - y_fib * y_fib))
                th_fib = golden_angle * pos
                fib_vec = np.array(
                    [r_fib * math.cos(th_fib), r_fib * math.sin(th_fib), y_fib * 0.72],
                    dtype=np.float32,
                )
                p_vec = pca_centered[pos]
                p_norm = float(np.linalg.norm(p_vec))
                p_dir = (p_vec / p_norm) if p_norm > 1e-5 else fib_vec
                blended = p_dir * 0.68 + fib_vec * 0.32
                b_norm = float(np.linalg.norm(blended))
                if b_norm > 1e-5:
                    blended /= b_norm
                # Largest cluster sits gently nearer focal core; others orbit gracefully outward
                ring_r = 0.26 if pos == 0 and num_c >= 4 else (0.58 + 0.26 * (pos / max(1, num_c - 1)))
                c_centers[pos] = blended * ring_r

            # Pairwise inter-cluster force relaxation: semantic neighbors attract, all galaxies keep breathing room
            c_cos = np.clip(c_z @ c_z.T, -1.0, 1.0)
            for step in range(48):
                lr = 0.22 * (1.0 - 0.65 * (step / 48.0))
                forces = np.zeros_like(c_centers)
                for a in range(num_c):
                    for b in range(a + 1, num_c):
                        diff = c_centers[a] - c_centers[b]
                        dist = float(np.linalg.norm(diff)) + 1e-5
                        direction = diff / dist
                        min_sep = float((c_rad[a] + c_rad[b]) * 1.46 + 0.11)
                        if dist < min_sep:
                            push = (min_sep - dist) * 1.15
                            forces[a] += direction * push
                            forces[b] -= direction * push
                        else:
                            # Mild semantic spring between related galaxies
                            sim_ab = float(c_cos[a, b])
                            if sim_ab > 0.22:
                                pull = (dist - min_sep) * (sim_ab - 0.18) * 0.14
                                forces[a] -= direction * pull
                                forces[b] += direction * pull
                            # Gentle inverse-square cosmic spacing
                            rep = 0.012 / (dist * dist + 0.08)
                            forces[a] += direction * rep
                            forces[b] -= direction * rep
                # Soft spherical containment
                radii = np.linalg.norm(c_centers, axis=1, keepdims=True)
                overflow = np.maximum(0.0, radii - 0.94)
                forces -= np.where(radii > 1e-5, (c_centers / np.maximum(radii, 1e-5)) * overflow * 0.85, 0.0)
                c_centers += np.clip(forces * lr, -0.14, 0.14)
                c_centers -= c_centers.mean(axis=0, keepdims=True)

        # Step 2: Arrange stars organically inside each semantic galaxy
        coords = np.zeros((n, 3), dtype=np.float32)
        for pos, cid in enumerate(cids):
            idx_list = members_by_cid[cid]
            arr_idx = np.asarray(idx_list, dtype=np.int32)
            m = len(idx_list)
            center = c_centers[pos]
            g_rad = float(c_rad[pos])

            if m == 1:
                coords[arr_idx[0]] = center
                continue

            # True semantic centrality inside cluster + subtle boost for pinned/important stars
            sim_c = z_norm[arr_idx] @ c_z[pos]
            boosts = np.zeros(m, dtype=np.float32)
            seeds = np.zeros((m, 3), dtype=np.float32)
            for k_i, orig_i in enumerate(idx_list):
                mid = ids[orig_i]
                info = meta_map.get(mid) or {}
                imp = float(info.get("importance") or 0.3)
                dur = info.get("durability") or "normal"
                dur_b = 0.16 if dur == "pinned" else (0.06 if dur == "durable" else 0.0)
                boosts[k_i] = 0.14 * imp + dur_b
                ux, uy, uz = _deterministic_unit_vec(mid)
                seeds[k_i, 0] = ux
                seeds[k_i, 1] = uy
                seeds[k_i, 2] = uz

            centrality = sim_c + boosts
            order = np.argsort(-centrality)
            ranks = np.empty(m, dtype=np.float32)
            ranks[order] = np.linspace(0.0, 1.0, m, dtype=np.float32)

            # Derive natural angular structure from local 3D SVD residual
            local_pca = pca_coords[arr_idx] - c_pca[pos]
            lp_norm = np.linalg.norm(local_pca, axis=1, keepdims=True)
            local_dir = np.where(lp_norm > 1e-4, local_pca / np.maximum(lp_norm, 1e-4), seeds)

            base_theta = np.arctan2(local_dir[:, 1], local_dir[:, 0])
            # Graceful spiral galaxy curl + organic nebula dispersion
            arm_count = 3.0 if m >= 40 else 2.0
            arm_phase = np.floor((seeds[:, 0] + 1.0) * 0.5 * arm_count) * (2.0 * math.pi / arm_count)
            blended_angle = base_theta * 0.68 + arm_phase * 0.32 + 1.25 * (ranks ** 0.82) + seeds[:, 1] * 0.42

            # Volumetric radial distribution (ranks**0.46 opens dense inner cores ~6x vs 0.70 while keeping centrality order)
            radial = g_rad * (0.08 + 0.92 * (ranks ** 0.46)) * (0.86 + 0.24 * np.abs(seeds[:, 2]))
            # Volumetric galactic disc thickness (richer 3D depth prevents core stacking in dense clusters)
            z_thick = g_rad * (0.36 + 0.26 * (1.0 - 0.45 * ranks)) * (local_dir[:, 2] * 0.65 + seeds[:, 2] * 0.35)

            local_xyz = np.stack(
                [
                    radial * np.cos(blended_angle),
                    radial * np.sin(blended_angle),
                    z_thick,
                ],
                axis=1,
            ).astype(np.float32)

            # Give each galaxy a gentle deterministic 3D cosmic tilt so 3D rotation reveals layered depth
            tilt_x = 0.42 * math.sin((cid + 1) * 1.73)
            tilt_y = 0.42 * math.cos((cid + 1) * 2.19)
            cx_t, sx_t = math.cos(tilt_x), math.sin(tilt_x)
            cy_t, sy_t = math.cos(tilt_y), math.sin(tilt_y)
            rot_x = np.array([[1.0, 0.0, 0.0], [0.0, cx_t, -sx_t], [0.0, sx_t, cx_t]], dtype=np.float32)
            rot_y = np.array([[cy_t, 0.0, sy_t], [0.0, 1.0, 0.0], [-sy_t, 0.0, cy_t]], dtype=np.float32)
            tilted = local_xyz @ (rot_x @ rot_y).T
            coords[arr_idx] = center + tilted

        # Step 3: Light intra-cluster kNN smoothing so close memory pairs sit beside each other
        if knn_idx is not None and knn_idx.shape[1] > 0:
            cid_arr = np.asarray(cluster_ids, dtype=np.int32)
            k_use = min(8, int(knn_idx.shape[1]))
            sub_idx = knn_idx[:, :k_use]
            same_mask = (cid_arr[sub_idx] == cid_arr[:, None]).astype(np.float32)
            w = (np.clip(knn_sim[:, :k_use], 0.0, 1.0) ** 2) * same_mask
            w_sum = w.sum(axis=1, keepdims=True)
            has_nbr = w_sum > 1e-6
            w_norm = np.where(has_nbr, w / np.maximum(w_sum, 1e-6), 0.0)
            anchor = coords.copy()
            for _ in range(8):
                nbr_pos = coords[sub_idx]
                target = (nbr_pos * w_norm[:, :, None]).sum(axis=1)
                coords = np.where(has_nbr, coords * 0.80 + target * 0.16 + anchor * 0.04, coords)

        # Global centering & clean normalization into [-1.12, 1.12]
        coords -= coords.mean(axis=0, keepdims=True)
        norms = np.linalg.norm(coords, axis=1)
        scale_r = float(np.percentile(norms, 98.5)) if n >= 20 else float(np.max(norms))
        if not math.isfinite(scale_r) or scale_r < 1e-6:
            scale_r = 1.0
        coords = np.clip((coords / scale_r) * 0.98, -1.16, 1.16)
        return coords.astype(np.float32, copy=False)

    @staticmethod
    def _refine_manifold_3d(pca_coords: Any, knn_idx: Any, knn_sim: Any) -> Any:
        """Legacy helper retained for direct unit tests; delegates to clean manifold smoothing."""
        np = _numpy()
        assert np is not None
        n = int(pca_coords.shape[0])
        if n <= 3 or knn_idx.shape[1] == 0:
            return pca_coords.copy()
        coords = pca_coords.astype(np.float32, copy=True)
        weights = np.clip(knn_sim, 0.0, 1.0) ** 2
        w_sum = weights.sum(axis=1, keepdims=True)
        w_norm = np.where(w_sum > 1e-6, weights / np.maximum(w_sum, 1e-6), 0.0)
        for _ in range(12):
            target = (coords[knn_idx] * w_norm[:, :, None]).sum(axis=1)
            coords = coords * 0.82 + target * 0.18
        coords -= coords.mean(axis=0, keepdims=True)
        max_rad = float(np.percentile(np.linalg.norm(coords, axis=1), 98)) if n >= 16 else float(
            np.max(np.linalg.norm(coords, axis=1))
        )
        if not math.isfinite(max_rad) or max_rad < 1e-6:
            max_rad = 1.0
        return np.clip(coords / max_rad, -1.18, 1.18)

    @staticmethod
    def _label_propagation_clusters(
        n: int,
        knn_idx: Any,
        knn_sim: Any,
        *,
        max_clusters: int = 20,
    ) -> list[int]:
        """Deterministic weighted Label Propagation on the 24D kNN graph (zero external deps)."""
        if n == 0:
            return []
        if n <= 3 or knn_idx.shape[1] == 0:
            return [0] * n

        # Build sparse symmetric adjacency with similarity floor
        adj: list[list[tuple[int, float]]] = [[] for _ in range(n)]
        k_use = min(10, int(knn_idx.shape[1]))
        idx_list = knn_idx[:, :k_use].tolist()
        sim_list = knn_sim[:, :k_use].tolist()
        for i in range(n):
            nbrs = idx_list[i]
            sims = sim_list[i]
            for j, s in zip(nbrs, sims):
                if s >= 0.22 and j != i:
                    w = float(s)
                    adj[i].append((j, w))
                    adj[j].append((i, w * 0.7))

        # Order nodes by descending weighted degree for deterministic high-centrality seeding
        degrees = [sum(w for _, w in adj[i]) for i in range(n)]
        order = sorted(range(n), key=lambda i: (-degrees[i], i))
        labels = list(range(n))

        for _ in range(10):
            changed = 0
            for i in order:
                nbr_edges = adj[i]
                if not nbr_edges:
                    continue
                scores: dict[int, float] = {}
                best_lbl = labels[i]
                best_score = -1.0
                for j, w in nbr_edges:
                    lbl = labels[j]
                    sc = scores.get(lbl, 0.0) + w
                    scores[lbl] = sc
                    if sc > best_score or (sc == best_score and lbl < best_lbl):
                        best_score = sc
                        best_lbl = lbl
                if best_lbl != labels[i]:
                    labels[i] = best_lbl
                    changed += 1
            if changed <= max(1, n // 400):
                break

        # Consolidate into at most `max_clusters` clean clusters by folding micro-clusters into nearest neighbor
        counts = Counter(labels)
        min_size = max(2, n // 90) if n >= 30 else 1
        cluster_cap = max(4, min(48, int(max_clusters or 20)))
        top_labels = {
            lbl
            for lbl, cnt in counts.most_common(cluster_cap)
            if cnt >= min_size
        }
        if not top_labels:
            top_labels = {counts.most_common(1)[0][0]}

        for i in range(n):
            if labels[i] in top_labels:
                continue
            reassigned = None
            for j, _w in adj[i]:
                if labels[j] in top_labels:
                    reassigned = labels[j]
                    break
            if reassigned is not None:
                labels[i] = reassigned
            else:
                # Assign to largest cluster so no orphans remain
                labels[i] = counts.most_common(1)[0][0]

        # Re-index cluster IDs 0..C-1 sorted by descending member count
        final_counts = Counter(labels)
        remap = {lbl: cid for cid, (lbl, _cnt) in enumerate(final_counts.most_common())}
        return [remap[lbl] for lbl in labels]

    def _summarize_clusters_and_links(
        self,
        *,
        ids: list[str],
        coords: Any,
        cluster_ids: list[int],
        knn_idx: Any,
        knn_sim: Any,
        meta_map: dict[str, dict[str, Any]],
        topic_map: dict[str, list[str]],
        identity_names: dict[str, str] | None = None,
        max_links: int = 7500,
    ) -> tuple[list[dict[str, Any]], list[list[Any]]]:
        """Compute clean Chinese cluster titles, centroids, hulls, and constellation links."""
        n = len(ids)
        id_names = identity_names or {}
        known_name_set: set[str] = set()
        for nm in id_names.values():
            cn = clean_text(nm, 40).strip()
            if len(cn) >= 2 and not _is_numeric_like_id(cn) and not _is_technical_term(cn):
                known_name_set.add(cn)
        for info in meta_map.values():
            cn = clean_text(info.get("subject_name"), 40).strip()
            if len(cn) >= 2 and not _is_numeric_like_id(cn) and not _is_technical_term(cn):
                known_name_set.add(cn)
        # Longest-first matching guarantees full display names are preserved intact
        known_names_ordered = sorted(known_name_set, key=lambda s: (-len(s), s))
        sliced_name_frags = _build_sliced_name_fragments(known_name_set)

        members_by_cluster: dict[int, list[int]] = defaultdict(list)
        for i, cid in enumerate(cluster_ids):
            members_by_cluster[cid].append(i)

        # Compute document frequency of candidate terms across clusters for TF-IDF distinctiveness
        cluster_terms: dict[int, Counter[str]] = {}
        df: Counter[str] = Counter()
        for cid, indices in members_by_cluster.items():
            term_scores: Counter[str] = Counter()
            m_len = len(indices)
            # For large clusters, stride-sample up to 250 members for regex snippet tokenization
            # while still counting 100% of structured topics, tags, and subjects across every member.
            snippet_stride = max(1, m_len // 250)
            for pos_in_c, i in enumerate(indices):
                mid = ids[i]
                info = meta_map.get(mid) or {}
                for topic in topic_map.get(mid, ()):
                    t_clean = _translate_cluster_token(topic)
                    if t_clean and t_clean not in sliced_name_frags:
                        term_scores[t_clean] += 4.2
                for tag in info.get("tags") or ():
                    t_clean = _translate_cluster_token(tag)
                    if t_clean and t_clean not in sliced_name_frags:
                        term_scores[t_clean] += 3.0
                raw_subj_id = clean_text(info.get("subject_id"), 120)
                raw_subj_name = clean_text(info.get("subject_name"), 40)
                subj = self._resolve_person_display_name(
                    raw_subj_id, raw_subj_name, id_names, mask_numeric=False
                )
                subj_clean = _translate_cluster_token(subj) if subj else ""
                if subj_clean and subj_clean not in sliced_name_frags:
                    term_scores[subj_clean] += 1.6
                if (
                    snippet_stride == 1
                    or (pos_in_c % snippet_stride) == 0
                    or float(info.get("importance") or 0.0) >= 0.85
                ):
                    w_tok = float(snippet_stride) if snippet_stride > 1 and (pos_in_c % snippet_stride) == 0 else 1.0
                    for tok in _extract_tokens(
                        info.get("content_snippet") or "",
                        known_names=known_names_ordered,
                        sliced_fragments=sliced_name_frags,
                    ):
                        tok_clean = _translate_cluster_token(tok)
                        if tok_clean and tok_clean not in sliced_name_frags:
                            term_scores[tok_clean] += w_tok
            cluster_terms[cid] = term_scores
            for term in term_scores:
                df[term] += 1

        num_clusters = max(1, len(members_by_cluster))
        clusters: list[dict[str, Any]] = []
        coords_list = coords.tolist() if hasattr(coords, "tolist") else coords

        for cid in sorted(members_by_cluster.keys()):
            indices = members_by_cluster[cid]
            pts = [coords_list[i] for i in indices]
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            cz = sum(p[2] for p in pts) / len(pts)

            dists = [math.sqrt((p[0] - cx) ** 2 + (p[1] - cy) ** 2) for p in pts]
            mean_d = sum(dists) / len(dists)
            var_d = sum((d - mean_d) ** 2 for d in dists) / len(dists)
            std_d = math.sqrt(var_d)
            cutoff = mean_d + 1.8 * std_d + 0.02
            core_2d = [(p[0], p[1]) for p, d in zip(pts, dists) if d <= cutoff] or [(p[0], p[1]) for p in pts]
            hull = _convex_hull_2d(core_2d)

            # Score terms with IDF weighting and strongly prefer natural Chinese words over ASCII fragments
            scored_terms: list[tuple[float, str]] = []
            for term, tf in cluster_terms[cid].items():
                if _is_technical_term(term):
                    continue
                idf = math.log(1.0 + num_clusters / (1.0 + df[term])) + 0.45
                cjk_bonus = 1.65 if _has_cjk(term) else 0.42
                scored_terms.append((tf * idf * cjk_bonus, term))
            scored_terms.sort(key=lambda kv: (-kv[0], kv[1]))
            # Prefer pure-Chinese terms whenever Chinese keywords exist so cluster pills stay harmonious
            cjk_ranked = [term for _sc, term in scored_terms if _has_cjk(term)]
            ascii_ranked = [term for _sc, term in scored_terms if not _has_cjk(term)]
            ordered_candidates = cjk_ranked + ascii_ranked if cjk_ranked else ascii_ranked
            chosen_terms: list[str] = []
            for term in ordered_candidates:
                if any(term in prev or prev in term for prev in chosen_terms):
                    continue
                chosen_terms.append(term)
                if len(chosen_terms) >= 3:
                    break

            scope_counts = Counter((meta_map.get(ids[i]) or {}).get("scope") or "unknown" for i in indices)
            type_counts = Counter((meta_map.get(ids[i]) or {}).get("memory_type") or "fact" for i in indices)
            dom_scope = scope_counts.most_common(1)[0][0]
            dom_type = type_counts.most_common(1)[0][0]

            zh_type = MEMORY_TYPE_ZH.get(dom_type)
            fallback_base = zh_type if zh_type else _FALLBACK_CLUSTER_TITLES[cid % len(_FALLBACK_CLUSTER_TITLES)]
            fallback_label = f"{fallback_base}星团"
            if chosen_terms:
                label = _humanize_cluster_label(
                    " · ".join(chosen_terms[:2]),
                    fallback=fallback_label,
                    known_names=known_names_ordered,
                )
            else:
                label = fallback_label

            clusters.append(
                {
                    "id": cid,
                    "label": label,
                    "keywords": chosen_terms,
                    "count": len(indices),
                    "cx": round(cx, 4),
                    "cy": round(cy, 4),
                    "cz": round(cz, 4),
                    "radius": round(max(0.06, mean_d + 0.65 * std_d), 4),
                    "dominant_scope": dom_scope,
                    "dominant_type": dom_type,
                    "hull": hull,
                }
            )

        # Compact sparse constellation filaments: top-3 strong kNN neighbors + inter-cluster semantic bridges
        knn_links: list[list[Any]] = []
        if knn_idx is not None and hasattr(knn_idx, "shape") and knn_idx.shape[1] > 0:
            link_cap = min(max(200, int(max_links)), n * 3)
            seen_pairs: set[tuple[int, int]] = set()
            k_scan = min(3, int(knn_idx.shape[1]))
            idx_k = knn_idx[:, :k_scan].tolist()
            sim_k = knn_sim[:, :k_scan].tolist()
            thresholds = (0.30, 0.42, 0.56)
            for i in range(n):
                for slot, (j, s) in enumerate(zip(idx_k[i], sim_k[i])):
                    if i == j or s < thresholds[min(slot, len(thresholds) - 1)]:
                        continue
                    pair = (i, j) if i < j else (j, i)
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    knn_links.append([pair[0], pair[1], round(float(s), 2)])
                    if len(knn_links) >= link_cap:
                        break
                if len(knn_links) >= link_cap:
                    break

            # Guarantee clean semantic bridges between neighboring clusters when links exist
            bridge_best: dict[tuple[int, int], tuple[float, int, int]] = {}
            k_bridge = min(6, int(knn_idx.shape[1]))
            idx_b = knn_idx[:, :k_bridge].tolist()
            sim_b = knn_sim[:, :k_bridge].tolist()
            for i in range(n):
                ca = cluster_ids[i]
                for j, s in zip(idx_b[i], sim_b[i]):
                    if s < 0.28 or i == j:
                        continue
                    cb = cluster_ids[j]
                    if ca == cb:
                        continue
                    cp = (ca, cb) if ca < cb else (cb, ca)
                    prev = bridge_best.get(cp)
                    if prev is None or s > prev[0]:
                        pair = (i, j) if i < j else (j, i)
                        bridge_best[cp] = (float(s), pair[0], pair[1])
            for s, u, v in sorted(bridge_best.values(), key=lambda x: -x[0])[:36]:
                if (u, v) not in seen_pairs:
                    seen_pairs.add((u, v))
                    knn_links.append([u, v, round(s, 2)])

        return clusters, knn_links

    def _build_metadata_fallback_vector_space(
        self,
        *,
        vec_rev: int,
        ids: list[str],
        meta_map: dict[str, dict[str, Any]],
        topic_map: dict[str, list[str]],
        emotion_flags: dict[str, int],
        identity_names: dict[str, str] | None = None,
        provider_id: str,
        dimension: int,
        reason: str,
        max_clusters: int = 20,
    ) -> tuple[dict[str, Any], bytes, dict[str, Any] | None]:
        """Graceful deterministic layout when embeddings are empty or NumPy is absent."""
        # Group memories by (dominant non-technical topic / tag / memory_type) into clean semantic islands
        bucket_of: list[str] = []
        for mid in ids:
            info = meta_map.get(mid) or {}
            topics = [t for t in (topic_map.get(mid) or []) if not _is_technical_term(t)]
            tags = [t for t in (info.get("tags") or []) if not _is_technical_term(t)]
            key = (topics[0] if topics else (tags[0] if tags else info.get("memory_type") or "fact"))
            bucket_of.append(key)

        bucket_counts = Counter(bucket_of)
        fallback_cap = max(4, min(48, int(max_clusters or 12)))
        top_buckets = [b for b, _ in bucket_counts.most_common(min(fallback_cap, 24))]
        bucket_to_cid = {b: idx for idx, b in enumerate(top_buckets)}
        other_cid = len(top_buckets)

        cluster_ids: list[int] = [bucket_to_cid.get(b, other_cid) for b in bucket_of]
        num_c = max(1, len(set(cluster_ids)))
        centers: dict[int, tuple[float, float, float]] = {}
        for idx, cid in enumerate(sorted(set(cluster_ids))):
            angle = (2.0 * math.pi * idx) / max(1, num_c)
            r = 0.62 if num_c > 1 else 0.0
            z = 0.25 * math.sin(angle * 2.0)
            centers[cid] = (r * math.cos(angle), r * math.sin(angle), z)

        coords: list[list[float]] = []
        for mid, cid in zip(ids, cluster_ids):
            cx, cy, cz = centers[cid]
            ux, uy, uz = _deterministic_unit_vec(mid)
            spread = 0.22 if num_c > 1 else 0.65
            coords.append(
                [
                    round(cx + ux * spread, 4),
                    round(cy + uy * spread, 4),
                    round(cz + uz * spread, 4),
                ]
            )

        clusters, _ = self._summarize_clusters_and_links(
            ids=ids,
            coords=coords,
            cluster_ids=cluster_ids,
            knn_idx=None,
            knn_sim=None,
            meta_map=meta_map,
            topic_map=topic_map,
            identity_names=identity_names,
        )
        payload = self._assemble_vector_payload(
            vec_rev=vec_rev,
            ids=ids,
            manifold_coords=coords,
            pca_coords=coords,
            cluster_ids=cluster_ids,
            clusters=clusters,
            knn_links=[],
            meta_map=meta_map,
            emotion_flags=emotion_flags,
            identity_names=identity_names,
            provider_id=provider_id,
            dimension=dimension,
            layout_source="metadata_fallback",
            fallback_reason=reason,
            incremental_basis=False,
        )
        return payload, b"", None

    def _assemble_vector_payload(
        self,
        *,
        vec_rev: int,
        ids: list[str],
        manifold_coords: list[list[float]],
        pca_coords: list[list[float]],
        cluster_ids: list[int],
        clusters: list[dict[str, Any]],
        knn_links: list[list[Any]],
        meta_map: dict[str, dict[str, Any]],
        emotion_flags: dict[str, int],
        identity_names: dict[str, str] | None = None,
        provider_id: str,
        dimension: int,
        layout_source: str,
        fallback_reason: str = "",
        incremental_basis: bool = False,
        sampled_total: int | None = None,
        truncated: bool = False,
    ) -> dict[str, Any]:
        type_dict: list[str] = []
        type_idx_map: dict[str, int] = {}
        scope_dict: list[str] = []
        scope_idx_map: dict[str, int] = {}
        bot_dict: list[str] = []
        bot_idx_map: dict[str, int] = {}
        person_dict: list[dict[str, str]] = []
        person_idx_map: dict[str, int] = {}
        session_dict: list[str] = []
        session_idx_map: dict[str, int] = {}

        def intern_str(val: str, lst: list[str], idx_map: dict[str, int]) -> int:
            key = val or ""
            pos = idx_map.get(key)
            if pos is None:
                pos = len(lst)
                lst.append(key)
                idx_map[key] = pos
            return pos

        col_x: list[float] = []
        col_y: list[float] = []
        col_z: list[float] = []
        col_px: list[float] = []
        col_py: list[float] = []
        col_pz: list[float] = []
        col_t: list[int] = []
        col_s: list[int] = []
        col_d: list[int] = []
        col_w: list[int] = []
        col_sal: list[int] = []
        col_c: list[int] = []
        col_ts: list[int] = []
        col_em: list[int] = []
        col_b: list[int] = []
        col_p: list[int] = []
        col_sess: list[int] = []
        col_st: list[int] = []
        col_lbl: list[str] = []

        month_counts: Counter[str] = Counter()
        min_ts = 0
        max_ts = 0

        for i, mid in enumerate(ids):
            info = meta_map.get(mid) or {}
            mc = manifold_coords[i]
            pc = pca_coords[i]
            col_x.append(round(float(mc[0]), 3))
            col_y.append(round(float(mc[1]), 3))
            col_z.append(round(float(mc[2]), 3))
            col_px.append(round(float(pc[0]), 3))
            col_py.append(round(float(pc[1]), 3))
            col_pz.append(round(float(pc[2]), 3))

            col_t.append(intern_str(info.get("memory_type") or "fact", type_dict, type_idx_map))
            col_s.append(intern_str(info.get("scope") or "unknown", scope_dict, scope_idx_map))
            col_d.append(DURABILITY_INDEX.get(info.get("durability") or "normal", 2))
            col_w.append(max(0, min(100, int(round(float(info.get("importance") or 0.3) * 100)))))
            col_sal.append(max(0, min(100, int(round(float(info.get("salience") or 0.3) * 100)))))
            col_c.append(int(cluster_ids[i]))

            ts = int(info.get("ts") or 0)
            col_ts.append(ts)
            if ts > 0:
                if min_ts == 0 or ts < min_ts:
                    min_ts = ts
                if ts > max_ts:
                    max_ts = ts
                gm = time.gmtime(ts)
                month_counts[f"{gm.tm_year:04d}-{gm.tm_mon:02d}"] += 1

            col_em.append(int(emotion_flags.get(mid, 0)))
            col_b.append(intern_str(info.get("owner_bot_id") or "", bot_dict, bot_idx_map))
            col_sess.append(intern_str(info.get("session_id") or "", session_dict, session_idx_map))
            col_st.append(int(info.get("archived") or 0))
            col_lbl.append(info.get("label") or mid[:16])

            pid = info.get("subject_id") or ""
            if not pid:
                col_p.append(-1)
            else:
                p_idx = person_idx_map.get(pid)
                resolved_pname = self._resolve_person_display_name(
                    pid, info.get("subject_name") or "", identity_names or {}, mask_numeric=True
                )
                if p_idx is None:
                    p_idx = len(person_dict)
                    person_dict.append({"id": pid, "name": resolved_pname or pid})
                    person_idx_map[pid] = p_idx
                elif resolved_pname and (_is_numeric_like_id(person_dict[p_idx]["name"]) or person_dict[p_idx]["name"] == pid):
                    person_dict[p_idx]["name"] = resolved_pname
                col_p.append(p_idx)

        timeline: list[dict[str, Any]] = []
        for ym in sorted(month_counts.keys()):
            year, month = int(ym[:4]), int(ym[5:7])
            start_s = int(parse_iso_timestamp(f"{year:04d}-{month:02d}-01T00:00:00+00:00") or 0)
            next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
            end_s = int(parse_iso_timestamp(f"{next_y:04d}-{next_m:02d}-01T00:00:00+00:00") or 0) - 1
            timeline.append({"ym": ym, "count": month_counts[ym], "start_ts": start_s, "end_ts": end_s})

        return {
            "revision": vec_rev,
            "count": len(ids),
            "sampled_total": int(sampled_total if sampled_total is not None else len(ids)),
            "truncated": bool(truncated),
            "provider_id": provider_id,
            "dimension": dimension,
            "layout_source": layout_source,
            "fallback_reason": fallback_reason,
            "incremental_basis": incremental_basis,
            "type_dict": type_dict,
            "scope_dict": scope_dict,
            "durability_dict": list(DURABILITY_ORDER),
            "emotion_dict": list(EMOTION_DICT),
            "bot_dict": bot_dict,
            "person_dict": person_dict,
            "session_dict": session_dict,
            "clusters": clusters,
            "knn_links": knn_links,
            "timeline": {
                "min_ts": min_ts,
                "max_ts": max_ts,
                "months": timeline,
            },
            "columns": {
                "id": ids,
                "x": col_x,
                "y": col_y,
                "z": col_z,
                "px": col_px,
                "py": col_py,
                "pz": col_pz,
                "t": col_t,
                "s": col_s,
                "d": col_d,
                "w": col_w,
                "sal": col_sal,
                "c": col_c,
                "ts": col_ts,
                "em": col_em,
                "b": col_b,
                "p": col_p,
                "sess": col_sess,
                "st": col_st,
                "lbl": col_lbl,
            },
        }

    def _empty_vector_payload(self, vec_rev: int) -> dict[str, Any]:
        return {
            "revision": vec_rev,
            "count": 0,
            "provider_id": "",
            "dimension": 0,
            "layout_source": "empty",
            "fallback_reason": "no_memories",
            "incremental_basis": False,
            "type_dict": [],
            "scope_dict": [],
            "durability_dict": list(DURABILITY_ORDER),
            "emotion_dict": list(EMOTION_DICT),
            "bot_dict": [],
            "person_dict": [],
            "session_dict": [],
            "clusters": [],
            "knn_links": [],
            "timeline": {"min_ts": 0, "max_ts": 0, "months": []},
            "columns": {
                "id": [], "x": [], "y": [], "z": [], "px": [], "py": [], "pz": [],
                "t": [], "s": [], "d": [], "w": [], "sal": [], "c": [], "ts": [],
                "em": [], "b": [], "p": [], "sess": [], "st": [], "lbl": [],
            },
        }

    # ------------------------------------------------------------------
    # 3-Tier Progressive LOD Knowledge & Relationship Graph Builder
    # ------------------------------------------------------------------

    async def get_graph(
        self,
        *,
        tier: str = "macro",
        scope: str = "",
        bot_id: str = "",
        min_degree: int = 2,
        include_cues: bool = False,
        max_nodes: int | None = None,
        max_edges: int | None = None,
        force_rebuild: bool = False,
        known_revision: int | None = None,
        known_policy: str = "",
        allow_stale: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._get_graph_sync,
            tier=tier,
            scope=scope,
            bot_id=bot_id,
            min_degree=min_degree,
            include_cues=include_cues,
            max_nodes=max_nodes,
            max_edges=max_edges,
            force_rebuild=force_rebuild,
            known_revision=known_revision,
            known_policy=known_policy,
            allow_stale=allow_stale,
        )

    def _format_graph_response(
        self,
        stored: dict[str, Any],
        *,
        cache_hit: bool,
        stale: bool,
        stale_delta: int,
        live_revision: int,
        revalidating: bool,
        policy: AtlasTierPolicy,
    ) -> dict[str, Any]:
        out = dict(stored)
        out["not_modified"] = False
        out["cache_hit"] = bool(cache_hit)
        out["is_stale"] = bool(stale)
        out["stale_delta"] = int(stale_delta)
        out["live_revision"] = int(live_revision)
        out["revalidating"] = bool(revalidating)
        out["perf_tier"] = policy.to_dict()
        return out

    def _get_graph_sync(
        self,
        *,
        tier: str = "macro",
        scope: str = "",
        bot_id: str = "",
        min_degree: int = 2,
        include_cues: bool = False,
        max_nodes: int | None = None,
        max_edges: int | None = None,
        force_rebuild: bool = False,
        known_revision: int | None = None,
        known_policy: str = "",
        allow_stale: bool = False,
    ) -> dict[str, Any]:
        tier_clean = "full" if clean_text(tier, 20).lower() == "full" else "macro"
        scope_clean = clean_text(scope, 40).lower()
        bot_clean = clean_text(bot_id, 120)
        deg_floor = max(0, min(50, int(min_degree)))
        known_policy_clean = clean_text(known_policy, 128)
        policy = self.tier_policy()
        policy_matches = (not known_policy_clean) or (known_policy_clean == policy.policy_fingerprint)

        if tier_clean == "macro":
            node_cap = max(20, min(2000, int(max_nodes or policy.graph_macro_nodes)))
            edge_cap = max(40, min(6000, int(max_edges or policy.graph_macro_edges)))
        else:
            node_cap = max(50, min(20000, int(max_nodes or policy.graph_full_nodes)))
            edge_cap = max(100, min(60000, int(max_edges or policy.graph_full_edges)))

        cache_key = (
            f"graph:t={tier_clean}:s={scope_clean or '*'}:b={bot_clean or '*'}:"
            f"d={deg_floor}:c={int(bool(include_cues))}:n={node_cap}:e={edge_cap}:lv=2"
        )

        conn, close_after = self._open_ro_conn()
        try:
            _vec_rev, kg_rev = self._read_revisions_sync(conn)
            if not force_rebuild:
                cached_rev: int | None = None
                cached_payload: dict[str, Any] | None = None
                cached_updated_at = 0.0

                with self._mem_lock:
                    mem_entry = self._graph_mem.get(cache_key)
                    if mem_entry is not None:
                        cached_rev, cached_payload, cached_updated_at = mem_entry

                # Zero-decompress not-modified check straight from sidecar metadata
                if cached_payload is None and known_revision is not None and policy_matches:
                    meta = self._sidecar.peek_graph_meta(cache_key)
                    if meta is not None:
                        disk_rev, disk_updated_at = meta
                        delta = abs(kg_rev - disk_rev)
                        if int(known_revision) == int(disk_rev) and (delta == 0 or allow_stale):
                            revalidating = self._is_revalidating(cache_key)
                            if delta > 0 and (
                                delta >= policy.swr_graph_delta
                                or (time.time() - disk_updated_at) >= policy.swr_max_age_seconds
                            ):
                                revalidating = self._schedule_bg_graph_rebuild(
                                    cache_key=cache_key,
                                    tier=tier_clean,
                                    scope=scope_clean,
                                    bot_id=bot_clean,
                                    min_degree=deg_floor,
                                    include_cues=include_cues,
                                    node_cap=node_cap,
                                    edge_cap=edge_cap,
                                )
                            return {
                                "not_modified": True,
                                "revision": int(disk_rev),
                                "live_revision": int(kg_rev),
                                "tier": tier_clean,
                                "cache_hit": True,
                                "is_stale": delta > 0,
                                "stale_delta": delta,
                                "revalidating": revalidating,
                                "perf_tier": policy.to_dict(),
                            }

                if cached_payload is None:
                    disk_entry = self._sidecar.get_latest_graph_entry(cache_key)
                    if disk_entry is not None:
                        d_rev, d_payload, d_updated_at = disk_entry
                        with self._mem_lock:
                            self._graph_mem[cache_key] = (d_rev, d_payload, d_updated_at)
                        cached_rev, cached_payload, cached_updated_at = d_rev, d_payload, d_updated_at

                if cached_payload is not None and cached_rev is not None:
                    delta = abs(kg_rev - cached_rev)
                    if delta == 0 or allow_stale:
                        revalidating = self._is_revalidating(cache_key)
                        if delta > 0 and (
                            delta >= policy.swr_graph_delta
                            or (time.time() - cached_updated_at) >= policy.swr_max_age_seconds
                        ):
                            revalidating = self._schedule_bg_graph_rebuild(
                                cache_key=cache_key,
                                tier=tier_clean,
                                scope=scope_clean,
                                bot_id=bot_clean,
                                min_degree=deg_floor,
                                include_cues=include_cues,
                                node_cap=node_cap,
                                edge_cap=edge_cap,
                            )
                        if known_revision is not None and policy_matches and int(known_revision) == int(cached_rev):
                            return {
                                "not_modified": True,
                                "revision": int(cached_rev),
                                "live_revision": int(kg_rev),
                                "tier": tier_clean,
                                "cache_hit": True,
                                "is_stale": delta > 0,
                                "stale_delta": delta,
                                "revalidating": revalidating,
                                "perf_tier": policy.to_dict(),
                            }
                        return self._format_graph_response(
                            cached_payload,
                            cache_hit=True,
                            stale=delta > 0,
                            stale_delta=delta,
                            live_revision=kg_rev,
                            revalidating=revalidating,
                            policy=policy,
                        )

            if tier_clean == "macro":
                payload = self._build_graph_macro_sync(
                    conn,
                    kg_rev=kg_rev,
                    scope=scope_clean,
                    bot_id=bot_clean,
                    include_cues=include_cues,
                    max_nodes=node_cap,
                    max_edges=edge_cap,
                )
            else:
                payload = self._build_graph_full_sync(
                    conn,
                    kg_rev=kg_rev,
                    scope=scope_clean,
                    bot_id=bot_clean,
                    min_degree=deg_floor,
                    include_cues=include_cues,
                    max_nodes=node_cap,
                    max_edges=edge_cap,
                )
        finally:
            if close_after:
                conn.close()

        self._sidecar.put_graph(cache_key, kg_rev, payload)
        with self._mem_lock:
            self._graph_mem[cache_key] = (kg_rev, payload, time.time())
        return self._format_graph_response(
            payload,
            cache_hit=False,
            stale=False,
            stale_delta=0,
            live_revision=kg_rev,
            revalidating=False,
            policy=policy,
        )

    @staticmethod
    def _resolve_person_display_name(
        raw_key: str,
        raw_label: str,
        identity_names: dict[str, str],
        *,
        mask_numeric: bool = True,
    ) -> str:
        """Resolve a human-readable person name, avoiding raw numeric platform IDs."""
        key_c = clean_text(raw_key, 120)
        lbl_c = clean_text(raw_label, 80)
        candidates_to_check = [key_c]
        if ":" in key_c:
            candidates_to_check.append(key_c.rsplit(":", 1)[-1])
        if lbl_c:
            candidates_to_check.append(lbl_c)
            if ":" in lbl_c:
                candidates_to_check.append(lbl_c.rsplit(":", 1)[-1])
        for cand in candidates_to_check:
            if not cand:
                continue
            hit = identity_names.get(cand)
            if hit and not _is_numeric_like_id(hit):
                return hit
        if lbl_c and not _is_numeric_like_id(lbl_c):
            return lbl_c
        if key_c and not _is_numeric_like_id(key_c):
            return key_c
        raw_fallback = lbl_c or key_c
        if mask_numeric and raw_fallback and _is_numeric_like_id(raw_fallback):
            digits = "".join(ch for ch in raw_fallback if ch.isdigit())
            if len(digits) >= 5:
                return f"伙伴 · {digits[-4:]}"
        return raw_fallback

    @staticmethod
    def _canonical_bot_label(raw_label: str, raw_key: str, identity_names: dict[str, str]) -> str:
        lbl = clean_text(raw_label, 80)
        key = clean_text(raw_key, 120)
        resolved = identity_names.get(key) or (identity_names.get(key.rsplit(":", 1)[-1]) if ":" in key else "")
        if resolved and resolved.lower() not in {"bot", "assistant", "ai"} and not _is_numeric_like_id(resolved):
            return resolved
        if lbl and lbl.lower() not in {"bot", "assistant", "ai", "bot_self", "self"} and not _is_numeric_like_id(lbl):
            return lbl
        return "小助手"

    @staticmethod
    def _dedupe_bot_nodes(
        bot_nodes: list[dict[str, Any]],
        identity_names: dict[str, str],
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Merge duplicate per-session bot nodes into clean canonical bot hubs."""
        if not bot_nodes:
            return [], {}
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for node in bot_nodes:
            nice_lbl = AtlasService._canonical_bot_label(
                node.get("full_label") or node.get("label") or "",
                node.get("node_key") or "",
                identity_names,
            )
            node["full_label"] = nice_lbl
            node["label"] = _compact_label(nice_lbl, 36)
            # Group duplicates sharing the same resolved bot display name (e.g. repeated generic "Bot")
            gkey = nice_lbl.lower()
            groups[gkey].append(node)

        merged: list[dict[str, Any]] = []
        alias_map: dict[str, str] = {}
        for _gkey, items in groups.items():
            items.sort(key=lambda x: (-x.get("degree", 0), x["id"]))
            primary = dict(items[0])
            primary["degree"] = sum(int(item.get("degree", 0)) for item in items)
            merged.append(primary)
            for item in items:
                alias_map[item["id"]] = primary["id"]
        merged.sort(key=lambda x: (-x["degree"], x["id"]))
        return merged, alias_map

    def _load_person_enrichment(
        self, conn: sqlite3.Connection, bot_id: str = ""
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """Read person_weights and resolved display names across tables strictly read-only."""
        weights: dict[str, dict[str, Any]] = {}
        if self._table_exists(conn, "person_weights"):
            sql = "SELECT user_id, weight, band, bot_id FROM person_weights"
            params: list[Any] = []
            if bot_id:
                sql += " WHERE bot_id = ? OR bot_id = ''"
                params.append(bot_id)
            for row in conn.execute(sql, params):
                uid = clean_text(row[0], 120)
                if not uid:
                    continue
                w = int(row[1] or 0)
                band = clean_text(row[2], 32) or "stranger"
                prev = weights.get(uid)
                if prev is None or w > prev["weight"]:
                    weights[uid] = {
                        "weight": w,
                        "band": band,
                        "band_label": BAND_LABELS.get(band, band),
                    }

        names: dict[str, str] = {}

        def _register_name(raw_id: str, raw_name: str) -> None:
            eid = clean_text(raw_id, 120)
            dname = clean_text(raw_name, 80)
            if not eid or not dname or _is_numeric_like_id(dname):
                return
            if eid not in names or _is_numeric_like_id(names[eid]):
                names[eid] = dname
            if ":" in eid:
                tail = eid.rsplit(":", 1)[-1]
                if tail and (tail not in names or _is_numeric_like_id(names[tail])):
                    names[tail] = dname

        # 1. Authoritative identities table
        if self._table_exists(conn, "identities"):
            try:
                for row in conn.execute(
                    "SELECT entity_id, display_name FROM identities WHERE display_name != ''"
                ):
                    _register_name(str(row[0] or ""), str(row[1] or ""))
            except sqlite3.OperationalError:
                pass

        # 2. Optional portrait_people table (schema-safe via PRAGMA table_info)
        if self._table_exists(conn, "portrait_people"):
            try:
                cols_info = {str(r[1]) for r in conn.execute("PRAGMA table_info(portrait_people)")}
                id_col = next((c for c in ("user_id", "person_id", "entity_id") if c in cols_info), "")
                name_col = next((c for c in ("display_name", "name", "nickname") if c in cols_info), "")
                if id_col and name_col:
                    for row in conn.execute(
                        f"SELECT {id_col}, {name_col} FROM portrait_people WHERE {name_col} != ''"
                    ):
                        _register_name(str(row[0] or ""), str(row[1] or ""))
            except sqlite3.OperationalError:
                pass

        # 3. Most-frequent subject_name in memories table
        if self._table_exists(conn, "memories"):
            try:
                for row in conn.execute(
                    """
                    SELECT subject_id, subject_name, COUNT(*) AS cnt
                    FROM memories
                    WHERE subject_id != '' AND subject_name != ''
                      AND validity_status NOT IN ('deleted', 'quarantined')
                    GROUP BY subject_id, subject_name
                    ORDER BY cnt DESC
                    """
                ):
                    _register_name(str(row[0] or ""), str(row[1] or ""))
            except sqlite3.OperationalError:
                pass

        # 4. Subject / object names in relationship_edges
        if self._table_exists(conn, "relationship_edges"):
            try:
                for row in conn.execute(
                    """
                    SELECT subject_id, subject_name, object_id, object_name
                    FROM relationship_edges
                    ORDER BY confidence DESC
                    """
                ):
                    _register_name(str(row[0] or ""), str(row[1] or ""))
                    _register_name(str(row[2] or ""), str(row[3] or ""))
            except sqlite3.OperationalError:
                pass

        return weights, names

    def _build_graph_macro_sync(
        self,
        conn: sqlite3.Connection,
        *,
        kg_rev: int,
        scope: str,
        bot_id: str,
        include_cues: bool,
        max_nodes: int,
        max_edges: int,
    ) -> dict[str, Any]:
        """Tier 1 Macro Backbone: bots + top persons + top topics + groups (<=350 core hubs)."""
        person_weights, identity_names = self._load_person_enrichment(conn, bot_id=bot_id)
        has_kn = self._table_exists(conn, "knowledge_nodes")
        has_ke = self._table_exists(conn, "knowledge_edges")
        has_re = self._table_exists(conn, "relationship_edges")

        deg_map: Counter[str] = Counter()
        total_raw_nodes = 0
        total_raw_edges = 0
        filtered_cue_nodes = 0
        filtered_route_edges = 0

        if has_ke:
            edge_where = []
            edge_params: list[Any] = []
            if scope:
                edge_where.append("LOWER(scope) = ?")
                edge_params.append(scope)
            if not include_cues:
                edge_where.append("relation_type NOT LIKE 'routes_to_%'")
                filtered_route_edges = int(
                    (
                        conn.execute(
                            "SELECT COUNT(*) FROM knowledge_edges WHERE relation_type LIKE 'routes_to_%'"
                        ).fetchone()
                        or [0]
                    )[0]
                    or 0
                )
            w_sql = f"WHERE {' AND '.join(edge_where)}" if edge_where else ""
            for row in conn.execute(
                f"SELECT source_node_id, target_node_id FROM knowledge_edges {w_sql}",
                edge_params,
            ):
                total_raw_edges += 1
                deg_map[str(row[0])] += 1
                deg_map[str(row[1])] += 1

        candidates_by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
        node_lookup: dict[str, dict[str, Any]] = {}

        if has_kn:
            node_where = []
            node_params: list[Any] = []
            if scope:
                node_where.append("LOWER(scope) = ?")
                node_params.append(scope)
            if not include_cues:
                node_where.append("node_type != 'cue'")
                filtered_cue_nodes = int(
                    (
                        conn.execute("SELECT COUNT(*) FROM knowledge_nodes WHERE node_type = 'cue'").fetchone()
                        or [0]
                    )[0]
                    or 0
                )
            w_sql = f"WHERE {' AND '.join(node_where)}" if node_where else ""
            for row in conn.execute(
                f"SELECT id, node_type, node_key, label, scope, session_id, group_id, confidence FROM knowledge_nodes {w_sql}",
                node_params,
            ):
                total_raw_nodes += 1
                nid = str(row["id"])
                ntype = clean_text(row["node_type"], 40) or "topic"
                nkey = clean_text(row["node_key"], 160)
                lbl = clean_text(row["label"], 80) or nkey or nid
                pw = person_weights.get(nkey) or person_weights.get(nkey.rsplit(":", 1)[-1]) or person_weights.get(lbl)
                if ntype == "person":
                    lbl = self._resolve_person_display_name(nkey, lbl, identity_names, mask_numeric=True)
                elif ntype == "bot":
                    lbl = self._canonical_bot_label(lbl, nkey, identity_names)
                elif ntype == "group" and nkey in identity_names and _is_numeric_like_id(lbl):
                    lbl = identity_names[nkey]
                deg = deg_map.get(nid, 0)
                weight_val = pw["weight"] if pw else 0
                band = pw["band"] if pw else ("important" if ntype == "bot" else "")
                node_obj = {
                    "id": nid,
                    "node_type": ntype,
                    "node_key": nkey,
                    "label": _compact_label(lbl, 36),
                    "full_label": lbl,
                    "scope": clean_text(row["scope"], 40).lower() or "unknown",
                    "session_id": clean_text(row["session_id"], 160),
                    "group_id": clean_text(row["group_id"], 120),
                    "degree": deg,
                    "confidence": round(float(row["confidence"] or 0.5), 3),
                    "person_weight": weight_val,
                    "band": band,
                    "band_label": BAND_LABELS.get(band, ""),
                }
                node_lookup[nid] = node_obj
                candidates_by_type[ntype].append(node_obj)

        # Select Tier 1 Macro Backbone budget across entity tiers
        selected_ids: set[str] = set()
        selected_nodes: list[dict[str, Any]] = []

        def add_nodes(items: list[dict[str, Any]], cap: int) -> None:
            for item in items:
                if len(selected_nodes) >= max_nodes or cap <= 0:
                    break
                if item["id"] in selected_ids:
                    continue
                selected_ids.add(item["id"])
                selected_nodes.append(item)
                cap -= 1

        # 1. Deduplicated canonical bots (prevents repeated generic "Bot" clusters)
        bots, bot_alias_map = self._dedupe_bot_nodes(candidates_by_type.get("bot", []), identity_names)
        add_nodes(bots, min(20, max_nodes))

        # 2. Top persons ranked by person_weight + degree
        persons = sorted(
            candidates_by_type.get("person", []),
            key=lambda x: (-x["person_weight"], -x["degree"], x["id"]),
        )
        add_nodes(persons, min(140, max(20, max_nodes // 2)))

        # 3. Top topics ranked by degree
        topics = sorted(candidates_by_type.get("topic", []), key=lambda x: (-x["degree"], x["id"]))
        add_nodes(topics, max(20, max_nodes - len(selected_nodes)))

        # 4. Include window/group hubs; only pull raw memory/fact nodes if no macro entities exist
        extra_types = [
            ntype
            for ntype in candidates_by_type
            if ntype not in {"bot", "person", "topic", "memory", "fact"}
            and (include_cues or ntype != "cue")
        ]
        if not selected_nodes:
            extra_types.extend([t for t in ("memory", "fact") if t in candidates_by_type])
        if extra_types and len(selected_nodes) < max_nodes:
            rest: list[dict[str, Any]] = []
            for ntype in extra_types:
                rest.extend(candidates_by_type.get(ntype, ()))
            rest.sort(key=lambda x: (-x["degree"], -x["confidence"], x["id"]))
            add_nodes(rest, max_nodes - len(selected_nodes))

        # Collect direct edges among selected nodes + collapse 2-hop person -> memory -> topic bridges
        agg_edges: dict[tuple[str, str, str], dict[str, Any]] = {}

        def add_agg_edge(
            src: str,
            dst: str,
            rel: str,
            conf: float,
            evidence: str = "",
            source_memory_id: str = "",
        ) -> None:
            src = bot_alias_map.get(src, src)
            dst = bot_alias_map.get(dst, dst)
            if src == dst or src not in selected_ids or dst not in selected_ids:
                return
            key = (src, dst, rel)
            cur = agg_edges.get(key)
            if cur is None:
                agg_edges[key] = {
                    "id": f"e:{hashlib.blake2b(f'{src}|{dst}|{rel}'.encode('utf-8'), digest_size=6).hexdigest()}",
                    "source": src,
                    "target": dst,
                    "relation_type": rel,
                    "relation_label": _relation_label(rel),
                    "weight": 1,
                    "confidence": round(float(conf or 0.5), 3),
                    "evidence": clean_text(evidence, 140),
                    "source_memory_id": clean_text(source_memory_id, 120),
                }
            else:
                cur["weight"] += 1
                cur["confidence"] = round(max(cur["confidence"], float(conf or 0.5)), 3)
                if not cur["evidence"] and evidence:
                    cur["evidence"] = clean_text(evidence, 140)

        if has_ke and selected_ids:
            edge_where = []
            edge_params = []
            if scope:
                edge_where.append("LOWER(scope) = ?")
                edge_params.append(scope)
            if not include_cues:
                edge_where.append("relation_type NOT LIKE 'routes_to_%'")
            w_sql = f"WHERE {' AND '.join(edge_where)}" if edge_where else ""
            # Also track memory bridges for collapsing person <-> memory <-> topic
            mem_to_selected: dict[str, list[tuple[str, str, float, str]]] = defaultdict(list)
            for row in conn.execute(
                f"SELECT source_node_id, target_node_id, relation_type, confidence, evidence, source_memory_id "
                f"FROM knowledge_edges {w_sql}",
                edge_params,
            ):
                s_id = bot_alias_map.get(str(row[0]), str(row[0]))
                t_id = bot_alias_map.get(str(row[1]), str(row[1]))
                rel = clean_text(row[2], 80) or "related_to"
                conf = float(row[3] or 0.5)
                ev = str(row[4] or "")
                smid = str(row[5] or "")
                if s_id in selected_ids and t_id in selected_ids:
                    add_agg_edge(s_id, t_id, rel, conf, ev, smid)
                elif s_id in selected_ids and t_id in node_lookup and node_lookup[t_id]["node_type"] == "memory":
                    mem_to_selected[t_id].append((s_id, rel, conf, smid))
                elif t_id in selected_ids and s_id in node_lookup and node_lookup[s_id]["node_type"] == "memory":
                    mem_to_selected[s_id].append((t_id, rel, conf, smid))

            for _mem_nid, endpoints in mem_to_selected.items():
                if len(endpoints) < 2 or len(endpoints) > 12:
                    continue
                for i in range(len(endpoints)):
                    for j in range(i + 1, len(endpoints)):
                        u_id, _r1, c1, smid = endpoints[i]
                        v_id, _r2, c2, _ = endpoints[j]
                        if u_id == v_id:
                            continue
                        a, b = (u_id, v_id) if u_id < v_id else (v_id, u_id)
                        add_agg_edge(a, b, "co_memory", min(c1, c2), "", smid)

        # Incorporate relationship_edges (e.g., member_of_group, person <-> group / person)
        if has_re:
            rel_where = []
            rel_params: list[Any] = []
            if scope:
                rel_where.append("LOWER(scope) = ?")
                rel_params.append(scope)
            w_sql = f"WHERE {' AND '.join(rel_where)}" if rel_where else ""

            key_to_node_id: dict[tuple[str, str], str] = {}
            for node in selected_nodes:
                if node["node_key"]:
                    key_to_node_id[(node["node_type"], node["node_key"])] = node["id"]

            def ensure_rel_node(kind: str, eid: str, name: str, r_scope: str) -> str | None:
                norm_kind = "person" if kind in {"user", "person"} else (kind or "group")
                existing = key_to_node_id.get((norm_kind, eid))
                if existing:
                    return existing
                if len(selected_nodes) >= max_nodes:
                    return None
                syn_id = f"rel:{norm_kind}:{eid}"
                if syn_id in selected_ids:
                    return syn_id
                pw = person_weights.get(eid) if norm_kind == "person" else None
                if norm_kind == "person":
                    lbl = self._resolve_person_display_name(eid, name, identity_names, mask_numeric=True)
                else:
                    lbl = clean_text(name, 60) or eid
                node_obj = {
                    "id": syn_id,
                    "node_type": norm_kind,
                    "node_key": eid,
                    "label": _compact_label(lbl, 36),
                    "full_label": lbl,
                    "scope": r_scope or "group",
                    "session_id": "",
                    "group_id": eid if norm_kind == "group" else "",
                    "degree": 1,
                    "confidence": 0.75,
                    "person_weight": pw["weight"] if pw else 0,
                    "band": pw["band"] if pw else "",
                    "band_label": BAND_LABELS.get(pw["band"], "") if pw else "",
                }
                selected_ids.add(syn_id)
                selected_nodes.append(node_obj)
                key_to_node_id[(norm_kind, eid)] = syn_id
                return syn_id

            for row in conn.execute(
                f"SELECT subject_kind, subject_id, subject_name, object_kind, object_id, object_name, "
                f"relation_type, scope, evidence, confidence, source_memory_id "
                f"FROM relationship_edges {w_sql} ORDER BY confidence DESC LIMIT 600",
                rel_params,
            ):
                s_nid = ensure_rel_node(str(row[0]), str(row[1]), str(row[2]), clean_text(row[7], 30).lower())
                t_nid = ensure_rel_node(str(row[3]), str(row[4]), str(row[5]), clean_text(row[7], 30).lower())
                if s_nid and t_nid:
                    add_agg_edge(
                        s_nid,
                        t_nid,
                        clean_text(row[6], 60) or "related_to",
                        float(row[9] or 0.6),
                        str(row[8] or ""),
                        str(row[10] or ""),
                    )

        edges_sorted = sorted(
            agg_edges.values(),
            key=lambda e: (-e["weight"], -e["confidence"], e["id"]),
        )
        truncated_edges = max(0, len(edges_sorted) - max_edges)
        final_edges = edges_sorted[:max_edges]

        self._layout_graph_nodes(selected_nodes, final_edges)
        communities = self._detect_graph_communities(selected_nodes, final_edges)

        return {
            "revision": kg_rev,
            "tier": "macro",
            "include_cues": bool(include_cues),
            "truncated": (total_raw_nodes > len(selected_nodes)) or (truncated_edges > 0),
            "truncated_node_count": max(0, total_raw_nodes - len(selected_nodes)),
            "truncated_edge_count": truncated_edges,
            "filtered_cue_nodes": filtered_cue_nodes,
            "filtered_route_edges": filtered_route_edges,
            "nodes": selected_nodes,
            "edges": final_edges,
            "communities": communities,
            "stats": {
                "node_count": len(selected_nodes),
                "edge_count": len(final_edges),
                "total_raw_nodes": total_raw_nodes,
                "total_raw_edges": total_raw_edges,
            },
        }

    def _build_graph_full_sync(
        self,
        conn: sqlite3.Connection,
        *,
        kg_rev: int,
        scope: str,
        bot_id: str,
        min_degree: int,
        include_cues: bool,
        max_nodes: int,
        max_edges: int,
    ) -> dict[str, Any]:
        """Tier 3 Full Graph: capped cleanly, pruning low-degree leaves and cue/routes_to noise."""
        person_weights, identity_names = self._load_person_enrichment(conn, bot_id=bot_id)
        if not self._table_exists(conn, "knowledge_nodes"):
            return {
                "revision": kg_rev,
                "tier": "full",
                "include_cues": bool(include_cues),
                "truncated": False,
                "truncated_node_count": 0,
                "truncated_edge_count": 0,
                "filtered_cue_nodes": 0,
                "filtered_route_edges": 0,
                "nodes": [],
                "edges": [],
                "communities": [],
                "stats": {"node_count": 0, "edge_count": 0, "total_raw_nodes": 0, "total_raw_edges": 0},
            }

        edge_where = []
        edge_params: list[Any] = []
        if scope:
            edge_where.append("LOWER(scope) = ?")
            edge_params.append(scope)
        filtered_route_edges = 0
        if not include_cues:
            edge_where.append("relation_type NOT LIKE 'routes_to_%'")
            filtered_route_edges = int(
                (
                    conn.execute(
                        "SELECT COUNT(*) FROM knowledge_edges WHERE relation_type LIKE 'routes_to_%'"
                    ).fetchone()
                    or [0]
                )[0]
                or 0
            )
        w_edge = f"WHERE {' AND '.join(edge_where)}" if edge_where else ""

        deg_map: Counter[str] = Counter()
        total_raw_edges = 0
        if self._table_exists(conn, "knowledge_edges"):
            for row in conn.execute(
                f"SELECT source_node_id, target_node_id FROM knowledge_edges {w_edge}",
                edge_params,
            ):
                total_raw_edges += 1
                deg_map[str(row[0])] += 1
                deg_map[str(row[1])] += 1

        node_where = []
        node_params: list[Any] = []
        if scope:
            node_where.append("LOWER(scope) = ?")
            node_params.append(scope)
        filtered_cue_nodes = 0
        if not include_cues:
            node_where.append("node_type != 'cue'")
            filtered_cue_nodes = int(
                (
                    conn.execute("SELECT COUNT(*) FROM knowledge_nodes WHERE node_type = 'cue'").fetchone()
                    or [0]
                )[0]
                or 0
            )
        w_node = f"WHERE {' AND '.join(node_where)}" if node_where else ""

        candidates: list[dict[str, Any]] = []
        bot_candidates: list[dict[str, Any]] = []
        total_raw_nodes = 0
        for row in conn.execute(
            f"SELECT id, node_type, node_key, label, scope, session_id, group_id, confidence FROM knowledge_nodes {w_node}",
            node_params,
        ):
            total_raw_nodes += 1
            nid = str(row["id"])
            deg = deg_map.get(nid, 0)
            ntype = clean_text(row["node_type"], 40) or "topic"
            if deg < min_degree and ntype not in {"bot", "person"}:
                continue
            nkey = clean_text(row["node_key"], 160)
            lbl = clean_text(row["label"], 80) or nkey or nid
            pw = person_weights.get(nkey) or person_weights.get(nkey.rsplit(":", 1)[-1]) or person_weights.get(lbl)
            if ntype == "person":
                lbl = self._resolve_person_display_name(nkey, lbl, identity_names, mask_numeric=True)
            elif ntype == "bot":
                lbl = self._canonical_bot_label(lbl, nkey, identity_names)
            band = pw["band"] if pw else ("important" if ntype == "bot" else "")
            item_obj = {
                "id": nid,
                "node_type": ntype,
                "node_key": nkey,
                "label": _compact_label(lbl, 36),
                "full_label": lbl,
                "scope": clean_text(row["scope"], 40).lower() or "unknown",
                "session_id": clean_text(row["session_id"], 160),
                "group_id": clean_text(row["group_id"], 120),
                "degree": deg,
                "confidence": round(float(row["confidence"] or 0.5), 3),
                "person_weight": pw["weight"] if pw else 0,
                "band": band,
                "band_label": BAND_LABELS.get(band, ""),
            }
            if ntype == "bot":
                bot_candidates.append(item_obj)
            else:
                candidates.append(item_obj)

        deduped_bots, bot_alias_map = self._dedupe_bot_nodes(bot_candidates, identity_names)
        candidates.extend(deduped_bots)
        candidates.sort(key=lambda x: (-x["person_weight"], -x["degree"], x["id"]))
        selected_nodes = candidates[:max_nodes]
        selected_ids = {n["id"] for n in selected_nodes}

        edges: list[dict[str, Any]] = []
        seen_edge_keys: set[tuple[str, str, str]] = set()
        skipped_edges = 0
        if self._table_exists(conn, "knowledge_edges") and selected_ids:
            for row in conn.execute(
                f"SELECT id, source_node_id, target_node_id, relation_type, confidence, evidence, source_memory_id "
                f"FROM knowledge_edges {w_edge} ORDER BY confidence DESC",
                edge_params,
            ):
                s_id = bot_alias_map.get(str(row[1]), str(row[1]))
                t_id = bot_alias_map.get(str(row[2]), str(row[2]))
                if s_id not in selected_ids or t_id not in selected_ids or s_id == t_id:
                    continue
                rel = clean_text(row[3], 80) or "related_to"
                ekey = (s_id, t_id, rel)
                if ekey in seen_edge_keys:
                    continue
                if len(edges) >= max_edges:
                    skipped_edges += 1
                    continue
                seen_edge_keys.add(ekey)
                edges.append(
                    {
                        "id": str(row[0]),
                        "source": s_id,
                        "target": t_id,
                        "relation_type": rel,
                        "relation_label": _relation_label(rel),
                        "weight": 1,
                        "confidence": round(float(row[4] or 0.5), 3),
                        "evidence": clean_text(row[5], 140),
                        "source_memory_id": clean_text(row[6], 120),
                    }
                )

        self._layout_graph_nodes(selected_nodes, edges)
        communities = self._detect_graph_communities(selected_nodes, edges)

        return {
            "revision": kg_rev,
            "tier": "full",
            "min_degree": min_degree,
            "include_cues": bool(include_cues),
            "truncated": (len(candidates) > len(selected_nodes)) or (skipped_edges > 0),
            "truncated_node_count": max(0, len(candidates) - len(selected_nodes)),
            "truncated_edge_count": skipped_edges,
            "filtered_cue_nodes": filtered_cue_nodes,
            "filtered_route_edges": filtered_route_edges,
            "nodes": selected_nodes,
            "edges": edges,
            "communities": communities,
            "stats": {
                "node_count": len(selected_nodes),
                "edge_count": len(edges),
                "total_raw_nodes": total_raw_nodes,
                "total_raw_edges": total_raw_edges,
            },
        }

    async def get_ego(
        self,
        *,
        node_id: str = "",
        person_id: str = "",
        memory_id: str = "",
        hops: int = 1,
        include_cues: bool = False,
        max_nodes: int = 320,
        max_edges: int = 600,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._get_ego_sync,
            node_id=node_id,
            person_id=person_id,
            memory_id=memory_id,
            hops=hops,
            include_cues=include_cues,
            max_nodes=max_nodes,
            max_edges=max_edges,
        )

    def _get_ego_sync(
        self,
        *,
        node_id: str = "",
        person_id: str = "",
        memory_id: str = "",
        hops: int = 1,
        include_cues: bool = False,
        max_nodes: int = 320,
        max_edges: int = 600,
    ) -> dict[str, Any]:
        """Tier 2 1-2 hop Ego Subgraph with super-hub truncation protection."""
        hops_clamped = 2 if int(hops) >= 2 else 1
        node_cap = max(2, min(600, int(max_nodes or 320)))
        edge_cap = max(1, min(1200, int(max_edges or 600)))

        node_id_c = clean_text(node_id, 160)
        person_id_c = clean_text(person_id, 160)
        memory_id_c = clean_text(memory_id, 160)

        conn, close_after = self._open_ro_conn()
        try:
            _vec_rev, kg_rev = self._read_revisions_sync(conn)
            person_weights, identity_names = self._load_person_enrichment(conn)
            seed_ids: list[str] = []
            has_kn = self._table_exists(conn, "knowledge_nodes")
            has_ke = self._table_exists(conn, "knowledge_edges")
            has_re = self._table_exists(conn, "relationship_edges")

            if node_id_c and has_kn:
                row = conn.execute(
                    "SELECT id FROM knowledge_nodes WHERE id = ? LIMIT 1", (node_id_c,)
                ).fetchone()
                if row:
                    seed_ids.append(str(row[0]))
            if not seed_ids and person_id_c and has_kn:
                for row in conn.execute(
                    """
                    SELECT id FROM knowledge_nodes
                    WHERE node_type = 'person' AND (node_key = ? OR label = ? OR id = ?)
                    LIMIT 6
                    """,
                    (person_id_c, person_id_c, person_id_c),
                ):
                    seed_ids.append(str(row[0]))
            if not seed_ids and memory_id_c and has_kn:
                for row in conn.execute(
                    """
                    SELECT id FROM knowledge_nodes
                    WHERE (node_type = 'memory' AND (node_key = ? OR id = ?))
                    LIMIT 4
                    """,
                    (memory_id_c, memory_id_c),
                ):
                    seed_ids.append(str(row[0]))
                if not seed_ids and has_ke:
                    for row in conn.execute(
                        """
                        SELECT source_node_id, target_node_id FROM knowledge_edges
                        WHERE source_memory_id = ? LIMIT 12
                        """,
                        (memory_id_c,),
                    ):
                        for nid in (str(row[0]), str(row[1])):
                            if nid and nid not in seed_ids:
                                seed_ids.append(nid)

            hop_dist: dict[str, int] = {sid: 0 for sid in seed_ids}
            frontier = deque(seed_ids)
            collected_edges: dict[str, dict[str, Any]] = {}
            truncated_edge_count = 0

            if has_ke and seed_ids:
                cue_clause = "" if include_cues else "AND relation_type NOT LIKE 'routes_to_%'"
                for depth in range(hops_clamped):
                    if not frontier:
                        break
                    level_nodes = list(frontier)
                    frontier.clear()
                    # Bounded per-node degree expansion prevents 2,801-degree super-hub blowup
                    per_node_limit = max(24, edge_cap // max(1, len(level_nodes)))
                    for current in level_nodes:
                        rows = conn.execute(
                            f"""
                            SELECT id, source_node_id, target_node_id, relation_type,
                                   confidence, evidence, source_memory_id, updated_at
                            FROM knowledge_edges
                            WHERE (source_node_id = ? OR target_node_id = ?) {cue_clause}
                            ORDER BY confidence DESC, updated_at DESC
                            LIMIT ?
                            """,
                            (current, current, per_node_limit + 50),
                        ).fetchall()
                        if len(rows) > per_node_limit:
                            truncated_edge_count += len(rows) - per_node_limit
                            rows = rows[:per_node_limit]
                        for row in rows:
                            eid = str(row["id"])
                            s_id = str(row["source_node_id"])
                            t_id = str(row["target_node_id"])
                            other = t_id if s_id == current else s_id
                            if len(hop_dist) >= node_cap and other not in hop_dist:
                                truncated_edge_count += 1
                                continue
                            if len(collected_edges) >= edge_cap and eid not in collected_edges:
                                truncated_edge_count += 1
                                continue
                            rel = clean_text(row["relation_type"], 80) or "related_to"
                            collected_edges[eid] = {
                                "id": eid,
                                "source": s_id,
                                "target": t_id,
                                "relation_type": rel,
                                "relation_label": _relation_label(rel),
                                "weight": 1,
                                "confidence": round(float(row["confidence"] or 0.5), 3),
                                "evidence": clean_text(row["evidence"], 160),
                                "source_memory_id": clean_text(row["source_memory_id"], 120),
                            }
                            if other not in hop_dist:
                                hop_dist[other] = depth + 1
                                frontier.append(other)

            # Hydrate node metadata (filtering out cues unless requested)
            nodes_by_id: dict[str, dict[str, Any]] = {}
            if has_kn and hop_dist:
                id_list = list(hop_dist.keys())
                chunk = 400
                for start in range(0, len(id_list), chunk):
                    batch = id_list[start : start + chunk]
                    marks = ",".join("?" for _ in batch)
                    for row in conn.execute(
                        f"""
                        SELECT id, node_type, node_key, label, scope, session_id, group_id, confidence
                        FROM knowledge_nodes
                        WHERE id IN ({marks})
                        """,
                        batch,
                    ):
                        ntype = clean_text(row["node_type"], 40) or "topic"
                        if ntype == "cue" and not include_cues:
                            continue
                        nid = str(row["id"])
                        nkey = clean_text(row["node_key"], 160)
                        lbl = clean_text(row["label"], 80) or nkey or nid
                        pw = person_weights.get(nkey) or person_weights.get(nkey.rsplit(":", 1)[-1]) or person_weights.get(lbl)
                        if ntype == "person":
                            lbl = self._resolve_person_display_name(nkey, lbl, identity_names, mask_numeric=True)
                        elif ntype == "bot":
                            lbl = self._canonical_bot_label(lbl, nkey, identity_names)
                        band = pw["band"] if pw else ("important" if ntype == "bot" else "")
                        nodes_by_id[nid] = {
                            "id": nid,
                            "node_type": ntype,
                            "node_key": nkey,
                            "label": _compact_label(lbl, 36),
                            "full_label": lbl,
                            "scope": clean_text(row["scope"], 40).lower() or "unknown",
                            "session_id": clean_text(row["session_id"], 160),
                            "group_id": clean_text(row["group_id"], 120),
                            "degree": 0,
                            "hop": hop_dist.get(nid, 1),
                            "confidence": round(float(row["confidence"] or 0.5), 3),
                            "person_weight": pw["weight"] if pw else 0,
                            "band": band,
                            "band_label": BAND_LABELS.get(band, ""),
                        }

            # Enrich person ego with relationship_edges (e.g., member_of_group)
            if person_id_c and has_re:
                center_id = seed_ids[0] if seed_ids and seed_ids[0] in nodes_by_id else f"rel:person:{person_id_c}"
                if center_id not in nodes_by_id:
                    pw = person_weights.get(person_id_c)
                    dname = identity_names.get(person_id_c) or person_id_c
                    band = pw["band"] if pw else ""
                    nodes_by_id[center_id] = {
                        "id": center_id,
                        "node_type": "person",
                        "node_key": person_id_c,
                        "label": _compact_label(dname, 36),
                        "full_label": dname,
                        "scope": "private",
                        "session_id": "",
                        "group_id": "",
                        "degree": 0,
                        "hop": 0,
                        "confidence": 1.0,
                        "person_weight": pw["weight"] if pw else 0,
                        "band": band,
                        "band_label": BAND_LABELS.get(band, ""),
                    }
                    if not seed_ids:
                        seed_ids.append(center_id)
                for row in conn.execute(
                    """
                    SELECT id, subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                           relation_type, scope, evidence, confidence, source_memory_id
                    FROM relationship_edges
                    WHERE subject_id = ? OR object_id = ?
                    ORDER BY confidence DESC LIMIT 60
                    """,
                    (person_id_c, person_id_c),
                ):
                    is_subj = str(row["subject_id"]) == person_id_c
                    other_kind = str(row["object_kind"] if is_subj else row["subject_kind"])
                    other_id = str(row["object_id"] if is_subj else row["subject_id"])
                    other_name = str(row["object_name"] if is_subj else row["subject_name"]) or other_id
                    norm_kind = "person" if other_kind in {"user", "person"} else (other_kind or "group")
                    other_nid = f"rel:{norm_kind}:{other_id}"
                    if other_nid not in nodes_by_id and len(nodes_by_id) < node_cap:
                        pw = person_weights.get(other_id) if norm_kind == "person" else None
                        if norm_kind == "person":
                            lbl = self._resolve_person_display_name(other_id, other_name, identity_names, mask_numeric=True)
                        else:
                            lbl = clean_text(other_name, 60) or other_id
                        nodes_by_id[other_nid] = {
                            "id": other_nid,
                            "node_type": norm_kind,
                            "node_key": other_id,
                            "label": _compact_label(lbl, 36),
                            "full_label": lbl,
                            "scope": clean_text(row["scope"], 30).lower() or "group",
                            "session_id": "",
                            "group_id": other_id if norm_kind == "group" else "",
                            "degree": 0,
                            "hop": 1,
                            "confidence": round(float(row["confidence"] or 0.6), 3),
                            "person_weight": pw["weight"] if pw else 0,
                            "band": pw["band"] if pw else "",
                            "band_label": BAND_LABELS.get(pw["band"], "") if pw else "",
                        }
                    if other_nid in nodes_by_id:
                        eid = f"re:{row['id']}"
                        rel = clean_text(row["relation_type"], 60) or "related_to"
                        collected_edges[eid] = {
                            "id": eid,
                            "source": center_id if is_subj else other_nid,
                            "target": other_nid if is_subj else center_id,
                            "relation_type": rel,
                            "relation_label": _relation_label(rel),
                            "weight": 1,
                            "confidence": round(float(row["confidence"] or 0.6), 3),
                            "evidence": clean_text(row["evidence"], 160),
                            "source_memory_id": clean_text(row["source_memory_id"], 120),
                        }

            # Keep only edges whose both endpoints survived cue filtering
            valid_edges = [
                e
                for e in collected_edges.values()
                if e["source"] in nodes_by_id and e["target"] in nodes_by_id and e["source"] != e["target"]
            ]
            for e in valid_edges:
                nodes_by_id[e["source"]]["degree"] += 1
                nodes_by_id[e["target"]]["degree"] += 1

            nodes_list = list(nodes_by_id.values())
            self._layout_ego_nodes(nodes_list, seed_ids)
            communities = self._detect_graph_communities(nodes_list, valid_edges)

            return {
                "revision": kg_rev,
                "tier": "ego",
                "hops": hops_clamped,
                "center_ids": [sid for sid in seed_ids if sid in nodes_by_id],
                "include_cues": bool(include_cues),
                "truncated": truncated_edge_count > 0,
                "truncated_edge_count": truncated_edge_count,
                "nodes": nodes_list,
                "edges": valid_edges,
                "communities": communities,
                "stats": {
                    "node_count": len(nodes_list),
                    "edge_count": len(valid_edges),
                },
            }
        finally:
            if close_after:
                conn.close()

    @staticmethod
    def _assign_graph_communities(
        nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
    ) -> dict[int, list[dict[str, Any]]]:
        """Deterministic weighted Label Propagation assigning community IDs onto nodes."""
        if not nodes:
            return {}
        id_to_idx = {n["id"]: idx for idx, n in enumerate(nodes)}
        n_count = len(nodes)
        adj: list[list[tuple[int, float]]] = [[] for _ in range(n_count)]
        for e in edges:
            u = id_to_idx.get(e["source"])
            v = id_to_idx.get(e["target"])
            if u is None or v is None or u == v:
                continue
            w = float(e.get("weight") or 1.0)
            adj[u].append((v, w))
            adj[v].append((u, w))

        labels = list(range(n_count))
        order = sorted(
            range(n_count),
            key=lambda i: (-nodes[i].get("person_weight", 0), -nodes[i].get("degree", 0), i),
        )
        for _ in range(14):
            changed = 0
            for i in order:
                if not adj[i]:
                    continue
                scores: dict[int, float] = {}
                for j, w in adj[i]:
                    lbl = labels[j]
                    scores[lbl] = scores.get(lbl, 0.0) + w
                best = max(scores.items(), key=lambda kv: (kv[1], -kv[0]))[0]
                if best != labels[i]:
                    labels[i] = best
                    changed += 1
            if changed == 0:
                break

        counts = Counter(labels)
        remap = {lbl: cid for cid, (lbl, _c) in enumerate(counts.most_common(14))}
        fallback_cid = len(remap)
        by_cid: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for i, node in enumerate(nodes):
            cid = remap.get(labels[i], fallback_cid)
            node["community"] = cid
            by_cid[cid].append(node)
        return by_cid

    @staticmethod
    def _layout_graph_nodes(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
        """16:9 widescreen golden-angle elliptical galaxy with organic hub-and-filament barycentric layout.

        Eliminates vertical snowman stacking and circular polka-dot petri dishes even on 6,000+ node full graphs:
        1. Communities spread horizontally across a balanced 16:9 widescreen ellipse (rx ≈ 1.38, ry ≈ 0.84).
        2. Structural hubs (bot/person/topic/group/window/fact) are laid out on spacious non-colliding inner
           constellation orbits and refined via fast hub-only spring + repulsion forces.
        3. Memory/cue dust nodes anchor organically via weighted barycentric pull between their connected hubs
           with soft deterministic Gaussian filament spread, creating luminous bridges & nebulae between people.
        """
        if not nodes:
            return

        by_cid = AtlasService._assign_graph_communities(nodes, edges)
        cids = sorted(by_cid.keys(), key=lambda c: (-len(by_cid[c]), c))
        num_c = len(cids)
        cid_to_idx = {cid: idx for idx, cid in enumerate(cids)}

        # Compute cross-community edge affinity so related constellations sit near each other
        comm_edges: dict[tuple[int, int], float] = defaultdict(float)
        node_comm = {n["id"]: int(n.get("community", 0)) for n in nodes}
        for e in edges:
            ca = node_comm.get(e["source"])
            cb = node_comm.get(e["target"])
            if ca is None or cb is None or ca == cb:
                continue
            pair = (ca, cb) if ca < cb else (cb, ca)
            comm_edges[pair] += min(5.0, float(e.get("weight") or 1.0))

        # 16:9 widescreen elliptical galaxy geometry (rx=1.38, ry=0.84)
        ellipse_rx = 1.38
        ellipse_ry = 0.84
        max_members = max(len(by_cid[c]) for c in cids)
        c_rad: dict[int, float] = {}
        c_pos: list[list[float]] = []
        golden_angle = math.pi * (3.0 - math.sqrt(5.0))

        # Horizontal-first major-hub anchors prevent top-3 communities from stacking vertically down x=0!
        major_anchors = (
            (-0.46, 0.04, 0.06),
            (0.54, -0.06, -0.06),
            (0.02, 0.42, 0.14),
            (-0.88, -0.34, -0.10),
            (0.86, 0.34, 0.08),
        )
        for idx, cid in enumerate(cids):
            m = len(by_cid[cid])
            size_ratio = math.sqrt(m / max(1.0, float(max_members)))
            c_rad[cid] = 0.78 if num_c == 1 else (0.15 + 0.24 * size_ratio)
            if num_c == 1:
                c_pos.append([0.0, 0.0, 0.0])
            elif idx < len(major_anchors) and num_c >= 3:
                ax, ay, az = major_anchors[idx]
                c_pos.append([ax, ay, az])
            else:
                angle = golden_angle * (idx + 1) + 0.35
                frac = math.sqrt((idx + 0.5) / max(1.0, float(num_c)))
                rx = (0.48 + 0.72 * frac) * (ellipse_rx / 1.15)
                ry = (0.36 + 0.44 * frac) * (ellipse_ry / 0.80)
                z_wave = 0.28 * math.sin(angle * 1.7 + idx * 0.6)
                c_pos.append([rx * math.cos(angle), ry * math.sin(angle), z_wave])

        # Relax community centers cleanly inside 16:9 widescreen ellipse
        if num_c >= 2:
            for step in range(44):
                lr = 0.24 * (1.0 - 0.65 * (step / 44.0))
                forces = [[0.0, 0.0, 0.0] for _ in range(num_c)]
                for a in range(num_c):
                    ca = cids[a]
                    for b in range(a + 1, num_c):
                        cb = cids[b]
                        dx = c_pos[a][0] - c_pos[b][0]
                        dy = c_pos[a][1] - c_pos[b][1]
                        dz = c_pos[a][2] - c_pos[b][2]
                        dist = math.sqrt(dx * dx + dy * dy + dz * dz) + 1e-5
                        ux, uy, uz = dx / dist, dy / dist, dz / dist
                        min_sep = (c_rad[ca] + c_rad[cb]) * 1.42 + 0.14
                        if dist < min_sep:
                            push = (min_sep - dist) * 1.15
                            forces[a][0] += ux * push * 1.18
                            forces[a][1] += uy * push * 0.88
                            forces[a][2] += uz * push * 0.65
                            forces[b][0] -= ux * push * 1.18
                            forces[b][1] -= uy * push * 0.88
                            forces[b][2] -= uz * push * 0.65
                        else:
                            pair = (ca, cb) if ca < cb else (cb, ca)
                            aff = comm_edges.get(pair, 0.0)
                            if aff > 0.0:
                                pull = min(0.32, 0.045 * math.log1p(aff)) * (dist - min_sep)
                                forces[a][0] -= ux * pull
                                forces[a][1] -= uy * pull
                                forces[a][2] -= uz * pull * 0.6
                                forces[b][0] += ux * pull
                                forces[b][1] += uy * pull
                                forces[b][2] += uz * pull * 0.6
                # Gentle 16:9 elliptical boundary containment so layout stays widescreen (no vertical snowman!)
                for a in range(num_c):
                    ex = c_pos[a][0] / ellipse_rx
                    ey = c_pos[a][1] / ellipse_ry
                    er = math.sqrt(ex * ex + ey * ey)
                    if er > 0.92:
                        excess = (er - 0.92) * 0.95
                        forces[a][0] -= (ex / er) * excess * ellipse_rx
                        forces[a][1] -= (ey / er) * excess * ellipse_ry
                    c_pos[a][0] += max(-0.14, min(0.14, forces[a][0] * lr))
                    c_pos[a][1] += max(-0.10, min(0.10, forces[a][1] * lr))
                    c_pos[a][2] += max(-0.08, min(0.08, forces[a][2] * lr))

        # Partition structural hubs vs memory/cue nebula dust
        dust_types = {"memory", "cue"}
        hub_nodes: list[dict[str, Any]] = []
        dust_nodes: list[dict[str, Any]] = []
        hub_ids: set[str] = set()
        for n in nodes:
            if n.get("node_type") in dust_types:
                dust_nodes.append(n)
            else:
                hub_nodes.append(n)
                hub_ids.add(n["id"])

        # Step 2A: Place structural hubs on spacious non-colliding inner orbits inside each community
        hubs_by_cid: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for n in hub_nodes:
            hubs_by_cid[int(n.get("community", 0))].append(n)

        type_rank = {"bot": 0, "person": 1, "group": 2, "window": 3, "topic": 4, "fact": 5}
        for cid in cids:
            members = hubs_by_cid.get(cid) or []
            if not members:
                continue
            members.sort(
                key=lambda x: (
                    type_rank.get(str(x.get("node_type") or ""), 6),
                    -float(x.get("person_weight") or 0),
                    -int(x.get("degree") or 0),
                    x["id"],
                )
            )
            cx, cy, cz = c_pos[cid_to_idx[cid]]
            rad = c_rad[cid]
            m = len(members)
            for idx, node in enumerate(members):
                if m == 1:
                    node["x"] = round(cx, 4)
                    node["y"] = round(cy, 4)
                    node["z"] = round(cz, 4)
                    continue
                t = idx / max(1, m - 1)
                ux, uy, uz = _deterministic_unit_vec(node["id"])
                # Core bot/top-person sits near center; remaining people & topics fan out on spacious elliptical orbits
                r_local = 0.0 if (idx == 0 and node.get("node_type") == "bot") else rad * (0.20 + 0.72 * math.sqrt(t))
                angle = golden_angle * (idx + 1) + (cid * 0.89) + ux * 0.22
                z_local = rad * 0.44 * math.sin(angle * 1.5 + uz * 1.4) * (0.35 + 0.65 * t)
                node["x"] = round(cx + r_local * math.cos(angle) * 1.12, 4)
                node["y"] = round(cy + r_local * math.sin(angle) * 0.90, 4)
                node["z"] = round(cz + z_local, 4)

        # Step 2B: Fast hub-only spring attraction + pairwise repulsion (scales cleanly even on 6,000+ node full graphs!)
        n_hubs = len(hub_nodes)
        if 2 <= n_hubs <= 1400:
            h_pos = [[float(n.get("x", 0.0)), float(n.get("y", 0.0)), float(n.get("z", 0.0))] for n in hub_nodes]
            h_id_to_i = {n["id"]: i for i, n in enumerate(hub_nodes)}
            h_adj: list[list[tuple[int, float]]] = [[] for _ in range(n_hubs)]
            for e in edges:
                u = h_id_to_i.get(e["source"])
                v = h_id_to_i.get(e["target"])
                if u is None or v is None or u == v:
                    continue
                w = min(4.0, float(e.get("weight") or 1.0))
                h_adj[u].append((v, w))
                h_adj[v].append((u, w))

            k_sep = max(0.085, min(0.20, 1.45 / math.sqrt(max(4, n_hubs))))
            steps = 18 if n_hubs <= 450 else 11
            for step in range(steps):
                lr = 0.22 * (1.0 - 0.65 * (step / max(1, steps)))
                disp = [[0.0, 0.0, 0.0] for _ in range(n_hubs)]

                for i in range(n_hubs):
                    nbrs = h_adj[i]
                    if not nbrs:
                        continue
                    px, py, pz = h_pos[i]
                    for j, w in nbrs:
                        dx = h_pos[j][0] - px
                        dy = h_pos[j][1] - py
                        dz = h_pos[j][2] - pz
                        dist = math.sqrt(dx * dx + dy * dy + dz * dz) + 1e-5
                        same_c = hub_nodes[i].get("community") == hub_nodes[j].get("community")
                        target_len = k_sep * (1.45 if same_c else 2.8)
                        if dist > target_len:
                            pull = (dist - target_len) * (0.12 if same_c else 0.04) * (0.7 + 0.14 * w)
                            disp[i][0] += (dx / dist) * pull
                            disp[i][1] += (dy / dist) * pull
                            disp[i][2] += (dz / dist) * pull * 0.65

                rep_radius = k_sep * 2.6
                rep_rad_sq = rep_radius * rep_radius
                stride = 1 if n_hubs <= 420 else max(1, n_hubs // 300)
                for i in range(n_hubs):
                    px, py, pz = h_pos[i]
                    is_hero_i = hub_nodes[i].get("node_type") in ("bot", "person")
                    for j in range(i + 1, n_hubs, stride):
                        dx = px - h_pos[j][0]
                        dy = py - h_pos[j][1]
                        dz = pz - h_pos[j][2]
                        d2 = dx * dx + dy * dy + dz * dz
                        if d2 >= rep_rad_sq:
                            continue
                        dist = math.sqrt(d2) + 1e-4
                        hero_boost = 1.38 if (is_hero_i and hub_nodes[j].get("node_type") in ("bot", "person")) else 1.0
                        push = ((rep_radius - dist) / rep_radius) * k_sep * 0.68 * hero_boost
                        ux, uy, uz = dx / dist, dy / dist, dz / dist
                        disp[i][0] += ux * push * 1.15
                        disp[i][1] += uy * push * 0.90
                        disp[i][2] += uz * push * 0.45
                        disp[j][0] -= ux * push * 1.15
                        disp[j][1] -= uy * push * 0.90
                        disp[j][2] -= uz * push * 0.45

                for i in range(n_hubs):
                    h_pos[i][0] += max(-0.09, min(0.09, disp[i][0] * lr))
                    h_pos[i][1] += max(-0.08, min(0.08, disp[i][1] * lr))
                    h_pos[i][2] += max(-0.06, min(0.06, disp[i][2] * lr))

            for i, node in enumerate(hub_nodes):
                node["x"] = round(h_pos[i][0], 4)
                node["y"] = round(h_pos[i][1], 4)
                node["z"] = round(h_pos[i][2], 4)

        # Step 3: Barycentric Hub-and-Filament placement for memory/cue dust (luminous nebulae & bridges, NOT polka-dot discs!)
        if dust_nodes:
            hub_coords: dict[str, tuple[float, float, float]] = {
                n["id"]: (float(n.get("x", 0.0)), float(n.get("y", 0.0)), float(n.get("z", 0.0)))
                for n in hub_nodes
            }
            dust_links: dict[str, list[tuple[str, float]]] = defaultdict(list)
            for e in edges:
                src, dst = e["source"], e["target"]
                w = min(4.0, float(e.get("weight") or 1.0))
                if src in hub_ids and dst not in hub_ids:
                    dust_links[dst].append((src, w))
                elif dst in hub_ids and src not in hub_ids:
                    dust_links[src].append((dst, w))

            for idx, node in enumerate(dust_nodes):
                nid = node["id"]
                cid = int(node.get("community", 0))
                cx, cy, cz = c_pos[cid_to_idx.get(cid, 0)]
                rad = c_rad.get(cid, 0.28)
                ux, uy, uz = _deterministic_unit_vec(nid)
                ux2, uy2, uz2 = _deterministic_unit_vec(nid + ":g")
                # Deterministic pseudo-Gaussian radial factor for soft organic cosmic nebula density
                gauss_r = min(2.2, math.sqrt(-2.0 * math.log(max(0.04, (abs(ux2) + 0.04) * 0.92)))) * 0.45
                linked = dust_links.get(nid)
                if linked and len(linked) >= 2:
                    # Multi-hub memory: form a curved starlight filament bridge between connected person/topic hubs!
                    w_sum = 0.0
                    bx = by = bz = 0.0
                    h0 = hub_coords[linked[0][0]]
                    h1 = hub_coords[linked[1][0]]
                    for hid, w in linked[:5]:
                        hx, hy, hz = hub_coords[hid]
                        bx += hx * w
                        by += hy * w
                        bz += hz * w
                        w_sum += w
                    bx /= max(1e-5, w_sum)
                    by /= max(1e-5, w_sum)
                    bz /= max(1e-5, w_sum)
                    # Gentle perpendicular filament bow + soft nebula thickness along the bridge
                    seg_dx = h1[0] - h0[0]
                    seg_dy = h1[1] - h0[1]
                    seg_len = math.hypot(seg_dx, seg_dy) + 1e-4
                    px_n, py_n = -seg_dy / seg_len, seg_dx / seg_len
                    along = ux * min(0.18, seg_len * 0.30)
                    perp = (uy * gauss_r) * min(0.12, max(0.035, seg_len * 0.22))
                    node["x"] = round(bx + (seg_dx / seg_len) * along + px_n * perp, 4)
                    node["y"] = round(by + (seg_dy / seg_len) * along + py_n * perp, 4)
                    node["z"] = round(bz + uz * max(0.04, rad * 0.28) * gauss_r, 4)
                elif linked:
                    # Single-hub memory: soft radial Gaussian nebula halo orbiting its parent person/topic hub
                    hx, hy, hz = hub_coords[linked[0][0]]
                    sigma = max(0.055, min(0.24, rad * 0.52)) * (0.28 + gauss_r)
                    ang = math.atan2(uy, ux) + uz2 * 0.8
                    node["x"] = round(hx + math.cos(ang) * sigma * 1.12, 4)
                    node["y"] = round(hy + math.sin(ang) * sigma * 0.90, 4)
                    node["z"] = round(hz + uz * sigma * 0.55, 4)
                else:
                    # Unlinked memory: soft elliptical galactic veil around its community centroid
                    ang = golden_angle * (idx + 1) + ux * 0.45
                    r_veil = rad * (0.25 + 0.82 * math.sqrt(((idx * 37) % 97) / 97.0)) * (0.7 + 0.4 * gauss_r)
                    node["x"] = round(cx + math.cos(ang) * r_veil * 1.18, 4)
                    node["y"] = round(cy + math.sin(ang) * r_veil * 0.84, 4)
                    node["z"] = round(cz + uz * rad * 0.38, 4)

        # Step 4: Normalize final constellation cleanly into 16:9 widescreen [-1.36, 1.36] x [-0.84, 0.84] x [-0.54, 0.54]
        n_total = len(nodes)
        if n_total >= 2:
            mx = sum(float(n.get("x", 0.0)) for n in nodes) / n_total
            my = sum(float(n.get("y", 0.0)) for n in nodes) / n_total
            mz = sum(float(n.get("z", 0.0)) for n in nodes) / n_total
            max_x = max(abs(float(n.get("x", 0.0)) - mx) for n in nodes)
            max_y = max(abs(float(n.get("y", 0.0)) - my) for n in nodes)
            max_z = max(abs(float(n.get("z", 0.0)) - mz) for n in nodes)
            # Preserve natural proportions while filling 16:9 widescreen cleanly (zero snowman column!)
            scale_x = (1.36 / max_x) if max_x > 1e-5 else 1.0
            scale_y = (0.84 / max_y) if max_y > 1e-5 else 1.0
            # Keep aspect gentle (don't over-stretch tiny 2-node graphs!)
            if n_total >= 12:
                sx_eff = min(scale_x, scale_y * 1.65)
                sy_eff = min(scale_y, scale_x * 0.85)
            else:
                uni = min(scale_x, scale_y)
                sx_eff = sy_eff = uni
            sz_eff = (0.54 / max_z) if max_z > 0.54 else 1.0
            for node in nodes:
                node["x"] = round((float(node.get("x", 0.0)) - mx) * sx_eff, 4)
                node["y"] = round((float(node.get("y", 0.0)) - my) * sy_eff, 4)
                node["z"] = round((float(node.get("z", 0.0)) - mz) * sz_eff, 4)

    @staticmethod
    def _layout_ego_nodes(nodes: list[dict[str, Any]], center_ids: list[str]) -> None:
        if not nodes:
            return
        center_set = set(center_ids)
        rings: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for node in nodes:
            hop = 0 if node["id"] in center_set else int(node.get("hop") or 1)
            rings[hop].append(node)
        for hop, items in rings.items():
            items.sort(key=lambda x: (-x.get("person_weight", 0), -x.get("degree", 0), x["id"]))
            r = 0.0 if hop == 0 and len(items) == 1 else (0.14 if hop == 0 else (0.52 if hop == 1 else 0.90))
            for idx, node in enumerate(items):
                angle = (2.0 * math.pi * idx) / max(1, len(items))
                jitter = 0.05 * math.sin(idx * 2.3) if len(items) > 10 else 0.0
                node["x"] = round((r + jitter) * math.cos(angle), 4)
                node["y"] = round((r + jitter) * math.sin(angle), 4)
                node["z"] = round((0.20 if hop == 1 else 0.34) * math.sin(angle * 3.0) if hop > 0 else 0.0, 4)

    @staticmethod
    def _detect_graph_communities(
        nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Summarize graph communities with clean post-layout centroids and Chinese titles."""
        if not nodes:
            return []
        if all("community" in n for n in nodes):
            by_cid: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for node in nodes:
                by_cid[int(node["community"])].append(node)
        else:
            by_cid = AtlasService._assign_graph_communities(nodes, edges)

        communities: list[dict[str, Any]] = []
        for cid in sorted(by_cid.keys()):
            members = by_cid[cid]
            members_sorted = sorted(
                members,
                key=lambda x: (-x.get("person_weight", 0), -x.get("degree", 0), x["id"]),
            )
            title_parts: list[str] = []
            for m in members_sorted:
                lbl = clean_text(m.get("label"), 24)
                if not lbl or _is_technical_term(lbl) or lbl in title_parts:
                    continue
                title_parts.append(lbl)
                if len(title_parts) >= 2:
                    break
            cx = sum(float(m.get("x", 0.0)) for m in members) / len(members)
            cy = sum(float(m.get("y", 0.0)) for m in members) / len(members)
            cz = sum(float(m.get("z", 0.0)) for m in members) / len(members)
            communities.append(
                {
                    "id": cid,
                    "label": " · ".join(title_parts) if title_parts else f"关系星群 #{cid + 1}",
                    "count": len(members),
                    "cx": round(cx, 4),
                    "cy": round(cy, 4),
                    "cz": round(cz, 4),
                }
            )
        return communities

    # ------------------------------------------------------------------
    # Real-Time Semantic Query Probe with Offline FTS Fallback
    # ------------------------------------------------------------------

    async def _embed_query_vector(self, query: str) -> tuple[list[float], str, str]:
        """Try to embed ``query`` using injected callback or active service provider."""
        if self._embed_query_fn is not None:
            try:
                vec = await self._embed_query_fn(query)
                normed = _normalize_embedding_vector_values([float(x) for x in vec])
                if normed:
                    return normed, "injected", ""
                return [], "injected", "empty_embedding"
            except Exception as exc:
                return [], "injected", f"embed_error:{type(exc).__name__}"

        if self.service is None or not self._embedding_enabled_flag():
            return [], "", "embedding_disabled"

        try:
            getter = getattr(self.service, "_resolve_embedding_provider", None)
            if not callable(getter):
                getter = getattr(self.service, "_embedding_provider_for_context", None)
            embedder = getattr(self.service, "_embed_text_with_provider", None)
            if not callable(getter) or not callable(embedder):
                return [], "", "provider_unavailable"
            ctx = SessionContext(scope="unknown", message_text=query)
            provider, provider_id = await getter(ctx)
            if provider is None:
                return [], provider_id or "", "provider_unavailable"
            cached_vec = get_shared_query_embedding(provider, provider_id, query, ttl_seconds=120.0)
            if cached_vec:
                normed = _normalize_embedding_vector_values(cached_vec)
                if normed:
                    return normed, provider_id, ""
            raw_vec = await embedder(provider, query, provider_id=provider_id, usage_task="atlas_probe")
            normed = _normalize_embedding_vector_values([float(x) for x in raw_vec])
            if not normed:
                return [], provider_id, "empty_embedding"
            put_shared_query_embedding(provider, provider_id, query, normed)
            return normed, provider_id, ""
        except Exception as exc:
            return [], "", f"embed_error:{type(exc).__name__}"

    async def probe(
        self,
        query: str,
        *,
        top_k: int = 12,
        scope: str = "",
        bot_id: str = "",
        mode: str = "manifold",
    ) -> dict[str, Any]:
        query_clean = clean_text(query, 400)
        k_clamped = max(1, min(50, int(top_k or 12)))
        scope_clean = clean_text(scope, 40).lower()
        bot_clean = clean_text(bot_id, 120)
        mode_clean = "pca" if clean_text(mode, 20).lower() == "pca" else "manifold"

        if not query_clean:
            return {
                "query": "",
                "mode": "empty",
                "fallback_reason": "empty_query",
                "provider_id": "",
                "probe_point": None,
                "hits": [],
                "total_searched": 0,
            }

        # Ensure vector space snapshot is available so coordinates match 1:1 (SWR avoids blocking probe)
        policy = self.tier_policy()
        vs_payload = await self.get_vector_space(
            mode=mode_clean,
            scope=scope_clean,
            bot_id=bot_clean,
            allow_stale=True,
        )
        cache_key = self._vector_cache_key(
            scope=scope_clean,
            bot_id=bot_clean,
            provider_id="",
            include_archived=False,
            max_stars=policy.max_stars,
            max_clusters=policy.max_clusters,
        )

        q_vec, provider_id, embed_err = await self._embed_query_vector(query_clean)
        return await asyncio.to_thread(
            self._finish_probe_sync,
            query=query_clean,
            top_k=k_clamped,
            scope=scope_clean,
            bot_id=bot_clean,
            mode=mode_clean,
            cache_key=cache_key,
            vs_payload=vs_payload,
            q_vec=q_vec,
            provider_id=provider_id,
            embed_err=embed_err,
        )

    def _finish_probe_sync(
        self,
        *,
        query: str,
        top_k: int,
        scope: str,
        bot_id: str,
        mode: str,
        cache_key: str,
        vs_payload: dict[str, Any],
        q_vec: list[float],
        provider_id: str,
        embed_err: str,
    ) -> dict[str, Any]:
        np = _numpy()
        cols = vs_payload.get("columns") or {}
        ids: list[str] = cols.get("id") or []
        id_to_pos = {mid: idx for idx, mid in enumerate(ids)}

        with self._mem_lock:
            cached_tuple = self._vector_mem.get(cache_key)
            basis = cached_tuple[2] if cached_tuple else None

        # True vector projection path when embedding succeeded and basis matches
        if (
            np is not None
            and q_vec
            and basis is not None
            and len(q_vec) == int(basis.get("dimension") or 0)
            and ids
        ):
            mean = basis["mean"]
            v_basis = basis["v_basis"]
            pca_scale = basis["pca_scale"]
            q_arr = np.asarray(q_vec, dtype=np.float32)
            q_centered = q_arr - mean
            q_proj = q_centered @ v_basis

            px = float(q_proj[0] / (pca_scale[0] or 1.0)) if q_proj.shape[0] >= 1 else 0.0
            py = float(q_proj[1] / (pca_scale[1] or 1.0)) if q_proj.shape[0] >= 2 else 0.0
            pz = float(q_proj[2] / (pca_scale[2] or 1.0)) if q_proj.shape[0] >= 3 else 0.0
            px = max(-1.35, min(1.35, px))
            py = max(-1.35, min(1.35, py))
            pz = max(-1.35, min(1.35, pz))

            # Score exact cosine similarity against vectors read-only
            conn, close_after = self._open_ro_conn()
            try:
                vec_rev = int(vs_payload.get("revision") or 0)
                vs_prov = str(vs_payload.get("provider_id") or "")
                borrowed = (
                    self._try_borrow_vector_corpus(vec_rev, vs_prov)
                    if not scope and not bot_id
                    else None
                )
                if borrowed is not None and borrowed[3] == len(q_vec):
                    b_ids, b_mat, _p, _d = borrowed
                    scores_all = b_mat @ q_arr
                    scored_pairs = [
                        (float(scores_all[i]), b_ids[i])
                        for i in range(len(b_ids))
                        if b_ids[i] in id_to_pos
                    ]
                else:
                    r_ids, r_mat, _p, r_dim = self._read_vectors_from_ro_db(
                        conn,
                        allowed_ids=set(ids),
                        provider_id=vs_prov,
                    )
                    if r_mat is not None and r_dim == len(q_vec):
                        scores_all = r_mat @ q_arr
                        scored_pairs = [(float(scores_all[i]), r_ids[i]) for i in range(len(r_ids))]
                    else:
                        scored_pairs = []

                scored_pairs.sort(key=lambda kv: (-kv[0], kv[1]))
                top_pairs = scored_pairs[:top_k]
                snippets = self._fetch_snippets_sync(conn, [mid for _, mid in top_pairs])
            finally:
                if close_after:
                    conn.close()

            if top_pairs:
                # Manifold probe position: softmax-weighted barycenter of top semantic hits
                hit_weights = [math.exp(max(-4.0, min(4.0, sc * 6.0))) for sc, _ in top_pairs[:8]]
                w_sum = sum(hit_weights) or 1.0
                mx = sum(
                    cols["x"][id_to_pos[mid]] * w
                    for (_sc, mid), w in zip(top_pairs[:8], hit_weights)
                ) / w_sum
                my = sum(
                    cols["y"][id_to_pos[mid]] * w
                    for (_sc, mid), w in zip(top_pairs[:8], hit_weights)
                ) / w_sum
                mz = sum(
                    cols["z"][id_to_pos[mid]] * w
                    for (_sc, mid), w in zip(top_pairs[:8], hit_weights)
                ) / w_sum

                hits: list[dict[str, Any]] = []
                for rank, (sc, mid) in enumerate(top_pairs, start=1):
                    pos = id_to_pos[mid]
                    snip = snippets.get(mid) or {}
                    hits.append(
                        {
                            "rank": rank,
                            "memory_id": mid,
                            "score": round(float(sc), 4),
                            "x": cols["x"][pos],
                            "y": cols["y"][pos],
                            "z": cols["z"][pos],
                            "px": cols["px"][pos],
                            "py": cols["py"][pos],
                            "pz": cols["pz"][pos],
                            "snippet": snip.get("snippet") or cols["lbl"][pos],
                            "scope": snip.get("scope") or "",
                            "memory_type": snip.get("memory_type") or "",
                            "durability": snip.get("durability") or "normal",
                            "occurred_at": snip.get("occurred_at") or "",
                        }
                    )

                return {
                    "query": query,
                    "mode": "vector",
                    "fallback_reason": "",
                    "provider_id": provider_id or str(vs_payload.get("provider_id") or ""),
                    "probe_point": {
                        "x": round(px if mode == "pca" else mx, 4),
                        "y": round(py if mode == "pca" else my, 4),
                        "z": round(pz if mode == "pca" else mz, 4),
                        "px": round(px, 4),
                        "py": round(py, 4),
                        "pz": round(pz, 4),
                    },
                    "hits": hits,
                    "total_searched": len(scored_pairs),
                }

        # Graceful offline FTS / lexical fallback
        fallback_reason = embed_err or ("dimension_mismatch" if q_vec else "offline_fts")
        return self._probe_fts_fallback_sync(
            query=query,
            top_k=top_k,
            scope=scope,
            bot_id=bot_id,
            vs_payload=vs_payload,
            fallback_reason=fallback_reason,
        )

    def _probe_fts_fallback_sync(
        self,
        *,
        query: str,
        top_k: int,
        scope: str,
        bot_id: str,
        vs_payload: dict[str, Any],
        fallback_reason: str,
    ) -> dict[str, Any]:
        cols = vs_payload.get("columns") or {}
        ids: list[str] = cols.get("id") or []
        id_to_pos = {mid: idx for idx, mid in enumerate(ids)}

        tokens = [t.lower() for t in _extract_tokens(query)]
        q_lower = query.lower()
        # Also include 2-char bigrams for CJK substring recall
        cjk_only = "".join(ch for ch in query if "\u4e00" <= ch <= "\u9fff")
        for i in range(max(0, len(cjk_only) - 1)):
            bg = cjk_only[i : i + 2]
            if bg not in tokens:
                tokens.append(bg)
        if not tokens and q_lower:
            tokens = [q_lower]

        conn, close_after = self._open_ro_conn()
        try:
            where = [
                "validity_status = 'active'",
                "lifecycle != 'archived'",
                "review_status != 'pending'",
                "visibility != 'internal'",
                self._recallable_memory_sql(conn),
            ]
            params: list[Any] = []
            if scope:
                where.append("LOWER(scope) = ?")
                params.append(scope)
            if bot_id:
                where.append("owner_bot_id = ?")
                params.append(bot_id)

            scored: list[tuple[float, dict[str, Any]]] = []
            total_searched = 0
            for row in conn.execute(
                f"""
                SELECT id, content, tags, scope, memory_type, durability, importance, occurred_at
                FROM memories
                WHERE {' AND '.join(where)}
                """,
                params,
            ):
                total_searched += 1
                content = str(row["content"] or "")
                hay = (content + " " + str(row["tags"] or "")).lower()
                score = 0.0
                if q_lower in hay:
                    score += 0.65
                matched = sum(1 for tok in tokens if tok in hay)
                if matched:
                    score += 0.35 * (matched / max(1, len(tokens)))
                if score > 0.0:
                    score = min(0.99, score + 0.05 * float(row["importance"] or 0.3))
                    scored.append(
                        (
                            score,
                            {
                                "id": str(row["id"]),
                                "snippet": clean_text(content, 140),
                                "scope": clean_text(row["scope"], 40).lower(),
                                "memory_type": clean_text(row["memory_type"], 60),
                                "durability": clean_text(row["durability"], 20) or "normal",
                                "occurred_at": clean_text(row["occurred_at"], 40),
                            },
                        )
                    )
        finally:
            if close_after:
                conn.close()

        scored.sort(key=lambda kv: (-kv[0], kv[1]["id"]))
        top_rows = scored[:top_k]

        hits: list[dict[str, Any]] = []
        pts: list[tuple[float, float, float, float]] = []
        for rank, (sc, info) in enumerate(top_rows, start=1):
            mid = info["id"]
            pos = id_to_pos.get(mid)
            if pos is not None:
                x, y, z = cols["x"][pos], cols["y"][pos], cols["z"][pos]
                px, py, pz = cols["px"][pos], cols["py"][pos], cols["pz"][pos]
                pts.append((x, y, z, sc))
            else:
                x = y = z = px = py = pz = 0.0
            hits.append(
                {
                    "rank": rank,
                    "memory_id": mid,
                    "score": round(float(sc), 4),
                    "x": x,
                    "y": y,
                    "z": z,
                    "px": px,
                    "py": py,
                    "pz": pz,
                    "snippet": info["snippet"],
                    "scope": info["scope"],
                    "memory_type": info["memory_type"],
                    "durability": info["durability"],
                    "occurred_at": info["occurred_at"],
                }
            )

        probe_point = None
        if pts:
            w_tot = sum(p[3] for p in pts) or 1.0
            cx = round(sum(p[0] * p[3] for p in pts) / w_tot, 4)
            cy = round(sum(p[1] * p[3] for p in pts) / w_tot, 4)
            cz = round(sum(p[2] * p[3] for p in pts) / w_tot, 4)
            probe_point = {"x": cx, "y": cy, "z": cz, "px": cx, "py": cy, "pz": cz}

        return {
            "query": query,
            "mode": "fts_fallback",
            "fallback_reason": fallback_reason,
            "provider_id": "",
            "probe_point": probe_point,
            "hits": hits,
            "total_searched": total_searched,
        }

    # ------------------------------------------------------------------
    # Lightweight Batched Hover Preview & Cache Rebuild
    # ------------------------------------------------------------------

    @staticmethod
    def _fetch_snippets_sync(conn: sqlite3.Connection, memory_ids: list[str]) -> dict[str, dict[str, Any]]:
        clean_ids = [clean_text(mid, 120) for mid in memory_ids if clean_text(mid, 120)]
        if not clean_ids:
            return {}
        marks = ",".join("?" for _ in clean_ids)
        out: dict[str, dict[str, Any]] = {}
        for row in conn.execute(
            f"""
            SELECT id, content, scope, memory_type, durability, importance, salience,
                   subject_id, subject_name, tags, occurred_at, created_at, validity_status
            FROM memories
            WHERE id IN ({marks})
              AND validity_status NOT IN ('deleted', 'quarantined')
            """,
            clean_ids,
        ):
            raw_tags = json_loads(row["tags"], [])
            tags = [clean_text(t, 40) for t in raw_tags if clean_text(t, 40)] if isinstance(raw_tags, list) else []
            out[str(row["id"])] = {
                "id": str(row["id"]),
                "snippet": clean_text(row["content"], 180),
                "scope": clean_text(row["scope"], 40).lower(),
                "memory_type": clean_text(row["memory_type"], 60),
                "durability": clean_text(row["durability"], 20) or "normal",
                "importance": round(float(row["importance"] or 0.3), 3),
                "salience": round(float(row["salience"] or 0.3), 3),
                "subject_id": clean_text(row["subject_id"], 120),
                "subject_name": clean_text(row["subject_name"], 60),
                "tags": tags[:6],
                "occurred_at": clean_text(row["occurred_at"], 40) or clean_text(row["created_at"], 40),
            }
        return out

    async def get_preview(self, memory_ids: list[str]) -> dict[str, Any]:
        bounded = [clean_text(mid, 120) for mid in memory_ids[:24] if clean_text(mid, 120)]
        return await asyncio.to_thread(self._get_preview_sync, bounded)

    def _get_preview_sync(self, memory_ids: list[str]) -> dict[str, Any]:
        if not memory_ids:
            return {"items": {}}
        conn, close_after = self._open_ro_conn()
        try:
            return {"items": self._fetch_snippets_sync(conn, memory_ids)}
        finally:
            if close_after:
                conn.close()

    async def rebuild(self, *, clear_cache: bool = True) -> dict[str, Any]:
        """Force rebuild of sidecar vector projection and macro graph caches."""
        if clear_cache:
            with self._mem_lock:
                self._vector_mem.clear()
                self._graph_mem.clear()
                self._overview_counts_cache = None
            await asyncio.to_thread(self._sidecar.clear)
        vs = await self.get_vector_space(force_rebuild=True)
        graph = await self.get_graph(tier="macro", force_rebuild=True)
        return {
            "rebuilt": True,
            "vector_count": int(vs.get("count") or 0),
            "cluster_count": len(vs.get("clusters") or []),
            "graph_node_count": len(graph.get("nodes") or []),
            "graph_edge_count": len(graph.get("edges") or []),
            "vector_revision": int(vs.get("revision") or 0),
            "knowledge_revision": int(graph.get("revision") or 0),
        }

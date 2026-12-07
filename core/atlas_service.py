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
import atexit
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
import gzip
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

from .atlas_intent import (
    backfill_geo_indexes_from_conn,
    build_geo_indexes,
    extract_geo_fields,
    merge_geo_indexes_incremental,
)
from .atlas_spiral_layout import (
    build_constellation_links,
    layout_graph_spiral_constellations_3d,
    layout_metadata_fallback_spirals_3d,
    layout_spiral_galaxy_manifold_3d,
    place_incremental_star_in_galaxy,
)
from .models import SessionContext, clean_text, json_loads
from .sensitive_data import redact_sensitive_text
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
_PCA_TANH_GAIN = 1.22
_PCA_TANH_DIVISOR = 1.15
_GRAPH_BACKBONE_PER_HUB_CAP = 12
_VECTOR_MEM_MAX_ENTRIES = 8
_GRAPH_MEM_MAX_ENTRIES = 8
_HTTP_WIRE_MEM_MAX_ENTRIES = 8
_SIDECAR_TABLE_MAX_ENTRIES = 24
_ENTITY_REV_MULTIPLIER = 1_000_000_000
ATLAS_TOPIC_EDGE_SCAN_LIMIT = 50000
ATLAS_EMOTION_EVENT_SCAN_LIMIT = 20000
ATLAS_GRAPH_NODE_SCAN_LIMIT = 50000
ATLAS_GRAPH_EDGE_SCAN_LIMIT = 50000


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
        "喜欢", "轻松", "整体", "整体上", "互动", "互动中", "氛围", "气氛", "话题", "主题",
        "状态", "愉快", "开心", "高兴", "有趣", "好玩", "温馨", "自然", "平和", "安静",
        "热闹", "活跃", "积极", "友好", "融洽", "随和", "随意", "随便", "不错", "挺好",
        "很好", "特别", "稍微", "基本", "大概", "主要", "通常", "正常", "一般", "普通",
        "明显", "简单", "复杂", "聊了", "聊起", "聊着", "说着", "说道", "谈论", "谈到",
        "谈及", "参与", "参加", "回应", "反馈", "关注", "关心", "表达", "表现", "体现",
        "展现", "显示", "产生", "发生", "出现", "存在", "保持", "维持", "变化", "影响",
        "过程", "结果", "效果", "方式", "方法", "形式", "行为", "举动", "语气", "态度",
        "风格", "特点", "特征", "程度", "范围", "部分", "全部", "各种", "各类", "多种",
        "许多", "很多", "不少", "大量", "少量", "多次", "频繁", "持续", "短暂", "有时",
        "常常", "往往", "围绕", "涉及", "包含", "包括", "属于", "作为", "成为", "并且",
        "不仅", "共同", "互相", "彼此", "之间", "左右", "上下", "前后", "内外", "当中",
        "里面", "外面", "这边", "那边", "其他", "其余", "其它", "某某", "某人", "某个",
        "某些", "闲聊", "一阵", "一种", "群里", "聊天记录",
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
        "喜欢", "轻松", "整体", "互动", "氛围", "气氛", "状态", "话题", "愉快", "热闹", "自然",
    }
)

_SCOPE_ZH: dict[str, str] = {
    "private": "私聊",
    "group": "群聊",
    "personal": "个人",
    "unknown": "综合",
}

_ORDINAL_ZH: tuple[str, ...] = (
    "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
    "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
)

_BOT_SELF_GENERIC_NAMES = frozenset({"小助手", "助手", "机器人", "bot", "assistant", "ai助手"})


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

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z][A-Za-z0-9_-]{2,20}")
_CJK_PARTICLE_SPLIT_RE = re.compile(
    r"[的了着过吗呢吧啊呀哇哦嗯嘛啦呗哈把被向给让从将曾已正刚很太挺都就也还又再只仅跟和与及或但而却]"
)
_CJK_STOP_PHRASES_SORTED = tuple(
    sorted(
        (w for w in _CLUSTER_STOPWORDS if len(w) >= 2 and all("\u4e00" <= ch <= "\u9fff" for ch in w)),
        key=lambda s: (-len(s), s),
    )
)
_CJK_STOP_PHRASE_RE = re.compile(
    "|".join(re.escape(w) for w in _CJK_STOP_PHRASES_SORTED)
)
_CJK_LEAD_GLUE = frozenset(
    "去来看听吃喝买玩聊谈说问发做找用带帮请写画学练打开关进出在到对于为以按照当每各某本该此其我你他她它们有是会能要想不没别第"
)
_CJK_TAIL_GLUE = frozenset("中里内上下前后时间等类们者")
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


_NARRATIVE_BOILERPLATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "Bot 主动向 XX 发送：" / "Bot 主动给 XX 说："
    re.compile(
        r"^(?:bot|机器人|助手)\s*主动(?:向|给|对)\s*[^:：，,\n]{1,32}?\s*(?:发送|发消息|发去|说|留言|表示|汇报|分享)(?:了|说|道)?\s*[:：]?\s*",
        re.IGNORECASE,
    ),
    # "Bot 主动联系对方时说：" / "Bot 主动联系 XX 时说："
    re.compile(
        r"^(?:bot|机器人|助手)\s*主动(?:联系|私聊|找|问候)\s*[^:：，,\n]{0,24}?(?:时|后)?(?:说|表示|提到|写道|发消息说)?\s*[:：]\s*",
        re.IGNORECASE,
    ),
    # "Bot 在 2026-08-02 ...：" / "Bot 在 2026年8月2日...："
    re.compile(
        r"^(?:bot|机器人|助手)\s*在\s*(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)[^:：\n]{0,48}[:：]\s*",
        re.IGNORECASE,
    ),
    # "用户本轮图片视觉摘要：图片类型：" / "图片视觉摘要：" / "图片类型："
    re.compile(
        r"^(?:用户本轮)?(?:图片|图像|照片)?视觉摘要\s*[:：]\s*(?:图片类型\s*[:：]\s*)?",
        re.IGNORECASE,
    ),
    re.compile(r"^图片类型\s*[:：]\s*", re.IGNORECASE),
    # "我在 XX 群里看到/观察到/旁观了..."
    re.compile(
        r"^我在\s*[^:：，,\n]{1,32}?(?:群里|群聊里|群聊中|群中|频道里|房间里)\s*(?:看到|观察到|旁观了|注意到|听到|见到了|发现)(?:了)?\s*[:：，,]?\s*",
        re.IGNORECASE,
    ),
    # Generic fact/summary wrappers
    re.compile(r"^(?:事实|摘要|记录|对话摘要)\s*[:：]\s*", re.IGNORECASE),
)


def _strip_narrative_boilerplate(text: str) -> str:
    """Strip repetitive Bot/vision/group-observer boilerplate prefixes before truncation."""
    original = clean_text(text, 240)
    current = original
    for _ in range(3):
        prev = current
        current = _strip_leading_datetime(current)
        for pat in _NARRATIVE_BOILERPLATE_PATTERNS:
            candidate = pat.sub("", current, count=1).strip()
            if candidate:
                current = candidate
        if current == prev:
            break
    return current or original


def _compact_label(text: str, max_chars: int = 28) -> str:
    cleaned = _strip_narrative_boilerplate(text)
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
    known_terms: list[str] | tuple[str, ...] | None = None,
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
    if known_terms:
        # Preserve known structured topic/tag phrases intact before particle splitting
        for term in known_terms:
            if len(term) >= 2 and term in masked:
                tokens.append(term)
                masked = masked.replace(term, " ")
    # Break sentences on multi-char stopwords and structural particles instead of arbitrary 2-char edge slicing
    masked = _CJK_STOP_PHRASE_RE.sub(" ", masked)
    masked = _CJK_PARTICLE_SPLIT_RE.sub(" ", masked)
    blocked_frags = sliced_fragments or set()
    for match in _TOKEN_RE.findall(masked):
        if _is_technical_term(match) or match in blocked_frags:
            continue
        if all("\u4e00" <= ch <= "\u9fff" for ch in match):
            span = match
            while len(span) > 4 and span[0] in _CJK_LEAD_GLUE:
                span = span[1:]
            while len(span) > 4 and span[-1] in _CJK_TAIL_GLUE:
                span = span[:-1]
            # Keep natural 2-6 char CJK noun phrases intact; never blindly slice >4 char spans into 2-char edge scraps
            if 2 <= len(span) <= 6 and not _is_technical_term(span) and span not in blocked_frags:
                tokens.append(span)
        else:
            tokens.append(match)
    return tokens


def _scale_pca_coords(z_proj: Any, pca_scale: tuple[float, float, float]) -> Any:
    """Apply canonical smooth radial compression 1.22 * tanh(x / (scale * 1.15)) across SVD/incremental/probe."""
    np = _numpy()
    assert np is not None
    arr = np.asarray(z_proj, dtype=np.float32)
    single = arr.ndim == 1
    if single:
        arr = arr.reshape(1, -1)
    n_rows = int(arr.shape[0])
    out = np.zeros((n_rows, 3), dtype=np.float32)
    k3 = min(3, int(arr.shape[1]))
    for axis in range(k3):
        s = float(pca_scale[axis]) if axis < len(pca_scale) else 1.0
        if not math.isfinite(s) or s < 1e-6:
            s = 1.0
        out[:, axis] = _PCA_TANH_GAIN * np.tanh(arr[:, axis] / (s * _PCA_TANH_DIVISOR))
    return out[0] if single else out


def _pack_basis_blob(
    *,
    mean: Any,
    v_basis: Any,
    pca_scale: tuple[float, float, float],
    provider_id: str,
    dimension: int,
    cluster_z_centroids: Any = None,
) -> bytes:
    """Serialize projection basis (mean + V_basis + scale + optional 24D cluster centroids)."""
    np = _numpy()
    if np is None or mean is None or v_basis is None:
        return b""
    mean_f32 = np.ascontiguousarray(mean, dtype="<f4")
    v_f32 = np.ascontiguousarray(v_basis, dtype="<f4")
    rank = int(v_f32.shape[1]) if v_f32.ndim == 2 else 0
    centroids_bytes = b""
    num_clusters = 0
    if cluster_z_centroids is not None and rank > 0:
        c_arr = np.ascontiguousarray(cluster_z_centroids, dtype="<f4")
        if c_arr.ndim == 2 and int(c_arr.shape[1]) == rank and int(c_arr.shape[0]) > 0:
            num_clusters = int(c_arr.shape[0])
            centroids_bytes = c_arr.tobytes()
    header = json.dumps(
        {
            "v": 2 if num_clusters > 0 else 1,
            "provider_id": provider_id,
            "dimension": int(dimension),
            "rank": rank,
            "pca_scale": [float(s) for s in pca_scale],
            "num_clusters": num_clusters,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    raw = struct.pack("<I", len(header)) + header + mean_f32.tobytes() + v_f32.tobytes() + centroids_bytes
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
        num_clusters = int(header.get("num_clusters") or 0)
        c_offset = offset + mean_bytes + v_bytes
        c_bytes = num_clusters * rank * 4
        cluster_z_centroids = None
        if num_clusters > 0 and len(raw) >= c_offset + c_bytes:
            cluster_z_centroids = (
                np.frombuffer(raw, dtype="<f4", count=num_clusters * rank, offset=c_offset)
                .reshape((num_clusters, rank))
                .copy()
            )
        return {
            "provider_id": str(header.get("provider_id") or ""),
            "dimension": dim,
            "rank": rank,
            "mean": mean,
            "v_basis": v_basis,
            "pca_scale": pca_scale,
            "cluster_z_centroids": cluster_z_centroids,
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
            CREATE TABLE IF NOT EXISTS http_wire_cache (
                wire_key TEXT PRIMARY KEY,
                revision INTEGER NOT NULL,
                payload_gzip BLOB NOT NULL,
                raw_size INTEGER NOT NULL,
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
            conn.execute("DELETE FROM http_wire_cache")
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
        if getattr(self, "_closed", False):
            return None
        with self._lock:
            if getattr(self, "_closed", False):
                return None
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
        if getattr(self, "_closed", False):
            return None
        with self._lock:
            if getattr(self, "_closed", False):
                return None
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
                self._reset_corrupt_file()
                return None

    def get_latest_vector_entry(
        self, cache_key: str
    ) -> tuple[int, dict[str, Any], bytes, float] | None:
        if getattr(self, "_closed", False):
            return None
        with self._lock:
            if getattr(self, "_closed", False):
                return None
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

    @staticmethod
    def _prune_table(
        conn: sqlite3.Connection,
        table: str,
        key_col: str,
        max_entries: int = _SIDECAR_TABLE_MAX_ENTRIES,
    ) -> None:
        if table not in {"vector_projections", "graph_snapshots", "http_wire_cache"}:
            return
        if key_col not in {"cache_key", "wire_key"}:
            return
        limit = max(1, int(max_entries))
        conn.execute(
            f"""
            DELETE FROM {table}
            WHERE {key_col} IN (
                SELECT {key_col} FROM {table}
                ORDER BY updated_at DESC, rowid DESC
                LIMIT -1 OFFSET ?
            )
            """,
            (limit,),
        )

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
                self._prune_table(conn, "vector_projections", "cache_key")
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()

    def peek_graph_meta(self, cache_key: str) -> tuple[int, float] | None:
        """Read graph cache revision/timestamp without decompressing payload blobs (<0.5ms)."""
        if getattr(self, "_closed", False):
            return None
        with self._lock:
            if getattr(self, "_closed", False):
                return None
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
                self._reset_corrupt_file()
                return None

    def get_latest_graph_entry(self, cache_key: str) -> tuple[int, dict[str, Any], float] | None:
        if getattr(self, "_closed", False):
            return None
        with self._lock:
            if getattr(self, "_closed", False):
                return None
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
                self._prune_table(conn, "graph_snapshots", "cache_key")
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()

    def get_http_wire(self, wire_key: str, expected_revision: int) -> tuple[bytes, int] | None:
        """Read pre-compressed HTTP gzip bytes directly without JSON decode or re-compression."""
        if getattr(self, "_closed", False):
            return None
        with self._lock:
            if getattr(self, "_closed", False):
                return None
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT revision, payload_gzip, raw_size FROM http_wire_cache WHERE wire_key=?",
                    (wire_key,),
                ).fetchone()
                if row is None or int(row[0]) != int(expected_revision):
                    return None
                return bytes(row[1] or b""), int(row[2] or 0)
            except (sqlite3.DatabaseError, ValueError):
                self._reset_corrupt_file()
                return None

    def put_http_wire(self, wire_key: str, revision: int, payload_gzip: bytes, raw_size: int) -> None:
        if getattr(self, "_closed", False):
            return
        with self._lock:
            if getattr(self, "_closed", False):
                return
            try:
                conn = self._get_conn(create=True)
                if conn is None:
                    return
                conn.execute(
                    """
                    INSERT OR REPLACE INTO http_wire_cache(
                        wire_key, revision, payload_gzip, raw_size, updated_at
                    ) VALUES(?, ?, ?, ?, ?)
                    """,
                    (wire_key, int(revision), payload_gzip, int(raw_size), time.time()),
                )
                self._prune_table(conn, "http_wire_cache", "wire_key")
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()

    def clear_http_wire(self) -> None:
        with self._lock:
            if getattr(self, "_closed", False) or not self.cache_path.exists():
                return
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return
                conn.execute("DELETE FROM http_wire_cache")
                conn.commit()
            except sqlite3.DatabaseError:
                self._reset_corrupt_file()

    def clear(self) -> None:
        with self._lock:
            if getattr(self, "_closed", False) or not self.cache_path.exists():
                if not getattr(self, "_closed", False):
                    self.close(permanent=False)
                return
            try:
                conn = self._get_conn(create=False)
                if conn is None:
                    return
                conn.execute("DELETE FROM vector_projections")
                conn.execute("DELETE FROM graph_snapshots")
                conn.execute("DELETE FROM http_wire_cache")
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

        # Bounded LRU in-memory caches keyed by cache_key -> (revision, payload, basis_dict, updated_at)
        self._mem_lock = threading.RLock()
        self._vector_mem: OrderedDict[str, tuple[int, dict[str, Any], dict[str, Any] | None, float]] = OrderedDict()
        self._graph_mem: OrderedDict[str, tuple[int, dict[str, Any], float]] = OrderedDict()
        # Bounded LRU hot cache of pre-compressed HTTP gzip payloads: wire_key -> (revision, gzip_bytes, raw_size, updated_at)
        self._wire_mem: OrderedDict[str, tuple[int, bytes, int, float]] = OrderedDict()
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
        self._shutdown_atexit_cb: Callable[[], None] | None = None
        self._register_shutdown_callbacks()
        if service is not None:
            try:
                setattr(service, "_atlas_service_instance", self)
            except Exception:
                pass

    def _register_shutdown_callbacks(self) -> None:
        """Register weakref-guarded close/exit callbacks so Windows sidecar handles never leak."""
        weak_self = weakref.ref(self)

        def _shutdown_on_close() -> None:
            inst = weak_self()
            if inst is not None:
                inst.shutdown()

        register_close = getattr(self.store, "register_close_callback", None)
        if callable(register_close):
            try:
                register_close(_shutdown_on_close)
            except Exception:
                pass
        self._shutdown_atexit_cb = _shutdown_on_close
        try:
            atexit.register(_shutdown_on_close)
        except Exception:
            pass

    def _vector_mem_get(
        self, cache_key: str
    ) -> tuple[int, dict[str, Any], dict[str, Any] | None, float] | None:
        with self._mem_lock:
            entry = self._vector_mem.get(cache_key)
            if entry is not None:
                self._vector_mem.move_to_end(cache_key)
            return entry

    def _vector_mem_put(
        self,
        cache_key: str,
        entry: tuple[int, dict[str, Any], dict[str, Any] | None, float],
    ) -> None:
        with self._mem_lock:
            self._vector_mem[cache_key] = entry
            self._vector_mem.move_to_end(cache_key)
            while len(self._vector_mem) > _VECTOR_MEM_MAX_ENTRIES:
                self._vector_mem.popitem(last=False)

    def _graph_mem_get(
        self, cache_key: str
    ) -> tuple[int, dict[str, Any], float] | None:
        with self._mem_lock:
            entry = self._graph_mem.get(cache_key)
            if entry is not None:
                self._graph_mem.move_to_end(cache_key)
            return entry

    def _graph_mem_put(
        self,
        cache_key: str,
        entry: tuple[int, dict[str, Any], float],
    ) -> None:
        with self._mem_lock:
            self._graph_mem[cache_key] = entry
            self._graph_mem.move_to_end(cache_key)
            while len(self._graph_mem) > _GRAPH_MEM_MAX_ENTRIES:
                self._graph_mem.popitem(last=False)

    def shutdown(self) -> None:
        """Signal any background SWR tasks to stop cleanly and close sidecar cache handle."""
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
        cb = getattr(self, "_shutdown_atexit_cb", None)
        if cb is not None:
            self._shutdown_atexit_cb = None
            try:
                atexit.unregister(cb)
            except Exception:
                pass
        close_fn = getattr(self._sidecar, "close", None)
        if callable(close_fn):
            try:
                close_fn(permanent=True)
            except Exception:
                pass

    def invalidate_policy_cache(self) -> None:
        """Flush in-memory Atlas snapshot and disk HTTP wire caches so updated settings/entities take effect immediately."""
        with self._mem_lock:
            self._vector_mem.clear()
            self._graph_mem.clear()
            self._wire_mem.clear()
            self._overview_counts_cache = None
        clear_wire = getattr(self._sidecar, "clear_http_wire", None)
        if callable(clear_wire):
            try:
                clear_wire()
            except Exception:
                pass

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
        conn, release_conn = self._open_ro_conn_guarded()
        try:
            vec_rev, _kg_rev = self._read_revisions_sync(conn)
        finally:
            release_conn()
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
        entity_changed = self._entity_epoch(vec_rev) != self._entity_epoch(cached_rev)
        delta = abs(vec_rev - cached_rev)
        if entity_changed or delta >= policy.swr_vector_delta or (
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

    def _open_ro_conn_guarded(self) -> tuple[sqlite3.Connection, Callable[[], None]]:
        """Return ``(conn, release_fn)`` strictly read-only, preserving locks on shared fallbacks."""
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
                    if os.name != "nt":
                        conn.execute(f"PRAGMA mmap_size={max(0, int(policy.sqlite_mmap_size_bytes))}")
                except sqlite3.OperationalError:
                    pass
                return conn, conn.close
        if getattr(self.store, "_closing", False) or getattr(self.store, "_closed", False):
            raise RuntimeError("MemoryStore connection unavailable for AtlasService")
        getter = getattr(self.store, "_vector_read_connection", None)
        if callable(getter):
            conn, lock = getter()
            if lock is not None:
                lock.acquire()
                return conn, lock.release
            return conn, (lambda: None)
        conn = getattr(self.store, "_conn", None)
        if conn is None:
            raise RuntimeError("MemoryStore connection unavailable for AtlasService")
        store_lock = getattr(self.store, "_lock", None)
        if store_lock is not None:
            store_lock.acquire()
            return conn, store_lock.release
        return conn, (lambda: None)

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

    @staticmethod
    def _raw_revision(rev: int) -> int:
        return int(rev) % _ENTITY_REV_MULTIPLIER

    @staticmethod
    def _entity_epoch(rev: int) -> int:
        return int(rev) // _ENTITY_REV_MULTIPLIER

    @staticmethod
    def _hash_entity_salt(parts: tuple[Any, ...]) -> int:
        raw = "|".join(str(p) for p in parts).encode("utf-8", errors="replace")
        val = int.from_bytes(hashlib.blake2b(raw, digest_size=4).digest(), "big") & 0xFFFFF
        return val if val > 0 else 1

    def _read_entity_salts_sync(self, conn: sqlite3.Connection) -> tuple[int, int]:
        """Compute deterministic 20-bit salts tracking identities, person_weights, relationship_edges, and emotion_events."""
        buckets_rev: Any = 0
        buckets_nonzero = False
        try:
            row = conn.execute("SELECT revision FROM buckets_meta_revision WHERE singleton=1").fetchone()
            if row is not None:
                buckets_rev = int(row[0] or 0)
                buckets_nonzero = buckets_rev != 0
        except sqlite3.OperationalError:
            id_sig = (0, "", 0)
            rel_sig = (0, "", 0)
            try:
                r = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(MAX(rowid), 0) FROM identities"
                ).fetchone()
                if r is not None:
                    id_sig = (int(r[0] or 0), str(r[1] or ""), int(r[2] or 0))
            except sqlite3.OperationalError:
                pass
            try:
                r = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(MAX(rowid), 0) FROM relationship_edges"
                ).fetchone()
                if r is not None:
                    rel_sig = (int(r[0] or 0), str(r[1] or ""), int(r[2] or 0))
            except sqlite3.OperationalError:
                pass
            buckets_rev = (id_sig, rel_sig)
            buckets_nonzero = bool(id_sig[0] or rel_sig[0])

        pw_sig: tuple[Any, ...] = (0,)
        pw_nonzero = False
        try:
            row = conn.execute(
                """
                SELECT COUNT(*),
                       COUNT(DISTINCT bot_id),
                       COALESCE(MIN(bot_id), ''),
                       COALESCE(MAX(bot_id), ''),
                       COALESCE(SUM(weight), 0),
                       COALESCE(SUM(correction), 0),
                       COALESCE(SUM(
                           CASE band
                               WHEN 'imprint' THEN 100003
                               WHEN 'close' THEN 10007
                               WHEN 'familiar' THEN 1009
                               WHEN 'known' THEN 101
                               ELSE 1
                           END
                       ), 0),
                       COALESCE(MAX(updated_at), ''),
                       COALESCE(MAX(rowid), 0)
                FROM person_weights
                """
            ).fetchone()
            if row is not None:
                pw_sig = tuple(row)
                pw_nonzero = int(row[0] or 0) > 0
        except sqlite3.OperationalError:
            pass

        emo_sig: tuple[Any, ...] = (0,)
        emo_nonzero = False
        try:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(revision), 0), COALESCE(MAX(occurred_at), ''), COALESCE(MAX(rowid), 0) "
                "FROM emotion_events"
            ).fetchone()
            if row is not None:
                emo_sig = tuple(row)
                emo_nonzero = int(row[0] or 0) > 0
        except sqlite3.OperationalError:
            pass

        vec_salt = self._hash_entity_salt(("v", buckets_rev, emo_sig)) if (buckets_nonzero or emo_nonzero) else 0
        graph_salt = self._hash_entity_salt(("g", buckets_rev, pw_sig)) if (buckets_nonzero or pw_nonzero) else 0
        return vec_salt, graph_salt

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
        vec_salt, graph_salt = self._read_entity_salts_sync(conn)
        composite_vec = (max(0, vec_rev) % _ENTITY_REV_MULTIPLIER) + vec_salt * _ENTITY_REV_MULTIPLIER
        composite_kg = (max(0, kg_rev) % _ENTITY_REV_MULTIPLIER) + graph_salt * _ENTITY_REV_MULTIPLIER
        return composite_vec, composite_kg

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
        conn, release_conn = self._open_ro_conn_guarded()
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
            release_conn()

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
                    conn, release_conn = self._open_ro_conn_guarded()
                    try:
                        live_rev, _kg = self._read_revisions_sync(conn)
                    finally:
                        release_conn()
                    cur = self._vector_mem_get(cache_key)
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
                        self._vector_mem_put(cache_key, (live_rev, payload, basis_dict, time.time()))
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
                conn, release_conn = self._open_ro_conn_guarded()
                try:
                    _vec_rev, live_kg_rev = self._read_revisions_sync(conn)
                    cur = self._graph_mem_get(cache_key)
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
                    release_conn()
                self._sidecar.put_graph(cache_key, live_kg_rev, payload)
                self._graph_mem_put(cache_key, (live_kg_rev, payload, time.time()))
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
        bot_clean = self._normalize_bot_filter(bot_id)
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

        conn, release_conn = self._open_ro_conn_guarded()
        try:
            vec_rev, _kg_rev = self._read_revisions_sync(conn)
        finally:
            release_conn()

        if not force_rebuild:
            cached_rev: int | None = None
            cached_payload: dict[str, Any] | None = None
            cached_basis: dict[str, Any] | None = None
            cached_updated_at = 0.0

            mem_hit = self._vector_mem_get(cache_key)
            if mem_hit is not None:
                cached_rev, cached_payload, cached_basis, cached_updated_at = mem_hit

            # Fast not-modified check straight from SQLite metadata (zero blob decompression!)
            if cached_payload is None and known_revision is not None and policy_matches:
                meta = self._sidecar.peek_vector_meta(cache_key)
                if meta is not None:
                    disk_rev, disk_updated_at, _disk_prov = meta
                    entity_changed = self._entity_epoch(vec_rev) != self._entity_epoch(disk_rev)
                    delta = abs(vec_rev - disk_rev)
                    if (
                        not entity_changed
                        and int(known_revision) == int(disk_rev)
                        and (delta == 0 or allow_stale)
                    ):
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
                    self._vector_mem_put(cache_key, (d_rev, d_payload, d_basis, d_updated_at))
                    cached_rev, cached_payload, cached_basis, cached_updated_at = d_rev, d_payload, d_basis, d_updated_at
                elif allow_stale and known_revision is None:
                    # Seamless first-boot adoption of pre-tier-scoped legacy sidecar snapshots
                    legacy_disk = self._sidecar.get_latest_vector_entry(legacy_cache_key)
                    if legacy_disk is not None:
                        l_rev, l_payload, l_basis_blob, l_updated_at = legacy_disk
                        if not self._vector_entry_needs_tier_resync(l_payload, policy):
                            l_basis = _unpack_basis_blob(l_basis_blob)
                            self._vector_mem_put(cache_key, (l_rev, l_payload, l_basis, l_updated_at))
                            cached_rev, cached_payload, cached_basis, cached_updated_at = l_rev, l_payload, l_basis, l_updated_at

            if cached_payload is not None and cached_rev is not None:
                if "geo_index" not in cached_payload or "geo_name_index" not in cached_payload:
                    cached_ids = (cached_payload.get("columns") or {}).get("id") or []
                    if cached_ids:
                        g_conn, g_release = self._open_ro_conn_guarded()
                        try:
                            bf_geo_idx, bf_geo_name_idx = backfill_geo_indexes_from_conn(g_conn, cached_ids)
                        finally:
                            g_release()
                    else:
                        bf_geo_idx, bf_geo_name_idx = {}, {}
                    cached_payload = dict(cached_payload)
                    cached_payload["geo_index"] = bf_geo_idx
                    cached_payload["geo_name_index"] = bf_geo_name_idx
                    self._vector_mem_put(cache_key, (cached_rev, cached_payload, cached_basis, cached_updated_at))
                entity_changed = self._entity_epoch(vec_rev) != self._entity_epoch(cached_rev)
                delta = abs(vec_rev - cached_rev)
                needs_tier_resync = self._vector_entry_needs_tier_resync(cached_payload, policy)

                if not entity_changed and ((delta == 0 and not needs_tier_resync) or allow_stale):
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
                cached = self._vector_mem_get(cache_key)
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
                self._vector_mem_put(cache_key, (vec_rev, payload, basis_dict, time.time()))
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
        out["geo_index"] = stored.get("geo_index") if isinstance(stored.get("geo_index"), dict) else {}
        out["geo_name_index"] = (
            stored.get("geo_name_index") if isinstance(stored.get("geo_name_index"), dict) else {}
        )
        out["columns"] = active_cols
        raw_clusters = stored.get("clusters")
        if isinstance(raw_clusters, list) and raw_clusters:
            known_person_names = tuple(
                str(p.get("name") or "").strip()
                for p in (stored.get("person_dict") or ())
                if isinstance(p, dict) and str(p.get("name") or "").strip()
            )
            clean_clusters: list[dict[str, Any]] = []
            seen_labels: set[str] = set()
            changed = False
            for idx, cl in enumerate(raw_clusters):
                if not isinstance(cl, dict):
                    clean_clusters.append(cl)
                    continue
                orig_lbl = str(cl.get("label") or "")
                dom_type = str(cl.get("dominant_type") or "")
                dom_scope = str(cl.get("dominant_scope") or "")
                zh_type = MEMORY_TYPE_ZH.get(dom_type)
                fb_base = zh_type if zh_type else _FALLBACK_CLUSTER_TITLES[idx % len(_FALLBACK_CLUSTER_TITLES)]
                fb = f"{fb_base}星团"
                clean_lbl = _humanize_cluster_label(orig_lbl, fallback=fb, known_names=known_person_names)
                if clean_lbl in seen_labels:
                    kws = [str(k).strip() for k in (cl.get("keywords") or ()) if str(k).strip()]
                    clean_lbl = self._disambiguate_cluster_label(
                        base_label=clean_lbl,
                        keywords=kws,
                        dom_scope=dom_scope,
                        dom_type=dom_type,
                        fallback_idx=idx,
                        used_labels=seen_labels,
                        known_names=known_person_names,
                    )
                seen_labels.add(clean_lbl)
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
        raw_expected_rev = self._raw_revision(expected_rev)
        try:
            best_corpus = None
            best_count = 0
            for key, corpus in corpus_cache.items():
                c_rev = getattr(corpus, "corpus_revision", None)
                if c_rev is None or int(c_rev) != raw_expected_rev:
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

    @staticmethod
    def _normalize_bot_filter(bot_id: str) -> str:
        cleaned = clean_text(bot_id, 120)
        return "" if cleaned == "__all__" else cleaned

    @staticmethod
    def _bot_ownership_where(bot_id: str, alias: str = "") -> tuple[str, list[Any]]:
        """Match memories owned by bot_id via owner_bot_id column or metadata fallback when column is empty."""
        prefix = f"{alias}." if alias else ""
        if bot_id == "__empty__":
            return (
                f"(COALESCE({prefix}owner_bot_id, '') = '' "
                f"AND (NOT json_valid({prefix}metadata) OR COALESCE("
                f"NULLIF(CAST(COALESCE(json_extract({prefix}metadata, '$.owner_bot_id'), '') AS TEXT), ''), "
                f"CAST(COALESCE(json_extract({prefix}metadata, '$.bot_id'), '') AS TEXT)"
                f") = ''))",
                [],
            )
        return (
            f"({prefix}owner_bot_id = ? "
            f"OR (COALESCE({prefix}owner_bot_id, '') = '' "
            f"AND json_valid({prefix}metadata) "
            f"AND COALESCE("
            f"NULLIF(CAST(COALESCE(json_extract({prefix}metadata, '$.owner_bot_id'), '') AS TEXT), ''), "
            f"CAST(COALESCE(json_extract({prefix}metadata, '$.bot_id'), '') AS TEXT)"
            f") = ?))",
            [bot_id, bot_id],
        )

    @staticmethod
    def _scope_where(scope: str, alias: str = "") -> tuple[str, list[Any]]:
        """Match scope column cleanly, falling back to metadata.scope only when column is empty/unknown."""
        prefix = f"{alias}." if alias else ""
        if scope == "unknown":
            return f"LOWER(COALESCE({prefix}scope, '')) IN ('', 'unknown')", []
        return (
            f"(LOWER({prefix}scope) = ? "
            f"OR (LOWER(COALESCE({prefix}scope, '')) IN ('', 'unknown') "
            f"AND json_valid({prefix}metadata) "
            f"AND LOWER(CAST(COALESCE(json_extract({prefix}metadata, '$.scope'), '') AS TEXT)) = ?))",
            [scope, scope],
        )

    @staticmethod
    def _meta_effective_bot_id(raw_meta_str: Any) -> str:
        if not raw_meta_str or raw_meta_str == "{}":
            return ""
        text = str(raw_meta_str)
        if "bot_id" not in text:
            return ""
        parsed = json_loads(text, {})
        if not isinstance(parsed, dict):
            return ""
        return clean_text(parsed.get("owner_bot_id") or parsed.get("bot_id") or "", 120)

    def _find_truly_unembedded_ids_sync(
        self,
        conn: sqlite3.Connection,
        candidate_ids: set[str],
    ) -> list[str]:
        """Return sorted IDs from candidate_ids that have NO row in memory_embeddings at all."""
        if not candidate_ids:
            return []
        if not self._table_exists(conn, "memory_embeddings"):
            return sorted(candidate_ids)
        embedded_any: set[str] = set()
        cand_list = sorted(candidate_ids)
        chunk_size = 400
        for start in range(0, len(cand_list), chunk_size):
            batch = cand_list[start : start + chunk_size]
            marks = ",".join("?" for _ in batch)
            try:
                for row in conn.execute(
                    f"SELECT DISTINCT memory_id FROM memory_embeddings WHERE memory_id IN ({marks})",
                    batch,
                ):
                    embedded_any.add(str(row[0] or ""))
            except sqlite3.OperationalError:
                return []
        return [mid for mid in cand_list if mid not in embedded_any]

    def _load_memory_metadata_sync(
        self,
        conn: sqlite3.Connection,
        *,
        scope: str,
        bot_id: str,
        include_archived: bool,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], dict[str, int]]:
        """Load compact scalar metadata, linked topics, and emotion flags read-only."""
        bot_filter = self._normalize_bot_filter(bot_id)
        where = [
            "validity_status NOT IN ('deleted', 'quarantined')",
            "COALESCE(LOWER(review_status), 'auto') != 'pending'",
            "COALESCE(LOWER(visibility), 'public') != 'internal'",
            self._recallable_memory_sql(conn),
        ]
        params: list[Any] = []
        if not include_archived:
            where.append("validity_status = 'active'")
            where.append("lifecycle != 'archived'")
        where.append("COALESCE(LOWER(sensitivity), 'internal') != 'restricted'")
        if scope:
            scope_clause, scope_params = self._scope_where(scope)
            where.append(scope_clause)
            params.extend(scope_params)
        if bot_filter:
            bot_clause, bot_params = self._bot_ownership_where(bot_filter)
            where.append(bot_clause)
            params.extend(bot_params)

        sql = (
            "SELECT id, memory_type, scope, session_id, group_id, subject_id, subject_name, "
            "owner_bot_id, durability, importance, salience, validity_status, lifecycle, "
            "occurred_at, created_at, tags, content, metadata "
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
                tags = (
                    [
                        clean_text(redact_sensitive_text(t), 40)
                        for t in raw_tags
                        if clean_text(t, 40)
                    ]
                    if isinstance(raw_tags, list)
                    else []
                )
            raw_meta_str = row["metadata"]
            raw_meta: dict[str, Any] = {}
            if (
                raw_meta_str
                and raw_meta_str != "{}"
                and (
                    "bot_id" in raw_meta_str
                    or "geo_" in raw_meta_str
                    or '"scope"' in raw_meta_str
                )
            ):
                parsed_meta = json_loads(raw_meta_str, {})
                if isinstance(parsed_meta, dict):
                    raw_meta = parsed_meta
            eff_owner_bot = clean_text(row["owner_bot_id"], 120)
            if not eff_owner_bot and raw_meta:
                eff_owner_bot = clean_text(raw_meta.get("owner_bot_id") or raw_meta.get("bot_id") or "", 120)
            eff_scope = clean_text(row["scope"], 40).lower()
            if (not eff_scope or eff_scope == "unknown") and raw_meta:
                meta_scope = clean_text(raw_meta.get("scope"), 40).lower()
                if meta_scope in {"private", "group", "personal"}:
                    eff_scope = meta_scope
            geo_hints: list[str] = []
            if raw_meta:
                for gk in ("geo_city", "geo_place_name", "geo_room_name"):
                    gv = clean_text(raw_meta.get(gk), 48)
                    if gv and gv not in geo_hints:
                        geo_hints.append(gv)
            ts = parse_iso_timestamp(row["occurred_at"]) or parse_iso_timestamp(row["created_at"]) or 0.0
            safe_content = redact_sensitive_text(str(row["content"] or ""))
            geo_place_id, geo_place_name, geo_city = extract_geo_fields(raw_meta)
            meta_map[mid] = {
                "id": mid,
                "memory_type": clean_text(row["memory_type"], 60) or "fact",
                "scope": eff_scope or "unknown",
                "session_id": clean_text(row["session_id"], 160),
                "group_id": clean_text(row["group_id"], 120),
                "subject_id": clean_text(row["subject_id"], 120),
                "subject_name": clean_text(redact_sensitive_text(row["subject_name"]), 60),
                "owner_bot_id": eff_owner_bot,
                "durability": clean_text(row["durability"], 20).lower() or "normal",
                "importance": float(row["importance"] or 0.3),
                "salience": float(row["salience"] or 0.3),
                "archived": 1 if (row["validity_status"] == "archived" or row["lifecycle"] == "archived") else 0,
                "ts": int(ts) if ts > 0 else 0,
                "tags": tags[:10],
                "geo_hints": geo_hints,
                "geo_place_id": geo_place_id,
                "geo_place_name": geo_place_name,
                "geo_city": geo_city,
                "label": _compact_label(safe_content, 28),
                "content_snippet": clean_text(safe_content, 160),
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
                    ORDER BY ke.updated_at DESC
                    LIMIT ?
                    """,
                    (ATLAS_TOPIC_EDGE_SCAN_LIMIT,),
                ):
                    mid = str(row[0] or "")
                    lbl = clean_text(redact_sensitive_text(row[1]), 40)
                    if mid in meta_map and lbl and len(topic_map[mid]) < 6:
                        topic_map[mid].append(lbl)
            except sqlite3.OperationalError:
                pass

        # Map session_id / approximate timestamp -> emotion flag from emotion_events
        emotion_by_session: dict[str, list[tuple[int, int]]] = defaultdict(list)
        if meta_map and self._table_exists(conn, "emotion_events"):
            try:
                for row in conn.execute(
                    """
                    SELECT session_id, event_type, occurred_at, created_at
                    FROM emotion_events
                    ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) DESC
                    LIMIT ?
                    """,
                    (ATLAS_EMOTION_EVENT_SCAN_LIMIT,),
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
        conn, release_conn = self._open_ro_conn_guarded()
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

            unembedded_ids: list[str] = []
            if ids and not provider_id and len(ids) < len(allowed_ids):
                missing_candidates = allowed_ids.difference(ids)
                if missing_candidates:
                    unembedded_ids = self._find_truly_unembedded_ids_sync(conn, missing_candidates)
        finally:
            release_conn()

        np = _numpy()
        # Fallback when there are zero embeddings or NumPy is unavailable
        if not ids or matrix is None or np is None:
            self._set_progress("computing_svd", 55, "生成轻量主题语义布局")
            layout_ids = (ids + unembedded_ids) if ids else sorted(allowed_ids)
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

        # Check whether true incremental projection can reuse prior SVD basis & cluster centroids (<30ms)
        n = len(ids)
        prev_payload: dict[str, Any] | None = None
        prev_basis: dict[str, Any] | None = None
        prev_blob = b""
        if not force_rebuild and n >= 8:
            with self._mem_lock:
                mem_prev = self._vector_mem.get(cache_key)
                if mem_prev is not None:
                    prev_payload = mem_prev[1]
                    prev_basis = mem_prev[2]
            if prev_payload is None or prev_basis is None:
                prev_disk = self._sidecar.get_latest_vector_any_revision(cache_key)
                if prev_disk is not None:
                    _prev_rev, prev_payload, prev_blob = prev_disk
                    prev_basis = _unpack_basis_blob(prev_blob)

        basis_dict: dict[str, Any] | None = None
        basis_blob = b""
        reused_basis = False

        self._set_progress("computing_svd", 38, f"计算高维语义投影（{n} 条）")

        if prev_payload is not None and prev_basis is not None and n >= 8:
            prev_ids = (prev_payload.get("columns") or {}).get("id") or []
            if (
                prev_basis.get("dimension") == chosen_dim
                and prev_basis.get("provider_id") == chosen_provider
                and prev_ids
            ):
                target_id_set = set(ids)
                if unembedded_ids:
                    target_id_set.update(unembedded_ids)
                diff_count = len(target_id_set.symmetric_difference(prev_ids))
                if 0 < diff_count <= max(20, int(0.05 * len(prev_ids))):
                    # Fast path: true incremental projection (<30ms) preserving stable cluster IDs & coordinates
                    inc_payload = self._incremental_vector_update_sync(
                        vec_rev=vec_rev,
                        ids=ids,
                        unembedded_ids=unembedded_ids,
                        matrix=matrix,
                        prev_payload=prev_payload,
                        prev_basis=prev_basis,
                        meta_map=meta_map,
                        topic_map=topic_map,
                        emotion_flags=emotion_flags,
                        identity_names=identity_names,
                        provider_id=chosen_provider,
                        dimension=chosen_dim,
                        sampled_total=total_eligible,
                        truncated=truncated,
                        max_links=active_policy.max_knn_links,
                    )
                    if inc_payload is not None:
                        if not prev_blob:
                            prev_blob = _pack_basis_blob(
                                mean=prev_basis["mean"],
                                v_basis=prev_basis["v_basis"],
                                pca_scale=prev_basis["pca_scale"],
                                provider_id=chosen_provider,
                                dimension=chosen_dim,
                                cluster_z_centroids=prev_basis.get("cluster_z_centroids"),
                            )
                        return inc_payload, prev_blob, prev_basis

                    # Legacy v1 basis fallback (without stored cluster centroids): reuse SVD basis with unified tanh scaling
                    mean = prev_basis["mean"]
                    v_basis = prev_basis["v_basis"]
                    pca_scale = prev_basis["pca_scale"]
                    if owned_matrix and getattr(matrix, "flags", None) and matrix.flags.writeable:
                        matrix -= mean
                        z_proj = matrix @ v_basis
                    else:
                        z_proj = (matrix - mean) @ v_basis
                    pca_coords = _scale_pca_coords(z_proj, pca_scale)
                    basis_dict = dict(prev_basis)
                    basis_blob = prev_blob
                    reused_basis = True

        if not reused_basis:
            pca_coords, z_proj, mean, v_basis, pca_scale = self._randomized_svd_projection(
                matrix,
                power_iters=active_policy.svd_power_iters,
                in_place_ok=bool(owned_matrix and getattr(matrix, "flags", None) and matrix.flags.writeable),
            )
            basis_dict = {
                "provider_id": chosen_provider,
                "dimension": chosen_dim,
                "rank": int(v_basis.shape[1]) if v_basis is not None and v_basis.ndim == 2 else 0,
                "mean": mean,
                "v_basis": v_basis,
                "pca_scale": pca_scale,
                "cluster_z_centroids": None,
            }

        self._set_progress("refining_manifold", 62, "构建语义近邻图与星系聚簇")
        knn_idx, knn_sim = self._compute_24d_knn(z_proj, k=min(10, max(1, n - 1)))
        cluster_ids = self._label_propagation_clusters(
            n,
            knn_idx,
            knn_sim,
            max_clusters=active_policy.max_clusters,
            z_proj=z_proj,
        )
        cluster_z_centroids = self._compute_cluster_z_centroids(z_proj, cluster_ids)
        assert basis_dict is not None
        basis_dict["cluster_z_centroids"] = cluster_z_centroids
        basis_blob = _pack_basis_blob(
            mean=basis_dict["mean"],
            v_basis=basis_dict["v_basis"],
            pca_scale=basis_dict["pca_scale"],
            provider_id=chosen_provider,
            dimension=chosen_dim,
            cluster_z_centroids=cluster_z_centroids,
        )
        manifold_coords, galaxy_meta = self._layout_galaxy_manifold_3d_with_meta(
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
            galaxy_meta=galaxy_meta,
            z_proj=z_proj,
        )

        out_ids = ids
        out_manifold = manifold_coords.tolist()
        out_pca = pca_coords.tolist()
        out_cluster_ids = cluster_ids
        out_clusters = clusters
        out_links = knn_links
        if unembedded_ids and clusters:
            (
                out_ids,
                out_manifold,
                out_pca,
                out_cluster_ids,
                out_clusters,
                out_links,
            ) = self._attach_unembedded_stars_to_clusters(
                embedded_ids=ids,
                unembedded_ids=unembedded_ids,
                embedded_manifold_coords=out_manifold,
                embedded_pca_coords=out_pca,
                embedded_cluster_ids=cluster_ids,
                clusters=clusters,
                knn_links=knn_links,
                meta_map=meta_map,
                topic_map=topic_map,
                max_links=active_policy.max_knn_links,
            )

        payload = self._assemble_vector_payload(
            vec_rev=vec_rev,
            ids=out_ids,
            manifold_coords=out_manifold,
            pca_coords=out_pca,
            cluster_ids=out_cluster_ids,
            clusters=out_clusters,
            knn_links=out_links,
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
    def _pick_unembedded_cluster_id(
        *,
        mid: str,
        meta_map: dict[str, dict[str, Any]],
        topic_map: dict[str, list[str]],
        ordered_cids: list[int],
        cluster_by_id: dict[int, dict[str, Any]],
        cluster_keywords: dict[int, set[str]],
        cluster_tags: dict[int, set[str]],
        cluster_subjects: dict[int, set[str]],
        cluster_types: dict[int, set[str]],
    ) -> tuple[int, float]:
        """Deterministically choose the best host cluster for a pending-embedding memory."""
        info = meta_map.get(mid) or {}
        mid_topics = {t.lower() for t in (topic_map.get(mid) or ()) if t and not _is_technical_term(t)}
        mid_tags = {t.lower() for t in (info.get("tags") or ()) if t and not _is_technical_term(t)}
        mid_geo = {g.lower() for g in (info.get("geo_hints") or ()) if g}
        mid_labels = mid_topics | mid_tags | mid_geo
        mid_tokens = {
            t.lower()
            for t in _extract_tokens(f"{info.get('label') or ''} {info.get('content_snippet') or ''}")
            if t
        }
        mid_terms = mid_labels | mid_tokens
        mid_subj = str(info.get("subject_id") or "")
        mid_scope = str(info.get("scope") or "unknown")
        mid_type = str(info.get("memory_type") or "fact")

        best_cid = ordered_cids[0]
        best_score = -1.0
        best_size = -1
        for cid in ordered_cids:
            cl = cluster_by_id[cid]
            sc = 0.0
            if mid_labels:
                tag_overlap = len(mid_labels & cluster_tags.get(cid, set()))
                if tag_overlap:
                    sc += tag_overlap * 3.5
            if mid_terms:
                kw_overlap = len(mid_terms & cluster_keywords.get(cid, set()))
                if kw_overlap:
                    sc += kw_overlap * 2.0
            if mid_subj and mid_subj in cluster_subjects.get(cid, set()):
                sc += 2.0
            if mid_scope and mid_scope != "unknown" and mid_scope == str(cl.get("dominant_scope") or ""):
                sc += 1.0
            if mid_type and (
                mid_type == str(cl.get("dominant_type") or "")
                or mid_type in cluster_types.get(cid, set())
            ):
                sc += 0.5
            c_size = int(cl.get("count") or 0)
            if sc > best_score or (sc == best_score and (c_size > best_size or (c_size == best_size and cid < best_cid))):
                best_score = sc
                best_size = c_size
                best_cid = cid

        if best_score <= 0.0 and len(ordered_cids) > 1:
            slot = int.from_bytes(hashlib.blake2b(mid.encode("utf-8"), digest_size=2).digest(), "big") % len(ordered_cids)
            best_cid = ordered_cids[slot]
            best_score = 0.0
        return best_cid, max(0.0, best_score)

    def _attach_unembedded_stars_to_clusters(
        self,
        *,
        embedded_ids: list[str],
        unembedded_ids: list[str],
        embedded_manifold_coords: list[list[float]],
        embedded_pca_coords: list[list[float]],
        embedded_cluster_ids: list[int],
        clusters: list[dict[str, Any]],
        knn_links: list[list[Any]],
        meta_map: dict[str, dict[str, Any]],
        topic_map: dict[str, list[str]],
        max_links: int,
    ) -> tuple[
        list[str],
        list[list[float]],
        list[list[float]],
        list[int],
        list[dict[str, Any]],
        list[list[Any]],
    ]:
        """Attach pending-embedding memories onto existing embedding galaxies without altering SVD basis."""
        ordered_cids: list[int] = []
        cluster_by_id: dict[int, dict[str, Any]] = {}
        cluster_keywords: dict[int, set[str]] = {}
        cluster_tags: dict[int, set[str]] = {}
        cluster_subjects: dict[int, set[str]] = {}
        cluster_types: dict[int, set[str]] = {}
        cluster_sample_slots: dict[int, list[int]] = {}

        for idx, cl in enumerate(clusters):
            if not isinstance(cl, dict):
                continue
            cid = int(cl.get("id", idx))
            cl_copy = dict(cl)
            ordered_cids.append(cid)
            cluster_by_id[cid] = cl_copy
            kws: set[str] = set()
            for raw_k in list(cl_copy.get("keywords") or ()) + list(cl_copy.get("top_tags") or ()):
                cleaned_k = clean_text(raw_k, 48).lower()
                if cleaned_k:
                    kws.add(cleaned_k)
            for tok in _extract_tokens(str(cl_copy.get("label") or "")):
                if tok:
                    kws.add(tok.lower())
            cluster_keywords[cid] = kws
            cluster_tags[cid] = set(kws)
            cluster_subjects[cid] = set()
            cluster_types[cid] = set()
            cluster_sample_slots[cid] = []

        if not ordered_cids:
            return (
                embedded_ids,
                embedded_manifold_coords,
                embedded_pca_coords,
                embedded_cluster_ids,
                clusters,
                knn_links,
            )

        pca_sums: dict[int, list[float]] = {cid: [0.0, 0.0, 0.0, 0.0] for cid in ordered_cids}
        for slot, mid in enumerate(embedded_ids):
            cid = int(embedded_cluster_ids[slot])
            if cid not in cluster_by_id:
                continue
            samples = cluster_sample_slots[cid]
            if len(samples) < 64:
                samples.append(slot)
                info = meta_map.get(mid) or {}
                for t in topic_map.get(mid) or ():
                    if t and not _is_technical_term(t):
                        cluster_tags[cid].add(t.lower())
                for t in info.get("tags") or ():
                    if t and not _is_technical_term(t):
                        cluster_tags[cid].add(t.lower())
                for g in info.get("geo_hints") or ():
                    if g:
                        cluster_tags[cid].add(g.lower())
                sid = str(info.get("subject_id") or "")
                if sid:
                    cluster_subjects[cid].add(sid)
                mtype = str(info.get("memory_type") or "")
                if mtype:
                    cluster_types[cid].add(mtype)
                if len(samples) <= 32:
                    pc = embedded_pca_coords[slot]
                    acc = pca_sums[cid]
                    acc[0] += float(pc[0])
                    acc[1] += float(pc[1])
                    acc[2] += float(pc[2])
                    acc[3] += 1.0

        pca_centers: dict[int, tuple[float, float, float]] = {}
        for cid, acc in pca_sums.items():
            cnt = acc[3]
            if cnt > 0.0:
                pca_centers[cid] = (acc[0] / cnt, acc[1] / cnt, acc[2] / cnt)
            else:
                pca_centers[cid] = (0.0, 0.0, 0.0)

        out_ids = list(embedded_ids)
        out_manifold = list(embedded_manifold_coords)
        out_pca = list(embedded_pca_coords)
        out_cluster_ids = list(embedded_cluster_ids)
        out_links = list(knn_links)
        total_n = len(out_ids) + len(unembedded_ids)
        link_cap = min(max(200, int(max_links)), total_n * 3)

        for mid in unembedded_ids:
            best_cid, best_score = self._pick_unembedded_cluster_id(
                mid=mid,
                meta_map=meta_map,
                topic_map=topic_map,
                ordered_cids=ordered_cids,
                cluster_by_id=cluster_by_id,
                cluster_keywords=cluster_keywords,
                cluster_tags=cluster_tags,
                cluster_subjects=cluster_subjects,
                cluster_types=cluster_types,
            )
            cl = cluster_by_id[best_cid]
            ux, uy, uz = _deterministic_unit_vec(mid)
            sim_hint = 0.58 if best_score >= 3.0 else (0.42 if best_score > 0.0 else 0.28)
            mx, my, mz = place_incremental_star_in_galaxy(
                star_id=mid,
                sim_val=sim_hint,
                pca_delta=(ux * 0.2, uy * 0.2, uz * 0.2),
                cluster_meta=cl,
            )
            pcx, pcy, pcz = pca_centers.get(best_cid, (0.0, 0.0, 0.0))
            px = round(max(-1.2, min(1.2, pcx + ux * 0.14)), 3)
            py = round(max(-1.2, min(1.2, pcy + uy * 0.14)), 3)
            pz = round(max(-1.2, min(1.2, pcz + uz * 0.14)), 3)

            new_slot = len(out_ids)
            out_ids.append(mid)
            out_manifold.append([mx, my, mz])
            out_pca.append([px, py, pz])
            out_cluster_ids.append(best_cid)
            cl["count"] = int(cl.get("count") or 0) + 1

            peers = cluster_sample_slots.get(best_cid)
            if peers and len(out_links) < link_cap:
                best_peer = min(
                    peers[:16],
                    key=lambda pi: (
                        (float(embedded_manifold_coords[pi][0]) - mx) ** 2
                        + (float(embedded_manifold_coords[pi][1]) - my) ** 2
                        + (float(embedded_manifold_coords[pi][2]) - mz) ** 2
                    ),
                )
                out_links.append([best_peer, new_slot, 0.55] if best_peer < new_slot else [new_slot, best_peer, 0.55])

        updated_clusters = [cluster_by_id[cid] for cid in ordered_cids]
        return out_ids, out_manifold, out_pca, out_cluster_ids, updated_clusters, out_links

    @staticmethod
    def _compute_cluster_z_centroids(z_proj: Any, cluster_ids: list[int]) -> Any:
        """Compute L2-normalized 24D cluster centroids ordered by cluster ID 0..C-1."""
        np = _numpy()
        if np is None or z_proj is None or not cluster_ids:
            return None
        rank = int(z_proj.shape[1]) if getattr(z_proj, "ndim", 0) == 2 else 0
        if rank <= 0:
            return None
        num_c = max(cluster_ids) + 1
        norms = np.linalg.norm(z_proj, axis=1, keepdims=True)
        norms = np.where(norms > 1e-6, norms, 1.0)
        z_norm = z_proj / norms
        centroids = np.zeros((num_c, rank), dtype=np.float32)
        members_by_cid: dict[int, list[int]] = defaultdict(list)
        for idx, cid in enumerate(cluster_ids):
            members_by_cid[cid].append(idx)
        for cid in range(num_c):
            idxs = members_by_cid.get(cid)
            if not idxs:
                continue
            mu = z_norm[np.asarray(idxs, dtype=np.int32)].mean(axis=0)
            mu_norm = float(np.linalg.norm(mu))
            centroids[cid] = (mu / mu_norm) if mu_norm > 1e-6 else mu
        return centroids

    def _incremental_vector_update_sync(
        self,
        *,
        vec_rev: int,
        ids: list[str],
        unembedded_ids: list[str] = (),
        matrix: Any,
        prev_payload: dict[str, Any],
        prev_basis: dict[str, Any],
        meta_map: dict[str, dict[str, Any]],
        topic_map: dict[str, list[str]] | None = None,
        emotion_flags: dict[str, int],
        identity_names: dict[str, str],
        provider_id: str,
        dimension: int,
        sampled_total: int,
        truncated: bool,
        max_links: int,
    ) -> dict[str, Any] | None:
        """Project ONLY new embeddings onto cached SVD basis and attach to nearest 24D cluster centroid (<30ms)."""
        np = _numpy()
        if np is None:
            return None
        centroids = prev_basis.get("cluster_z_centroids")
        if centroids is None or getattr(centroids, "ndim", 0) != 2 or int(centroids.shape[0]) == 0:
            return None
        prev_cols = prev_payload.get("columns") or {}
        prev_ids = prev_cols.get("id") or []
        prev_x = prev_cols.get("x") or []
        prev_y = prev_cols.get("y") or []
        prev_z = prev_cols.get("z") or []
        prev_px = prev_cols.get("px") or []
        prev_py = prev_cols.get("py") or []
        prev_pz = prev_cols.get("pz") or []
        prev_c = prev_cols.get("c") or []
        prev_clusters = prev_payload.get("clusters") or []
        prev_n = len(prev_ids)
        if (
            prev_n == 0
            or len(prev_x) != prev_n
            or len(prev_y) != prev_n
            or len(prev_z) != prev_n
            or len(prev_px) != prev_n
            or len(prev_py) != prev_n
            or len(prev_pz) != prev_n
            or len(prev_c) != prev_n
            or len(prev_clusters) != int(centroids.shape[0])
        ):
            return None

        prev_pos_by_id = {mid: idx for idx, mid in enumerate(prev_ids)}
        cur_id_set = set(ids)
        unemb_list = list(unembedded_ids or ())
        if unemb_list:
            cur_id_set.update(unemb_list)
        kept_old_indices = [old_i for old_i, mid in enumerate(prev_ids) if mid in cur_id_set]
        if len(kept_old_indices) < max(1, int(0.90 * prev_n)):
            return None
        new_cur_indices = [cur_i for cur_i, mid in enumerate(ids) if mid not in prev_pos_by_id]
        new_unembedded_ids = [mid for mid in unemb_list if mid not in prev_pos_by_id]
        new_all_mids = [ids[i] for i in new_cur_indices] + new_unembedded_ids
        n_kept = len(kept_old_indices)
        n_new = len(new_all_mids)
        no_deletions = n_kept == prev_n
        out_ids = (list(prev_ids) if no_deletions else [prev_ids[i] for i in kept_old_indices]) + new_all_mids
        n = len(out_ids)

        # Project ONLY the new vectors onto the cached SVD basis
        mean = prev_basis["mean"]
        v_basis = prev_basis["v_basis"]
        pca_scale = prev_basis["pca_scale"]
        num_c = len(prev_clusters)
        cluster_by_id = {int(cl.get("id", idx)): cl for idx, cl in enumerate(prev_clusters) if isinstance(cl, dict)}
        ordered_cids = [int(cl.get("id", idx)) for idx, cl in enumerate(prev_clusters) if isinstance(cl, dict)]

        new_mx: list[float] = []
        new_my: list[float] = []
        new_mz: list[float] = []
        new_px_l: list[float] = []
        new_py_l: list[float] = []
        new_pz_l: list[float] = []
        new_cids: list[int] = []

        best_cids: list[int] = []
        best_sims: list[float] = []
        new_pca = None
        if new_cur_indices:
            new_arr = np.asarray(matrix[new_cur_indices], dtype=np.float32)
            new_z = (new_arr - mean) @ v_basis
            new_pca = _scale_pca_coords(new_z, pca_scale)
            z_norms = np.linalg.norm(new_z, axis=1, keepdims=True)
            z_norms = np.where(z_norms > 1e-6, z_norms, 1.0)
            new_z_norm = new_z / z_norms

            sims = new_z_norm @ centroids.T
            best_cids = np.argmax(sims, axis=1).tolist()
            best_sims = [float(sims[row_i, cid]) for row_i, cid in enumerate(best_cids)]

        unemb_picks: list[tuple[int, float]] = []
        if new_unembedded_ids and ordered_cids:
            cluster_keywords: dict[int, set[str]] = {}
            cluster_tags: dict[int, set[str]] = {}
            cluster_subjects: dict[int, set[str]] = {cid: set() for cid in ordered_cids}
            cluster_types: dict[int, set[str]] = {cid: set() for cid in ordered_cids}
            for cid in ordered_cids:
                cl = cluster_by_id[cid]
                kws: set[str] = set()
                for raw_k in list(cl.get("keywords") or ()) + list(cl.get("top_tags") or ()):
                    cleaned_k = clean_text(raw_k, 48).lower()
                    if cleaned_k:
                        kws.add(cleaned_k)
                for tok in _extract_tokens(str(cl.get("label") or "")):
                    if tok:
                        kws.add(tok.lower())
                cluster_keywords[cid] = kws
                cluster_tags[cid] = set(kws)
            tmap = topic_map or {}
            for mid in new_unembedded_ids:
                unemb_picks.append(
                    self._pick_unembedded_cluster_id(
                        mid=mid,
                        meta_map=meta_map,
                        topic_map=tmap,
                        ordered_cids=ordered_cids,
                        cluster_by_id=cluster_by_id,
                        cluster_keywords=cluster_keywords,
                        cluster_tags=cluster_tags,
                        cluster_subjects=cluster_subjects,
                        cluster_types=cluster_types,
                    )
                )

        touched_cids = set(best_cids) | {cid for cid, _sc in unemb_picks}
        sample_by_cid: dict[int, list[int]] = {cid: [] for cid in touched_cids}
        if touched_cids:
            # Sample up to 32 existing members per touched cluster for local PCA centering (O(1) per touched cluster)
            need_more = len(touched_cids)
            for old_i in kept_old_indices:
                c_val = int(prev_c[old_i])
                bucket = sample_by_cid.get(c_val)
                if bucket is not None and len(bucket) < 32:
                    bucket.append(old_i)
                    if len(bucket) == 32:
                        need_more -= 1
                        if need_more <= 0:
                            break
            pca_center_cache: dict[int, tuple[float, float, float]] = {}
            for cid, sample in sample_by_cid.items():
                if sample:
                    inv = 1.0 / len(sample)
                    pca_center_cache[cid] = (
                        sum(float(prev_px[i]) for i in sample) * inv,
                        sum(float(prev_py[i]) for i in sample) * inv,
                        sum(float(prev_pz[i]) for i in sample) * inv,
                    )
                else:
                    pca_center_cache[cid] = (0.0, 0.0, 0.0)

            for k, cur_i in enumerate(new_cur_indices):
                cid = int(best_cids[k])
                if cid < 0 or cid >= num_c:
                    cid = 0
                sim_val = max(0.0, min(0.95, best_sims[k]))
                px_v = float(new_pca[k, 0])
                py_v = float(new_pca[k, 1])
                pz_v = float(new_pca[k, 2])
                new_px_l.append(round(px_v, 3))
                new_py_l.append(round(py_v, 3))
                new_pz_l.append(round(pz_v, 3))
                new_cids.append(cid)

                cl = cluster_by_id.get(cid) or {}
                pcx, pcy, pcz = pca_center_cache.get(cid, (0.0, 0.0, 0.0))
                dx = px_v - pcx
                dy = py_v - pcy
                dz = pz_v - pcz
                mx_v, my_v, mz_v = place_incremental_star_in_galaxy(
                    star_id=ids[cur_i],
                    sim_val=sim_val,
                    pca_delta=(dx, dy, dz),
                    cluster_meta=cl,
                )
                new_mx.append(mx_v)
                new_my.append(my_v)
                new_mz.append(mz_v)

            for mid, (cid, best_score) in zip(new_unembedded_ids, unemb_picks):
                if cid < 0 or cid >= num_c:
                    cid = 0
                ux, uy, uz = _deterministic_unit_vec(mid)
                pcx, pcy, pcz = pca_center_cache.get(cid, (0.0, 0.0, 0.0))
                new_px_l.append(round(max(-1.2, min(1.2, pcx + ux * 0.14)), 3))
                new_py_l.append(round(max(-1.2, min(1.2, pcy + uy * 0.14)), 3))
                new_pz_l.append(round(max(-1.2, min(1.2, pcz + uz * 0.14)), 3))
                new_cids.append(cid)
                cl = cluster_by_id.get(cid) or {}
                sim_hint = 0.58 if best_score >= 3.0 else (0.42 if best_score > 0.0 else 0.28)
                mx_v, my_v, mz_v = place_incremental_star_in_galaxy(
                    star_id=mid,
                    sim_val=sim_hint,
                    pca_delta=(ux * 0.2, uy * 0.2, uz * 0.2),
                    cluster_meta=cl,
                )
                new_mx.append(mx_v)
                new_my.append(my_v)
                new_mz.append(mz_v)

        # Update cluster counts in O(deleted + new) instead of scanning all N stars
        counts_by_cid: Counter[int] = Counter()
        for idx, cl in enumerate(prev_clusters):
            if isinstance(cl, dict):
                counts_by_cid[int(cl.get("id", idx))] = int(cl.get("count") or 0)
        deleted_old_indices: list[int] = []
        if not no_deletions:
            kept_set = set(kept_old_indices)
            for old_i in range(prev_n):
                if old_i not in kept_set:
                    deleted_old_indices.append(old_i)
                    c_del = int(prev_c[old_i])
                    if counts_by_cid[c_del] > 0:
                        counts_by_cid[c_del] -= 1
        for cid in new_cids:
            counts_by_cid[cid] += 1

        # Keep cluster IDs 100% stable; fall back to full rebuild only if deletions emptied an entire cluster
        if any(counts_by_cid.get(int(cl.get("id", idx)), 0) == 0 for idx, cl in enumerate(prev_clusters) if isinstance(cl, dict)):
            return None

        updated_clusters: list[dict[str, Any]] = []
        for idx, cl in enumerate(prev_clusters):
            if not isinstance(cl, dict):
                continue
            cid = int(cl.get("id", idx))
            cl_copy = dict(cl)
            cl_copy["count"] = int(counts_by_cid.get(cid, 0))
            updated_clusters.append(cl_copy)

        # Preserve or remap kNN links in O(1) for pure additions, O(E) if deletions occurred
        link_cap = min(max(200, int(max_links)), n * 3)
        raw_prev_links = prev_payload.get("knn_links") or ()
        if no_deletions:
            knn_links: list[list[Any]] = list(raw_prev_links[:link_cap])
            old_to_new: dict[int, int] | None = None
        else:
            old_to_new = {old_i: new_pos for new_pos, old_i in enumerate(kept_old_indices)}
            knn_links = []
            for link in raw_prev_links:
                if not isinstance(link, (list, tuple)) or len(link) < 3:
                    continue
                nu = old_to_new.get(int(link[0]))
                nv = old_to_new.get(int(link[1]))
                if nu is None or nv is None or nu == nv:
                    continue
                knn_links.append([nu, nv, link[2]] if nu < nv else [nv, nu, link[2]])
                if len(knn_links) >= link_cap:
                    break

        if new_all_mids and len(knn_links) < link_cap:
            for k in range(n_new):
                new_slot = n_kept + k
                cid = new_cids[k]
                peers_old = sample_by_cid.get(cid)
                if not peers_old:
                    continue
                mx, my, mz = new_mx[k], new_my[k], new_mz[k]
                best_old = min(
                    peers_old[:16],
                    key=lambda oi: (
                        (float(prev_x[oi]) - mx) ** 2
                        + (float(prev_y[oi]) - my) ** 2
                        + (float(prev_z[oi]) - mz) ** 2
                    ),
                )
                peer_slot = best_old if old_to_new is None else old_to_new.get(best_old)
                if peer_slot is not None and peer_slot != new_slot:
                    knn_links.append([peer_slot, new_slot, 0.65] if peer_slot < new_slot else [new_slot, peer_slot, 0.65])
                    if len(knn_links) >= link_cap:
                        break

        # Fast column-preserving assembly: C-speed list copy for kept stars, encode ONLY new stars (<10ms at 10k)
        req_cols = ("t", "s", "d", "w", "sal", "ts", "em", "b", "p", "sess", "st", "lbl")
        can_reuse_cols = all(
            isinstance(prev_cols.get(k), list) and len(prev_cols[k]) == prev_n for k in req_cols
        )
        if can_reuse_cols:
            type_dict = list(prev_payload.get("type_dict") or [])
            type_idx_map = {v: idx for idx, v in enumerate(type_dict)}
            scope_dict = list(prev_payload.get("scope_dict") or [])
            scope_idx_map = {v: idx for idx, v in enumerate(scope_dict)}
            bot_dict = list(prev_payload.get("bot_dict") or [])
            bot_idx_map = {v: idx for idx, v in enumerate(bot_dict)}
            person_dict = [
                {"id": str(p.get("id") or ""), "name": str(p.get("name") or "")}
                for p in (prev_payload.get("person_dict") or ())
                if isinstance(p, dict)
            ]
            person_idx_map = {p["id"]: idx for idx, p in enumerate(person_dict)}
            session_dict = list(prev_payload.get("session_dict") or [])
            session_idx_map = {v: idx for idx, v in enumerate(session_dict)}

            def intern_str(val: str, lst: list[str], idx_map: dict[str, int]) -> int:
                key = val or ""
                pos = idx_map.get(key)
                if pos is None:
                    pos = len(lst)
                    lst.append(key)
                    idx_map[key] = pos
                return pos

            new_t: list[int] = []
            new_s: list[int] = []
            new_d: list[int] = []
            new_w: list[int] = []
            new_sal: list[int] = []
            new_ts: list[int] = []
            new_em: list[int] = []
            new_b: list[int] = []
            new_p: list[int] = []
            new_sess: list[int] = []
            new_st: list[int] = []
            new_lbl: list[str] = []

            prev_tl = prev_payload.get("timeline") or {}
            month_counts: Counter[str] = Counter()
            for m_entry in prev_tl.get("months") or ():
                if isinstance(m_entry, dict) and m_entry.get("ym"):
                    month_counts[str(m_entry["ym"])] = int(m_entry.get("count") or 0)
            min_ts = int(prev_tl.get("min_ts") or 0)
            max_ts = int(prev_tl.get("max_ts") or 0)

            if deleted_old_indices:
                prev_ts_col = prev_cols["ts"]
                for old_i in deleted_old_indices:
                    old_ts = int(prev_ts_col[old_i] or 0)
                    if old_ts > 0:
                        gm = time.gmtime(old_ts)
                        ym = f"{gm.tm_year:04d}-{gm.tm_mon:02d}"
                        if month_counts[ym] > 1:
                            month_counts[ym] -= 1
                        else:
                            month_counts.pop(ym, None)

            for mid in new_all_mids:
                info = meta_map.get(mid) or {}
                new_t.append(intern_str(info.get("memory_type") or "fact", type_dict, type_idx_map))
                new_s.append(intern_str(info.get("scope") or "unknown", scope_dict, scope_idx_map))
                new_d.append(DURABILITY_INDEX.get(info.get("durability") or "normal", 2))
                new_w.append(max(0, min(100, int(round(float(info.get("importance") or 0.3) * 100)))))
                new_sal.append(max(0, min(100, int(round(float(info.get("salience") or 0.3) * 100)))))
                ts = int(info.get("ts") or 0)
                new_ts.append(ts)
                if ts > 0:
                    if min_ts == 0 or ts < min_ts:
                        min_ts = ts
                    if ts > max_ts:
                        max_ts = ts
                    gm = time.gmtime(ts)
                    month_counts[f"{gm.tm_year:04d}-{gm.tm_mon:02d}"] += 1
                new_em.append(int(emotion_flags.get(mid, 0)))
                new_b.append(intern_str(info.get("owner_bot_id") or "", bot_dict, bot_idx_map))
                new_sess.append(intern_str(info.get("session_id") or "", session_dict, session_idx_map))
                new_st.append(int(info.get("archived") or 0))
                new_lbl.append(info.get("label") or mid[:16])
                pid = info.get("subject_id") or ""
                if not pid:
                    new_p.append(-1)
                else:
                    p_idx = person_idx_map.get(pid)
                    resolved_pname = self._resolve_person_display_name(
                        pid, info.get("subject_name") or "", identity_names or {}, mask_numeric=True
                    )
                    if p_idx is None:
                        p_idx = len(person_dict)
                        person_dict.append({"id": pid, "name": resolved_pname or pid})
                        person_idx_map[pid] = p_idx
                    new_p.append(p_idx)

            if no_deletions:
                col_x = prev_x + new_mx
                col_y = prev_y + new_my
                col_z = prev_z + new_mz
                col_px = prev_px + new_px_l
                col_py = prev_py + new_py_l
                col_pz = prev_pz + new_pz_l
                col_c = prev_c + new_cids
                col_t = prev_cols["t"] + new_t
                col_s = prev_cols["s"] + new_s
                col_d = prev_cols["d"] + new_d
                col_w = prev_cols["w"] + new_w
                col_sal = prev_cols["sal"] + new_sal
                col_ts = prev_cols["ts"] + new_ts
                col_em = prev_cols["em"] + new_em
                col_b = prev_cols["b"] + new_b
                col_p = prev_cols["p"] + new_p
                col_sess = prev_cols["sess"] + new_sess
                col_st = prev_cols["st"] + new_st
                col_lbl = prev_cols["lbl"] + new_lbl
            else:
                col_x = [prev_x[i] for i in kept_old_indices] + new_mx
                col_y = [prev_y[i] for i in kept_old_indices] + new_my
                col_z = [prev_z[i] for i in kept_old_indices] + new_mz
                col_px = [prev_px[i] for i in kept_old_indices] + new_px_l
                col_py = [prev_py[i] for i in kept_old_indices] + new_py_l
                col_pz = [prev_pz[i] for i in kept_old_indices] + new_pz_l
                col_c = [prev_c[i] for i in kept_old_indices] + new_cids
                pt, ps, pd, pw = prev_cols["t"], prev_cols["s"], prev_cols["d"], prev_cols["w"]
                psal, pts, pem, pb = prev_cols["sal"], prev_cols["ts"], prev_cols["em"], prev_cols["b"]
                pp, psess, pst, plbl = prev_cols["p"], prev_cols["sess"], prev_cols["st"], prev_cols["lbl"]
                col_t = [pt[i] for i in kept_old_indices] + new_t
                col_s = [ps[i] for i in kept_old_indices] + new_s
                col_d = [pd[i] for i in kept_old_indices] + new_d
                col_w = [pw[i] for i in kept_old_indices] + new_w
                col_sal = [psal[i] for i in kept_old_indices] + new_sal
                col_ts = [pts[i] for i in kept_old_indices] + new_ts
                col_em = [pem[i] for i in kept_old_indices] + new_em
                col_b = [pb[i] for i in kept_old_indices] + new_b
                col_p = [pp[i] for i in kept_old_indices] + new_p
                col_sess = [psess[i] for i in kept_old_indices] + new_sess
                col_st = [pst[i] for i in kept_old_indices] + new_st
                col_lbl = [plbl[i] for i in kept_old_indices] + new_lbl
                pos_ts = [t for t in col_ts if t > 0]
                min_ts = min(pos_ts) if pos_ts else 0
                max_ts = max(pos_ts) if pos_ts else 0

            timeline: list[dict[str, Any]] = []
            for ym in sorted(month_counts.keys()):
                if month_counts[ym] <= 0:
                    continue
                year, month = int(ym[:4]), int(ym[5:7])
                start_s = int(parse_iso_timestamp(f"{year:04d}-{month:02d}-01T00:00:00+00:00") or 0)
                next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
                end_s = int(parse_iso_timestamp(f"{next_y:04d}-{next_m:02d}-01T00:00:00+00:00") or 0) - 1
                timeline.append({"ym": ym, "count": month_counts[ym], "start_ts": start_s, "end_ts": end_s})

            if isinstance(prev_payload.get("geo_index"), dict) and isinstance(prev_payload.get("geo_name_index"), dict):
                kept_id_set = {out_ids[i] for i in range(n_kept)}
                geo_index, geo_name_index = merge_geo_indexes_incremental(
                    prev_payload.get("geo_index"),
                    prev_payload.get("geo_name_index"),
                    kept_id_set,
                    new_all_mids,
                    meta_map,
                )
            else:
                geo_index, geo_name_index = build_geo_indexes(out_ids, meta_map)

            return {
                "revision": vec_rev,
                "count": n,
                "sampled_total": int(sampled_total),
                "truncated": bool(truncated),
                "provider_id": provider_id,
                "dimension": dimension,
                "layout_source": "embeddings",
                "fallback_reason": "",
                "incremental_basis": True,
                "type_dict": type_dict,
                "scope_dict": scope_dict,
                "durability_dict": list(DURABILITY_ORDER),
                "emotion_dict": list(EMOTION_DICT),
                "bot_dict": bot_dict,
                "person_dict": person_dict,
                "session_dict": session_dict,
                "clusters": updated_clusters,
                "knn_links": knn_links,
                "geo_index": geo_index,
                "geo_name_index": geo_name_index,
                "timeline": {
                    "min_ts": min_ts,
                    "max_ts": max_ts,
                    "months": timeline,
                },
                "columns": {
                    "id": out_ids,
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

        manifold_coords = [[float(prev_x[i]), float(prev_y[i]), float(prev_z[i])] for i in kept_old_indices] + [
            [new_mx[k], new_my[k], new_mz[k]] for k in range(n_new)
        ]
        pca_coords_list = [[float(prev_px[i]), float(prev_py[i]), float(prev_pz[i])] for i in kept_old_indices] + [
            [new_px_l[k], new_py_l[k], new_pz_l[k]] for k in range(n_new)
        ]
        cluster_ids = [int(prev_c[i]) for i in kept_old_indices] + new_cids
        return self._assemble_vector_payload(
            vec_rev=vec_rev,
            ids=out_ids,
            manifold_coords=manifold_coords,
            pca_coords=pca_coords_list,
            cluster_ids=cluster_ids,
            clusters=updated_clusters,
            knn_links=knn_links,
            meta_map=meta_map,
            emotion_flags=emotion_flags,
            identity_names=identity_names,
            provider_id=provider_id,
            dimension=dimension,
            layout_source="embeddings",
            incremental_basis=True,
            sampled_total=sampled_total,
            truncated=truncated,
        )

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
        # Project directly onto v_basis so cold SVD, incremental projection, and probe share exact algebra
        z_proj = np.ascontiguousarray(xc @ v_basis, dtype=np.float32)

        scales = [1.0, 1.0, 1.0]
        for axis in range(min(3, z_proj.shape[1])):
            col = z_proj[:, axis]
            scale = float(np.percentile(np.abs(col), 98)) if n >= 16 else float(np.max(np.abs(col)))
            if not math.isfinite(scale) or scale < 1e-6:
                scale = float(np.max(np.abs(col)))
            if not math.isfinite(scale) or scale < 1e-6:
                scale = 1.0
            scales[axis] = scale
        # Smooth monotonic radial compression shared across SVD, incremental projection, and probe
        pca = _scale_pca_coords(z_proj, (scales[0], scales[1], scales[2]))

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
    def _layout_galaxy_manifold_3d_with_meta(
        *,
        pca_coords: Any,
        z_proj: Any,
        knn_idx: Any,
        knn_sim: Any,
        cluster_ids: list[int],
        ids: list[str],
        meta_map: dict[str, dict[str, Any]],
    ) -> tuple[Any, dict[int, dict[str, Any]]]:
        """True 3D logarithmic spiral galaxy layout returning coordinates and per-galaxy metadata."""
        return layout_spiral_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )

    @classmethod
    def _layout_galaxy_manifold_3d(
        cls,
        *,
        pca_coords: Any,
        z_proj: Any,
        knn_idx: Any,
        knn_sim: Any,
        cluster_ids: list[int],
        ids: list[str],
        meta_map: dict[str, dict[str, Any]],
    ) -> Any:
        """True 3D astronomical spiral galaxy layout preserving semantic core-to-arm proximity."""
        coords, _meta = cls._layout_galaxy_manifold_3d_with_meta(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )
        return coords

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
    def _spherical_bisect_24d(
        z_norm: Any,
        member_indices: list[int],
        *,
        min_split_size: int,
        force_gain_floor: float = 0.012,
    ) -> tuple[list[int], list[int]] | None:
        """Deterministic pure-NumPy PCA-seeded Spherical 2-Means bisection for oversized high-variance clusters."""
        np = _numpy()
        m = len(member_indices)
        if np is None or m < max(8, min_split_size * 2):
            return None
        arr_idx = np.asarray(member_indices, dtype=np.int32)
        sub_z = z_norm[arr_idx]
        mu = sub_z.mean(axis=0)
        mu_n = float(np.linalg.norm(mu))
        if mu_n < 1e-6:
            return None
        mu = mu / mu_n
        old_mean_cos = float((sub_z @ mu).mean())
        dispersion = 1.0 - old_mean_cos
        if dispersion < 0.05:
            return None

        centered = sub_z - sub_z.mean(axis=0, keepdims=True)
        norms = np.linalg.norm(centered, axis=1)
        pivot = int(np.argmax(norms))
        if float(norms[pivot]) < 1e-6:
            return None
        v = centered[pivot].astype(np.float32, copy=True)
        v /= float(np.linalg.norm(v))
        for _ in range(6):
            v_next = centered.T @ (centered @ v)
            vn = float(np.linalg.norm(v_next))
            if vn < 1e-6:
                break
            v = v_next / vn

        proj = centered @ v
        order = np.argsort(proj)
        seed_k = max(1, min(m // 4, max(3, m // 8)))
        c0 = sub_z[order[:seed_k]].mean(axis=0)
        c1 = sub_z[order[-seed_k:]].mean(axis=0)
        n0, n1 = float(np.linalg.norm(c0)), float(np.linalg.norm(c1))
        if n0 < 1e-6 or n1 < 1e-6:
            return None
        c0 /= n0
        c1 /= n1

        mask = (sub_z @ c1) > (sub_z @ c0)
        for _ in range(8):
            cnt1 = int(mask.sum())
            cnt0 = m - cnt1
            if cnt0 < min_split_size or cnt1 < min_split_size:
                break
            c0 = sub_z[~mask].mean(axis=0)
            c1 = sub_z[mask].mean(axis=0)
            n0, n1 = float(np.linalg.norm(c0)), float(np.linalg.norm(c1))
            if n0 < 1e-6 or n1 < 1e-6:
                break
            c0 /= n0
            c1 /= n1
            new_mask = (sub_z @ c1) > (sub_z @ c0)
            if bool(np.array_equal(new_mask, mask)):
                break
            mask = new_mask

        cnt1 = int(mask.sum())
        cnt0 = m - cnt1
        if cnt0 < min_split_size or cnt1 < min_split_size:
            return None
        c0 = sub_z[~mask].mean(axis=0)
        c1 = sub_z[mask].mean(axis=0)
        n0, n1 = float(np.linalg.norm(c0)), float(np.linalg.norm(c1))
        if n0 < 1e-6 or n1 < 1e-6:
            return None
        c0 /= n0
        c1 /= n1
        new_mean_cos = float(((sub_z[~mask] @ c0).sum() + (sub_z[mask] @ c1).sum()) / float(m))
        if (new_mean_cos - old_mean_cos) < force_gain_floor:
            return None

        left = [member_indices[i] for i in range(m) if not bool(mask[i])]
        right = [member_indices[i] for i in range(m) if bool(mask[i])]
        return left, right

    @classmethod
    def _label_propagation_clusters(
        cls,
        n: int,
        knn_idx: Any,
        knn_sim: Any,
        *,
        max_clusters: int = 20,
        z_proj: Any = None,
    ) -> list[int]:
        """Balanced community clustering on the 24D kNN graph with adaptive subdivision & centroid orphan routing."""
        if n == 0:
            return []
        if n <= 3 or knn_idx.shape[1] == 0:
            return [0] * n

        np = _numpy()
        z_norm = None
        if np is not None and z_proj is not None and getattr(z_proj, "ndim", 0) == 2 and int(z_proj.shape[0]) == n:
            z_norms = np.linalg.norm(z_proj, axis=1, keepdims=True)
            z_norms = np.where(z_norms > 1e-6, z_norms, 1.0)
            z_norm = np.ascontiguousarray(z_proj / z_norms, dtype=np.float32)

        # Adaptive similarity floor + mutual-kNN weighting prevents weak bridges causing giant component snowball
        k_use = min(10, int(knn_idx.shape[1]))
        idx_list = knn_idx[:, :k_use].tolist()
        sim_list = knn_sim[:, :k_use].tolist()
        if np is not None and n >= 24:
            k_stat = min(6, k_use)
            sim_p50 = float(np.percentile(knn_sim[:, :k_stat], 50))
            sim_floor = max(0.32, min(0.56, sim_p50 * 0.88))
        else:
            sim_floor = 0.28

        nbr_sets = [set(row[: min(6, k_use)]) for row in idx_list]
        adj: list[list[tuple[int, float]]] = [[] for _ in range(n)]
        denom = max(0.08, 1.0 - sim_floor)
        for i in range(n):
            nbrs = idx_list[i]
            sims = sim_list[i]
            added = 0
            for slot, (j, s) in enumerate(zip(nbrs, sims)):
                if j == i:
                    continue
                if s >= sim_floor or (slot < 2 and s >= 0.26):
                    excess = max(0.0, (float(s) - sim_floor) / denom)
                    base_w = (excess ** 1.5) + 0.08 * max(0.0, float(s))
                    mutual = 1.45 if i in nbr_sets[j] else 0.72
                    w = base_w * mutual
                    adj[i].append((j, w))
                    adj[j].append((i, w * 0.65))
                    added += 1
            if added == 0 and nbrs and sims[0] >= 0.20 and nbrs[0] != i:
                j0 = nbrs[0]
                w0 = max(0.05, float(sims[0]) * 0.5)
                adj[i].append((j0, w0))
                adj[j0].append((i, w0 * 0.5))

        # Order nodes by descending weighted degree for deterministic seeding
        degrees = [sum(w for _, w in adj[i]) for i in range(n)]
        order = sorted(range(n), key=lambda i: (-degrees[i], i))
        labels = list(range(n))
        label_sizes: Counter[int] = Counter(labels)
        soft_cap = max(8, int(n * 0.14)) if n >= 32 else n + 1

        for _ in range(12):
            changed = 0
            for i in order:
                nbr_edges = adj[i]
                if not nbr_edges:
                    continue
                scores: dict[int, float] = {}
                for j, w in nbr_edges:
                    lbl = labels[j]
                    scores[lbl] = scores.get(lbl, 0.0) + w
                cur_lbl = labels[i]
                best_lbl = cur_lbl
                best_score = -1.0
                for lbl, raw_sc in scores.items():
                    sz = label_sizes[lbl] - (1 if lbl == cur_lbl else 0)
                    if sz > soft_cap:
                        damped = raw_sc / (1.0 + ((sz - soft_cap) / float(soft_cap)) * 1.25)
                    else:
                        damped = raw_sc
                    if damped > best_score or (damped == best_score and lbl < best_lbl):
                        best_score = damped
                        best_lbl = lbl
                if best_lbl != cur_lbl:
                    label_sizes[cur_lbl] -= 1
                    label_sizes[best_lbl] += 1
                    labels[i] = best_lbl
                    changed += 1
            if changed <= max(1, n // 400):
                break

        # Consolidate into at most `max_clusters` clean clusters; route orphans to nearest 24D cosine centroid
        counts = Counter(labels)
        min_size = max(2, n // 90) if n >= 30 else 1
        cluster_cap = max(4, min(48, int(max_clusters or 20)))
        top_label_list = [
            lbl
            for lbl, cnt in counts.most_common(cluster_cap)
            if cnt >= min_size
        ]
        if not top_label_list:
            top_label_list = [counts.most_common(1)[0][0]]
        top_labels = set(top_label_list)

        orphans = [i for i in range(n) if labels[i] not in top_labels]
        if orphans:
            if z_norm is not None and len(top_label_list) >= 1:
                rank = int(z_norm.shape[1])
                c_mat = np.zeros((len(top_label_list), rank), dtype=np.float32)
                members_by_top: dict[int, list[int]] = defaultdict(list)
                for idx in range(n):
                    lbl = labels[idx]
                    if lbl in top_labels:
                        members_by_top[lbl].append(idx)
                for pos, lbl in enumerate(top_label_list):
                    idxs = members_by_top.get(lbl)
                    if not idxs:
                        continue
                    mu = z_norm[np.asarray(idxs, dtype=np.int32)].mean(axis=0)
                    mu_n = float(np.linalg.norm(mu))
                    c_mat[pos] = (mu / mu_n) if mu_n > 1e-6 else mu
                orphan_arr = np.asarray(orphans, dtype=np.int32)
                sims_mat = z_norm[orphan_arr] @ c_mat.T
                nearest_pos = np.argmax(sims_mat, axis=1).tolist()
                for row_i, node_i in enumerate(orphans):
                    labels[node_i] = top_label_list[nearest_pos[row_i]]
            else:
                # Fallback without z_proj: scan full kNN list for nearest kept cluster before balanced fallback
                for node_i in orphans:
                    reassigned = None
                    for j in idx_list[node_i]:
                        if labels[j] in top_labels:
                            reassigned = labels[j]
                            break
                    if reassigned is not None:
                        labels[node_i] = reassigned
                    else:
                        labels[node_i] = top_label_list[node_i % len(top_label_list)]

        # Adaptive subdivision: cleanly split oversized high-variance clusters (>18% of corpus)
        if z_norm is not None and n >= 40:
            max_share = max(12, int(math.ceil(n * 0.18)))
            min_split = max(4, min_size)
            groups: dict[int, list[int]] = defaultdict(list)
            for idx, lbl in enumerate(labels):
                groups[lbl].append(idx)
            next_lbl = (max(groups.keys()) + 1) if groups else 0
            unsplit: set[int] = set()
            while len(groups) < cluster_cap:
                oversized = [
                    (len(mems), lbl)
                    for lbl, mems in groups.items()
                    if len(mems) > max_share and lbl not in unsplit
                ]
                if not oversized:
                    break
                oversized.sort(key=lambda kv: (-kv[0], kv[1]))
                target_len, target_lbl = oversized[0]
                gain_floor = 0.004 if target_len > int(n * 0.24) else 0.012
                bisected = cls._spherical_bisect_24d(
                    z_norm,
                    groups[target_lbl],
                    min_split_size=min_split,
                    force_gain_floor=gain_floor,
                )
                if bisected is None:
                    unsplit.add(target_lbl)
                    continue
                left, right = bisected
                groups[target_lbl] = left
                new_lbl = next_lbl
                next_lbl += 1
                groups[new_lbl] = right
                for idx in right:
                    labels[idx] = new_lbl

        # Re-index cluster IDs 0..C-1 sorted by descending member count
        final_counts = Counter(labels)
        remap = {lbl: cid for cid, (lbl, _cnt) in enumerate(final_counts.most_common())}
        return [remap[lbl] for lbl in labels]

    @staticmethod
    def _disambiguate_cluster_label(
        *,
        base_label: str,
        keywords: list[str],
        dom_scope: str,
        dom_type: str,
        fallback_idx: int,
        used_labels: set[str],
        known_names: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> str:
        """Guarantee a clean, human-readable, globally unique cluster title on collision."""
        base_parts = [p.strip() for p in base_label.split("·") if p.strip()]
        primary = base_parts[0] if base_parts else base_label
        # 1. Try promoting alternate distinctive keywords from the same cluster
        for kw in keywords:
            if not kw or kw in base_parts or any(kw in bp or bp in kw for bp in base_parts):
                continue
            cand = _humanize_cluster_label(
                f"{primary} · {kw}",
                fallback=base_label,
                known_names=known_names,
            )
            if cand and cand not in used_labels:
                return cand
        # 2. Try qualifying by scope or memory type in natural Chinese
        scope_zh = _SCOPE_ZH.get(dom_scope or "", "")
        type_zh = MEMORY_TYPE_ZH.get(dom_type or "", "")
        for qualifier in (scope_zh, type_zh):
            if qualifier and qualifier not in primary and primary not in qualifier:
                cand = f"{primary} · {qualifier}"
                if cand not in used_labels:
                    return cand
        # 3. Cycle clean fallback themes, then append Chinese chapter numerals if exhausted
        for offset in range(len(_FALLBACK_CLUSTER_TITLES)):
            fb = f"{_FALLBACK_CLUSTER_TITLES[(fallback_idx + offset) % len(_FALLBACK_CLUSTER_TITLES)]}星团"
            if fb not in used_labels:
                return fb
        for ordinal in _ORDINAL_ZH:
            cand = f"{primary} · {ordinal}"
            if cand not in used_labels:
                return cand
        suffix = len(used_labels) + 1
        while f"{primary} · {suffix}" in used_labels:
            suffix += 1
        return f"{primary} · {suffix}"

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
        galaxy_meta: dict[int, dict[str, Any]] | None = None,
        z_proj: Any = None,
    ) -> tuple[list[dict[str, Any]], list[list[Any]]]:
        """Compute globally unique c-TF-IDF Chinese cluster titles, centroids, hulls, and constellation links."""
        n = len(ids)
        id_names = identity_names or {}
        known_name_set: set[str] = set()
        bot_name_set: set[str] = set(_BOT_SELF_GENERIC_NAMES)
        bot_ids: set[str] = set()
        for info in meta_map.values():
            bid = clean_text(info.get("owner_bot_id"), 120)
            if bid:
                bot_ids.add(bid)
                bot_ids.add(f"bot:{bid}")
        for raw_key, nm in id_names.items():
            cn = clean_text(nm, 40).strip()
            if len(cn) >= 2 and not _is_numeric_like_id(cn) and not _is_technical_term(cn):
                known_name_set.add(cn)
                key_low = clean_text(raw_key, 120).lower()
                if key_low.startswith("bot:") or raw_key in bot_ids:
                    bot_name_set.add(cn)
                    bot_name_set.add(cn.lower())
        for info in meta_map.values():
            cn = clean_text(info.get("subject_name"), 40).strip()
            if len(cn) >= 2 and not _is_numeric_like_id(cn) and not _is_technical_term(cn):
                known_name_set.add(cn)
        # Longest-first matching guarantees full display names and structured topic/tag terms stay intact
        known_names_ordered = sorted(known_name_set, key=lambda s: (-len(s), s))
        sliced_name_frags = _build_sliced_name_fragments(known_name_set)

        structured_term_set: set[str] = set()
        for mid in ids:
            for t in topic_map.get(mid, ()):
                tc = _translate_cluster_token(t)
                if len(tc) >= 2 and tc not in sliced_name_frags:
                    structured_term_set.add(tc)
            for t in (meta_map.get(mid) or {}).get("tags") or ():
                tc = _translate_cluster_token(t)
                if len(tc) >= 2 and tc not in sliced_name_frags:
                    structured_term_set.add(tc)
        known_terms_ordered = sorted(structured_term_set - known_name_set, key=lambda s: (-len(s), s))[:240]

        members_by_cluster: dict[int, list[int]] = defaultdict(list)
        for i, cid in enumerate(cluster_ids):
            members_by_cluster[cid].append(i)

        # Compute document frequency of candidate terms across clusters for true c-TF-IDF
        cluster_terms: dict[int, Counter[str]] = {}
        cluster_entity_terms: dict[int, set[str]] = {}
        cluster_topic_terms: dict[int, set[str]] = {}
        df: Counter[str] = Counter()
        for cid, indices in members_by_cluster.items():
            term_scores: Counter[str] = Counter()
            ent_terms: set[str] = set()
            top_terms: set[str] = set()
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
                        top_terms.add(t_clean)
                for tag in info.get("tags") or ():
                    t_clean = _translate_cluster_token(tag)
                    if t_clean and t_clean not in sliced_name_frags:
                        term_scores[t_clean] += 3.0
                        top_terms.add(t_clean)
                raw_subj_id = clean_text(info.get("subject_id"), 120)
                raw_subj_name = clean_text(info.get("subject_name"), 40)
                subj = self._resolve_person_display_name(
                    raw_subj_id, raw_subj_name, id_names, mask_numeric=False
                )
                subj_clean = _translate_cluster_token(subj) if subj else ""
                if subj_clean and subj_clean not in sliced_name_frags:
                    term_scores[subj_clean] += 1.25
                    ent_terms.add(subj_clean)
                if (
                    snippet_stride == 1
                    or (pos_in_c % snippet_stride) == 0
                    or float(info.get("importance") or 0.0) >= 0.85
                ):
                    w_tok = float(snippet_stride) if snippet_stride > 1 and (pos_in_c % snippet_stride) == 0 else 1.0
                    seen_in_doc: set[str] = {subj_clean} if subj_clean else set()
                    for tok in _extract_tokens(
                        info.get("content_snippet") or "",
                        known_names=known_names_ordered,
                        sliced_fragments=sliced_name_frags,
                        known_terms=known_terms_ordered,
                    ):
                        tok_clean = _translate_cluster_token(tok)
                        if not tok_clean or tok_clean in sliced_name_frags or tok_clean in seen_in_doc:
                            continue
                        seen_in_doc.add(tok_clean)
                        term_scores[tok_clean] += w_tok
                        if tok_clean in known_name_set:
                            ent_terms.add(tok_clean)
            cluster_terms[cid] = term_scores
            cluster_entity_terms[cid] = ent_terms
            cluster_topic_terms[cid] = top_terms
            for term in term_scores:
                df[term] += 1

        num_clusters = max(1, len(members_by_cluster))
        coords_list = coords.tolist() if hasattr(coords, "tolist") else coords

        # Stage 1: Compute cluster geometry & true c-TF-IDF ranked term candidates per cluster
        cluster_drafts: dict[int, dict[str, Any]] = {}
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

            # True c-TF-IDF (no +0.45 floor): strongly suppress ubiquitous terms (>40% of clusters -> 0.15x) & bot names
            scored_terms: list[tuple[float, str]] = []
            ent_set = cluster_entity_terms[cid]
            top_set = cluster_topic_terms[cid]
            for term, tf in cluster_terms[cid].items():
                if _is_technical_term(term):
                    continue
                if num_clusters == 1:
                    idf = 1.0
                else:
                    idf = max(0.02, math.log((num_clusters + 0.5) / (df[term] + 0.5)))
                ubiquitous_mult = 0.15 if (df[term] >= 2 and (df[term] / float(num_clusters)) > 0.40) else 1.0
                bot_mult = 0.15 if (term in bot_name_set or term.lower() in bot_name_set) else 1.0
                topic_bonus = 1.25 if term in top_set else (0.85 if term in ent_set else 1.0)
                cjk_bonus = 1.65 if _has_cjk(term) else 0.42
                tf_sub = float(tf) ** 0.75
                scored_terms.append((tf_sub * idf * ubiquitous_mult * bot_mult * topic_bonus * cjk_bonus, term))
            scored_terms.sort(key=lambda kv: (-kv[0], kv[1]))
            cjk_ranked = [(sc, term) for sc, term in scored_terms if _has_cjk(term)]
            ascii_ranked = [(sc, term) for sc, term in scored_terms if not _has_cjk(term)]
            ranked_scored = (cjk_ranked + ascii_ranked) if cjk_ranked else ascii_ranked

            scope_counts = Counter((meta_map.get(ids[i]) or {}).get("scope") or "unknown" for i in indices)
            type_counts = Counter((meta_map.get(ids[i]) or {}).get("memory_type") or "fact" for i in indices)
            dom_scope = scope_counts.most_common(1)[0][0]
            dom_type = type_counts.most_common(1)[0][0]

            zh_type = MEMORY_TYPE_ZH.get(dom_type)
            fallback_base = zh_type if zh_type else _FALLBACK_CLUSTER_TITLES[cid % len(_FALLBACK_CLUSTER_TITLES)]
            fallback_label = f"{fallback_base}星团"

            cluster_drafts[cid] = {
                "id": cid,
                "count": len(indices),
                "cx": round(cx, 4),
                "cy": round(cy, 4),
                "cz": round(cz, 4),
                "radius": round(max(0.06, mean_d + 0.65 * std_d), 4),
                "dominant_scope": dom_scope,
                "dominant_type": dom_type,
                "hull": hull,
                "ranked_scored": ranked_scored[:16],
                "entity_set": ent_set,
                "fallback_label": fallback_label,
            }

        # Stage 2: Global Unique Cluster-Name Allocator (largest clusters claim cleanest distinct themes first)
        used_labels: set[str] = set()
        used_headline_terms: Counter[str] = Counter()
        alloc_order = sorted(cluster_drafts.keys(), key=lambda c: (-cluster_drafts[c]["count"], c))
        allocated: dict[int, tuple[str, list[str]]] = {}

        for cid in alloc_order:
            draft = cluster_drafts[cid]
            ranked = draft["ranked_scored"]
            ent_set = draft["entity_set"]
            fallback_label = draft["fallback_label"]
            cand_terms = [t for _sc, t in ranked]

            # Build distinct candidate titles ordered by adjusted distinctive score (penalizing repeated headline terms)
            pair_options: list[tuple[float, str, list[str]]] = []
            top_m = min(10, len(ranked))
            for a in range(top_m):
                sc_a, ta = ranked[a]
                adj_a = sc_a * (0.52 ** used_headline_terms[ta])
                for b in range(a + 1, top_m):
                    sc_b, tb = ranked[b]
                    if ta in tb or tb in ta:
                        continue
                    adj_b = sc_b * (0.52 ** used_headline_terms[tb])
                    # Gently prefer (topic, topic) or (topic, entity) over (entity, entity)
                    both_ent_pen = 0.72 if (ta in ent_set and tb in ent_set) else 1.0
                    lbl = _humanize_cluster_label(
                        f"{ta} · {tb}",
                        fallback=fallback_label,
                        known_names=known_names_ordered,
                    )
                    if lbl:
                        pair_options.append(((adj_a + adj_b) * both_ent_pen, lbl, [ta, tb]))

            pair_options.sort(key=lambda item: (-item[0], item[1]))
            chosen_label = ""
            chosen_headline: list[str] = []

            for _sc, lbl, pair_terms in pair_options:
                if lbl not in used_labels:
                    chosen_label = lbl
                    chosen_headline = list(pair_terms)
                    break

            if not chosen_label:
                # Try single distinctive terms before disambiguated fallback
                single_options = sorted(
                    ((sc * (0.52 ** used_headline_terms[t]), t) for sc, t in ranked[:12]),
                    key=lambda item: (-item[0], item[1]),
                )
                for _sc, term in single_options:
                    lbl = _humanize_cluster_label(term, fallback=fallback_label, known_names=known_names_ordered)
                    if lbl and lbl not in used_labels:
                        chosen_label = lbl
                        chosen_headline = [term]
                        break

            if not chosen_label:
                seed_lbl = pair_options[0][1] if pair_options else (
                    _humanize_cluster_label(cand_terms[0], fallback=fallback_label, known_names=known_names_ordered)
                    if cand_terms
                    else fallback_label
                )
                if seed_lbl and seed_lbl not in used_labels:
                    chosen_label = seed_lbl
                else:
                    chosen_label = self._disambiguate_cluster_label(
                        base_label=seed_lbl or fallback_label,
                        keywords=cand_terms,
                        dom_scope=draft["dominant_scope"],
                        dom_type=draft["dominant_type"],
                        fallback_idx=cid,
                        used_labels=used_labels,
                        known_names=known_names_ordered,
                    )

            used_labels.add(chosen_label)
            for ht in chosen_headline:
                used_headline_terms[ht] += 1

            keywords: list[str] = list(chosen_headline)
            for term in cand_terms:
                if any(term in prev or prev in term for prev in keywords):
                    continue
                keywords.append(term)
                if len(keywords) >= 3:
                    break
            allocated[cid] = (chosen_label, keywords[:3])

        clusters: list[dict[str, Any]] = []
        g_meta_map = galaxy_meta or {}
        for cid in sorted(cluster_drafts.keys()):
            draft = cluster_drafts[cid]
            label, keywords = allocated[cid]
            cl_entry: dict[str, Any] = {
                "id": cid,
                "label": label,
                "keywords": keywords,
                "count": draft["count"],
                "cx": draft["cx"],
                "cy": draft["cy"],
                "cz": draft["cz"],
                "radius": draft["radius"],
                "dominant_scope": draft["dominant_scope"],
                "dominant_type": draft["dominant_type"],
                "hull": draft["hull"],
            }
            gm = g_meta_map.get(cid)
            if isinstance(gm, dict):
                for key in (
                    "morphology",
                    "arm_count",
                    "winding_k",
                    "spiral_log_c",
                    "core_radius",
                    "disk_radius",
                    "plane_u",
                    "plane_v",
                    "plane_normal",
                    "spin_dir",
                    "spin_speed",
                ):
                    if key in gm:
                        cl_entry[key] = gm[key]
            clusters.append(cl_entry)

        # Quality-sorted, span-balanced intra-galaxy spanning backbone + multi-strand inter-galaxy bridges
        knn_links = build_constellation_links(
            n=n,
            cluster_ids=cluster_ids,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            z_proj=z_proj,
            max_links=max_links,
        )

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
        coords, galaxy_meta = layout_metadata_fallback_spirals_3d(
            ids=ids,
            cluster_ids=cluster_ids,
            meta_map=meta_map,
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
            galaxy_meta=galaxy_meta,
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

        geo_index, geo_name_index = build_geo_indexes(ids, meta_map)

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
            "geo_index": geo_index,
            "geo_name_index": geo_name_index,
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
            "geo_index": {},
            "geo_name_index": {},
            "timeline": {"min_ts": 0, "max_ts": 0, "months": []},
            "columns": {
                "id": [], "x": [], "y": [], "z": [], "px": [], "py": [], "pz": [],
                "t": [], "s": [], "d": [], "w": [], "sal": [], "c": [], "ts": [],
                "em": [], "b": [], "p": [], "sess": [], "st": [], "lbl": [],
            },
        }

    # ------------------------------------------------------------------
    # Pre-Compressed HTTP Gzip Wire Cache (Zero Decompress / JSON Parse)
    # ------------------------------------------------------------------

    def _wire_mem_get(self, wire_key: str) -> tuple[int, bytes, int, float] | None:
        with self._mem_lock:
            entry = self._wire_mem.get(wire_key)
            if entry is not None:
                self._wire_mem.move_to_end(wire_key)
            return entry

    def _wire_mem_put(self, wire_key: str, revision: int, gz_bytes: bytes, raw_size: int) -> None:
        with self._mem_lock:
            self._wire_mem[wire_key] = (int(revision), gz_bytes, int(raw_size), time.time())
            self._wire_mem.move_to_end(wire_key)
            while len(self._wire_mem) > _HTTP_WIRE_MEM_MAX_ENTRIES:
                self._wire_mem.popitem(last=False)

    def _vector_wire_key(
        self,
        *,
        mode: str,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        compact: bool,
        policy: AtlasTierPolicy,
    ) -> str:
        resolved_mode = "pca" if clean_text(mode, 20).lower() == "pca" else "manifold"
        cache_key = self._vector_cache_key(
            scope=clean_text(scope, 40).lower(),
            bot_id=self._normalize_bot_filter(bot_id),
            provider_id=clean_text(provider_id, 120),
            include_archived=include_archived,
            max_stars=policy.max_stars,
            max_clusters=policy.max_clusters,
        )
        ee = int(self._embedding_enabled_flag())
        return (
            f"http:v1:vec:{cache_key}:m={resolved_mode}:c={int(bool(compact))}:"
            f"t={policy.effective_tier}:ee={ee}:pf={policy.policy_fingerprint}"
        )

    def _graph_wire_key(
        self,
        *,
        tier: str,
        scope: str,
        bot_id: str,
        min_degree: int,
        include_cues: bool,
        max_nodes: int | None,
        max_edges: int | None,
        compact: bool,
        policy: AtlasTierPolicy,
    ) -> str:
        tier_clean = "full" if clean_text(tier, 20).lower() == "full" else "macro"
        scope_clean = clean_text(scope, 40).lower()
        bot_clean = self._normalize_bot_filter(bot_id)
        deg_floor = max(0, min(50, int(min_degree)))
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
        return f"http:v1:{cache_key}:cmp={int(bool(compact))}:t={policy.effective_tier}:pf={policy.policy_fingerprint}"

    @staticmethod
    def _graph_uses_standard_caps(
        *,
        tier: str,
        max_nodes: int | None,
        max_edges: int | None,
        policy: AtlasTierPolicy,
    ) -> bool:
        tier_clean = "full" if clean_text(tier, 20).lower() == "full" else "macro"
        if tier_clean == "macro":
            default_nodes, default_edges = policy.graph_macro_nodes, policy.graph_macro_edges
            node_cap = max(20, min(2000, int(max_nodes or default_nodes)))
            edge_cap = max(40, min(6000, int(max_edges or default_edges)))
        else:
            default_nodes, default_edges = policy.graph_full_nodes, policy.graph_full_edges
            node_cap = max(50, min(20000, int(max_nodes or default_nodes)))
            edge_cap = max(100, min(60000, int(max_edges or default_edges)))
        return (max_nodes is None or node_cap == default_nodes) and (max_edges is None or edge_cap == default_edges)

    def _try_get_vector_space_wire_gzip_sync(
        self,
        *,
        mode: str,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        compact: bool,
    ) -> tuple[bytes, int] | None:
        policy = self.tier_policy()
        wire_key = self._vector_wire_key(
            mode=mode,
            scope=scope,
            bot_id=bot_id,
            provider_id=provider_id,
            include_archived=include_archived,
            compact=compact,
            policy=policy,
        )
        conn, release_conn = self._open_ro_conn_guarded()
        try:
            vec_rev, _kg_rev = self._read_revisions_sync(conn)
        finally:
            release_conn()
        mem = self._wire_mem_get(wire_key)
        if mem is not None and mem[0] == vec_rev:
            return mem[1], mem[2]
        disk = self._sidecar.get_http_wire(wire_key, vec_rev)
        if disk is not None:
            gz_bytes, raw_size = disk
            self._wire_mem_put(wire_key, vec_rev, gz_bytes, raw_size)
            return gz_bytes, raw_size
        return None

    async def try_get_vector_space_wire_gzip(
        self,
        *,
        mode: str = "manifold",
        scope: str = "",
        bot_id: str = "",
        provider_id: str = "",
        include_archived: bool = False,
        compact: bool = False,
    ) -> tuple[bytes, int] | None:
        return await asyncio.to_thread(
            self._try_get_vector_space_wire_gzip_sync,
            mode=mode,
            scope=scope,
            bot_id=bot_id,
            provider_id=provider_id,
            include_archived=include_archived,
            compact=compact,
        )

    def _put_vector_space_wire_gzip_sync(
        self,
        *,
        mode: str,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        compact: bool,
        revision: int,
        gz_bytes: bytes,
        raw_size: int,
    ) -> None:
        policy = self.tier_policy()
        wire_key = self._vector_wire_key(
            mode=mode,
            scope=scope,
            bot_id=bot_id,
            provider_id=provider_id,
            include_archived=include_archived,
            compact=compact,
            policy=policy,
        )
        self._sidecar.put_http_wire(wire_key, revision, gz_bytes, raw_size)
        self._wire_mem_put(wire_key, revision, gz_bytes, raw_size)

    async def put_vector_space_wire_gzip(
        self,
        *,
        mode: str,
        scope: str,
        bot_id: str,
        provider_id: str,
        include_archived: bool,
        compact: bool,
        revision: int,
        gz_bytes: bytes,
        raw_size: int,
    ) -> None:
        await asyncio.to_thread(
            self._put_vector_space_wire_gzip_sync,
            mode=mode,
            scope=scope,
            bot_id=bot_id,
            provider_id=provider_id,
            include_archived=include_archived,
            compact=compact,
            revision=revision,
            gz_bytes=gz_bytes,
            raw_size=raw_size,
        )

    def _try_get_graph_wire_gzip_sync(
        self,
        *,
        tier: str,
        scope: str,
        bot_id: str,
        min_degree: int,
        include_cues: bool,
        max_nodes: int | None,
        max_edges: int | None,
        compact: bool,
    ) -> tuple[bytes, int] | None:
        policy = self.tier_policy()
        wire_key = self._graph_wire_key(
            tier=tier,
            scope=scope,
            bot_id=bot_id,
            min_degree=min_degree,
            include_cues=include_cues,
            max_nodes=max_nodes,
            max_edges=max_edges,
            compact=compact,
            policy=policy,
        )
        conn, release_conn = self._open_ro_conn_guarded()
        try:
            _vec_rev, kg_rev = self._read_revisions_sync(conn)
        finally:
            release_conn()
        mem = self._wire_mem_get(wire_key)
        if mem is not None and mem[0] == kg_rev:
            return mem[1], mem[2]
        if self._graph_uses_standard_caps(
            tier=tier, max_nodes=max_nodes, max_edges=max_edges, policy=policy
        ):
            disk = self._sidecar.get_http_wire(wire_key, kg_rev)
            if disk is not None:
                gz_bytes, raw_size = disk
                self._wire_mem_put(wire_key, kg_rev, gz_bytes, raw_size)
                return gz_bytes, raw_size
        return None

    async def try_get_graph_wire_gzip(
        self,
        *,
        tier: str = "macro",
        scope: str = "",
        bot_id: str = "",
        min_degree: int = 2,
        include_cues: bool = False,
        max_nodes: int | None = None,
        max_edges: int | None = None,
        compact: bool = False,
    ) -> tuple[bytes, int] | None:
        return await asyncio.to_thread(
            self._try_get_graph_wire_gzip_sync,
            tier=tier,
            scope=scope,
            bot_id=bot_id,
            min_degree=min_degree,
            include_cues=include_cues,
            max_nodes=max_nodes,
            max_edges=max_edges,
            compact=compact,
        )

    def _put_graph_wire_gzip_sync(
        self,
        *,
        tier: str,
        scope: str,
        bot_id: str,
        min_degree: int,
        include_cues: bool,
        max_nodes: int | None,
        max_edges: int | None,
        compact: bool,
        revision: int,
        gz_bytes: bytes,
        raw_size: int,
    ) -> None:
        policy = self.tier_policy()
        wire_key = self._graph_wire_key(
            tier=tier,
            scope=scope,
            bot_id=bot_id,
            min_degree=min_degree,
            include_cues=include_cues,
            max_nodes=max_nodes,
            max_edges=max_edges,
            compact=compact,
            policy=policy,
        )
        if self._graph_uses_standard_caps(
            tier=tier, max_nodes=max_nodes, max_edges=max_edges, policy=policy
        ):
            self._sidecar.put_http_wire(wire_key, revision, gz_bytes, raw_size)
        self._wire_mem_put(wire_key, revision, gz_bytes, raw_size)

    async def put_graph_wire_gzip(
        self,
        *,
        tier: str,
        scope: str,
        bot_id: str,
        min_degree: int,
        include_cues: bool,
        max_nodes: int | None,
        max_edges: int | None,
        compact: bool,
        revision: int,
        gz_bytes: bytes,
        raw_size: int,
    ) -> None:
        await asyncio.to_thread(
            self._put_graph_wire_gzip_sync,
            tier=tier,
            scope=scope,
            bot_id=bot_id,
            min_degree=min_degree,
            include_cues=include_cues,
            max_nodes=max_nodes,
            max_edges=max_edges,
            compact=compact,
            revision=revision,
            gz_bytes=gz_bytes,
            raw_size=raw_size,
        )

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
        compact: bool = False,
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
            compact=compact,
        )

    @staticmethod
    def _mark_graph_backbone_edges(
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        *,
        per_hub_cap: int = _GRAPH_BACKBONE_PER_HUB_CAP,
    ) -> None:
        """Compute per-hub PMI/disparity backbone ranking (`is_backbone`) so super-hubs never drown the graph."""
        if not edges:
            return
        structured_types = {"bot", "person", "group", "topic", "fact"}
        structural_rels = {
            "knows", "member_of_group", "related_to", "about_topic", "has_fact",
            "family", "friend", "partner", "colleague", "classmate", "belongs_to",
        }
        node_type_by_id: dict[str, str] = {}
        for n in nodes:
            if isinstance(n, dict):
                node_type_by_id[str(n.get("id") or "")] = str(n.get("node_type") or "")

        deg: Counter[str] = Counter()
        incident: dict[str, list[int]] = defaultdict(list)
        for idx, e in enumerate(edges):
            u = str(e.get("source") or "")
            v = str(e.get("target") or "")
            deg[u] += 1
            deg[v] += 1
            incident[u].append(idx)
            incident[v].append(idx)

        salience: list[float] = [0.0] * len(edges)
        for idx, e in enumerate(edges):
            u = str(e.get("source") or "")
            v = str(e.get("target") or "")
            tu = node_type_by_id.get(u, "")
            tv = node_type_by_id.get(v, "")
            su = tu in structured_types
            sv = tv in structured_types
            struct_mult = 1.65 if (su and sv) else (0.85 if (su or sv) else 0.55)
            rel = str(e.get("relation_type") or "").lower()
            rel_mult = 1.15 if rel in structural_rels else (0.95 if rel in {"mentions", "co_memory"} else 1.0)
            conf = max(0.05, float(e.get("confidence") or 0.5))
            wt = max(1, int(e.get("weight") or 1))
            base = conf * (1.0 + math.log1p(wt))
            du = max(1, deg[u])
            dv = max(1, deg[v])
            pmi_factor = 1.0 / math.sqrt(math.sqrt(float(du * dv)))
            sc = base * struct_mult * rel_mult * pmi_factor
            salience[idx] = sc
            e["backbone_score"] = round(sc, 4)

        cap_eff = max(1, int(per_hub_cap))
        cap_by_node: dict[str, int] = {}
        for nid in incident:
            d = deg[nid]
            ntype = node_type_by_id.get(nid, "")
            if d >= 24:
                cap_by_node[nid] = cap_eff
            elif d >= 8:
                cap_by_node[nid] = min(cap_eff, 8)
            elif ntype in structured_types:
                cap_by_node[nid] = min(cap_eff, 4)
            else:
                cap_by_node[nid] = 1

        all_ranked = sorted(
            range(len(edges)),
            key=lambda i: (
                -salience[i],
                -float(edges[i].get("confidence") or 0.0),
                -int(edges[i].get("weight") or 1),
                str(edges[i].get("id") or ""),
            ),
        )

        # Pass 1: Maximum-salience spanning backbone forest respecting super-hub caps
        uf_parent: dict[str, str] = {nid: nid for nid in incident}

        def _uf_find(x: str) -> str:
            while uf_parent[x] != x:
                uf_parent[x] = uf_parent[uf_parent[x]]
                x = uf_parent[x]
            return x

        bb_used: Counter[str] = Counter()
        backbone_indices: set[int] = set()

        for idx in all_ranked:
            e = edges[idx]
            u = str(e.get("source") or "")
            v = str(e.get("target") or "")
            if not u or not v or u == v:
                continue
            ru, rv = _uf_find(u), _uf_find(v)
            if ru == rv:
                continue
            u_super = deg[u] > cap_eff
            v_super = deg[v] > cap_eff
            if u_super and bb_used[u] >= cap_eff:
                continue
            if v_super and bb_used[v] >= cap_eff:
                continue
            uf_parent[ru] = rv
            backbone_indices.add(idx)
            bb_used[u] += 1
            bb_used[v] += 1

        # Pass 2: Top-salience span-balanced constellation fill up to per-hub caps
        for idx in all_ranked:
            if idx in backbone_indices:
                continue
            e = edges[idx]
            u = str(e.get("source") or "")
            v = str(e.get("target") or "")
            if not u or not v or u == v:
                continue
            u_super = deg[u] > cap_eff
            v_super = deg[v] > cap_eff
            u_ok = bb_used[u] < cap_by_node.get(u, 1)
            v_ok = bb_used[v] < cap_by_node.get(v, 1)
            if u_super and v_super:
                take = u_ok and v_ok
            elif u_super:
                take = u_ok and (v_ok or bb_used[v] < min(cap_eff, cap_by_node.get(v, 1) + 1))
            elif v_super:
                take = v_ok and (u_ok or bb_used[u] < min(cap_eff, cap_by_node.get(u, 1) + 1))
            else:
                take = (u_ok or v_ok) and bb_used[u] < cap_eff and bb_used[v] < cap_eff
            if take:
                backbone_indices.add(idx)
                bb_used[u] += 1
                bb_used[v] += 1

        for idx, e in enumerate(edges):
            e["is_backbone"] = idx in backbone_indices

        # Quality-sorted edge order: spanning & constellation backbone first, descending by salience
        edges.sort(
            key=lambda e: (
                0 if e.get("is_backbone") else 1,
                -float(e.get("backbone_score") or 0.0),
                -float(e.get("confidence") or 0.0),
                -int(e.get("weight") or 1),
                str(e.get("id") or ""),
            )
        )

    @staticmethod
    def _pack_graph_compact(payload: dict[str, Any]) -> dict[str, Any]:
        """Dictionary-encoded columnar graph wire format omitting inline edge evidence for lazy preview."""
        nodes = payload.get("nodes") or []
        edges = payload.get("edges") or []
        node_type_dict: list[str] = []
        node_type_map: dict[str, int] = {}
        scope_dict: list[str] = []
        scope_map: dict[str, int] = {}
        band_dict: list[str] = []
        band_map: dict[str, int] = {}
        relation_dict: list[list[str]] = []
        relation_map: dict[tuple[str, str], int] = {}

        def intern(val: str, lst: list[str], idx_map: dict[str, int]) -> int:
            pos = idx_map.get(val)
            if pos is None:
                pos = len(lst)
                lst.append(val)
                idx_map[val] = pos
            return pos

        node_index: dict[str, int] = {}
        n_id: list[str] = []
        n_t: list[int] = []
        n_lbl: list[str] = []
        n_x: list[float] = []
        n_y: list[float] = []
        n_z: list[float] = []
        n_deg: list[int] = []
        n_pw: list[int] = []
        n_b: list[int] = []
        n_s: list[int] = []
        n_c: list[int] = []
        n_conf: list[float] = []

        for idx, node in enumerate(nodes):
            nid = str(node.get("id") or "")
            node_index[nid] = idx
            n_id.append(nid)
            n_t.append(intern(str(node.get("node_type") or ""), node_type_dict, node_type_map))
            n_lbl.append(str(node.get("label") or ""))
            n_x.append(round(float(node.get("x") or 0.0), 3))
            n_y.append(round(float(node.get("y") or 0.0), 3))
            n_z.append(round(float(node.get("z") or 0.0), 3))
            n_deg.append(int(node.get("degree") or 0))
            n_pw.append(int(node.get("person_weight") or 0))
            n_b.append(intern(str(node.get("band") or ""), band_dict, band_map))
            n_s.append(intern(str(node.get("scope") or ""), scope_dict, scope_map))
            n_c.append(int(node.get("community") or 0))
            n_conf.append(round(float(node.get("confidence") or 0.5), 3))

        e_id: list[str] = []
        e_s: list[int] = []
        e_t: list[int] = []
        e_r: list[int] = []
        e_w: list[int] = []
        e_conf: list[float] = []
        e_bb: list[int] = []
        e_ev: list[int] = []
        e_mid: list[str] = []

        for edge in edges:
            si = node_index.get(str(edge.get("source") or ""))
            ti = node_index.get(str(edge.get("target") or ""))
            if si is None or ti is None:
                continue
            r_pair = (str(edge.get("relation_type") or ""), str(edge.get("relation_label") or ""))
            r_idx = relation_map.get(r_pair)
            if r_idx is None:
                r_idx = len(relation_dict)
                relation_dict.append([r_pair[0], r_pair[1]])
                relation_map[r_pair] = r_idx
            e_id.append(str(edge.get("id") or ""))
            e_s.append(si)
            e_t.append(ti)
            e_r.append(r_idx)
            e_w.append(int(edge.get("weight") or 1))
            e_conf.append(round(float(edge.get("confidence") or 0.5), 3))
            e_bb.append(1 if edge.get("is_backbone") else 0)
            e_ev.append(1 if edge.get("evidence") else 0)
            e_mid.append(str(edge.get("source_memory_id") or ""))

        compact_out = dict(payload)
        compact_out.pop("nodes", None)
        compact_out.pop("edges", None)
        compact_out["compact"] = True
        compact_out["node_type_dict"] = node_type_dict
        compact_out["scope_dict"] = scope_dict
        compact_out["band_dict"] = band_dict
        compact_out["relation_dict"] = relation_dict
        compact_out["node_columns"] = {
            "id": n_id,
            "t": n_t,
            "lbl": n_lbl,
            "x": n_x,
            "y": n_y,
            "z": n_z,
            "deg": n_deg,
            "pw": n_pw,
            "b": n_b,
            "s": n_s,
            "c": n_c,
            "conf": n_conf,
        }
        compact_out["edge_columns"] = {
            "id": e_id,
            "s": e_s,
            "t": e_t,
            "r": e_r,
            "w": e_w,
            "conf": e_conf,
            "bb": e_bb,
            "ev": e_ev,
            "mid": e_mid,
        }
        return compact_out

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
        compact: bool = False,
    ) -> dict[str, Any]:
        out = dict(stored)
        raw_edges = out.get("edges")
        if isinstance(raw_edges, list) and raw_edges and "is_backbone" not in raw_edges[0]:
            edges_copy = [dict(e) for e in raw_edges]
            self._mark_graph_backbone_edges(out.get("nodes") or [], edges_copy)
            out["edges"] = edges_copy
        out["not_modified"] = False
        out["cache_hit"] = bool(cache_hit)
        out["is_stale"] = bool(stale)
        out["stale_delta"] = int(stale_delta)
        out["live_revision"] = int(live_revision)
        out["revalidating"] = bool(revalidating)
        out["perf_tier"] = policy.to_dict()
        if compact:
            return self._pack_graph_compact(out)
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
        compact: bool = False,
    ) -> dict[str, Any]:
        tier_clean = "full" if clean_text(tier, 20).lower() == "full" else "macro"
        scope_clean = clean_text(scope, 40).lower()
        bot_clean = self._normalize_bot_filter(bot_id)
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

        persist_disk = self._graph_uses_standard_caps(
            tier=tier_clean, max_nodes=max_nodes, max_edges=max_edges, policy=policy
        )
        conn, release_conn = self._open_ro_conn_guarded()
        try:
            _vec_rev, kg_rev = self._read_revisions_sync(conn)
            if not force_rebuild:
                cached_rev: int | None = None
                cached_payload: dict[str, Any] | None = None
                cached_updated_at = 0.0

                mem_entry = self._graph_mem_get(cache_key)
                if mem_entry is not None:
                    cached_rev, cached_payload, cached_updated_at = mem_entry

                # Zero-decompress not-modified check straight from sidecar metadata
                if cached_payload is None and known_revision is not None and policy_matches and persist_disk:
                    meta = self._sidecar.peek_graph_meta(cache_key)
                    if meta is not None:
                        disk_rev, disk_updated_at = meta
                        entity_changed = self._entity_epoch(kg_rev) != self._entity_epoch(disk_rev)
                        delta = abs(kg_rev - disk_rev)
                        if (
                            not entity_changed
                            and int(known_revision) == int(disk_rev)
                            and (delta == 0 or allow_stale)
                        ):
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

                if cached_payload is None and persist_disk:
                    disk_entry = self._sidecar.get_latest_graph_entry(cache_key)
                    if disk_entry is not None:
                        d_rev, d_payload, d_updated_at = disk_entry
                        self._graph_mem_put(cache_key, (d_rev, d_payload, d_updated_at))
                        cached_rev, cached_payload, cached_updated_at = d_rev, d_payload, d_updated_at

                if cached_payload is not None and cached_rev is not None:
                    entity_changed = self._entity_epoch(kg_rev) != self._entity_epoch(cached_rev)
                    delta = abs(kg_rev - cached_rev)
                    if not entity_changed and (delta == 0 or allow_stale):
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
                            compact=compact,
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
            release_conn()

        if persist_disk:
            self._sidecar.put_graph(cache_key, kg_rev, payload)
        self._graph_mem_put(cache_key, (kg_rev, payload, time.time()))
        return self._format_graph_response(
            payload,
            cache_hit=False,
            stale=False,
            stale_delta=0,
            live_revision=kg_rev,
            revalidating=False,
            policy=policy,
            compact=compact,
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

    def _load_bot_allowed_memory_ids_sync(self, conn: sqlite3.Connection, bot_id: str) -> set[str]:
        if not bot_id or not self._table_exists(conn, "memories"):
            return set()
        bot_clause, bot_params = self._bot_ownership_where(bot_id)
        where = [
            "validity_status NOT IN ('deleted', 'quarantined')",
            "COALESCE(LOWER(review_status), 'auto') != 'pending'",
            "COALESCE(LOWER(visibility), 'public') != 'internal'",
            self._recallable_memory_sql(conn),
            bot_clause,
        ]
        try:
            return {
                str(r[0])
                for r in conn.execute(
                    f"SELECT id FROM memories WHERE {' AND '.join(where)}",
                    bot_params,
                )
            }
        except sqlite3.OperationalError:
            return set()

    @classmethod
    def _edge_matches_bot(
        cls,
        source_memory_id: str,
        raw_meta: Any,
        bot_id: str,
        allowed_memory_ids: set[str],
    ) -> bool:
        smid = clean_text(source_memory_id, 120)
        if smid:
            return smid in allowed_memory_ids
        ebot = cls._meta_effective_bot_id(raw_meta)
        return (ebot == "") if bot_id == "__empty__" else (ebot == bot_id)

    @classmethod
    def _node_matches_bot(
        cls,
        node_type: str,
        node_key: str,
        raw_meta: Any,
        bot_id: str,
        allowed_memory_ids: set[str],
    ) -> bool:
        mbot = cls._meta_effective_bot_id(raw_meta)
        if bot_id == "__empty__":
            if node_type == "bot":
                return False
            if node_type == "memory":
                return node_key in allowed_memory_ids
            return False
        if node_type == "bot":
            return node_key in {bot_id, f"bot:{bot_id}"} or mbot == bot_id
        if node_type == "memory":
            return node_key in allowed_memory_ids or mbot == bot_id
        return mbot == bot_id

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
        bot_filter = self._normalize_bot_filter(bot_id)
        person_weights, identity_names = self._load_person_enrichment(conn, bot_id=bot_filter)
        has_kn = self._table_exists(conn, "knowledge_nodes")
        has_ke = self._table_exists(conn, "knowledge_edges")
        has_re = self._table_exists(conn, "relationship_edges")
        bot_mem_ids = self._load_bot_allowed_memory_ids_sync(conn, bot_filter) if bot_filter else None
        bot_edge_node_ids: set[str] = set()

        deg_map: Counter[str] = Counter()
        total_raw_nodes = 0
        total_raw_edges = 0
        filtered_cue_nodes = 0
        filtered_route_edges = 0

        if has_ke:
            edge_where = []
            edge_params: list[Any] = []
            if scope:
                sc_clause, sc_params = self._scope_where(scope)
                edge_where.append(sc_clause)
                edge_params.extend(sc_params)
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
                f"SELECT source_node_id, target_node_id, source_memory_id, metadata FROM knowledge_edges {w_sql} ORDER BY updated_at DESC LIMIT ?",
                [*edge_params, ATLAS_GRAPH_EDGE_SCAN_LIMIT if bot_mem_ids is None else -1],
            ):
                if bot_mem_ids is not None and not self._edge_matches_bot(
                    str(row[2] or ""), row[3], bot_filter, bot_mem_ids
                ):
                    continue
                total_raw_edges += 1
                s_nid_raw = str(row[0])
                t_nid_raw = str(row[1])
                deg_map[s_nid_raw] += 1
                deg_map[t_nid_raw] += 1
                if bot_mem_ids is not None:
                    bot_edge_node_ids.add(s_nid_raw)
                    bot_edge_node_ids.add(t_nid_raw)

        candidates_by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
        node_lookup: dict[str, dict[str, Any]] = {}

        if has_kn:
            node_where = []
            node_params: list[Any] = []
            if scope:
                sc_clause, sc_params = self._scope_where(scope)
                node_where.append(sc_clause)
                node_params.extend(sc_params)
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
                f"SELECT id, node_type, node_key, label, scope, session_id, group_id, confidence, metadata FROM knowledge_nodes {w_sql} ORDER BY updated_at DESC LIMIT ?",
                [*node_params, ATLAS_GRAPH_NODE_SCAN_LIMIT if bot_mem_ids is None else -1],
            ):
                nid = str(row["id"])
                ntype = clean_text(row["node_type"], 40) or "topic"
                nkey = clean_text(row["node_key"], 160)
                if bot_mem_ids is not None:
                    if ntype == "bot":
                        if not self._node_matches_bot(ntype, nkey, row["metadata"], bot_filter, bot_mem_ids):
                            continue
                    elif nid not in bot_edge_node_ids and not self._node_matches_bot(
                        ntype, nkey, row["metadata"], bot_filter, bot_mem_ids
                    ):
                        continue
                total_raw_nodes += 1
                lbl = clean_text(redact_sensitive_text(row["label"]), 80) or nkey or nid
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
                    "evidence": clean_text(redact_sensitive_text(evidence), 140),
                    "source_memory_id": clean_text(source_memory_id, 120),
                }
            else:
                cur["weight"] += 1
                cur["confidence"] = round(max(cur["confidence"], float(conf or 0.5)), 3)
                if not cur["evidence"] and evidence:
                    cur["evidence"] = clean_text(redact_sensitive_text(evidence), 140)

        if has_ke and selected_ids:
            edge_where = []
            edge_params = []
            if scope:
                sc_clause, sc_params = self._scope_where(scope)
                edge_where.append(sc_clause)
                edge_params.extend(sc_params)
            if not include_cues:
                edge_where.append("relation_type NOT LIKE 'routes_to_%'")
            w_sql = f"WHERE {' AND '.join(edge_where)}" if edge_where else ""
            # Also track memory bridges for collapsing person <-> memory <-> topic
            mem_to_selected: dict[str, list[tuple[str, str, float, str]]] = defaultdict(list)
            for row in conn.execute(
                f"SELECT source_node_id, target_node_id, relation_type, confidence, evidence, source_memory_id, metadata "
                f"FROM knowledge_edges {w_sql} ORDER BY updated_at DESC LIMIT ?",
                [*edge_params, ATLAS_GRAPH_EDGE_SCAN_LIMIT if bot_mem_ids is None else -1],
            ):
                smid = str(row[5] or "")
                if bot_mem_ids is not None and not self._edge_matches_bot(smid, row[6], bot_filter, bot_mem_ids):
                    continue
                s_id = bot_alias_map.get(str(row[0]), str(row[0]))
                t_id = bot_alias_map.get(str(row[1]), str(row[1]))
                rel = clean_text(row[2], 80) or "related_to"
                conf = float(row[3] or 0.5)
                ev = str(row[4] or "")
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
                sc_clause, sc_params = self._scope_where(scope)
                rel_where.append(sc_clause)
                rel_params.extend(sc_params)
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
                f"relation_type, scope, evidence, confidence, source_memory_id, metadata "
                f"FROM relationship_edges {w_sql} ORDER BY confidence DESC LIMIT 600",
                rel_params,
            ):
                if bot_mem_ids is not None and not self._edge_matches_bot(
                    str(row[10] or ""), row[11], bot_filter, bot_mem_ids
                ):
                    continue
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

        self._mark_graph_backbone_edges(selected_nodes, final_edges)
        community_meta = self._layout_graph_nodes(selected_nodes, final_edges)
        communities = self._detect_graph_communities(selected_nodes, final_edges, community_meta=community_meta)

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
        bot_filter = self._normalize_bot_filter(bot_id)
        person_weights, identity_names = self._load_person_enrichment(conn, bot_id=bot_filter)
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

        bot_mem_ids = self._load_bot_allowed_memory_ids_sync(conn, bot_filter) if bot_filter else None
        bot_edge_node_ids: set[str] = set()

        edge_where = []
        edge_params: list[Any] = []
        if scope:
            sc_clause, sc_params = self._scope_where(scope)
            edge_where.append(sc_clause)
            edge_params.extend(sc_params)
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
                f"SELECT source_node_id, target_node_id, source_memory_id, metadata FROM knowledge_edges {w_edge} ORDER BY updated_at DESC LIMIT ?",
                [*edge_params, ATLAS_GRAPH_EDGE_SCAN_LIMIT if bot_mem_ids is None else -1],
            ):
                if bot_mem_ids is not None and not self._edge_matches_bot(
                    str(row[2] or ""), row[3], bot_filter, bot_mem_ids
                ):
                    continue
                total_raw_edges += 1
                s_nid_raw = str(row[0])
                t_nid_raw = str(row[1])
                deg_map[s_nid_raw] += 1
                deg_map[t_nid_raw] += 1
                if bot_mem_ids is not None:
                    bot_edge_node_ids.add(s_nid_raw)
                    bot_edge_node_ids.add(t_nid_raw)

        node_where = []
        node_params: list[Any] = []
        if scope:
            sc_clause, sc_params = self._scope_where(scope)
            node_where.append(sc_clause)
            node_params.extend(sc_params)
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
            f"SELECT id, node_type, node_key, label, scope, session_id, group_id, confidence, metadata FROM knowledge_nodes {w_node} ORDER BY updated_at DESC LIMIT ?",
            [*node_params, ATLAS_GRAPH_NODE_SCAN_LIMIT if bot_mem_ids is None else -1],
        ):
            nid = str(row["id"])
            ntype = clean_text(row["node_type"], 40) or "topic"
            nkey = clean_text(row["node_key"], 160)
            if bot_mem_ids is not None:
                if ntype == "bot":
                    if not self._node_matches_bot(ntype, nkey, row["metadata"], bot_filter, bot_mem_ids):
                        continue
                elif nid not in bot_edge_node_ids and not self._node_matches_bot(
                    ntype, nkey, row["metadata"], bot_filter, bot_mem_ids
                ):
                    continue
            total_raw_nodes += 1
            deg = deg_map.get(nid, 0)
            if deg < min_degree and ntype not in {"bot", "person"}:
                continue
            lbl = clean_text(redact_sensitive_text(row["label"]), 80) or nkey or nid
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
        # Priority quota: guarantee structured entities (bot/person/group/topic/fact) before filling with memory dust
        persons = sorted(
            (c for c in candidates if c["node_type"] == "person"),
            key=lambda x: (-x["person_weight"], -x["degree"], x["id"]),
        )
        groups_topics = sorted(
            (c for c in candidates if c["node_type"] in {"group", "topic"}),
            key=lambda x: (0 if x["node_type"] == "group" else 1, -x["degree"], -x["confidence"], x["id"]),
        )
        facts_other = sorted(
            (c for c in candidates if c["node_type"] not in {"bot", "person", "group", "topic", "memory", "cue"}),
            key=lambda x: (0 if x["node_type"] == "fact" else 1, -x["degree"], -x["confidence"], x["id"]),
        )
        memories_cues = sorted(
            (c for c in candidates if c["node_type"] in {"memory", "cue"}),
            key=lambda x: (0 if x["node_type"] == "memory" else 1, -x["degree"], -x["confidence"], x["id"]),
        )
        total_candidates = len(deduped_bots) + len(candidates)

        selected_nodes: list[dict[str, Any]] = []
        selected_ids: set[str] = set()

        def _take_nodes(pool: list[dict[str, Any]], quota: int) -> None:
            taken = 0
            for item in pool:
                if len(selected_nodes) >= max_nodes or taken >= quota:
                    break
                nid = item["id"]
                if nid in selected_ids:
                    continue
                selected_ids.add(nid)
                selected_nodes.append(item)
                taken += 1

        structured_total = len(deduped_bots) + len(persons) + len(groups_topics) + len(facts_other)
        if structured_total <= max_nodes:
            _take_nodes(deduped_bots, max_nodes)
            _take_nodes(persons, max_nodes)
            _take_nodes(groups_topics, max_nodes)
            _take_nodes(facts_other, max_nodes)
        else:
            # Fair structured priority quotas when structured entities alone exceed max_nodes
            _take_nodes(deduped_bots, min(30, max_nodes))
            _take_nodes(persons, max(20, int(max_nodes * 0.40)))
            _take_nodes(groups_topics, max(20, int(max_nodes * 0.35)))
            _take_nodes(facts_other, max(10, int(max_nodes * 0.15)))
            for overflow_pool in (persons, groups_topics, facts_other, deduped_bots):
                if len(selected_nodes) < max_nodes:
                    _take_nodes(overflow_pool, max_nodes - len(selected_nodes))

        # Fill all remaining slots with top-degree memory (and optional cue) nodes
        if len(selected_nodes) < max_nodes:
            _take_nodes(memories_cues, max_nodes - len(selected_nodes))

        node_type_by_id = {n["id"]: n["node_type"] for n in selected_nodes}
        structured_types = {"bot", "person", "group", "topic", "fact"}

        raw_edges: list[dict[str, Any]] = []
        seen_edge_keys: set[tuple[str, str, str]] = set()
        if self._table_exists(conn, "knowledge_edges") and selected_ids:
            for row in conn.execute(
                f"SELECT id, source_node_id, target_node_id, relation_type, confidence, evidence, source_memory_id, metadata "
                f"FROM knowledge_edges {w_edge} ORDER BY confidence DESC LIMIT ?",
                [*edge_params, ATLAS_GRAPH_EDGE_SCAN_LIMIT if bot_mem_ids is None else -1],
            ):
                if bot_mem_ids is not None and not self._edge_matches_bot(
                    str(row[6] or ""), row[7], bot_filter, bot_mem_ids
                ):
                    continue
                s_id = bot_alias_map.get(str(row[1]), str(row[1]))
                t_id = bot_alias_map.get(str(row[2]), str(row[2]))
                if s_id not in selected_ids or t_id not in selected_ids or s_id == t_id:
                    continue
                rel = clean_text(row[3], 80) or "related_to"
                ekey = (s_id, t_id, rel)
                if ekey in seen_edge_keys:
                    continue
                seen_edge_keys.add(ekey)
                raw_edges.append(
                    {
                        "id": str(row[0]),
                        "source": s_id,
                        "target": t_id,
                        "relation_type": rel,
                        "relation_label": _relation_label(rel),
                        "weight": 1,
                        "confidence": round(float(row[4] or 0.5), 3),
                        "evidence": clean_text(redact_sensitive_text(row[5]), 140),
                        "source_memory_id": clean_text(row[6], 120),
                    }
                )

        if len(raw_edges) <= max_edges:
            edges = raw_edges
            skipped_edges = 0
        else:
            # Structured-first + per-hub fair pass prevents a super-hub from starving the rest of the graph
            def _edge_priority(e: dict[str, Any]) -> tuple[int, float, str]:
                s_st = node_type_by_id.get(e["source"], "") in structured_types
                t_st = node_type_by_id.get(e["target"], "") in structured_types
                tier_rank = 0 if (s_st and t_st) else (1 if (s_st or t_st) else 2)
                return (tier_rank, -float(e["confidence"]), e["id"])

            raw_edges.sort(key=_edge_priority)
            fair_cap = max(24, (max_edges * 2) // max(1, len(selected_nodes)))
            hub_used: Counter[str] = Counter()
            edges = []
            deferred: list[dict[str, Any]] = []
            for e in raw_edges:
                if len(edges) >= max_edges:
                    break
                u, v = e["source"], e["target"]
                if hub_used[u] < fair_cap and hub_used[v] < fair_cap:
                    edges.append(e)
                    hub_used[u] += 1
                    hub_used[v] += 1
                else:
                    deferred.append(e)
            if len(edges) < max_edges and deferred:
                need = max_edges - len(edges)
                edges.extend(deferred[:need])
            skipped_edges = max(0, len(raw_edges) - len(edges))

        self._mark_graph_backbone_edges(selected_nodes, edges)
        community_meta = self._layout_graph_nodes(selected_nodes, edges)
        communities = self._detect_graph_communities(selected_nodes, edges, community_meta=community_meta)

        return {
            "revision": kg_rev,
            "tier": "full",
            "min_degree": min_degree,
            "include_cues": bool(include_cues),
            "truncated": (total_candidates > len(selected_nodes)) or (skipped_edges > 0),
            "truncated_node_count": max(0, total_candidates - len(selected_nodes)),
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

        conn, release_conn = self._open_ro_conn_guarded()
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
            self._mark_graph_backbone_edges(nodes_list, valid_edges)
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
            release_conn()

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
    def _layout_graph_nodes(
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
    ) -> dict[int, dict[str, Any]]:
        """16:9 widescreen tilted 3D logarithmic spiral constellation layout for Knowledge Graph."""
        if not nodes:
            return {}
        by_cid = AtlasService._assign_graph_communities(nodes, edges)
        return layout_graph_spiral_constellations_3d(nodes=nodes, edges=edges, by_cid=by_cid)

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
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        *,
        community_meta: dict[int, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Summarize graph communities with clean post-layout centroids, titles, and galaxy geometry."""
        if not nodes:
            return []
        if all("community" in n for n in nodes):
            by_cid: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for node in nodes:
                by_cid[int(node["community"])].append(node)
        else:
            by_cid = AtlasService._assign_graph_communities(nodes, edges)

        c_meta_map = community_meta or {}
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
            entry: dict[str, Any] = {
                "id": cid,
                "label": " · ".join(title_parts) if title_parts else f"关系星群 #{cid + 1}",
                "count": len(members),
                "cx": round(cx, 4),
                "cy": round(cy, 4),
                "cz": round(cz, 4),
            }
            gm = c_meta_map.get(cid)
            if isinstance(gm, dict):
                for key in (
                    "morphology",
                    "arm_count",
                    "winding_k",
                    "spiral_log_c",
                    "core_radius",
                    "disk_radius",
                    "plane_u",
                    "plane_v",
                    "plane_normal",
                    "spin_dir",
                    "spin_speed",
                ):
                    if key in gm:
                        entry[key] = gm[key]
            communities.append(entry)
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
        bot_clean = self._normalize_bot_filter(bot_id)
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

            scaled_pca = _scale_pca_coords(q_proj, pca_scale)
            px = float(scaled_pca[0])
            py = float(scaled_pca[1])
            pz = float(scaled_pca[2])

            # Score exact cosine similarity against vectors read-only
            conn, release_conn = self._open_ro_conn_guarded()
            try:
                vec_rev = int(vs_payload.get("revision") or 0)
                vs_prov = str(vs_payload.get("provider_id") or "")
                borrowed = (
                    self._try_borrow_vector_corpus(self._raw_revision(vec_rev), vs_prov)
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
                top_mids = [mid for _, mid in top_pairs]
                snippets = self._fetch_snippets_sync(conn, top_mids)
                route_meta = self._compute_probe_route_scores_sync(
                    conn,
                    query=query,
                    memory_ids=top_mids,
                    snippets=snippets,
                    bot_id=bot_id,
                )
            finally:
                release_conn()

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
                    rm = route_meta.get(mid) or {}
                    vec_sc = round(max(0.0, min(1.0, float(sc))), 4)
                    lex_sc = round(float(rm.get("lexical_score") or 0.0), 4)
                    grp_sc = round(float(rm.get("graph_score") or 0.0), 4)
                    pw_sc = round(float(rm.get("person_weight") or 0.0), 4)
                    final_sc = round(float(sc), 4)
                    hits.append(
                        {
                            "rank": rank,
                            "memory_id": mid,
                            "score": final_sc,
                            "vector_score": vec_sc,
                            "lexical_score": lex_sc,
                            "graph_score": grp_sc,
                            "person_weight": pw_sc,
                            "final_score": final_sc,
                            "route_scores": {
                                "vector_score": vec_sc,
                                "lexical_score": lex_sc,
                                "graph_score": grp_sc,
                                "person_weight": pw_sc,
                                "final_score": final_sc,
                            },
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
                            "in_canvas": True,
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

    def _compute_probe_route_scores_sync(
        self,
        conn: sqlite3.Connection,
        *,
        query: str,
        memory_ids: list[str],
        snippets: dict[str, dict[str, Any]],
        bot_id: str = "",
    ) -> dict[str, dict[str, float]]:
        """Read-only per-hit multi-route score signals (lexical, knowledge graph, person weight)."""
        if not memory_ids:
            return {}

        q_lower = query.lower().strip()
        tokens = [t.lower() for t in _extract_tokens(query)]
        cjk_only = "".join(ch for ch in query if "\u4e00" <= ch <= "\u9fff")
        for i in range(max(0, len(cjk_only) - 1)):
            bg = cjk_only[i : i + 2]
            if bg not in tokens:
                tokens.append(bg)
        if not tokens and q_lower:
            tokens = [q_lower]

        # 1. Lexical score from snippet + tags
        lex_scores: dict[str, float] = {}
        subj_by_mid: dict[str, str] = {}
        subj_lookup_keys: set[str] = set()
        for mid in memory_ids:
            info = snippets.get(mid) or {}
            text_part = str(info.get("raw_text") or info.get("snippet") or "")
            raw_tags = info.get("tags") or ()
            tags_str = " ".join(str(t) for t in raw_tags) if isinstance(raw_tags, (list, tuple)) else str(raw_tags)
            hay = (text_part + " " + tags_str).lower()
            sc = 0.0
            if q_lower and q_lower in hay:
                sc += 0.65
            matched = sum(1 for tok in tokens if tok in hay)
            if matched:
                sc += 0.35 * (matched / max(1, len(tokens)))
            lex_scores[mid] = round(max(0.0, min(1.0, sc)), 4)

            sid = clean_text(info.get("subject_id"), 120)
            if sid:
                subj_by_mid[mid] = sid
                subj_lookup_keys.add(sid)
                if ":" in sid:
                    tail = sid.rsplit(":", 1)[-1]
                    if tail:
                        subj_lookup_keys.add(tail)

        # 2. Knowledge graph participation + query-matching connected entity/topic bonus
        graph_scores: dict[str, float] = {}
        if self._table_exists(conn, "knowledge_edges") and self._table_exists(conn, "knowledge_nodes"):
            try:
                mid_set = set(memory_ids)
                marks = ",".join("?" for _ in memory_ids)
                # Map memory node IDs that reference memory_ids via id or node_key
                node_to_mid: dict[str, str] = {mid: mid for mid in memory_ids}
                for row in conn.execute(
                    f"SELECT id, node_key FROM knowledge_nodes WHERE id IN ({marks}) OR node_key IN ({marks})",
                    memory_ids + memory_ids,
                ):
                    nid = str(row[0] or "")
                    nkey = str(row[1] or "")
                    if nid in mid_set:
                        node_to_mid[nid] = nid
                    elif nkey in mid_set:
                        node_to_mid[nid] = nkey

                edge_count_by_mid: Counter[str] = Counter()
                nbr_nodes_by_mid: dict[str, set[str]] = defaultdict(set)
                all_nbr_ids: set[str] = set()
                node_keys = list(node_to_mid.keys())
                n_marks = ",".join("?" for _ in node_keys)
                for row in conn.execute(
                    f"""
                    SELECT source_node_id, target_node_id, source_memory_id
                    FROM knowledge_edges
                    WHERE source_memory_id IN ({marks})
                       OR source_node_id IN ({n_marks})
                       OR target_node_id IN ({n_marks})
                    """,
                    memory_ids + node_keys + node_keys,
                ):
                    s_id = str(row[0] or "")
                    t_id = str(row[1] or "")
                    sm_id = str(row[2] or "")
                    matched_mids: set[str] = set()
                    if sm_id in mid_set:
                        matched_mids.add(sm_id)
                    if s_id in node_to_mid:
                        matched_mids.add(node_to_mid[s_id])
                    if t_id in node_to_mid:
                        matched_mids.add(node_to_mid[t_id])
                    for mm in matched_mids:
                        edge_count_by_mid[mm] += 1
                        if s_id and s_id != mm:
                            nbr_nodes_by_mid[mm].add(s_id)
                            all_nbr_ids.add(s_id)
                        if t_id and t_id != mm:
                            nbr_nodes_by_mid[mm].add(t_id)
                            all_nbr_ids.add(t_id)

                matched_node_ids: set[str] = set()
                if all_nbr_ids and (q_lower or tokens):
                    nbr_list = list(all_nbr_ids)[:250]
                    lbl_marks = ",".join("?" for _ in nbr_list)
                    for row in conn.execute(
                        f"SELECT id, label FROM knowledge_nodes WHERE id IN ({lbl_marks})",
                        nbr_list,
                    ):
                        lbl = redact_sensitive_text(str(row[1] or "")).lower()
                        if not lbl:
                            continue
                        if (q_lower and q_lower in lbl) or any(tok in lbl for tok in tokens):
                            matched_node_ids.add(str(row[0] or ""))

                for mid in memory_ids:
                    ec = int(edge_count_by_mid.get(mid, 0))
                    if ec <= 0:
                        graph_scores[mid] = 0.0
                        continue
                    ent_hit = any(nid in matched_node_ids for nid in nbr_nodes_by_mid.get(mid, ()))
                    g_val = 0.24 * math.log1p(ec) + (0.42 if ent_hit else 0.0)
                    graph_scores[mid] = round(max(0.0, min(1.0, g_val)), 4)
            except sqlite3.OperationalError:
                pass

        # 3. Normalized person weight [0.0, 1.0] from person_weights
        pw_by_uid: dict[str, float] = {}
        if subj_lookup_keys and self._table_exists(conn, "person_weights"):
            try:
                u_list = sorted(subj_lookup_keys)
                u_marks = ",".join("?" for _ in u_list)
                sql = f"SELECT user_id, MAX(weight) FROM person_weights WHERE user_id IN ({u_marks})"
                params: list[Any] = list(u_list)
                if bot_id:
                    sql += " AND (bot_id = ? OR bot_id = '')"
                    params.append(bot_id)
                sql += " GROUP BY user_id"
                for row in conn.execute(sql, params):
                    uid = clean_text(row[0], 120)
                    raw_w = float(row[1] or 0.0)
                    if uid:
                        pw_by_uid[uid] = round(max(0.0, min(1.0, raw_w / 100.0)), 4)
            except sqlite3.OperationalError:
                pass

        out: dict[str, dict[str, float]] = {}
        for mid in memory_ids:
            sid = subj_by_mid.get(mid, "")
            pw_val = 0.0
            if sid:
                pw_val = pw_by_uid.get(sid, 0.0)
                if pw_val == 0.0 and ":" in sid:
                    pw_val = pw_by_uid.get(sid.rsplit(":", 1)[-1], 0.0)
            out[mid] = {
                "lexical_score": lex_scores.get(mid, 0.0),
                "graph_score": graph_scores.get(mid, 0.0),
                "person_weight": pw_val,
            }
        return out

    @staticmethod
    def _build_safe_fts5_query(query: str) -> str:
        """Build an injection-safe FTS5 MATCH query from mixed CJK+ASCII text."""
        lowered = clean_text(query, 200).lower()
        if not lowered:
            return ""
        raw_terms = [t for t in lowered.split() if t][:8]
        if not raw_terms:
            raw_terms = [lowered]
        clauses: list[str] = []
        seen_clauses: set[str] = set()
        total_tokens = 0
        for term in raw_terms:
            segments = re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", term)
            toks: list[str] = []
            seen_tok: set[str] = set()
            for seg in segments:
                if "\u4e00" <= seg[0] <= "\u9fff":
                    if len(seg) <= 2:
                        if seg not in seen_tok:
                            seen_tok.add(seg)
                            toks.append(seg)
                    else:
                        for i in range(len(seg) - 1):
                            bg = seg[i : i + 2]
                            if bg not in seen_tok:
                                seen_tok.add(bg)
                                toks.append(bg)
                                if len(toks) >= 12:
                                    break
                else:
                    if seg not in seen_tok:
                        seen_tok.add(seg)
                        toks.append(seg)
                if len(toks) >= 12:
                    break
            if not toks:
                continue
            if total_tokens + len(toks) > 40:
                toks = toks[: max(0, 40 - total_tokens)]
            if not toks:
                break
            quoted = ['"' + t.replace('"', '""') + '"' for t in toks]
            clause = quoted[0] if len(quoted) == 1 else "(" + " AND ".join(quoted) + ")"
            if clause not in seen_clauses:
                seen_clauses.add(clause)
                clauses.append(clause)
                total_tokens += len(toks)
        return " OR ".join(clauses)

    @staticmethod
    def _escape_like_pattern(term: str) -> str:
        escaped = clean_text(term, 120).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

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

        clean_q = clean_text(query, 240)
        q_stripped_id = clean_q.lstrip("#").strip()
        q_lower = clean_q.lower()
        tokens = [t.lower() for t in _extract_tokens(clean_q)]
        cjk_only = "".join(ch for ch in clean_q if "\u4e00" <= ch <= "\u9fff")
        for i in range(max(0, len(cjk_only) - 1)):
            bg = cjk_only[i : i + 2]
            if bg not in tokens:
                tokens.append(bg)
        if not tokens and q_lower:
            tokens = [q_lower]

        conn, release_conn = self._open_ro_conn_guarded()
        try:
            where = [
                "m.validity_status = 'active'",
                "m.lifecycle != 'archived'",
                "COALESCE(LOWER(m.review_status), 'auto') != 'pending'",
                "COALESCE(LOWER(m.visibility), 'public') != 'internal'",
                self._recallable_memory_sql(conn, alias="m"),
                "COALESCE(LOWER(m.sensitivity), 'internal') != 'restricted'",
            ]
            bot_filter = self._normalize_bot_filter(bot_id)
            params: list[Any] = []
            if scope:
                sc_clause, sc_params = self._scope_where(scope, alias="m")
                where.append(sc_clause)
                params.extend(sc_params)
            if bot_filter:
                bot_clause, bot_params = self._bot_ownership_where(bot_filter, alias="m")
                where.append(bot_clause)
                params.extend(bot_params)
            where_sql = " AND ".join(where)

            candidate_rows: dict[str, tuple[float, Any]] = {}
            total_searched = 0

            # 1) Exact / prefix #ID match fast path
            looks_like_id = bool(
                q_stripped_id
                and (
                    clean_q.startswith("#")
                    or re.match(r"^(?:mem_|cap_|core_|rel_|lm_|evt_|m_)[A-Za-z0-9_-]{2,}$", q_stripped_id, re.I)
                    or (re.match(r"^[0-9a-f_-]{6,}$", q_stripped_id, re.I) and " " not in q_stripped_id)
                )
            )
            if looks_like_id:
                id_prefix = (
                    clean_text(q_stripped_id, 120)
                    .replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                    + "%"
                )
                try:
                    for row in conn.execute(
                        f"""
                        SELECT m.id, m.content, m.evidence, m.tags, m.scope, m.memory_type,
                               m.durability, m.importance, m.occurred_at, m.subject_id, m.metadata
                        FROM memories m
                        WHERE (m.id = ? OR m.id LIKE ? ESCAPE '\\')
                          AND {where_sql}
                        ORDER BY CASE WHEN m.id = ? THEN 0 ELSE 1 END,
                                 COALESCE(NULLIF(m.occurred_at, ''), m.created_at) DESC
                        LIMIT ?
                        """,
                        [q_stripped_id, id_prefix, *params, q_stripped_id, max(5, top_k)],
                    ):
                        total_searched += 1
                        mid = str(row["id"])
                        boost = 0.99 if mid.lower() == q_stripped_id.lower() else 0.94
                        candidate_rows[mid] = (boost, row)
                except sqlite3.Error:
                    pass

            # 2) True memory_fts BM25 path (no 20k truncation, safe FTS5 quoting)
            if self._table_exists(conn, "memory_fts"):
                fts_match = self._build_safe_fts5_query(q_stripped_id if clean_q.startswith("#") else clean_q)
                if fts_match:
                    try:
                        fts_cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(memory_fts)")}
                        fts_join = (
                            "JOIN memories m ON m.id = memory_fts.memory_id"
                            if "memory_id" in fts_cols
                            else "JOIN memories m ON m.rowid = memory_fts.rowid"
                        )
                        fts_limit = max(top_k * 6, 48)
                        for idx_pos, row in enumerate(
                            conn.execute(
                                f"""
                                SELECT m.id, m.content, m.evidence, m.tags, m.scope, m.memory_type,
                                       m.durability, m.importance, m.occurred_at, m.subject_id, m.metadata
                                FROM memory_fts
                                {fts_join}
                                WHERE memory_fts MATCH ?
                                  AND {where_sql}
                                ORDER BY bm25(memory_fts), m.importance DESC,
                                         COALESCE(NULLIF(m.occurred_at, ''), m.created_at) DESC
                                LIMIT ?
                                """,
                                [fts_match, *params, fts_limit],
                            )
                        ):
                            total_searched += 1
                            mid = str(row["id"])
                            if mid not in candidate_rows:
                                # Rank-decaying base score combined with lexical coverage below
                                rank_prior = max(0.35, 0.86 - 0.012 * idx_pos)
                                candidate_rows[mid] = (rank_prior, row)
                    except sqlite3.Error:
                        pass

            # 3) Parameterized multi-term AND LIKE fallback (covers evidence, tags, geo metadata, id, and non-FTS DBs)
            if len(candidate_rows) < top_k:
                raw_terms = [t for t in (q_stripped_id if clean_q.startswith("#") else clean_q).split() if t][:6]
                if not raw_terms and clean_q:
                    raw_terms = [clean_q]
                if raw_terms:
                    like_where = [where_sql]
                    like_params: list[Any] = list(params)
                    for tok in raw_terms:
                        pat = self._escape_like_pattern(tok)
                        like_where.append(
                            "(m.id LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\' OR m.evidence LIKE ? ESCAPE '\\'"
                            " OR m.tags LIKE ? ESCAPE '\\' OR m.subject_name LIKE ? ESCAPE '\\'"
                            " OR (json_valid(m.metadata) AND ("
                            "CAST(COALESCE(json_extract(m.metadata, '$.geo_city'), '') AS TEXT) LIKE ? ESCAPE '\\'"
                            " OR CAST(COALESCE(json_extract(m.metadata, '$.geo_place_name'), '') AS TEXT) LIKE ? ESCAPE '\\'"
                            " OR CAST(COALESCE(json_extract(m.metadata, '$.geo_room_name'), '') AS TEXT) LIKE ? ESCAPE '\\'"
                            " OR CAST(COALESCE(json_extract(m.metadata, '$.geo_place_id'), '') AS TEXT) LIKE ? ESCAPE '\\')))"
                        )
                        like_params.extend([pat] * 9)
                    try:
                        for row in conn.execute(
                            f"""
                            SELECT m.id, m.content, m.evidence, m.tags, m.scope, m.memory_type,
                                   m.durability, m.importance, m.occurred_at, m.subject_id, m.metadata
                            FROM memories m
                            WHERE {' AND '.join(like_where)}
                            ORDER BY m.importance DESC, COALESCE(NULLIF(m.occurred_at, ''), m.created_at) DESC
                            LIMIT ?
                            """,
                            like_params + [max(top_k * 4, 40)],
                        ):
                            total_searched += 1
                            mid = str(row["id"])
                            if mid not in candidate_rows:
                                candidate_rows[mid] = (0.55, row)
                    except sqlite3.Error:
                        pass

            # 4) CJK-bigram bounded fallback only when both FTS and LIKE yielded 0 candidates
            if not candidate_rows and tokens:
                for row in conn.execute(
                    f"""
                    SELECT m.id, m.content, m.evidence, m.tags, m.scope, m.memory_type,
                           m.durability, m.importance, m.occurred_at, m.subject_id, m.metadata
                    FROM memories m
                    WHERE {where_sql}
                    ORDER BY COALESCE(NULLIF(m.occurred_at, ''), m.created_at) DESC
                    LIMIT ?
                    """,
                    [*params, 4000],
                ):
                    total_searched += 1
                    content = redact_sensitive_text(str(row["content"] or ""))
                    raw_tags = redact_sensitive_text(str(row["tags"] or ""))
                    geo_hay = ""
                    raw_meta_s = row["metadata"]
                    if raw_meta_s and "geo_" in str(raw_meta_s):
                        parsed_m = json_loads(raw_meta_s, {})
                        if isinstance(parsed_m, dict):
                            geo_hay = " ".join(
                                clean_text(parsed_m.get(k), 64)
                                for k in ("geo_city", "geo_place_name", "geo_room_name", "geo_place_id")
                                if parsed_m.get(k)
                            )
                    hay = (content + " " + raw_tags + " " + geo_hay).lower()
                    if any(tok in hay for tok in tokens):
                        candidate_rows[str(row["id"])] = (0.35, row)

            scored: list[tuple[float, dict[str, Any]]] = []
            for mid, (prior, row) in candidate_rows.items():
                content = redact_sensitive_text(str(row["content"] or ""))
                evidence = redact_sensitive_text(str(row["evidence"] or ""))
                raw_tags = redact_sensitive_text(str(row["tags"] or ""))
                geo_hay = ""
                raw_meta_s = row["metadata"]
                if raw_meta_s and "geo_" in str(raw_meta_s):
                    parsed_m = json_loads(raw_meta_s, {})
                    if isinstance(parsed_m, dict):
                        geo_hay = " ".join(
                            clean_text(parsed_m.get(k), 64)
                            for k in ("geo_city", "geo_place_name", "geo_room_name", "geo_place_id")
                            if parsed_m.get(k)
                        )
                hay = (mid + " " + content + " " + raw_tags + " " + evidence + " " + geo_hay).lower()
                raw_lex = 0.0
                if mid.lower() == q_stripped_id.lower() and q_stripped_id:
                    raw_lex = 1.0
                else:
                    if q_lower and q_lower in hay:
                        raw_lex += 0.65
                    matched = sum(1 for tok in tokens if tok in hay)
                    if matched:
                        raw_lex += 0.35 * (matched / max(1, len(tokens)))
                effective_lex = max(raw_lex, prior * 0.72)
                if effective_lex > 0.0:
                    score = min(0.99, max(prior, raw_lex) + 0.05 * float(row["importance"] or 0.3))
                    scored.append(
                        (
                            score,
                            {
                                "id": mid,
                                "raw_text": content,
                                "tags": raw_tags,
                                "raw_lex": min(1.0, effective_lex),
                                "subject_id": clean_text(row["subject_id"], 120),
                                "snippet": clean_text(content, 140),
                                "scope": clean_text(row["scope"], 40).lower(),
                                "memory_type": clean_text(row["memory_type"], 60),
                                "durability": clean_text(row["durability"], 20) or "normal",
                                "occurred_at": clean_text(row["occurred_at"], 40),
                            },
                        )
                    )

            scored.sort(key=lambda kv: (-kv[0], kv[1]["id"]))
            top_rows = scored[:top_k]
            top_mids = [info["id"] for _sc, info in top_rows]
            top_snip_map = {info["id"]: info for _sc, info in top_rows}
            route_meta = self._compute_probe_route_scores_sync(
                conn,
                query=query,
                memory_ids=top_mids,
                snippets=top_snip_map,
                bot_id=bot_id,
            )
        finally:
            release_conn()

        hits: list[dict[str, Any]] = []
        pts: list[tuple[float, float, float, float]] = []
        for rank, (sc, info) in enumerate(top_rows, start=1):
            mid = info["id"]
            pos = id_to_pos.get(mid)
            in_canvas = pos is not None
            if in_canvas:
                x, y, z = cols["x"][pos], cols["y"][pos], cols["z"][pos]
                px, py, pz = cols["px"][pos], cols["py"][pos], cols["pz"][pos]
                pts.append((x, y, z, sc))
            else:
                x = y = z = px = py = pz = 0.0
            rm = route_meta.get(mid) or {}
            vec_sc = 0.0
            lex_sc = round(max(0.0, min(1.0, float(info.get("raw_lex") or rm.get("lexical_score") or 0.0))), 4)
            grp_sc = round(float(rm.get("graph_score") or 0.0), 4)
            pw_sc = round(float(rm.get("person_weight") or 0.0), 4)
            final_sc = round(float(sc), 4)
            hits.append(
                {
                    "rank": rank,
                    "memory_id": mid,
                    "score": final_sc,
                    "vector_score": vec_sc,
                    "lexical_score": lex_sc,
                    "graph_score": grp_sc,
                    "person_weight": pw_sc,
                    "final_score": final_sc,
                    "route_scores": {
                        "vector_score": vec_sc,
                        "lexical_score": lex_sc,
                        "graph_score": grp_sc,
                        "person_weight": pw_sc,
                        "final_score": final_sc,
                    },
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
                    "in_canvas": in_canvas,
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
              AND COALESCE(LOWER(review_status), 'auto') != 'pending'
              AND COALESCE(LOWER(visibility), 'public') != 'internal'
              AND COALESCE(LOWER(sensitivity), 'internal') != 'restricted'
            """,
            clean_ids,
        ):
            raw_tags = json_loads(row["tags"], [])
            tags = (
                [
                    clean_text(redact_sensitive_text(t), 40)
                    for t in raw_tags
                    if clean_text(t, 40)
                ]
                if isinstance(raw_tags, list)
                else []
            )
            out[str(row["id"])] = {
                "id": str(row["id"]),
                "snippet": clean_text(redact_sensitive_text(row["content"]), 180),
                "scope": clean_text(row["scope"], 40).lower(),
                "memory_type": clean_text(row["memory_type"], 60),
                "durability": clean_text(row["durability"], 20) or "normal",
                "importance": round(float(row["importance"] or 0.3), 3),
                "salience": round(float(row["salience"] or 0.3), 3),
                "subject_id": clean_text(row["subject_id"], 120),
                "subject_name": clean_text(redact_sensitive_text(row["subject_name"]), 60),
                "tags": tags[:6],
                "occurred_at": clean_text(row["occurred_at"], 40) or clean_text(row["created_at"], 40),
            }
        return out

    @classmethod
    def _fetch_edge_evidence_sync(
        cls,
        conn: sqlite3.Connection,
        edge_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Lazy-fetch full edge evidence & source memory links on hover/click for compact graph clients."""
        clean_ids = [clean_text(eid, 120) for eid in edge_ids if clean_text(eid, 120)]
        if not clean_ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        ke_ids = [eid for eid in clean_ids if not eid.startswith("re:")]
        re_ids = [eid[3:] for eid in clean_ids if eid.startswith("re:") and len(eid) > 3]

        if ke_ids and cls._table_exists(conn, "knowledge_edges"):
            marks = ",".join("?" for _ in ke_ids)
            for row in conn.execute(
                f"""
                SELECT id, source_node_id, target_node_id, relation_type, confidence, evidence, source_memory_id
                FROM knowledge_edges
                WHERE id IN ({marks})
                """,
                ke_ids,
            ):
                rel = clean_text(row["relation_type"], 80) or "related_to"
                eid = str(row["id"])
                out[eid] = {
                    "id": eid,
                    "source": str(row["source_node_id"]),
                    "target": str(row["target_node_id"]),
                    "relation_type": rel,
                    "relation_label": _relation_label(rel),
                    "confidence": round(float(row["confidence"] or 0.5), 3),
                    "evidence": clean_text(redact_sensitive_text(row["evidence"]), 240),
                    "source_memory_id": clean_text(row["source_memory_id"], 120),
                }

        if re_ids and cls._table_exists(conn, "relationship_edges"):
            marks = ",".join("?" for _ in re_ids)
            for row in conn.execute(
                f"""
                SELECT id, subject_id, object_id, relation_type, confidence, evidence, source_memory_id
                FROM relationship_edges
                WHERE id IN ({marks})
                """,
                re_ids,
            ):
                rel = clean_text(row["relation_type"], 80) or "related_to"
                eid = f"re:{row['id']}"
                out[eid] = {
                    "id": eid,
                    "source": str(row["subject_id"]),
                    "target": str(row["object_id"]),
                    "relation_type": rel,
                    "relation_label": _relation_label(rel),
                    "confidence": round(float(row["confidence"] or 0.6), 3),
                    "evidence": clean_text(redact_sensitive_text(row["evidence"]), 240),
                    "source_memory_id": clean_text(row["source_memory_id"], 120),
                }
        return out

    async def get_preview(
        self,
        memory_ids: list[str],
        *,
        edge_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        bounded_mems = [clean_text(mid, 120) for mid in memory_ids[:24] if clean_text(mid, 120)]
        bounded_edges = [clean_text(eid, 120) for eid in (edge_ids or ())[:48] if clean_text(eid, 120)]
        return await asyncio.to_thread(self._get_preview_sync, bounded_mems, bounded_edges)

    def _get_preview_sync(
        self,
        memory_ids: list[str],
        edge_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_edges = list(edge_ids or ())
        if not memory_ids and not clean_edges:
            return {"items": {}}
        conn, release_conn = self._open_ro_conn_guarded()
        try:
            items = self._fetch_snippets_sync(conn, memory_ids) if memory_ids else {}
            if not clean_edges:
                return {"items": items}
            edges = self._fetch_edge_evidence_sync(conn, clean_edges)
            return {"items": items, "edges": edges}
        finally:
            release_conn()

    async def rebuild(self, *, clear_cache: bool = True) -> dict[str, Any]:
        """Force rebuild of sidecar vector projection and macro graph caches."""
        if clear_cache:
            with self._mem_lock:
                self._vector_mem.clear()
                self._graph_mem.clear()
                self._wire_mem.clear()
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

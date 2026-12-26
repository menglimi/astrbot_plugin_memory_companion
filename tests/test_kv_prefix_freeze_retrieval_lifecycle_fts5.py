"""Regression suite for KV prefix freeze, retrieval scoring, lifecycle, KG, vector cache, and Chinese FTS5.

Covers:
- Layer 2 <core_memory> session KV prefix freeze (stable prompt across affection turns and timeout fallbacks)
- Post-filter RRF rank re-indexing, BM25/graph channel separation, and immediate assertion vector scheduling
- Unified bitemporal supersedes_id / superseded_by / valid_from / valid_to chain and unified expires_at checks
- Decay compression timestamp/importance preservation, atomic commit + vector/FTS purge, LLM timeout, SQL fade cooldown
- Single-transaction KG batch commit, idempotent kg_indexed_version watermark, and Atlas restricted/redaction/LIMIT guards
- ContextVar per-turn isolation, per-session FIFO async observe queue, and summary wall-clock/attempt budgets
- Vector search_cache owned_bytes billing, <=4 read pool + role-tiered page cache, CoW prewarm, and shadow cache invalidation
- Dual-track Chinese FTS5 (1-char, 2-char, mixed CJK+ASCII, 800-char tail, mixed 2+4 char; zero full scan)
- Fuzzy impression memory_refs, blocked.extend preservation, person card cache key, dead method removal, atomic sleep_state, and corpus metadata whitelist
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import atlas_service, shadow_embedding, store as store_mod, vector_search
from astrbot_plugin_memory_companion.core.atlas_service import AtlasService
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.injection import (
    CORE_MEMORY_PREFIX_HEADER,
    InjectionComposer,
)
from astrbot_plugin_memory_companion.core.memory_lifecycle import evaluate_memory_lifecycle
from astrbot_plugin_memory_companion.core.memory_revision import memory_ref
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine, TimeIntent
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy
from astrbot_plugin_memory_companion.core.service import (
    MemoryCompanionService,
    _HOOK_STAGE_TIMER,
    _TURN_RETRIEVAL_PATH_INFO,
)
from astrbot_plugin_memory_companion.core.source_query import SourceQuery
from astrbot_plugin_memory_companion.core.store import (
    ASSERTION_MEMORY_TYPE,
    MemoryStore,
    _pack_embedding_vector,
    _read_pool_capacity,
    _sqlite_connection_pragmas,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_record(
    memory_id: str,
    *,
    content: str = "普通记忆内容",
    memory_type: str = "conversation_summary",
    scope: str = "private",
    platform: str = "qq",
    bot_id: str = "b1",
    user_id: str = "u1",
    user_name: str = "小月",
    session_id: str = "qq:FriendMessage:u1",
    group_id: str = "",
    visibility: str = "private_pair",
    lifecycle: str = "stable_memory",
    validity_status: str = "active",
    review_status: str = "auto",
    sensitivity: str = "internal",
    importance: float = 0.6,
    salience: float = 0.6,
    occurred_at: str = "",
    created_at: str = "",
    updated_at: str = "",
    valid_from: str = "",
    valid_to: str = "",
    tags: list[str] | None = None,
    metadata: dict | None = None,
) -> MemoryRecord:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta = {"persona_id": "p1", "owner_bot_id": bot_id}
    if metadata:
        meta.update(metadata)
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id=user_id, name=user_name),
        object=EntityRef.bot_self(bot_id),
        owner_bot_id=bot_id,
        scope=scope,
        platform=platform,
        session_id=session_id,
        group_id=group_id,
        visibility=visibility,
        sayability="direct",
        reality_level="real_user_fact",
        lifecycle=lifecycle,
        validity_status=validity_status,
        review_status=review_status,
        sensitivity=sensitivity,
        content=content,
        tags=list(tags or []),
        metadata=meta,
        importance=importance,
        salience=salience,
        confidence=0.9,
        occurred_at=occurred_at or now,
        created_at=created_at or occurred_at or now,
        updated_at=updated_at or occurred_at or now,
        valid_from=valid_from,
        valid_to=valid_to,
    ).ensure_defaults()


class _FakeReq:
    def __init__(self, prompt: str = "", system_prompt: str = "Base persona.") -> None:
        self.prompt = prompt
        self.system_prompt = system_prompt
        self.contexts: list[dict] = []
        self.extra_user_content_parts: list = []
        self.func_tool = None


class _FakeEvent:
    def __init__(
        self,
        text: str,
        *,
        session_id: str = "qq:FriendMessage:u1",
        user_id: str = "u1",
        user_name: str = "小月",
        bot_id: str = "b1",
        group_id: str = "",
        message_id: str = "msg-1",
    ) -> None:
        self.message_str = text
        self.unified_msg_origin = session_id
        self.session_id = session_id
        self.user_id = user_id
        self.user_name = user_name
        self.bot_id = bot_id
        self.group_id = group_id
        self.message_id = message_id

    def get_sender_id(self) -> str:
        return self.user_id

    def get_sender_name(self) -> str:
        return self.user_name

    def get_group_id(self) -> str:
        return self.group_id

    def get_platform_name(self) -> str:
        return "qq"

    def get_self_id(self) -> str:
        return self.bot_id

    def get_message_str(self) -> str:
        return self.message_str


def _make_service(tmp_dir: Path, config_override: dict | None = None) -> MemoryCompanionService:
    cfg: dict = {
        "enabled": True,
        "startup": {"background_grace_seconds": 0},
        "retrieval": {
            "embedding_enabled": False,
            "rerank_enabled": False,
        },
        "memory_injection": {
            "enabled": True,
            "core_memory_enabled": True,
            "core_memory_freeze_idle_seconds": 1800,
        },
    }
    if config_override:
        for k, v in config_override.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return MemoryCompanionService(
        context=SimpleNamespace(),
        config=cfg,
        plugin_root=ROOT,
        data_dir=tmp_dir,
    )


class Layer2KvPrefixFreezeTests(unittest.IsolatedAsyncioTestCase):
    """Layer 2 <core_memory> per-session frozen KV prefix contract."""

    async def test_normal_affection_normal_and_timeout_fallback_keep_identical_sha256(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    user_name="小月",
                    bot_id="b1",
                    persona_id="p1",
                    message_id="m0",
                    message_text="最近怎么样",
                )
                saved_core = await service.save_core_memory_block(
                    {
                        "label": "称呼约定",
                        "content": "始终称呼用户为小月，说话温柔自然。",
                        "scope": "private",
                        "target_id": "u1",
                        "session_id": ctx.session_id,
                        "platform": "qq",
                        "bot_id": "b1",
                        "persona_id": "p1",
                        "priority": 95,
                    }
                )
                self.assertTrue(saved_core.get("ok"), saved_core)

                async def _resolve(ev, **_kw):
                    return SessionContext(
                        session_id=ev.session_id,
                        scope="private",
                        platform="qq",
                        user_id=ev.user_id,
                        user_name=ev.user_name,
                        bot_id=ev.bot_id,
                        persona_id="p1",
                        message_id=ev.message_id,
                        message_text=ev.message_str,
                    )

                service.identity.resolve_event_context = _resolve  # type: ignore[method-assign]

                orig_list_core = service.store.list_core_memories
                core_db_calls = 0

                async def _counting_list_core(*args, **kwargs):
                    nonlocal core_db_calls
                    core_db_calls += 1
                    return await orig_list_core(*args, **kwargs)

                service.store.list_core_memories = _counting_list_core  # type: ignore[method-assign]

                # Turn 1: normal message warms the frozen Layer 2 snapshot.
                req1 = _FakeReq(prompt="最近过得怎么样？")
                await service.handle_llm_request(_FakeEvent("最近过得怎么样？", message_id="m1"), req1)
                self.assertIn(CORE_MEMORY_PREFIX_HEADER, req1.system_prompt)
                self.assertIn("始终称呼用户为小月", req1.system_prompt)
                sha1 = _sha256(req1.system_prompt)
                calls_after_turn1 = core_db_calls
                self.assertEqual(1, calls_after_turn1)

                # Turn 2: affection short phrase ("抱抱") must reuse frozen <core_memory> with 0 DB reads and identical SHA-256.
                req2 = _FakeReq(prompt="抱抱")
                await service.handle_llm_request(_FakeEvent("抱抱", message_id="m2"), req2)
                self.assertEqual(sha1, _sha256(req2.system_prompt))
                self.assertEqual(calls_after_turn1, core_db_calls)

                # Turn 3: back to normal message -> 100% identical SHA-256 and still 0 extra DB reads.
                req3 = _FakeReq(prompt="周末想去吃火锅")
                await service.handle_llm_request(_FakeEvent("周末想去吃火锅", message_id="m3"), req3)
                self.assertEqual(sha1, _sha256(req3.system_prompt))
                self.assertEqual(calls_after_turn1, core_db_calls)

                # Turn 4: timeout fallback on the warmed session must preserve frozen <core_memory> -> identical SHA-256!
                req4 = _FakeReq(prompt="突然超时了")
                service.ensure_request_prefix_contracts_on_fallback(
                    _FakeEvent("突然超时了", message_id="m4"), req4
                )
                self.assertEqual(sha1, _sha256(req4.system_prompt))
            finally:
                await service.aclose()

    async def test_auto_distill_preserves_active_freeze_while_idle_reset_and_manual_edit_refresh(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            # Exercise only the explicit writes below. Asynchronous chat capture can
            # advance SQLite's revision while the distilled sources are being verified.
            service = _make_service(Path(tmp), {"scope_control": {"private_capture_enabled": False}})
            try:
                async def _resolve(ev, **_kw):
                    return SessionContext(
                        session_id=ev.session_id,
                        scope="private",
                        platform="qq",
                        user_id=ev.user_id,
                        user_name=ev.user_name,
                        bot_id=ev.bot_id,
                        persona_id="p1",
                        message_id=ev.message_id,
                        message_text=ev.message_str,
                    )

                service.identity.resolve_event_context = _resolve  # type: ignore[method-assign]
                first_saved = await service.save_core_memory_block(
                    {
                        "label": "规则A",
                        "content": "初始核心设定A",
                        "scope": "private",
                        "target_id": "u1",
                        "session_id": "qq:FriendMessage:u1",
                        "platform": "qq",
                        "bot_id": "b1",
                        "persona_id": "p1",
                        "priority": 90,
                    }
                )
                self.assertTrue(first_saved.get("ok"), first_saved)

                req1 = _FakeReq(prompt="你好呀")
                await service.handle_llm_request(_FakeEvent("你好呀", message_id="m1"), req1)
                sha_initial = _sha256(req1.system_prompt)
                self.assertIn("初始核心设定A", req1.system_prompt)

                # Background auto_distill save MUST NOT break active frozen session KV prefix.
                distill_src = _make_record("distill_src_1", content="后台提炼设定B")
                await service.store.insert_memory(distill_src)
                distill_stored = await service.store.get_memory(distill_src.id)
                assert distill_stored is not None
                auto_saved = await service.save_core_memory_block(
                    {
                        "label": "后台提炼B",
                        "content": service._core_distill_line(distill_stored),
                        "scope": "private",
                        "target_id": "u1",
                        "session_id": "qq:FriendMessage:u1",
                        "platform": "qq",
                        "bot_id": "b1",
                        "persona_id": "p1",
                        "priority": 85,
                        "core_source_refs": [memory_ref(distill_stored)],
                    },
                    auto_distilled=True,
                )
                self.assertTrue(auto_saved.get("ok"), auto_saved)
                req2 = _FakeReq(prompt="继续聊")
                await service.handle_llm_request(_FakeEvent("继续聊", message_id="m2"), req2)
                self.assertEqual(sha_initial, _sha256(req2.system_prompt))
                self.assertNotIn("后台提炼设定B", req2.system_prompt)

                # Idle >= 30 minutes triggers clean generation switch to pick up B.
                for k, snap in list(service._frozen_core_memory_cache.items()):
                    service._frozen_core_memory_cache[k] = replace(
                        snap, last_active_at=snap.last_active_at - 1805.0
                    )
                req3 = _FakeReq(prompt="隔了半小时回来")
                await service.handle_llm_request(_FakeEvent("隔了半小时回来", message_id="m3"), req3)
                self.assertIn("后台提炼设定B", req3.system_prompt)
                sha_after_idle = _sha256(req3.system_prompt)
                self.assertNotEqual(sha_initial, sha_after_idle)

                # Manual addition preserves Layer-2 KV prefix freeze even when an auto-distilled
                # block is present, surfacing immediately via Zone C <core_memory_delta> until reset.
                manual_saved = await service.save_core_memory_block(
                    {
                        "label": "手动设定C",
                        "content": "手动新增设定C",
                        "scope": "private",
                        "target_id": "u1",
                        "session_id": "qq:FriendMessage:u1",
                        "platform": "qq",
                        "bot_id": "b1",
                        "persona_id": "p1",
                        "priority": 92,
                    },
                    auto_distilled=False,
                )
                self.assertTrue(manual_saved.get("ok"), manual_saved)
                req4 = _FakeReq(prompt="再聊一句")
                await service.handle_llm_request(_FakeEvent("再聊一句", message_id="m4"), req4)
                self.assertEqual(sha_after_idle, _sha256(req4.system_prompt))
                tail_delta = "\n".join(getattr(p, "text", str(p)) for p in req4.extra_user_content_parts)
                self.assertIn("<core_memory_delta>", tail_delta)
                self.assertIn("手动新增设定C", tail_delta)

                # Mutating the referenced non-core source immediately invalidates the auto block.
                self.assertTrue(await service.store.update_memory_lifecycle(distill_src.id, "archived"))
                req4b = _FakeReq(prompt="源记忆归档后")
                await service.handle_llm_request(_FakeEvent("源记忆归档后", message_id="m4b"), req4b)
                self.assertNotIn("后台提炼设定B", req4b.system_prompt)
                self.assertIn("手动新增设定C", req4b.system_prompt)

                # Window reset (/new) invalidates frozen snapshot for that session.
                self.assertTrue(len(service._frozen_core_memory_cache) >= 1)
                service.mark_window_reset("qq:FriendMessage:u1")
                self.assertEqual(0, len(service._frozen_core_memory_cache))

                # Direct store delete of a core memory invalidates frozen snapshot.
                req5 = _FakeReq(prompt="重新预热")
                await service.handle_llm_request(_FakeEvent("重新预热", message_id="m5"), req5)
                self.assertIn("初始核心设定A", req5.system_prompt)
                self.assertIn("手动新增设定C", req5.system_prompt)
                first_id = str(first_saved.get("memory_id") or first_saved.get("id") or "")
                self.assertTrue(first_id)
                await service.store.delete_memory(first_id)
                req6 = _FakeReq(prompt="删除之后")
                await service.handle_llm_request(_FakeEvent("删除之后", message_id="m6"), req6)
                self.assertNotIn("初始核心设定A", req6.system_prompt)
            finally:
                await service.aclose()


class RrfAndAssertionVectorTests(unittest.IsolatedAsyncioTestCase):
    """Post-filter RRF rank re-indexing, BM25/graph channel split, assertion vector scheduling."""

    async def test_rrf_reindexes_after_visibility_filter_and_drops_static_priority(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "rrf.db")
            store.initialize()
            try:
                config = ConfigView({"retrieval": {"embedding_enabled": False, "rerank_enabled": False}})
                engine = RetrievalEngine(store, VisibilityPolicy())
                ctx_a = SessionContext(
                    session_id="qq:FriendMessage:uA",
                    scope="private",
                    platform="qq",
                    user_id="uA",
                    user_name="甲",
                    bot_id="b1",
                    persona_id="p1",
                )
                target = _make_record(
                    "target_a",
                    content="蓝风铃音乐盒放在书架第二层",
                    user_id="uA",
                    session_id="qq:FriendMessage:uA",
                    importance=0.4,
                    salience=0.4,
                )
                await store.insert_memory(target)
                clean_res, _ = await engine.search_with_diagnostics("蓝风铃音乐盒在哪", ctx_a)
                self.assertEqual(["target_a"], [r.memory.id for r in clean_res])
                clean_m = re.search(r"rrf=([0-9.]+)", clean_res[0].reason)
                self.assertIsNotNone(clean_m, clean_res[0].reason)
                clean_rrf = float(clean_m.group(1))

                # Insert 50 invisible cross-session FTS noise records with higher keyword density & importance.
                for idx in range(50):
                    noise = _make_record(
                        f"noise_b_{idx}",
                        content=f"蓝风铃音乐盒 蓝风铃音乐盒 蓝风铃音乐盒 噪音记录 {idx}",
                        user_id="uB",
                        session_id="qq:FriendMessage:uB",
                        importance=0.95,
                        salience=0.95,
                    )
                    await store.insert_memory(noise)

                noisy_res, _ = await engine.search_with_diagnostics("蓝风铃音乐盒在哪", ctx_a)
                self.assertEqual(["target_a"], [r.memory.id for r in noisy_res])
                noisy_m = re.search(r"rrf=([0-9.]+)", noisy_res[0].reason)
                self.assertIsNotNone(noisy_m, noisy_res[0].reason)
                noisy_rrf = float(noisy_m.group(1))
                # Visible rank is re-indexed to 1..N after visibility filtering -> identical RRF!
                self.assertAlmostEqual(clean_rrf, noisy_rrf, places=6)
                # Static priority must NOT inflate RRF (3 query/window routes => <= 3/61, not 4/61).
                self.assertLessEqual(noisy_rrf, 3.0 / 61.0 + 1e-4)
                self.assertNotIn("priority", (noisy_res[0].score_breakdown or {}).get("channels", ()))
            finally:
                store.close()

    async def test_graph_only_hit_has_zero_bm25_and_zero_agreement_bonus(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "graph_sep.db")
            store.initialize()
            try:
                engine = RetrievalEngine(store, VisibilityPolicy())
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                # Memory contains "三文鱼冻干" (graph term) but ZERO overlap with base query terms ["橘猫", "布丁"].
                mem = _make_record("graph_only_m1", content="家里囤了两箱三文鱼冻干", tags=["零食"])
                breakdown: dict = {}
                score, _reason = engine._score(
                    mem,
                    ["橘猫", "布丁", "三文鱼冻干"],
                    ctx,
                    {},
                    {"avg_len": 20.0, "doc_count": 10, "df": {"橘猫": 1, "布丁": 1, "三文鱼冻干": 1}},
                    graph_terms=["三文鱼冻干"],
                    out_breakdown=breakdown,
                )
                self.assertGreater(score, 0.0)
                self.assertEqual(0.0, breakdown.get("bm25", 0.0))
                self.assertEqual(0.0, breakdown.get("agreement_bonus", 0.0))
                self.assertIn("graph", breakdown.get("channels", ()))
                self.assertNotIn("bm25", breakdown.get("channels", ()))
            finally:
                store.close()

    async def test_assertion_create_and_semantic_merge_schedule_embedding_and_invalidate_old_vector(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                scheduled_ids: list[str] = []
                service._schedule_memory_embedding = lambda mid, *a, **kw: scheduled_ids.append(mid)  # type: ignore[method-assign]
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    user_name="小月",
                    bot_id="b1",
                    persona_id="p1",
                )
                rows = [
                    {
                        "id": "tl_1",
                        "event_type": "user_message",
                        "subject_id": "u1",
                        "subject_name": "小月",
                        "content": "我从小累的时候会咬后槽牙，这个习惯一直没改过",
                    }
                ]
                written = await service._persist_assertions(
                    ctx,
                    {
                        "assertions": [
                            {
                                "subject": "小月",
                                "predicate": "habit",
                                "value": "累的时候会咬后槽牙",
                                "polarity": "positive",
                                "durability": "stable",
                                "refs": ["tl_1"],
                            }
                        ]
                    },
                    "sum_1",
                    rows,
                )
                self.assertEqual(1, len(written))
                aid = written[0]
                self.assertIn(aid, scheduled_ids)

                # Seed an old embedding for aid, then trigger semantic merge changing content.
                stored = await service.store.get_memory(aid)
                assert stored is not None
                await service.store.upsert_memory_embedding(
                    memory_id=aid,
                    provider_id="p_emb",
                    text_hash=memory_embedding_text_hash(stored),
                    vector=[1.0, 0.0, 0.0, 0.0],
                )
                scheduled_ids.clear()
                merged = await service._persist_assertions(
                    ctx,
                    {
                        "assertions": [
                            {
                                "subject": "小月",
                                "predicate": "habit",
                                "value": "一疲惫就会不自觉咬后槽牙",
                                "polarity": "positive",
                                "durability": "stable",
                                "refs": ["tl_2"],
                                "merges_with_id": aid,
                            }
                        ]
                    },
                    "sum_2",
                    [
                        {
                            "id": "tl_2",
                            "event_type": "user_message",
                            "subject_id": "u1",
                            "subject_name": "小月",
                            "content": "我一疲惫就会不自觉咬后槽牙，一直是老习惯",
                        }
                    ],
                    active_assertions=[{"memory_id": aid, "subject_id": "u1"}],
                )
                self.assertEqual([aid], merged)
                self.assertIn(aid, scheduled_ids)
                # Stale embedding MUST have been deleted immediately upon content change / semantic merge.
                stale_cnt = service.store._conn.execute(
                    "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id=?", (aid,)
                ).fetchone()[0]
                self.assertEqual(0, stale_cnt)
            finally:
                await service.aclose()


class BitemporalAndExpiryTests(unittest.IsolatedAsyncioTestCase):
    """Bitemporal version chain, historical window recall, and unified expires_at enforcement."""

    async def test_bitemporal_chain_direction_and_past_tense_retrieval(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "bitemp.db")
            store.initialize()
            try:
                def _assert_rec(val: str, vf: str) -> MemoryRecord:
                    return _make_record(
                        f"a_{hashlib.md5((val + vf).encode()).hexdigest()[:10]}",
                        memory_type=ASSERTION_MEMORY_TYPE,
                        content=val,
                        occurred_at=vf,
                        created_at=vf,
                        valid_from=vf,
                        metadata={
                            "profile_dimension": "preferred_address",
                            "profile_value": val,
                            "normalized_value": val.casefold(),
                            "profile_polarity": "positive",
                            "profile_cardinality": "single",
                            "profile_state": "stable",
                            "assertion_evidence_refs": [f"ref_{vf}"],
                        },
                    )

                r1 = await store.upsert_assertion(_assert_rec("住在上海徐汇", "2025-03-01T00:00:00+00:00"))
                r2 = await store.upsert_assertion(_assert_rec("搬到北京海淀", "2026-01-15T00:00:00+00:00"))
                r3 = await store.upsert_assertion(_assert_rec("现在住深圳南山", "2026-08-01T00:00:00+00:00"))
                self.assertTrue(r1.get("ok") and r2.get("ok") and r3.get("ok"), (r1, r2, r3))

                m1 = await store.get_memory(r1["memory_id"])
                m2 = await store.get_memory(r2["memory_id"])
                m3 = await store.get_memory(r3["memory_id"])
                assert m1 and m2 and m3

                # Direction invariant: new.supersedes_id -> old.id; old.metadata["superseded_by"] -> new.id.
                self.assertEqual("", m1.supersedes_id)
                self.assertEqual(m1.id, m2.supersedes_id)
                self.assertEqual(m2.id, m3.supersedes_id)
                self.assertEqual(m2.id, m1.metadata.get("superseded_by"))
                self.assertEqual(m3.id, m2.metadata.get("superseded_by"))
                self.assertTrue(m1.valid_from and m1.valid_to)
                self.assertTrue(m2.valid_from and m2.valid_to)
                self.assertTrue(m3.valid_from)
                self.assertEqual("", m3.valid_to)

                # Present-tense retrieval returns only current active assertion (m3).
                cfg = ConfigView({"retrieval": {"embedding_enabled": False}})
                engine = RetrievalEngine(store, VisibilityPolicy())
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                now_results, _ = await engine.search_with_diagnostics("深圳南山住在哪", ctx)
                now_ids = [item.memory.id for item in now_results]
                self.assertIn(m3.id, now_ids)
                self.assertNotIn(m1.id, now_ids)
                self.assertNotIn(m2.id, now_ids)

                # Past-tense historical window [2025-01-01, 2025-12-31] admits m1!
                hist_decision = evaluate_memory_lifecycle(
                    m1,
                    ctx,
                    historical_window=("2025-01-01T00:00:00+00:00", "2025-12-31T23:59:59+00:00"),
                )
                self.assertTrue(hist_decision.eligible)
                self.assertIn("validity=superseded_historical", hist_decision.reason)
                past_intent = TimeIntent(
                    active=True,
                    label="2025年",
                    start_at="2025-01-01T00:00:00+00:00",
                    end_at="2025-12-31T23:59:59+00:00",
                )
                past_results, _ = await engine.search_with_diagnostics(
                    "2025年上海徐汇", ctx, time_intent=past_intent
                )
                past_ids = [item.memory.id for item in past_results]
                self.assertIn(m1.id, past_ids)
            finally:
                store.close()

    async def test_unified_expires_at_filters_all_memory_types(self) -> None:
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        expired_summary = _make_record(
            "exp_sum_1",
            memory_type="conversation_summary",
            content="仅限昨天的临时通知",
            metadata={"expires_at": yesterday},
        )
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p1",
        )
        decision = evaluate_memory_lifecycle(expired_summary, ctx)
        self.assertFalse(decision.eligible)
        self.assertEqual("validity=expired", decision.reason)

        # End-to-end: retrieval excludes expired non-open-loop summary so valid sibling survives cleanly.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "expiry.db")
            store.initialize()
            try:
                valid_summary = _make_record(
                    "valid_sum_1",
                    memory_type="conversation_summary",
                    content="长期有效的临时通知记录",
                )
                await store.insert_memory(expired_summary)
                await store.insert_memory(valid_summary)
                cfg = ConfigView({"retrieval": {"embedding_enabled": False}})
                engine = RetrievalEngine(store, VisibilityPolicy())
                res, blocked = await engine.search_with_diagnostics("临时通知", ctx)
                ids = [r.memory.id for r in res]
                self.assertIn("valid_sum_1", ids)
                self.assertNotIn("exp_sum_1", ids)
                blocked_index = getattr(engine, "last_blocked_index", {}) or {}
                expired_bucket = blocked_index.get("validity=expired") or []
                self.assertTrue(
                    any(b.get("id") == "exp_sum_1" for b in blocked)
                    or any(
                        (entry.get("id") if isinstance(entry, dict) else entry) == "exp_sum_1"
                        for entry in expired_bucket
                    ),
                    (blocked, blocked_index),
                )
            finally:
                store.close()


class DecayAtomicTimeoutStarvationTests(unittest.IsolatedAsyncioTestCase):
    """Decay compression timestamp/importance, atomicity, LLM timeout, SQL fade cooldown."""

    async def test_decay_summary_keeps_200d_occurred_at_controlled_weight_and_purges_vectors_fts(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                now = datetime.now(timezone.utc)
                t_200d = (now - timedelta(days=200)).isoformat(timespec="seconds")
                t_198d = (now - timedelta(days=198)).isoformat(timespec="seconds")
                t_15d = (now - timedelta(days=15)).isoformat(timespec="seconds")

                old1 = _make_record(
                    "old_1", content="200天前去海边看星星聊天", importance=0.35, salience=0.22, occurred_at=t_200d
                )
                old2 = _make_record(
                    "old_2", content="198天前在海边看星星拍照", importance=0.38, salience=0.24, occurred_at=t_198d
                )
                fresh = _make_record(
                    "fresh_1", content="15天前去海边看星星露营", importance=0.55, salience=0.55, occurred_at=t_15d
                )
                for rec in (old1, old2, fresh):
                    await service.store.insert_memory(rec)
                    await service.store.upsert_memory_embedding(
                        memory_id=rec.id,
                        provider_id="p1",
                        text_hash=memory_embedding_text_hash(rec),
                        vector=[1.0, 0.0],
                    )

                class _DecayProvider:
                    async def text_chat(self, *args, **kwargs):
                        return SimpleNamespace(
                            completion_text=json.dumps(
                                {
                                    "summary": "200天前去海边看星星聊天拍照的旧记忆整合摘要。",
                                    "sensitivity": "internal",
                                    "memory_tier": "normal",
                                    "open_loops": [],
                                },
                                ensure_ascii=False,
                            )
                        )

                async def _attempts(_ctx):
                    return [{"provider": _DecayProvider(), "provider_id": "p_decay", "source": "test"}]

                service._summary_provider_attempts = _attempts  # type: ignore[method-assign]
                group_res = await service._summarize_decay_group(
                    {
                        "bucket": "private:u1:old",
                        "items": [{"record": old1, "score": 0.25}, {"record": old2, "score": 0.28}],
                    }
                )
                summary_id = group_res["summary_id"]
                archived = group_res["archived"]
                self.assertTrue(summary_id)
                self.assertEqual(2, archived)

                summary = await service.store.get_memory(summary_id)
                assert summary is not None
                # Historical occurred_at preserved (NOT utc_now!), controlled importance <= max source.
                self.assertEqual(t_198d, summary.occurred_at)
                self.assertEqual(t_200d, summary.metadata.get("time_range_start"))
                self.assertEqual(t_198d, summary.metadata.get("time_range_end"))
                self.assertLessEqual(summary.importance, 0.38 + 1e-6)
                self.assertEqual(old1.id, summary.supersedes_id)

                # Archived sources purged from memory_embeddings & memory_fts, forward pointer set.
                for oid in (old1.id, old2.id):
                    archived_rec = await service.store.get_memory(oid)
                    assert archived_rec is not None
                    self.assertEqual("archived", archived_rec.lifecycle)
                    self.assertEqual(summary_id, archived_rec.metadata.get("superseded_by"))
                    self.assertTrue(archived_rec.valid_to)
                    emb_cnt = service.store._conn.execute(
                        "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id=?", (oid,)
                    ).fetchone()[0]
                    self.assertEqual(0, emb_cnt)
                    rid = service.store._conn.execute(
                        "SELECT rowid FROM memories WHERE id=?", (oid,)
                    ).fetchone()[0]
                    fts_cnt = service.store._conn.execute(
                        "SELECT COUNT(*) FROM memory_fts WHERE rowid=?", (rid,)
                    ).fetchone()[0]
                    self.assertEqual(0, fts_cnt)

                # Fresh 15-day memory MUST rank above compressed 200-day decay summary!
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                engine = RetrievalEngine(service.store, VisibilityPolicy())
                res, _ = await engine.search_with_diagnostics("海边看星星", ctx)
                self.assertTrue(len(res) >= 2)
                self.assertEqual("fresh_1", res[0].memory.id)
            finally:
                await service.aclose()

    async def test_commit_decay_compression_atomic_rollback_on_error(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "atomic_decay.db")
            store.initialize()
            try:
                src = _make_record("src_atom_1", content="待压缩源记忆")
                await store.insert_memory(src)
                summary = _make_record("sum_atom_1", content="压缩摘要")
                with patch.object(store, "_archive_memories_in_tx_sync", side_effect=RuntimeError("simulated_disk_fail")):
                    with self.assertRaises(RuntimeError):
                        await store.commit_decay_compression([src.id], summary_record=summary, reason="test")
                # Atomic rollback: summary MUST NOT exist, source MUST still be active!
                self.assertIsNone(await store.get_memory("sum_atom_1"))
                still_active = await store.get_memory("src_atom_1")
                assert still_active is not None
                self.assertEqual("stable_memory", still_active.lifecycle)
            finally:
                store.close()

    async def test_decay_llm_timeout_prevents_lock_deadlock(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(
                Path(tmp),
                {"maintenance": {"memory_decay_llm_timeout_seconds": 0.15}},
            )
            try:
                class _HangingProvider:
                    async def text_chat(self, *args, **kwargs):
                        await asyncio.sleep(5.0)
                        return SimpleNamespace(completion_text="never")

                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                recs = [_make_record("d1", content="旧记忆1"), _make_record("d2", content="旧记忆2")]
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    await service._summarize_decay_records_structured(
                        _HangingProvider(),
                        ctx=ctx,
                        items=[{"record": r, "score": 0.2} for r in recs],
                    )
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 1.2)
                self.assertFalse(service._decay_lock.locked())
            finally:
                await service.aclose()

    async def test_decay_sql_excludes_recently_faded_preventing_starvation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "starve.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                faded_1h_ago = (now - timedelta(hours=1)).isoformat(timespec="seconds")
                exclude_since = (now - timedelta(hours=24)).isoformat(timespec="seconds")
                for i in range(150):
                    occ = (now - timedelta(days=300 - i)).isoformat(timespec="seconds")
                    meta = {}
                    if i < 120:
                        meta["decay_fade"] = {"fade_level": 1, "faded_at": faded_1h_ago}
                    rec = _make_record(
                        f"cand_{i:03d}",
                        content=f"旧记忆候选 {i}",
                        occurred_at=occ,
                        importance=0.50,
                        salience=0.50,
                        metadata=meta,
                    )
                    await store.insert_memory(rec)
                pool = await store.list_decay_candidate_pool(
                    limit=50,
                    exclude_faded_since=exclude_since,
                    fade_floor=0.25,
                )
                ids = [r.id for r in pool]
                self.assertEqual(30, len(ids))
                self.assertTrue(all(int(mid.split("_")[1]) >= 120 for mid in ids))
            finally:
                store.close()


class KgBatchAndAtlasSecurityTests(unittest.IsolatedAsyncioTestCase):
    """Single-tx KG batch commit, idempotent watermark, and Atlas restricted/redaction/LIMIT guards."""

    async def test_kg_single_commit_and_idempotent_backfill(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                ctx = SessionContext(
                    session_id="qq:GroupMessage:g1",
                    scope="group",
                    platform="qq",
                    user_id="u1",
                    user_name="小月",
                    group_id="g1",
                    bot_id="b1",
                    persona_id="p1",
                )
                summary = _make_record(
                    "kg_sum_1",
                    scope="group",
                    group_id="g1",
                    session_id="qq:GroupMessage:g1",
                    visibility="group_public",
                    content="小月和阿瓜讨论成都旅游和重庆火锅计划",
                    metadata={
                        "participants": ["小月", "阿瓜"],
                        "topics": ["成都旅游", "火锅"],
                        "key_facts": ["小月喜欢微辣火锅", "阿瓜推荐去成都旅游看熊猫"],
                        "associations": [
                            {"cue": "熊猫", "tag": "地点", "content": "成都旅游", "layer": "topic"}
                        ],
                    },
                )
                await service.store.insert_memory(summary)

                commits: list[str] = []
                service.store._conn.set_trace_callback(
                    lambda sql: commits.append(sql) if sql.strip().upper().startswith("COMMIT") else None
                )
                try:
                    edges = await service._index_summary_knowledge_graph_inner(
                        ctx, summary, summary.metadata, summary.id
                    )
                finally:
                    service.store._conn.set_trace_callback(None)

                self.assertGreaterEqual(edges, 5)
                # Entire summary KG indexing MUST commit in a single SQLite transaction!
                self.assertEqual(1, len(commits))

                updated = await service.store.get_memory(summary.id)
                assert updated is not None
                self.assertEqual(service.KG_INDEXED_VERSION, updated.metadata.get("kg_indexed_version"))

                # Second backfill run MUST skip already-indexed summary (0 processed).
                indexed_calls = 0
                orig_inner = service._index_summary_knowledge_graph_inner

                async def _spy(*args, **kwargs):
                    nonlocal indexed_calls
                    indexed_calls += 1
                    return await orig_inner(*args, **kwargs)

                service._index_summary_knowledge_graph_inner = _spy  # type: ignore[method-assign]
                backfilled = await service._backfill_knowledge_graph()
                self.assertEqual(0, int(backfilled.get("processed", 0)))
                self.assertEqual(0, indexed_calls)
            finally:
                await service.aclose()

    async def test_atlas_excludes_restricted_redacts_secrets_and_applies_limits(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "atlas_sec.db")
            store.initialize()
            try:
                restricted = _make_record(
                    "sec_restricted",
                    content="机密信息 秘钥 sk-1234567890abcdef1234567890abcdef 绝不外泄",
                    sensitivity="restricted",
                )
                internal_with_secret = _make_record(
                    "sec_internal",
                    content="普通记忆里不小心粘贴了 sk-abcdef1234567890abcdef1234567890 测试",
                    sensitivity="internal",
                )
                await store.insert_memory(restricted)
                await store.insert_memory(internal_with_secret)

                atlas = AtlasService(store)
                with store._read_conn_sync() as conn:
                    meta, _topics, _emo = atlas._load_memory_metadata_sync(
                        conn, scope="", bot_id="", include_archived=False
                    )
                    snippets = atlas._fetch_snippets_sync(conn, ["sec_restricted", "sec_internal"])
                self.assertNotIn("sec_restricted", meta)
                self.assertIn("sec_internal", meta)
                self.assertNotIn("sk-abcdef1234567890", meta["sec_internal"]["content_snippet"])

                self.assertNotIn("sec_restricted", snippets)
                self.assertIn("sec_internal", snippets)
                self.assertNotIn("sk-abcdef1234567890", str(snippets["sec_internal"]))

                probe = atlas._probe_fts_fallback_sync(
                    query="测试",
                    top_k=10,
                    scope="",
                    bot_id="",
                    vs_payload={},
                    fallback_reason="offline_fts",
                )
                probe_ids = [str(item.get("memory_id") or item.get("id") or "") for item in (probe.get("matches") or probe.get("results") or probe.get("hits") or [])]
                self.assertNotIn("sec_restricted", probe_ids)
                self.assertIn("sec_internal", probe_ids)
            finally:
                store.close()


class ConcurrencyQueueAndSummaryBudgetTests(unittest.IsolatedAsyncioTestCase):
    """ContextVar isolation, non-blocking FIFO observe queue, and summary wall-clock budget."""

    async def test_contextvar_diagnostic_isolation_under_concurrent_sessions(self) -> None:
        results: dict[str, tuple[str, str]] = {}

        async def _session_task(name: str, delay: float) -> None:
            tok_t = _HOOK_STAGE_TIMER.set(f"timer_{name}")
            tok_p = _TURN_RETRIEVAL_PATH_INFO.set({"session": name})
            try:
                await asyncio.sleep(delay)
                results[name] = (
                    str(_HOOK_STAGE_TIMER.get()),
                    str((_TURN_RETRIEVAL_PATH_INFO.get() or {}).get("session")),
                )
            finally:
                _HOOK_STAGE_TIMER.reset(tok_t)
                _TURN_RETRIEVAL_PATH_INFO.reset(tok_p)

        await asyncio.gather(_session_task("A", 0.05), _session_task("B", 0.01))
        self.assertEqual(("timer_A", "A"), results["A"])
        self.assertEqual(("timer_B", "B"), results["B"])
        self.assertIsNone(_HOOK_STAGE_TIMER.get())
        self.assertIsNone(_TURN_RETRIEVAL_PATH_INFO.get())

    async def test_observe_queue_non_blocking_under_write_lock_and_preserves_fifo(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                async def _resolve(ev, **_kw):
                    return SessionContext(
                        session_id=ev.session_id,
                        scope="private",
                        platform="qq",
                        user_id=ev.user_id,
                        user_name=ev.user_name,
                        bot_id=ev.bot_id,
                        persona_id="p1",
                        message_id=ev.message_id,
                        message_text=ev.message_str,
                    )

                service.identity.resolve_event_context = _resolve  # type: ignore[method-assign]
                service.maybe_summarize_session = AsyncMock(return_value=0)  # type: ignore[method-assign]

                lock_acquired = threading.Event()
                release_lock = threading.Event()

                def _hold_write_lock() -> None:
                    with service.store._lock:
                        lock_acquired.set()
                        release_lock.wait(timeout=3.0)

                holder = threading.Thread(target=_hold_write_lock, daemon=True)
                holder.start()
                self.assertTrue(lock_acquired.wait(timeout=2.0))
                try:
                    t0 = time.monotonic()
                    for idx in range(3):
                        await service.handle_group_message(
                            _FakeEvent(f"第{idx + 1}条保序消息", message_id=f"fifo-{idx + 1}")
                        )
                    enqueue_ms = (time.monotonic() - t0) * 1000.0
                    # Must NOT block on the held SQLite write lock!
                    self.assertLess(enqueue_ms, 150.0)
                finally:
                    release_lock.set()
                    holder.join(timeout=2.0)

                db_path = service.store.db_path
                await service.aclose()
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        "SELECT message_id FROM timeline WHERE session_id=? ORDER BY rowid ASC",
                        ("qq:FriendMessage:u1",),
                    ).fetchall()
                self.assertEqual(
                    ["fifo-1", "fifo-2", "fifo-3"],
                    [row["message_id"] for row in rows],
                )
            finally:
                await service.aclose()

    async def test_maybe_summarize_session_honors_wall_clock_budget_and_max_attempts(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(
                Path(tmp),
                {
                    "summary": {
                        "enabled": True,
                        "min_messages": 2,
                        "batch_size": 2,
                        "max_calls_per_batch": 1,
                        "max_total_attempts_per_run": 2,
                        "run_total_budget_seconds": 0.35,
                        "provider_timeout_seconds": 0.25,
                    }
                },
            )
            try:
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u_budget",
                    scope="private",
                    platform="qq",
                    user_id="u_budget",
                    user_name="预算测试",
                    bot_id="b1",
                    persona_id="p1",
                )
                for idx in range(4):
                    await service.store.add_timeline_event(
                        event_type="user_message",
                        session_id=ctx.session_id,
                        scope="private",
                        subject_id="u_budget",
                        object_id=ctx.current_target_id,
                        content=f"预算测试聊天消息内容 {idx} 需要被总结",
                        metadata={
                            "owner_bot_id": "b1",
                            "platform": "qq",
                            "persona_id": "p1",
                            "message_id": f"bmsg-{idx}",
                        },
                    )

                call_count = 0

                class _SlowFailProvider:
                    async def text_chat(self, *args, **kwargs):
                        nonlocal call_count
                        call_count += 1
                        await asyncio.sleep(0.18)
                        raise RuntimeError("transient_provider_error")

                service._resolve_summary_provider_candidates = lambda: [
                    (f"p{i}", _SlowFailProvider()) for i in range(4)
                ]  # type: ignore[method-assign]
                started = time.monotonic()
                await service.maybe_summarize_session(ctx, force=True)
                elapsed = time.monotonic() - started
                self.assertLessEqual(call_count, 2)
                self.assertLess(elapsed, 1.5)
                lock = service._summary_locks.get(ctx.session_id)
                self.assertTrue(lock is None or not lock.locked())
            finally:
                await service.aclose()


class VectorCacheLockFreeAndShadowFixTests(unittest.IsolatedAsyncioTestCase):
    """Vector owned_bytes billing, <=4 pool + tiered cache, CoW prewarm, and shadow cache invalidation."""

    def test_read_pool_cap_and_role_tiered_page_cache(self) -> None:
        self.assertLessEqual(_read_pool_capacity(total_memory_mb=32768, cpu_count=16), 4)
        p_main = _sqlite_connection_pragmas(role="main", total_memory_mb=32768, cpu_count=16)
        p_read = _sqlite_connection_pragmas(role="read", total_memory_mb=32768, cpu_count=16)
        p_pool = _sqlite_connection_pragmas(role="pool", total_memory_mb=32768, cpu_count=16)
        self.assertEqual(-65536, p_main["cache_size"])
        self.assertEqual(-16384, p_read["cache_size"])
        self.assertEqual(-8192, p_pool["cache_size"])
        # Total SQLite page cache across 1 main + 3 dedicated read + 4 pooled <= 160 MiB.
        total_kb = abs(p_main["cache_size"]) + 3 * abs(p_read["cache_size"]) + p_main["read_pool_size"] * abs(p_pool["cache_size"])
        self.assertLessEqual(total_kb, 160 * 1024)

    async def test_search_cache_bills_owned_bytes_so_two_large_views_coexist(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "owned_bytes.db")
            store.initialize()
            try:
                # 1024-dim float32 * 400 rows = ~1.6 MB logical per view; set budget = 2.0 MB.
                # Under old byte_size billing, 1.6 + 1.6 = 3.2 MB > 2.0 MB -> thrashing!
                # Under owned_bytes billing, each zero-copy view owns only ~120 KB -> both coexist!
                dim = 1024
                vec = [1.0] + [0.0] * (dim - 1)
                with store._lock, store._conn:
                    for i in range(400):
                        rec = _make_record(
                            f"vb_{i:03d}",
                            scope="group",
                            group_id="g_shared",
                            session_id="qq:GroupMessage:g_shared",
                            visibility="group_public",
                            content=f"共享零拷贝向量记忆 {i}",
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT OR REPLACE INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "p1", memory_embedding_text_hash(rec), dim, _pack_embedding_vector(vec), rec.created_at, rec.updated_at),
                        )
                store.vector_snapshot_cache_bytes = 2 * 1024 * 1024
                rev = store._memory_revision_sync()
                cancel = threading.Event()
                # Prewarm shared corpus first so both scopes build zero-copy views over it.
                vector_search.prewarm_vector_corpus_sync(store, provider_id="p1", dimension=dim)

                vector_search.search_embeddings_sync(
                    store, "p1", vec, rev, ("scope_A",), lambda _m: True, False, 5, 0.0, 400, 1200, time.time(), cancel
                )
                vector_search.search_embeddings_sync(
                    store, "p1", vec, rev, ("scope_B",), lambda _m: True, False, 5, 0.0, 400, 1200, time.time(), cancel
                )
                self.assertEqual(2, len(store._vector_search_cache))
                snaps = list(store._vector_search_cache.values())
                self.assertGreater(sum(s.byte_size for s in snaps), store.vector_snapshot_cache_bytes)
                self.assertLess(sum(s.owned_bytes for s in snaps), store.vector_snapshot_cache_bytes)
            finally:
                store.close()

    async def test_hot_cached_search_returns_under_30ms_during_slow_prewarm(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "cow_prewarm.db")
            store.initialize()
            try:
                vec = [1.0, 0.0, 0.0, 0.0]
                for i in range(10):
                    rec = _make_record(f"cow_{i}", content=f"预热并发记忆 {i}")
                    await store.insert_memory(rec)
                    await store.upsert_memory_embedding(
                        memory_id=rec.id,
                        provider_id="p1",
                        text_hash=memory_embedding_text_hash(rec),
                        vector=vec,
                    )
                rev = store._memory_revision_sync()
                cancel = threading.Event()
                # Warm hot snapshot for scope_hot.
                vector_search.search_embeddings_sync(
                    store, "p1", vec, rev, ("scope_hot",), lambda _m: True, False, 5, 0.0, 64, 1200, time.time(), cancel
                )
                # Clear corpus_cache only so prewarm has to rebuild from SQLite while hot search_cache stays warm!
                with store._vector_search_lock:
                    store._vector_corpus_cache.clear()

                prewarm_entered = threading.Event()
                orig_populate = vector_search._populate_corpus_from_rows

                def _slow_populate(*args, **kwargs):
                    prewarm_entered.set()
                    time.sleep(0.6)
                    return orig_populate(*args, **kwargs)

                prewarm_errors: list[BaseException] = []

                def _run_prewarm() -> None:
                    try:
                        vector_search.prewarm_vector_corpus_sync(store, provider_id="p1", dimension=4)
                    except BaseException as exc:
                        prewarm_errors.append(exc)

                with patch.object(vector_search, "_populate_corpus_from_rows", side_effect=_slow_populate):
                    t = threading.Thread(target=_run_prewarm, daemon=True)
                    t.start()
                    self.assertTrue(prewarm_entered.wait(timeout=2.0))
                    started = time.perf_counter()
                    res, _scores, info = vector_search.search_embeddings_sync(
                        store, "p1", vec, rev, ("scope_hot",), lambda _m: True, False, 5, 0.0, 64, 1200, time.time(), cancel
                    )
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    t.join(timeout=3.0)

                self.assertEqual([], prewarm_errors)
                self.assertTrue(info["embedding_cache_hit"])
                self.assertEqual(5, len(res))
                self.assertLess(elapsed_ms, 30.0)
            finally:
                store.close()

    async def test_shadow_cutover_clears_shared_query_cache_and_10_thread_stress_zero_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "shadow_fix.db")
            store.initialize()
            try:
                dummy_provider = SimpleNamespace(name="emb")
                vector_search.put_shared_query_embedding(dummy_provider, "p1", "hello", [1.0, 0.0])
                self.assertEqual(
                    [1.0, 0.0],
                    vector_search.get_shared_query_embedding(dummy_provider, "p1", "hello", 60.0),
                )
                shadow_embedding._clear_store_vector_caches(store)
                # Must actually clear the shared query embedding cache (no misspelled ImportError)!
                self.assertEqual(
                    [],
                    vector_search.get_shared_query_embedding(dummy_provider, "p1", "hello", 60.0),
                )

                # 10-thread stress: concurrent search_embeddings_sync + invalidate_vector_caches_sync -> 0 RuntimeError.
                vec = [1.0, 0.0, 0.0, 0.0]
                for i in range(6):
                    rec = _make_record(f"st_{i}", content=f"并发压测记忆 {i}")
                    await store.insert_memory(rec)
                    await store.upsert_memory_embedding(
                        memory_id=rec.id,
                        provider_id="p1",
                        text_hash=memory_embedding_text_hash(rec),
                        vector=vec,
                    )
                rev = store._memory_revision_sync()
                errors: list[BaseException] = []
                stop = threading.Event()

                def _searcher(idx: int) -> None:
                    cancel = threading.Event()
                    for _ in range(15):
                        if stop.is_set():
                            break
                        try:
                            vector_search.search_embeddings_sync(
                                store, "p1", vec, rev, (f"k_{idx % 3}",), lambda _m: True, False, 3, 0.0, 32, 1200, time.time(), cancel
                            )
                        except vector_search.VectorSnapshotChanged:
                            continue
                        except BaseException as exc:
                            errors.append(exc)
                            stop.set()
                            break

                def _invalidator() -> None:
                    for _ in range(25):
                        if stop.is_set():
                            break
                        try:
                            store.invalidate_vector_caches_sync()
                            time.sleep(0.001)
                        except BaseException as exc:
                            errors.append(exc)
                            stop.set()
                            break

                threads = [threading.Thread(target=_searcher, args=(i,)) for i in range(8)]
                threads.extend(threading.Thread(target=_invalidator) for _ in range(2))
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=10.0)
                self.assertEqual([], errors)
            finally:
                store.close()


class DualTrackChineseFts5Tests(unittest.IsolatedAsyncioTestCase):
    """Dual-track Chinese FTS5 across memory_fts, knowledge_label_cjk_fts, and timeline."""

    async def test_memory_fts_hits_all_five_cjk_and_mixed_classes(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "fts5_cjk.db")
            store.initialize()
            try:
                # Generate >600 distinct CJK bigrams before the tail keyword so old 512 cap would fail!
                filler_chars = [chr(0x4E00 + i) for i in range(700)]
                long_text = "".join(filler_chars) + " 终极尾词秘境宝藏"
                self.assertGreater(len(long_text), 700)

                recs = [
                    _make_record("c1", content="家里养了一只猫每天蹭人"),
                    _make_record("c2", content="周末约好了去吃重庆火锅"),
                    _make_record("c3", content="昨晚熬夜写Python代码顺便去B站看番还想买iPhone16"),
                    _make_record("c4", content=long_text),
                    _make_record("c5", content="去年秋天去成都旅游顺路吃了火锅"),
                ]
                for rec in recs:
                    await store.insert_memory(rec)

                def _fts_ids(terms: list[str]) -> set[str]:
                    with store._read_conn_sync() as conn:
                        rows = store._fts_candidate_rows(conn, terms, 20, False)
                    return {str(r["id"]) for r in rows}

                # 1) 1-char CJK
                self.assertIn("c1", _fts_ids(["猫"]))
                # 2) 2-char CJK
                self.assertIn("c2", _fts_ids(["火锅"]))
                # 3) Mixed CJK+ASCII
                self.assertIn("c3", _fts_ids(["写Python代码"]))
                self.assertIn("c3", _fts_ids(["去B站看番"]))
                self.assertIn("c3", _fts_ids(["买iPhone16"]))
                # 4) 800-char tail word (>512 bigrams)
                self.assertIn("c4", _fts_ids(["终极尾词秘境宝藏"]))
                # 5) Mixed 2-char + 4-char
                mixed_hits = _fts_ids(["火锅", "成都旅游"])
                self.assertIn("c5", mixed_hits)
                self.assertIn("c2", mixed_hits)
            finally:
                store.close()

    async def test_kg_cjk_fts_and_mixed_timeline_zero_full_table_scan(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "fts5_plan.db")
            store.initialize()
            try:
                self.assertTrue(store._knowledge_cjk_fts_enabled)
                n_hotpot = await store.upsert_knowledge_node(node_type="topic", label="重庆火锅")
                n_cat = await store.upsert_knowledge_node(node_type="topic", label="橘猫")
                n_py = await store.upsert_knowledge_node(node_type="topic", label="写Python代码")
                n_adj = await store.upsert_knowledge_node(node_type="topic", label="微辣红油锅底")
                await store.upsert_knowledge_edge(
                    source_node_id=n_hotpot,
                    target_node_id=n_adj,
                    relation_type="related",
                )

                hotpot_terms = await store.related_knowledge_terms(["火锅"], limit=10)
                self.assertIn("重庆火锅", hotpot_terms)
                self.assertIn("微辣红油锅底", hotpot_terms)
                self.assertIn("橘猫", await store.related_knowledge_terms(["猫"], limit=10))
                self.assertIn("写Python代码", await store.related_knowledge_terms(["写Python代码"], limit=10))

                # EXPLAIN QUERY PLAN for 2-char CJK KG lookup MUST use knowledge_label_cjk_fts (no SCAN knowledge_nodes).
                kg_clause = store._fts_term_clause("火锅")
                kg_plan = [
                    row[3]
                    for row in store._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT n.id, n.label FROM knowledge_nodes n "
                        "WHERE n.rowid IN (SELECT rowid FROM knowledge_label_cjk_fts WHERE knowledge_label_cjk_fts MATCH ?) "
                        "AND instr(lower(n.label), lower(?)) > 0",
                        (kg_clause, "火锅"),
                    ).fetchall()
                ]
                self.assertTrue(any("knowledge_label_cjk_fts" in step for step in kg_plan), kg_plan)
                self.assertFalse(any("SCAN n" in step or "SCAN knowledge_nodes" in step for step in kg_plan), kg_plan)

                # Timeline mixed 2-char + 4-char ("火锅" + "成都旅游") uses timeline_source_fts (no full scan).
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u_tl",
                    scope="private",
                    platform="qq",
                    user_id="u_tl",
                    bot_id="b1",
                    persona_id="p1",
                )
                meta = {"owner_bot_id": "b1", "platform": "qq", "persona_id": "p1"}
                both_id = await store.add_timeline_event(
                    event_type="user_message",
                    session_id=ctx.session_id,
                    scope="private",
                    subject_id="u_tl",
                    object_id=ctx.current_target_id,
                    content="去年去成都旅游吃了超香的火锅",
                    occurred_at="2026-09-01T12:00:00+00:00",
                    metadata=meta,
                )
                await store.add_timeline_event(
                    event_type="user_message",
                    session_id=ctx.session_id,
                    scope="private",
                    subject_id="u_tl",
                    object_id=ctx.current_target_id,
                    content="去年去成都旅游看了大熊猫",
                    occurred_at="2026-09-02T12:00:00+00:00",
                    metadata=meta,
                )
                await store.add_timeline_event(
                    event_type="user_message",
                    session_id=ctx.session_id,
                    scope="private",
                    subject_id="u_tl",
                    object_id=ctx.current_target_id,
                    content="昨晚在家吃火锅",
                    occurred_at="2026-09-03T12:00:00+00:00",
                    metadata=meta,
                )

                page = store._query_source_page_sync(
                    ctx,
                    SourceQuery(action="search", terms=("火锅", "成都旅游")),
                    limit=10,
                    boundary=None,
                    expected_revision=None,
                )
                self.assertEqual("fts5_trigram", page["path"])
                self.assertEqual([both_id], [row["id"] for row in page["rows"]])

                tl_plan = [
                    row[3]
                    for row in store._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT t.id FROM timeline t "
                        "WHERE t.rowid IN (SELECT rowid FROM timeline_source_fts WHERE timeline_source_fts MATCH ?) "
                        "AND instr(lower(t.content), lower(?)) > 0",
                        ('"成都旅游"', "火锅"),
                    ).fetchall()
                ]
                self.assertTrue(any("timeline_source_fts" in step for step in tl_plan), tl_plan)
                self.assertTrue(any("SEARCH t USING INTEGER PRIMARY KEY" in step for step in tl_plan), tl_plan)
                self.assertFalse(
                    any(step.startswith("SCAN t ") or step.startswith("SCAN timeline ") for step in tl_plan),
                    tl_plan,
                )
            finally:
                store.close()


class LifecycleAndInjectionConsistencyTests(unittest.IsolatedAsyncioTestCase):
    """Fuzzy refs, blocked.extend, person card cache key, dead method removal, atomic sleep_state, corpus metadata keys."""

    def test_fuzzy_impressions_record_included_memory_ids_and_memory_refs(self) -> None:
        composer = InjectionComposer(humanize_options={"enabled": True, "fuzzy_impression_max_items": 3})
        fuzzy_mem = _make_record("fuzzy_m1", content="好像提过想去冰岛看极光")
        fuzzy_mem.confidence = 0.35
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p1",
            message_text="还记得我想去哪旅游吗",
        )
        included_ids: list[str] = []
        rendered = composer.compose(
            ctx,
            [SearchResult(memory=fuzzy_mem, score=0.42, reason="expression=uncertain")],
            included_memory_ids=included_ids,
            skip_empty_context=False,
        )
        self.assertIn("fuzzy_m1", included_ids)
        self.assertIn("fuzzy_m1", [r["id"] for r in rendered.memory_refs])
        self.assertIn("<fuzzy_impressions>", str(rendered))

    def test_dead_select_relevant_facts_removed_and_corpus_metadata_whitelist_extended(self) -> None:
        self.assertFalse(hasattr(InjectionComposer, "_select_relevant_facts"))
        rec = _make_record(
            "ol_1",
            content="约定周五交报告",
            metadata={
                "resolved_at": "2026-10-05T12:00:00+00:00",
                "open_loop_status": "resolved",
                "open_loops": [{"text": "交报告", "status": "resolved"}],
                "superseded_by": "ol_2",
                "bulky_unused_blob": "x" * 5000,
            },
        )
        slim = vector_search._slim_corpus_memory(rec)
        self.assertEqual("2026-10-05T12:00:00+00:00", slim.metadata.get("resolved_at"))
        self.assertEqual("resolved", slim.metadata.get("open_loop_status"))
        self.assertEqual([{"text": "交报告", "status": "resolved"}], slim.metadata.get("open_loops"))
        self.assertEqual("ol_2", slim.metadata.get("superseded_by"))
        self.assertNotIn("bulky_unused_blob", slim.metadata)

    async def test_person_card_cache_key_and_atomic_sleep_state_write(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                ctx1 = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    user_name="小月",
                    bot_id="b1",
                    persona_id="p1",
                )
                ctx2 = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    user_name="阿月",
                    bot_id="b1",
                    persona_id="p1",
                )
                k1 = service._person_card_cache_key(ctx1, max_chars=240, max_items=4, relationship_score=0.2)
                k2 = service._person_card_cache_key(ctx1, max_chars=360, max_items=4, relationship_score=0.2)
                k3 = service._person_card_cache_key(ctx1, max_chars=240, max_items=6, relationship_score=0.2)
                k4 = service._person_card_cache_key(ctx1, max_chars=240, max_items=4, relationship_score=0.8)
                k5 = service._person_card_cache_key(ctx2, max_chars=240, max_items=4, relationship_score=0.2)
                self.assertEqual(5, len({k1, k2, k3, k4, k5}))

                # Atomic off-loop sleep_state write & async read.
                state = {"last_run_at": "2026-12-06T00:00:00+00:00", "status": "ok"}
                await asyncio.to_thread(service._write_sleep_state_atomic_sync, state)
                loaded = await service.sleep_status_async()
                self.assertEqual("2026-12-06T00:00:00+00:00", loaded.get("last_run_at"))
                self.assertEqual("ok", loaded.get("status"))
                self.assertTrue(service.sleep_state_path.exists())
            finally:
                await service.aclose()


if __name__ == "__main__":
    unittest.main()

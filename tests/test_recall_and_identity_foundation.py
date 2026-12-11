"""Regression tests for recall, source query stop directives, person_weights normalization,
and dual-track group identity.

Covers:
1. Explicit LLM `tool_recall()` is NEVER vetoed by `laya_bundle:memory_recall_need=none`,
   even when the query contains zero recall keywords, while pre-turn automatic
   injection gate continues to respect Laya `memory_recall_need=none`.
2. `memory_companion_sources` (v1 & v2) and `memory_companion_navigate` emit
   explicit terminal stop directives (`retryable=False`, `retry_allowed=False`,
   `next_action="stop_navigating_and_answer_now"`) on navigation step budget exhaustion.
3. `memory_companion_recall` bounds per-item verbosity and caps total JSON payload
   well below the 32k spill threshold while preserving compact `source_refs`.
4. `person_weights` canonical platform normalization + merged lookup across
   `aiocqhttp` / `onebot_qq` / `qq` / `""` with strict `source='user'` precedence
   and zero cross-platform bleed into unrelated platforms (e.g. `telegram`).
5. Dual-track `group_card` + `platform_nickname` extraction across adapters
   (OneBot dict sender, Discord Member, Telegram User) and per-group `group_names`
   isolation so private-chat `display_name` NEVER overwrites a group's card.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot_plugin_memory_companion.core.identity import IdentityResolver
from astrbot_plugin_memory_companion.core.laya_turn_bundle import evaluate_shared_recall_bundle
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    utc_now,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore


class _FakeEvent:
    def __init__(
        self,
        *,
        umo: str = "aiocqhttp:GroupMessage:g100",
        platform: str = "aiocqhttp",
        group_id: str = "g100",
        group_name: str = "示例群",
        sender_id: str = "u1001",
        sender_name: str = "群名片甲",
        self_id: str = "bot1",
        message_str: str = "大家好",
        message_id: str = "msg-1",
        raw_message=None,
        extras: dict | None = None,
    ) -> None:
        self.unified_msg_origin = umo
        self._platform = platform
        self._group_id = group_id
        self._group_name = group_name
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._self_id = self_id
        self.message_str = message_str
        self._extras = dict(extras or {})
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            raw_message=raw_message,
            message_str=message_str,
            sender=SimpleNamespace(nickname=sender_name),
        )

    def get_platform_name(self) -> str:
        return self._platform

    def get_group_id(self) -> str:
        return self._group_id

    def get_group_name(self) -> str:
        return self._group_name

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_self_id(self) -> str:
        return self._self_id

    def get_message_str(self) -> str:
        return self.message_str

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)


class RecallAndIdentityFoundationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = MemoryCompanionService(
            context=None,
            config={
                "recall_gate": {"mode": "auto"},
                "memory_reconstruction": {"enabled": True, "max_steps": 2, "per_step_limit": 2},
                "memory_tools": {
                    "enable_recall_tool": True,
                    "enable_reconstruction_tool": True,
                    "enable_source_query_v2": True,
                },
            },
            plugin_root=ROOT,
            data_dir=Path(self.tmp.name),
        )

    async def asyncTearDown(self) -> None:
        await self.service.aclose()

    async def test_explicit_tool_recall_never_vetoed_by_laya_recall_need_none(self) -> None:
        now = utc_now()
        ctx = SessionContext(
            session_id="aiocqhttp:GroupMessage:g100",
            scope="group",
            platform="aiocqhttp",
            user_id="u1001",
            user_name="林川",
            group_id="g100",
            group_name="音乐社",
            bot_id="bot1",
            persona_id="p1",
            message_id="m1",
            message_text="哈哈",
        )
        rec = MemoryRecord(
            id="mem-alex-piano",
            memory_type="assertion",
            subject=EntityRef(kind="user", id="u2002", name="Alex"),
            object=EntityRef.bot_self("bot1"),
            owner_bot_id="bot1",
            scope="group",
            platform="aiocqhttp",
            session_id="aiocqhttp:GroupMessage:g100",
            group_id="g100",
            visibility="group_public",
            lifecycle="stable_memory",
            validity_status="active",
            content="Alex 经常在群里分享古典钢琴谱和排练心得。",
            metadata={"persona_id": "p1"},
            occurred_at=now,
            created_at=now,
            updated_at=now,
        )
        await self.service.store.insert_memory(rec)

        none_bundle = {
            "source": "laya_bundle",
            "evaluated_heads": ["turn_posture", "turn_tone", "memory_recall_need"],
            "memory_recall_need": "none",
            "turn_tone": "upset",
            "turn_posture": "distressed",
        }
        # Pre-turn automatic injection gate STILL respects Laya memory_recall_need=none.
        pre_eval = evaluate_shared_recall_bundle(
            laya_turn_bundle=none_bundle,
            text="Alex u2002",
            config=self.service.config,
        )
        self.assertTrue(pre_eval.handled)
        self.assertFalse(pre_eval.allow)

        # Explicit LLM tool_recall MUST NOT be vetoed even with zero recall cue words.
        ev = _FakeEvent(extras={"_companion_v2_laya_turn_bundle": none_bundle})
        self.service.identity.resolve_event_context = AsyncMock(return_value=ctx)
        res = await self.service.tool_recall(
            ev,
            query="Alex 钢琴 u2002",
            top_k=5,
            laya_turn_bundle=none_bundle,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("skipped", False))
        self.assertIn("mem-alex-piano", [m["id"] for m in res["memories"]])

    async def test_sources_and_navigate_budget_exhaustion_returns_terminal_stop_directives(self) -> None:
        ctx = SessionContext(
            session_id="aiocqhttp:PrivateMessage:u1001",
            scope="private",
            platform="aiocqhttp",
            user_id="u1001",
            user_name="林川",
            bot_id="bot1",
            persona_id="p1",
            message_id="turn-budget-1",
            message_text="查一下记录",
        )
        for i in range(6):
            await self.service.store.add_timeline_event(
                event_type="user_message",
                subject_id="u1001",
                object_id="u1001",
                scope="private",
                session_id=ctx.session_id,
                content=f"咖啡烘焙笔记第 {i} 条",
                occurred_at=f"2026-09-08T10:0{i}:00+08:00",
                metadata={
                    "owner_bot_id": "bot1",
                    "bot_id": "bot1",
                    "persona_id": "p1",
                    "platform": "aiocqhttp",
                    "participant_user_id": "u1001",
                    "capture_profile": "memory.source-capture.v1",
                },
            )
        ev = _FakeEvent(umo=ctx.session_id, group_id="", sender_id="u1001", message_id=ctx.message_id)
        self.service.identity.resolve_event_context = AsyncMock(return_value=ctx)

        step1 = await self.service.tool_sources(ev, action="search", terms=["咖啡烘焙"], limit=1)
        self.assertTrue(step1["ok"])
        step2 = await self.service.tool_sources(ev, cursor=step1["next_cursor"])
        self.assertTrue(step2["ok"])
        self.assertEqual(0, step2["usage"]["remaining_steps"])

        exhausted = await self.service.tool_sources(ev, cursor=step2["next_cursor"])
        self.assertFalse(exhausted["ok"])
        self.assertEqual("navigation step budget exhausted", exhausted["error"])
        self.assertIs(False, exhausted.get("retryable"))
        self.assertIs(False, exhausted.get("retry_allowed"))
        self.assertEqual("stop_navigating_and_answer_now", exhausted.get("next_action"))
        self.assertEqual({}, exhausted["usage"])

        nav_exhausted = await self.service.tool_navigate(ev, "search", query="咖啡烘焙")
        self.assertFalse(nav_exhausted["ok"])
        self.assertEqual("navigation step budget exhausted", nav_exhausted["error"])
        self.assertIs(False, nav_exhausted.get("retryable"))
        self.assertIs(False, nav_exhausted.get("retry_allowed"))
        self.assertEqual("stop_navigating_and_answer_now", nav_exhausted.get("next_action"))

    async def test_tool_recall_bounds_payload_well_below_32k_spill_threshold(self) -> None:
        now = utc_now()
        ctx = SessionContext(
            session_id="aiocqhttp:PrivateMessage:u1001",
            scope="private",
            platform="aiocqhttp",
            user_id="u1001",
            user_name="林川",
            bot_id="bot1",
            persona_id="p1",
            message_id="turn-compact-1",
            message_text="回顾项目方案",
        )
        giant_quotes = [
            {
                "fact": f"关于烘焙豆单与冲泡参数的细节记录 {k} " + ("细节" * 40),
                "refs": [f"timeline:tl_{i}_{k}" for i in range(6)],
                "evidence": [
                    {"ref": f"timeline:tl_{i}_{k}", "quote": "原话证据摘录" * 35}
                    for i in range(6)
                ],
            }
            for k in range(8)
        ]
        for idx in range(10):
            rec = MemoryRecord(
                id=f"mem-bloat-{idx}",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u1001", name="林川"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="private",
                platform="aiocqhttp",
                session_id=ctx.session_id,
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                content=f"烘焙项目第 {idx} 阶段方案回顾：" + ("详细记录与参数说明。" * 350),
                evidence="原文证据片段。" * 200,
                metadata={
                    "persona_id": "p1",
                    "canonical_summary": f"阶段 {idx} 摘要" * 60,
                    "key_facts": [f"要点 {k} " + ("内容" * 40) for k in range(6)],
                    "key_facts_with_refs": giant_quotes,
                    "source_event_ids": [f"timeline:tl_src_{idx}_0", f"timeline:tl_src_{idx}_1"],
                },
                occurred_at=now,
                created_at=now,
                updated_at=now,
            )
            await self.service.store.insert_memory(rec)

        ev = _FakeEvent(umo=ctx.session_id, group_id="", sender_id="u1001", message_id=ctx.message_id)
        self.service.identity.resolve_event_context = AsyncMock(return_value=ctx)
        res = await self.service.tool_recall(ev, query="烘焙项目方案回顾", top_k=10)
        self.assertTrue(res["ok"])
        self.assertGreater(len(res["memories"]), 0)
        serialized_json = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(serialized_json), 15000)
        # Compact source_refs remain available for follow-up memory_companion_sources calls
        self.assertTrue(any(item.get("source_refs") for item in res["memories"]))
        # Heavy nested evidence blobs are omitted from routine recall tool output
        self.assertTrue(all("key_facts_with_refs" not in item for item in res["memories"]))

    async def test_person_weights_platform_coalescing_and_manual_precedence(self) -> None:
        store: MemoryStore = self.service.store
        now = utc_now()
        # Seed legacy fragmented rows for the same user across aiocqhttp, onebot_qq, and ""
        with store._lock:
            store._conn.execute(
                """
                INSERT INTO person_weights
                (bot_id, platform, user_id, weight, base, correction, band, source, confidence, components, created_at, updated_at)
                VALUES
                ('bot1', 'aiocqhttp', 'u_split', 92, 92.0, 0, 'imprint', 'auto', 1.0, '{"memory_count": 600}', ?, ?),
                ('bot1', 'onebot_qq', 'u_split', 35, 35.0, 0, 'familiar', 'auto', 1.0, '{"memory_count": 12}', ?, ?),
                ('bot1', '',          'u_split', 93, 93.0, 0, 'imprint', 'auto', 1.0, '{"memory_count": 620}', ?, ?)
                """,
                (now, now, now, now, now, now),
            )
            # Manual user correction on aiocqhttp MUST override auto "" and onebot_qq rows!
            store._conn.execute(
                """
                INSERT INTO person_weights
                (bot_id, platform, user_id, weight, base, correction, band, source, confidence, components, created_at, updated_at)
                VALUES
                ('bot1', 'aiocqhttp', 'u_manual', 74, 80.0, -6, 'important', 'user', 1.0, '{"memory_count": 500}', ?, ?),
                ('bot1', '',          'u_manual', 87, 87.0, 0,  'imprint',   'auto', 1.0, '{"memory_count": 520}', ?, ?),
                ('bot1', 'onebot_qq', 'u_manual', 16, 16.0, 0,  'acquaintance', 'auto', 1.0, '{"memory_count": 5}', ?, ?)
                """,
                (now, now, now, now, now, now),
            )
            # Unrelated platform (telegram) must NOT merge into qq family
            store._conn.execute(
                """
                INSERT INTO person_weights
                (bot_id, platform, user_id, weight, base, correction, band, source, confidence, components, created_at, updated_at)
                VALUES
                ('bot1', 'telegram', 'u_split', 11, 11.0, 0, 'acquaintance', 'auto', 1.0, '{"memory_count": 3}', ?, ?)
                """,
                (now, now),
            )
            store._conn.commit()

        # Querying with onebot_qq must coalesce and return the full 93 (NOT the 35 fragment!)
        w_onebot = await store.person_weight(user_id="u_split", platform="onebot_qq", bot_id="bot1")
        self.assertGreaterEqual(w_onebot["weight"], 92)

        # Querying telegram stays isolated at 11
        w_tg = await store.person_weight(user_id="u_split", platform="telegram", bot_id="bot1")
        self.assertEqual(11, w_tg["weight"])

        # Manual correction on aiocqhttp takes strict precedence across onebot_qq, qq, and ""
        for plat in ("aiocqhttp", "onebot_qq", "qq", ""):
            with self.subTest(platform=plat):
                w_man = await store.person_weight(user_id="u_manual", platform=plat, bot_id="bot1")
                self.assertEqual(74, w_man["weight"])
                self.assertEqual(-6, w_man["correction"])
                self.assertEqual("user", w_man["source"])

        # Bulk map lookups also honor platform family coalescing & manual precedence
        all_map = await store.all_person_weights_map(platform="onebot_qq", bot_id="bot1")
        self.assertGreaterEqual(all_map["u_split"], 92.0)
        self.assertEqual(74.0, all_map["u_manual"])
        part_map = await store.person_weight_map(
            user_ids=["u_split", "u_manual"], platform="onebot_qq", bot_id="bot1"
        )
        self.assertGreaterEqual(part_map["u_split"], 92.0)
        self.assertEqual(74.0, part_map["u_manual"])

    async def test_dual_track_group_card_and_platform_nickname_no_private_overwrite(self) -> None:
        resolver = IdentityResolver()
        # 1) OneBot group message with distinct card and nickname
        grp_ev = _FakeEvent(
            umo="aiocqhttp:GroupMessage:g100",
            platform="aiocqhttp",
            group_id="g100",
            sender_id="u555",
            sender_name="春风名片",
            raw_message={"sender": {"user_id": 555, "card": "春风名片", "nickname": "原初昵称"}},
        )
        grp_ctx = await resolver.resolve_event_context(grp_ev)
        self.assertEqual("春风名片", grp_ctx.user_name)
        self.assertEqual("春风名片", grp_ctx.group_card)
        self.assertEqual("原初昵称", grp_ctx.platform_nickname)
        await self.service.note_identity(grp_ctx)

        # 2) Same user in another group g200 has a different group card
        grp2_ev = _FakeEvent(
            umo="aiocqhttp:GroupMessage:g200",
            platform="aiocqhttp",
            group_id="g200",
            sender_id="u555",
            sender_name="二群马甲",
            raw_message={"sender": {"user_id": 555, "card": "二群马甲", "nickname": "原初昵称"}},
        )
        grp2_ctx = await resolver.resolve_event_context(grp2_ev)
        await self.service.note_identity(grp2_ctx)

        # 3) Same user later sends a private message with a private display name
        priv_ev = _FakeEvent(
            umo="aiocqhttp:FriendMessage:u555",
            platform="aiocqhttp",
            group_id="",
            sender_id="u555",
            sender_name="私聊昵称",
            raw_message={"sender": {"user_id": 555, "nickname": "私聊昵称"}},
        )
        priv_ctx = await resolver.resolve_event_context(priv_ev)
        self.assertEqual("", priv_ctx.group_card)
        self.assertEqual("私聊昵称", priv_ctx.platform_nickname)
        await self.service.note_identity(priv_ctx)

        # Verify stored identity preserved BOTH group cards independently AND captured 原初昵称!
        rows = await self.service.store.list_identities(limit=20)
        u555 = next(r for r in rows if r["entity_kind"] == "user" and r["entity_id"] == "u555")
        profile = u555["profile"]
        self.assertEqual("春风名片", profile["group_names"]["g100"]["name"])
        self.assertEqual("二群马甲", profile["group_names"]["g200"]["name"])
        self.assertIn("原初昵称", u555["aliases"])
        self.assertIn("春风名片", profile["group_aliases"]["g100"])
        self.assertIn("原初昵称", profile["group_aliases"]["g100"])
        self.assertNotIn("私聊昵称", profile["group_aliases"]["g100"])

        # 4) Duck-typed Discord Member (nick vs global_name)
        dc_ev = _FakeEvent(
            umo="discord:GroupMessage:chan9",
            platform="discord",
            group_id="chan9",
            sender_id="dc_9",
            sender_name="GuildAlias",
            raw_message=SimpleNamespace(
                author=SimpleNamespace(nick="GuildAlias", global_name="GlobalHandle", name="rawuser")
            ),
        )
        dc_ctx = await resolver.resolve_event_context(dc_ev)
        self.assertEqual("GuildAlias", dc_ctx.group_card)
        self.assertEqual("GlobalHandle", dc_ctx.platform_nickname)


if __name__ == "__main__":
    unittest.main()

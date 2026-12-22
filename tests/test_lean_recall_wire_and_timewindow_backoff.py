# -*- coding: utf-8 -*-
"""Regression tests for lean recall wire payload, time-window backoff, and correction routing."""
from __future__ import annotations

import json
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.service import (  # noqa: E402
    MemoryCompanionService,
    _RECALL_STATIC_GUIDANCE,
    _RECALL_STATIC_GUIDANCE_V2,
)
from astrbot_plugin_memory_companion.core.time_intent import (  # noqa: E402
    time_intent_from_temporal_scope,
)
from astrbot_plugin_memory_companion.core.turn_signal import (  # noqa: E402
    TurnSignal,
    analyze_turn_signal,
)

TZ_SHANGHAI = timezone(timedelta(hours=8))
NOW_AFTERNOON = datetime(2026, 12, 21, 15, 39, 4, tzinfo=TZ_SHANGHAI)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _group_ctx(
    text: str,
    *,
    group_id: str = "g_music_101",
    user_id: str = "u_listener_01",
    user_name: str = "陈林",
    bot_id: str = "bot_test_01",
) -> SessionContext:
    return SessionContext(
        session_id=f"onebot_qq:GroupMessage:{group_id}",
        scope="group",
        platform="aiocqhttp",
        user_id=user_id,
        user_name=user_name,
        group_id=group_id,
        group_name="古典乐交流群",
        bot_id=bot_id,
        persona_id="p_test",
        message_text=text,
    )


def _group_event(
    text: str,
    *,
    group_id: str = "g_music_101",
    user_id: str = "u_listener_01",
    user_name: str = "陈林",
    bot_id: str = "bot_test_01",
):
    return types.SimpleNamespace(
        unified_msg_origin=f"onebot_qq:GroupMessage:{group_id}",
        get_platform_name=lambda: "aiocqhttp",
        get_group_id=lambda: group_id,
        get_group_name=lambda: "古典乐交流群",
        get_sender_id=lambda: user_id,
        get_sender_name=lambda: user_name,
        get_self_id=lambda: bot_id,
        message_obj=types.SimpleNamespace(message_str=text, message_id="msg-recall-1"),
    )


class LeanRecallAndTimeWindowBackoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for target_path in (
            "astrbot_plugin_memory_companion.core.time_intent._now",
            "astrbot_plugin_memory_companion.core.local_time.local_now",
        ):
            clock_patch = patch(target_path, return_value=NOW_AFTERNOON)
            clock_patch.start()
            self.addCleanup(clock_patch.stop)
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.service = MemoryCompanionService(
            context=None,
            config={
                "visibility": {
                    "enable_acl_rules": True,
                    "allow_group_public_in_private": True,
                    "allow_self_timeline_everywhere": True,
                    "hide_pending_review": True,
                },
                "retrieval": {
                    "mode": "basic",
                    "embedding_enabled": False,
                },
                "knowledge_graph": {
                    "retrieval_expansion_enabled": False,
                },
                "memory_tools": {
                    "enable_recall_tool": True,
                    "enable_query_progress": False,
                    "enable_reconstruction_tool": True,
                },
            },
            plugin_root=ROOT,
            data_dir=Path(self.temp.name),
        )
        self.addCleanup(self.service.close)

    async def test_recent_moments_suppressed_timeline_does_not_block_same_day_backoff(self) -> None:
        # Unrelated chatter 15 minutes ago (will populate time_window_timeline)
        recent_ts = _iso_utc(NOW_AFTERNOON - timedelta(minutes=15))
        await self.service.store.add_timeline_event(
            event_type="user_message",
            scope="group",
            session_id="onebot_qq:GroupMessage:g_music_101",
            subject_id="u_listener_01",
            object_id="g_music_101",
            content="刚下课回宿舍拿快递",
            occurred_at=recent_ts,
            metadata={"owner_bot_id": "bot_test_01", "group_id": "g_music_101", "user_name": "陈林"},
        )
        # Classical music summary from TODAY MORNING (05:57 — outside 1h recent_moments, inside same_day!)
        morning_ts = _iso_utc(NOW_AFTERNOON.replace(hour=5, minute=57, second=0))
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-morning-classical",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="bot_test_01", name="Bot"),
                object=EntityRef(kind="group", id="g_music_101", name="古典乐交流群"),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_music_101",
                platform="aiocqhttp",
                group_id="g_music_101",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_01",
                content="今天清晨在群里和陈林聊起古典钢琴曲，我给他推荐了肖邦的《黑键练习曲》、德彪西《帕斯比叶舞曲》和齐默尔曼版《船歌》。",
                confidence=0.92,
                importance=0.65,
                occurred_at=morning_ts,
                metadata={"owner_bot_id": "bot_test_01", "persona_id": "p_test"},
            )
        )

        ctx = _group_ctx("我不是经常让你推荐古典吗")
        ti = time_intent_from_temporal_scope(
            "recent_moments",
            now=NOW_AFTERNOON,
            decision_source="laya_bundle",
        )
        # Even when summary_like=True caused retrieval_query="" and timeline slot is suppressed by
        # short-reply policy, Stage 2 same-day backoff MUST recover today's morning classical memory.
        results, _blocked, slot_map, eff = await self.service._search_time_window_with_backoff(
            ctx,
            "",
            8,
            ti,
            now=NOW_AFTERNOON,
            suppress_timeline_slot=True,
            fallback_query=ctx.message_text,
        )
        hit_ids = {item.memory.id for item in results}
        self.assertIn("mem-morning-classical", hit_ids)
        self.assertEqual("same_day", eff.widened_stage)
        self.assertTrue(self.service._slot_map_has_memory_hits(slot_map))

    async def test_laya_recent_moments_unscoped_fallback_recovers_older_memory_while_explicit_date_stays_strict(
        self,
    ) -> None:
        # Classical music memory from 5 days ago (outside same calendar day)
        older_ts = _iso_utc(NOW_AFTERNOON - timedelta(days=5))
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem-5d-classical",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="bot_test_01", name="Bot"),
                object=EntityRef(kind="group", id="g_music_101", name="古典乐交流群"),
                scope="group",
                session_id="onebot_qq:GroupMessage:g_music_101",
                platform="aiocqhttp",
                group_id="g_music_101",
                visibility="group_public",
                lifecycle="stable_memory",
                owner_bot_id="bot_test_01",
                content="五天前晚上陈林聊起经常让我推荐古典乐，推荐了拉威尔《悼念公主的帕凡舞曲》的佩勒米泰尔录音版本。",
                confidence=0.92,
                importance=0.65,
                occurred_at=older_ts,
                metadata={"owner_bot_id": "bot_test_01", "persona_id": "p_test"},
            )
        )
        ctx = _group_ctx("我不是经常让你推荐古典吗")

        # 1) Laya recent_moments -> zero hits in today -> soft unscoped fallback finds older classical memory
        ti_recent = time_intent_from_temporal_scope(
            "recent_moments",
            now=NOW_AFTERNOON,
            decision_source="laya_bundle",
        )
        results, _blocked, _slots, eff = await self.service._search_time_window_with_backoff(
            ctx,
            "",
            8,
            ti_recent,
            now=NOW_AFTERNOON,
            suppress_timeline_slot=True,
            fallback_query=ctx.message_text,
        )
        self.assertIn("mem-5d-classical", {item.memory.id for item in results})
        self.assertFalse(eff.active)
        self.assertEqual("laya_recent_moments_unscoped_fallback", eff.decision_source)

        # 2) Explicit "yesterday" scope MUST strictly NEVER widen into 5-day-old memory
        ti_yesterday = time_intent_from_temporal_scope(
            "yesterday",
            now=NOW_AFTERNOON,
            decision_source="laya_bundle",
        )
        y_results, _yb, _ys, y_eff = await self.service._search_time_window_with_backoff(
            ctx,
            "昨天聊的古典",
            8,
            ti_yesterday,
            now=NOW_AFTERNOON,
            fallback_query="昨天聊的古典",
        )
        self.assertNotIn("mem-5d-classical", {item.memory.id for item in y_results})
        self.assertTrue(y_eff.active)

    async def test_current_correction_respects_laya_recall_and_substantive_clarifications(self) -> None:
        # 1) Substantive preference clarification with Laya recall_need="light" -> NOT suppressed
        msg_rich = "我明明更喜欢古典的说，但你想起来我了我很高兴"
        ctx_rich = _group_ctx(msg_rich)
        ts_laya = TurnSignal(
            kind="correction",
            low_information=False,
            reason="laya_bundle:memory_recall_need=light",
            signal_source="laya_bundle",
            memory_recall_need="light",
        )
        dec_laya = self.service._memory_route_decision(
            ctx_rich,
            ts_laya,
            time_intent_from_temporal_scope("none", now=NOW_AFTERNOON),
        )
        self.assertNotEqual("current_correction", dec_laya.layer)
        self.assertFalse(dec_laya.suppress_long_memory)

        # 2) Rich clarification even WITHOUT Laya -> NOT falsely suppressed as bare negation
        dec_nolaya = self.service._memory_route_decision(
            ctx_rich,
            analyze_turn_signal(msg_rich),
            time_intent_from_temporal_scope("none", now=NOW_AFTERNOON),
        )
        self.assertNotEqual("current_correction", dec_nolaya.layer)
        self.assertFalse(dec_nolaya.suppress_long_memory)

        # 3) Bare low-information correction without Laya recall need -> STILL suppressed as current_correction
        for bare in ("不对", "你记错了", "不是那个"):
            ctx_bare = _group_ctx(bare)
            dec_bare = self.service._memory_route_decision(
                ctx_bare,
                analyze_turn_signal(bare),
                time_intent_from_temporal_scope("none", now=NOW_AFTERNOON),
            )
            self.assertEqual("current_correction", dec_bare.layer, bare)
            self.assertTrue(dec_bare.suppress_long_memory, bare)

    async def test_recall_tool_wire_payload_is_lean_and_omits_internal_noise(self) -> None:
        ts = _iso_utc(NOW_AFTERNOON - timedelta(hours=2))
        # Seed 2 summaries + 8 short assertions (same shape as live 12.2K payload)
        for idx in range(2):
            await self.service.store.insert_memory(
                MemoryRecord(
                    id=f"mem-sum-{idx}",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="bot", id="bot_test_01", name="Bot"),
                    object=EntityRef(kind="group", id="g_music_101", name="古典乐交流群"),
                    scope="group",
                    session_id="onebot_qq:GroupMessage:g_music_101",
                    platform="aiocqhttp",
                    group_id="g_music_101",
                    visibility="group_public",
                    lifecycle="stable_memory",
                    owner_bot_id="bot_test_01",
                    content=f"清晨在群里和陈林聊古典钢琴曲（第{idx}段），推荐了肖邦黑键练习曲与巴赫三部创意曲。",
                    evidence=f"清晨在群里和陈林聊古典钢琴曲（第{idx}段），推荐了肖邦黑键练习曲与巴赫三部创意曲。",
                    tags=["古典", "钢琴", "群聊摘要", "音乐", "练习曲", "巴赫"],
                    occurred_at=ts,
                    importance=0.75,
                    metadata={
                        "owner_bot_id": "bot_test_01",
                        "persona_id": "p_test",
                        "canonical_summary": f"清晨在群里和陈林聊古典钢琴曲（第{idx}段），推荐了肖邦黑键练习曲与巴赫三部创意曲。",
                        "source_event_ids": [f"timeline:tl_sum_{idx}_1", f"timeline:tl_sum_{idx}_2"],
                    },
                )
            )
        for idx in range(8):
            await self.service.store.insert_memory(
                MemoryRecord(
                    id=f"mem-assert-{idx}",
                    memory_type="assertion",
                    subject=EntityRef(kind="user", id="u_listener_01", name="陈林"),
                    object=EntityRef(kind="bot", id="bot_test_01", name="Bot"),
                    scope="group",
                    session_id="onebot_qq:GroupMessage:g_music_101",
                    platform="aiocqhttp",
                    group_id="g_music_101",
                    visibility="group_public",
                    lifecycle="stable_memory",
                    owner_bot_id="bot_test_01",
                    content=f"古典偏好{idx}：喜欢肖邦与拉威尔钢琴独奏",
                    evidence=f"古典偏好{idx}：喜欢肖邦与拉威尔钢琴独奏",
                    tags=["古典", "肖邦", "拉威尔", "assertion", "music", "preference"],
                    occurred_at=ts,
                    importance=0.7,
                    metadata={"owner_bot_id": "bot_test_01", "persona_id": "p_test"},
                )
            )

        ev = _group_event("古典 肖邦 钢琴")
        ctx = _group_ctx("古典 肖邦 钢琴")
        with patch.object(self.service.identity, "resolve_event_context", AsyncMock(return_value=ctx)):
            res = await self.service.tool_recall(ev, query="古典 肖邦 钢琴", top_k=10)
        self.assertTrue(res["ok"])
        mems = res["memories"]
        self.assertEqual(10, len(mems))

        wire_json = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        # Lean wire payload for 10 items stays well below 4800 chars (vs ~12,200 chars previously!)
        self.assertLessEqual(len(wire_json), 4800, f"lean wire too large: {len(wire_json)}")

        banned_keys = {
            "reason",
            "memory_ref",
            "scope",
            "visibility",
            "sayability",
            "reality_level",
            "lifecycle",
            "durability",
            "session_id",
            "group_id",
            "occurred_at",
            "created_at_local",
            "tags",
            "score",
        }
        for entry in mems:
            self.assertEqual(set(), banned_keys.intersection(entry.keys()))
            self.assertIn("id", entry)
            self.assertIn("memory_type", entry)
            self.assertIn("content", entry)
            self.assertEqual("group:g_music_101", entry.get("source_scope"))
            self.assertTrue(entry.get("occurred_at_local"))
            self.assertNotIn("acl_private", entry)
            # Duplicate evidence_preview / canonical_summary must be omitted
            self.assertNotIn("evidence_preview", entry)
            self.assertNotIn("canonical_summary", entry)
            # Compact 8-char ver present when reconstruction is enabled
            self.assertEqual(8, len(entry.get("ver", "")))

        # Source refs preserved for summaries
        sum_items = [m for m in mems if m["memory_type"] == "conversation_summary"]
        self.assertTrue(all(m.get("source_refs") for m in sum_items))

        # Conditional acl_private flag appears ONLY on acl_allowed:private: items, and ver omitted when reconstruction off
        priv_rec = MemoryRecord(
            id="mem-priv-1",
            memory_type="explicit_memory",
            subject=EntityRef(kind="user", id="u_listener_01", name="陈林"),
            object=EntityRef(kind="bot", id="bot_test_01", name="Bot"),
            scope="private",
            session_id="onebot_qq:FriendMessage:u_listener_01",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="私聊约定周末练琴",
            occurred_at=ts,
        ).ensure_defaults()
        priv_entry, _ = MemoryCompanionService._serialize_recall_tool_item(
            SearchResult(
                memory=priv_rec,
                score=0.9,
                reason="acl_allowed:private:u_listener_01->group:g_music_101;bm25=3.2",
            ),
            include_memory_ref=False,
        )
        self.assertTrue(priv_entry.get("acl_private"))
        self.assertEqual("private", priv_entry.get("source_scope"))
        self.assertNotIn("ver", priv_entry)
        self.assertNotIn("reason", priv_entry)

    def test_recall_guidance_and_docstring_discourage_double_calls_and_round1_tool_search(self) -> None:
        from astrbot_plugin_memory_companion import main as plugin_main

        doc = plugin_main.MemoryCompanionPlugin.memory_companion_recall_tool.__doc__ or ""
        self.assertIn("重复并发调用", doc)
        self.assertIn("压缩句柄", doc)
        for guide in (_RECALL_STATIC_GUIDANCE, _RECALL_STATIC_GUIDANCE_V2):
            self.assertIn("memory_companion_recall", guide)
            self.assertIn("别首轮预搜", guide)


if __name__ == "__main__":
    unittest.main()

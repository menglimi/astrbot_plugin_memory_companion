"""G3 Zero-Vocabulary Laya Temporal Recall regression suite (15+ scenarios + SQL perf)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.laya_turn_bundle import (
    SharedTurnIntentBundle,
    extract_laya_turn_bundle,
    extract_temporal_recall_scope,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.recall_gate import (
    classify_temporal_recall_scope_via_laya,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.time_intent import (
    TEMPORAL_RECALL_SCOPE_CHOICES,
    TimeIntent,
    extract_temporal_intent_via_llm,
    parse_calendar_syntax_time_intent,
    parse_time_intent,
    time_intent_from_temporal_scope,
)
from astrbot_plugin_memory_companion.page_api import PluginPageApi


TZ_SHANGHAI = timezone(timedelta(hours=8))
NOW_AFTERNOON = datetime(2026, 12, 7, 15, 30, 0, tzinfo=TZ_SHANGHAI)  # Monday 15:30 +08
NOW_EARLY_MORNING = datetime(2026, 12, 7, 8, 0, 0, tzinfo=TZ_SHANGHAI)
NOW_TEN_AM = datetime(2026, 12, 7, 10, 0, 0, tzinfo=TZ_SHANGHAI)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _laya_event(
    scope: str,
    *,
    recall_need: str = "deep",
    evaluated_heads: tuple[str, ...] = ("memory_recall_need", "temporal_recall_scope"),
    focus_query: str = "",
) -> SimpleNamespace:
    bundle = {
        "source": "laya_bundle",
        "is_laya_bundle": True,
        "memory_recall_need": recall_need,
        "temporal_recall_scope": scope,
        "evaluated_heads": list(evaluated_heads),
    }
    if focus_query:
        bundle["temporal_focus_query"] = focus_query
    return SimpleNamespace(
        extra={"_companion_v2_laya_turn_bundle": bundle},
        get_extra=lambda k, default=None: bundle if k == "_companion_v2_laya_turn_bundle" else default,
    )


class G3ZeroVocabLayaTemporalRecallTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, extra_cfg: dict | None = None, *, context: object | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg = {
            "retrieval": {"mode": "basic"},
            "memory_injection": {"enable_injection_logs": False, "max_chars": 4000},
        }
        if extra_cfg:
            for k, v in extra_cfg.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **v}
                else:
                    cfg[k] = v
        service = MemoryCompanionService(
            context=context,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def private_ctx(message_text: str) -> SessionContext:
        return SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="阿明",
            bot_id="b1",
            message_text=message_text,
        )

    @staticmethod
    def make_memory(
        mem_id: str,
        content: str,
        occurred_dt: datetime,
        *,
        memory_type: str = "conversation_summary",
        metadata: dict | None = None,
        valid_from: str = "",
        valid_to: str = "",
        importance: float = 0.78,
    ) -> MemoryRecord:
        iso = _iso_utc(occurred_dt)
        return MemoryRecord(
            id=mem_id,
            memory_type=memory_type,
            subject=EntityRef(kind="user", id="u1", name="阿明"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            platform="qq",
            visibility="private_pair",
            sayability="direct",
            reality_level="real_user_fact",
            lifecycle="stable_memory",
            content=content,
            evidence=content,
            confidence=0.9,
            importance=importance,
            occurred_at=iso,
            created_at=iso,
            updated_at=iso,
            valid_from=valid_from,
            valid_to=valid_to,
            metadata=metadata or {},
        )

    # ------------------------------------------------------------------
    # Contract A & Architectural Red-Line Verification
    # ------------------------------------------------------------------
    def test_contract_a_exact_10_scopes_and_default_compat(self) -> None:
        expected = (
            "none",
            "recent_moments",
            "today_morning",
            "today_noon",
            "today_afternoon",
            "today_evening",
            "today_all",
            "yesterday",
            "recent_days",
            "specific_past",
        )
        self.assertEqual(expected, TEMPORAL_RECALL_SCOPE_CHOICES)
        # Legacy bundle without temporal_recall_scope remains valid & defaults to "none"
        legacy = extract_laya_turn_bundle({"source": "laya_bundle", "memory_recall_need": "light"})
        self.assertIsNotNone(legacy)
        assert legacy is not None
        self.assertEqual("none", legacy.temporal_recall_scope)
        self.assertFalse(legacy.has_temporal_scope)
        # Non-authoritative fallback bundle must be rejected
        scope, _ = extract_temporal_recall_scope(
            {"source": "fallback", "temporal_recall_scope": "today_morning"}
        )
        self.assertIsNone(scope)

    def test_old_9_char_hardcoded_filter_demolished_and_summary_allowed(self) -> None:
        service = self.make_service()
        self.assertEqual(set(), service._current_state_query_anchors("你早上干什么了？"))
        self.assertEqual(set(), service._current_state_query_anchors("你在干嘛"))
        self.assertEqual(set(), service._current_state_query_anchors("今天忙什么呢"))
        summary = self.make_memory(
            "sum-1",
            "和朋友排位连胜上了星耀。",
            datetime.now(TZ_SHANGHAI) - timedelta(hours=2),
            memory_type="conversation_summary",
        )
        self.assertTrue(service._memory_is_current_state_candidate(summary, set()))

    # ------------------------------------------------------------------
    # T1: Morning Honor of Kings, afternoon asks "你早上干了什么"
    # ------------------------------------------------------------------
    async def test_t01_morning_wzry_recalled_in_afternoon_and_old_coffee_blocked(self) -> None:
        service = self.make_service()
        m_today = self.make_memory(
            "mem-today-wzry",
            "和朋友打了几把王者荣耀，排位连胜上了星耀。",
            datetime(2026, 12, 7, 9, 30, tzinfo=TZ_SHANGHAI),
            memory_type="conversation_summary",
        )
        m_old = self.make_memory(
            "mem-old-coffee",
            "早上起床喝了杯美式咖啡，差点迟到。",
            datetime(2026, 11, 16, 8, 30, tzinfo=TZ_SHANGHAI),
            memory_type="explicit_memory",
        )
        await service.store.insert_memory(m_today)
        await service.store.insert_memory(m_old)

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.local_time.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI), patch(
            "astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI
        ):
            ctx = self.private_ctx("你早上干了什么")
            req = SimpleNamespace(prompt=ctx.message_text, contexts=[], extra_user_content_parts=[])
            event = _laya_event("today_morning")
            await service.inject_memories(ctx, req, event=event)

        injected_ids = req.memory_companion_injection_state["injected_memory_ids"]
        self.assertIn("mem-today-wzry", injected_ids)
        self.assertNotIn("mem-old-coffee", injected_ids)

    # ------------------------------------------------------------------
    # T2: Specific entity inside morning window ("今天早上玩王者赢了吗")
    # ------------------------------------------------------------------
    async def test_t02_morning_specific_query_ranks_wzry_first(self) -> None:
        service = self.make_service()
        m_soymilk = self.make_memory(
            "mem-soymilk",
            "去楼下便利店买了豆浆和包子。",
            datetime(2026, 12, 7, 8, 15, tzinfo=TZ_SHANGHAI),
        )
        m_wzry = self.make_memory(
            "mem-wzry",
            "和朋友打了几把王者荣耀，排位连胜赢了五把上了星耀。",
            datetime(2026, 12, 7, 9, 30, tzinfo=TZ_SHANGHAI),
        )
        m_old = self.make_memory(
            "mem-old-wzry",
            "三周前早上打王者连跪。",
            datetime(2026, 11, 16, 9, 0, tzinfo=TZ_SHANGHAI),
        )
        for rec in (m_soymilk, m_wzry, m_old):
            await service.store.insert_memory(rec)

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ):
            ti = time_intent_from_temporal_scope("today_morning", now=NOW_AFTERNOON)
            results, _blocked, _slots = await service.search_context_slots(
                "今天早上玩王者赢了吗",
                self.private_ctx("今天早上玩王者赢了吗"),
                8,
                time_intent=ti,
            )
        ids = [r.memory.id for r in results]
        self.assertIn("mem-wzry", ids)
        self.assertEqual("mem-wzry", ids[0])
        self.assertNotIn("mem-old-wzry", ids)

    # ------------------------------------------------------------------
    # T3: Summary + unsummarized timeline dual-source dedup & zero no_query_terms
    # ------------------------------------------------------------------
    async def test_t03_summary_and_unsummarized_timeline_dedup_no_query_terms_zero(self) -> None:
        service = self.make_service()
        m_sum = self.make_memory(
            "mem-morning-sum",
            "上午讨论了周末去植物园拍照的行程。",
            datetime(2026, 12, 7, 9, 30, tzinfo=TZ_SHANGHAI),
            memory_type="conversation_summary",
            metadata={
                "source_start_at": _iso_utc(datetime(2026, 12, 7, 9, 0, tzinfo=TZ_SHANGHAI)),
                "source_end_at": _iso_utc(datetime(2026, 12, 7, 10, 0, tzinfo=TZ_SHANGHAI)),
            },
        )
        await service.store.insert_memory(m_sum)
        # Covered timeline row (09:20) -> should be deduped against m_sum!
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u1",
            scope="private",
            subject_id="u1",
            object_id="b1",
            content="我们周末去植物园拍银杏吧。",
            occurred_at=_iso_utc(datetime(2026, 12, 7, 9, 20, tzinfo=TZ_SHANGHAI)),
            metadata={"bot_id": "b1", "platform": "qq"},
        )
        # Fresh unsummarized timeline row (11:10) -> must be preserved!
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u1",
            scope="private",
            subject_id="u1",
            object_id="b1",
            content="刚抢到了周五晚上的音乐会门票！",
            occurred_at=_iso_utc(datetime(2026, 12, 7, 11, 10, tzinfo=TZ_SHANGHAI)),
            metadata={"bot_id": "b1", "platform": "qq"},
        )

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ti = time_intent_from_temporal_scope("today_morning", now=NOW_AFTERNOON, summary_like=True)
            results, blocked, slot_map, _eff = await service._search_time_window_with_backoff(
                self.private_ctx("上午发生了什么"),
                "",
                10,
                ti,
                now=NOW_AFTERNOON,
            )

        self.assertNotIn("no_query_terms", {b.get("reason", "") for b in blocked})
        all_contents = "\n".join(r.memory.content for r in results)
        self.assertIn("植物园拍照", all_contents)
        self.assertIn("音乐会门票", all_contents)
        tl_contents = "\n".join(r.memory.content for r in slot_map.get("time_window_timeline", []))
        self.assertNotIn("拍银杏", tl_contents)
        self.assertIn("音乐会门票", tl_contents)

    # ------------------------------------------------------------------
    # T4: Today noon lunch summary not killed by current_state guard
    # ------------------------------------------------------------------
    async def test_t04_today_noon_lunch_recalled_without_current_state_drop(self) -> None:
        service = self.make_service()
        m_lunch = self.make_memory(
            "mem-lunch",
            "点了外卖海南鸡饭配冰柠檬茶。",
            datetime(2026, 12, 7, 12, 20, tzinfo=TZ_SHANGHAI),
            memory_type="conversation_summary",
        )
        await service.store.insert_memory(m_lunch)

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ctx = self.private_ctx("中午吃了啥")
            req = SimpleNamespace(prompt=ctx.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx, req, event=_laya_event("today_noon"))

        self.assertIn("mem-lunch", req.memory_companion_injection_state["injected_memory_ids"])

    # ------------------------------------------------------------------
    # T5: recent_moments via Laya bypasses recent_context suppression
    # ------------------------------------------------------------------
    async def test_t05_recent_moments_via_laya_recalls_fresh_timeline(self) -> None:
        service = self.make_service()
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u1",
            scope="private",
            subject_id="u1",
            object_id="b1",
            content="刚才我们在对下周露营装备清单，差一个天幕。",
            occurred_at=_iso_utc(datetime(2026, 12, 7, 15, 5, tzinfo=TZ_SHANGHAI)),
            metadata={"bot_id": "b1", "platform": "qq"},
        )
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ctx = self.private_ctx("刚才聊到哪了")
            req = SimpleNamespace(prompt=ctx.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx, req, event=_laya_event("recent_moments"))

        rendered = "\n".join(getattr(p, "text", str(p)) for p in req.extra_user_content_parts)
        self.assertIn("露营装备清单", rendered)

    # ------------------------------------------------------------------
    # T6: Pure numeric calendar arithmetic (N小时前 / N分钟前 / N天前)
    # ------------------------------------------------------------------
    async def test_t06_pure_calendar_relative_hours_minutes_days_no_laya(self) -> None:
        with patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI):
            ti_hours = parse_calendar_syntax_time_intent("两小时前我发给你的那个链接", now=NOW_AFTERNOON)
            self.assertTrue(ti_hours.active)
            self.assertEqual("relative_recent", ti_hours.granularity)
            self.assertEqual("2026-12-07 12:30", ti_hours.display_start)
            self.assertEqual("2026-12-07 14:30", ti_hours.display_end)
            self.assertIn("链接", ti_hours.stripped_query)

            ti_mins = parse_calendar_syntax_time_intent("30分钟前刚发的图", now=NOW_AFTERNOON)
            self.assertTrue(ti_mins.active)
            self.assertEqual("relative_recent", ti_mins.granularity)

            ti_days = parse_calendar_syntax_time_intent("3天前买的书", now=NOW_AFTERNOON)
            self.assertTrue(ti_days.active)
            self.assertEqual("2026-12-04", ti_days.display_start)
            self.assertEqual("2026-12-04", ti_days.display_end)

        service = self.make_service()
        m_link = self.make_memory(
            "mem-link",
            "发来了一个 GitHub 链接讨论缓存优化方案。",
            datetime(2026, 12, 7, 13, 30, tzinfo=TZ_SHANGHAI),
        )
        await service.store.insert_memory(m_link)
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ctx = self.private_ctx("两小时前我发给你的那个链接")
            req = SimpleNamespace(prompt=ctx.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx, req, event=SimpleNamespace())
        self.assertIn("mem-link", req.memory_companion_injection_state["injected_memory_ids"])

    # ------------------------------------------------------------------
    # T7: Cross-midnight yesterday buffer catches 00:45 late-night record
    # ------------------------------------------------------------------
    async def test_t07_cross_midnight_yesterday_buffer_catches_late_night(self) -> None:
        service = self.make_service()
        m_late = self.make_memory(
            "mem-late-night",
            "凌晨熬夜追完了动画大结局。",
            datetime(2026, 12, 7, 0, 45, tzinfo=TZ_SHANGHAI),
        )
        await service.store.insert_memory(m_late)
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ti = time_intent_from_temporal_scope("yesterday", now=NOW_AFTERNOON)
            results, _blocked, _slots, eff = await service._search_time_window_with_backoff(
                self.private_ctx("昨晚熬夜干嘛去了"),
                "昨晚熬夜干嘛去了",
                8,
                ti,
                now=NOW_AFTERNOON,
            )
        self.assertEqual("buffer", eff.widened_stage)
        self.assertIn("mem-late-night", [r.memory.id for r in results])

    # ------------------------------------------------------------------
    # T8: 08:00 asking evening -> Contract A <17:00 anchors last night
    # ------------------------------------------------------------------
    async def test_t08_early_morning_today_evening_anchors_last_night(self) -> None:
        with patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI):
            ti = time_intent_from_temporal_scope("today_evening", now=NOW_EARLY_MORNING)
        self.assertTrue(ti.active)
        self.assertEqual("2026-12-06 17:00", ti.display_start)
        self.assertEqual("2026-12-07 02:00", ti.display_end)

        service = self.make_service()
        m_last_eve = self.make_memory(
            "mem-last-eve",
            "昨晚九点半一起听了爵士乐直播。",
            datetime(2026, 12, 6, 21, 30, tzinfo=TZ_SHANGHAI),
        )
        await service.store.insert_memory(m_last_eve)
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_EARLY_MORNING), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ctx = self.private_ctx("晚上干了什么")
            req = SimpleNamespace(prompt=ctx.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx, req, event=_laya_event("today_evening"))
        self.assertIn("mem-last-eve", req.memory_companion_injection_state["injected_memory_ids"])

    # ------------------------------------------------------------------
    # T9: Future dinner plan -> Laya temporal_recall_scope="none"
    # ------------------------------------------------------------------
    async def test_t09_future_plan_laya_none_does_not_apply_past_window(self) -> None:
        service = self.make_service()
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_TEN_AM), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ):
            ctx = self.private_ctx("今晚准备吃什么")
            ti = await service._resolve_turn_time_intent(
                ctx, ctx.message_text, event=_laya_event("none", recall_need="light"), now=NOW_TEN_AM
            )
        self.assertFalse(ti.active)
        self.assertEqual("none", ti.temporal_scope)
        self.assertEqual("laya_bundle", ti.decision_source)

    # ------------------------------------------------------------------
    # T10: Habitual preference ("我平时早上喜欢喝美式") -> Laya "none"
    # ------------------------------------------------------------------
    async def test_t10_habitual_morning_americano_not_filtered_to_today(self) -> None:
        service = self.make_service()
        m_habit = self.make_memory(
            "mem-habit-americano",
            "阿明长期习惯：平时早上喜欢喝冰美式咖啡。",
            datetime(2026, 11, 10, 9, 0, tzinfo=TZ_SHANGHAI),
            memory_type="user_preference",
        )
        await service.store.insert_memory(m_habit)

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ):
            ctx = self.private_ctx("我平时早上喜欢喝美式")
            req = SimpleNamespace(prompt=ctx.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx, req, event=_laya_event("none", recall_need="light"))

        self.assertIn("mem-habit-americano", req.memory_companion_injection_state["injected_memory_ids"])

    # ------------------------------------------------------------------
    # T11: Pure ISO date arithmetic + recent_days scope
    # ------------------------------------------------------------------
    async def test_t11_iso_date_and_recent_days_window(self) -> None:
        service = self.make_service()
        m_dec5 = self.make_memory(
            "mem-dec5",
            "敲定了新版架构迁移方案。",
            datetime(2026, 12, 5, 15, 0, tzinfo=TZ_SHANGHAI),
        )
        m_dec7 = self.make_memory(
            "mem-dec7",
            "今天只聊了天气。",
            datetime(2026, 12, 7, 10, 0, tzinfo=TZ_SHANGHAI),
        )
        await service.store.insert_memory(m_dec5)
        await service.store.insert_memory(m_dec7)

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ):
            ti_iso = parse_calendar_syntax_time_intent("2026-12-05 我们聊的那个方案", now=NOW_AFTERNOON)
            self.assertTrue(ti_iso.active)
            self.assertEqual("2026-12-05", ti_iso.display_start)
            results, _b, _s = await service.search_context_slots(
                ti_iso.stripped_query,
                self.private_ctx("2026-12-05 我们聊的那个方案"),
                8,
                time_intent=ti_iso,
            )
            self.assertEqual(["mem-dec5"], [r.memory.id for r in results])

            ti_recent = time_intent_from_temporal_scope("recent_days", now=NOW_AFTERNOON)
            self.assertTrue(ti_recent.active)
            self.assertEqual("multi_day", ti_recent.granularity)
            self.assertFalse(ti_recent.strict_window)

    # ------------------------------------------------------------------
    # T12: Optional lightweight LLM extractor + standalone Laya degradation
    # ------------------------------------------------------------------
    async def test_t12_optional_aux_llm_and_standalone_laya_degradation(self) -> None:
        # 12a: Optional lightweight LLM resolves "上周五去了哪里" cleanly without word lists
        class _FakeAuxLLM:
            async def text_chat(self, prompt: str, system_prompt: str = ""):
                return SimpleNamespace(
                    completion_text='{"temporal_recall_scope":"specific_past","date_iso":"2026-12-04","start_hour":null,"end_hour":null,"focus_query":"","summary_like":true}'
                )

        with patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI):
            llm_ti = await extract_temporal_intent_via_llm(
                "上周五去了哪里", _FakeAuxLLM(), now=NOW_AFTERNOON
            )
        self.assertIsNotNone(llm_ti)
        assert llm_ti is not None
        self.assertTrue(llm_ti.active)
        self.assertEqual("2026-12-04", llm_ti.display_start)
        self.assertEqual("aux_llm", llm_ti.decision_source)

        # 12b: Standalone Laya DecisionService fallback works; paid OpenAIDecisionProvider is blocked
        class _LocalSystemOneDecision:
            provider_config = {"type": "system_one_decision"}

            async def ask(self, question, state):
                return SimpleNamespace(choice="today_morning")

        class _PaidOpenAIDecision:
            provider_config = {"type": "openai_decision"}

            async def ask(self, question, state):
                raise AssertionError("paid openai_decision must never be invoked")

        ctx_local = SimpleNamespace(
            decision=_LocalSystemOneDecision(),
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=_LocalSystemOneDecision(),
                decision_provider_insts=[_LocalSystemOneDecision()],
            ),
        )
        scope, src = await classify_temporal_recall_scope_via_laya(
            "你早上干了什么", context=ctx_local, now=NOW_AFTERNOON
        )
        self.assertEqual("today_morning", scope)
        self.assertEqual("laya_standalone", src)

        ctx_paid = SimpleNamespace(
            decision=_PaidOpenAIDecision(),
            provider_manager=SimpleNamespace(
                curr_decision_provider_inst=_PaidOpenAIDecision(),
                decision_provider_insts=[_PaidOpenAIDecision()],
            ),
        )
        scope_paid, _ = await classify_temporal_recall_scope_via_laya(
            "你早上干了什么", context=ctx_paid, now=NOW_AFTERNOON
        )
        self.assertIsNone(scope_paid)

    # ------------------------------------------------------------------
    # T13: Month-day arithmetic, cross-year rollback, and leap-day safety
    # ------------------------------------------------------------------
    def test_t13_month_day_and_cross_year_leap_day_calendar_arithmetic(self) -> None:
        with patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI):
            ti_same_year = parse_calendar_syntax_time_intent("12月3号说了什么", now=NOW_AFTERNOON)
            self.assertTrue(ti_same_year.active)
            self.assertEqual("2026-12-03", ti_same_year.display_start)

            jan_now = datetime(2027, 1, 5, 10, 0, tzinfo=TZ_SHANGHAI)
            ti_cross_year = parse_calendar_syntax_time_intent("12月28号我们去哪了", now=jan_now)
            self.assertTrue(ti_cross_year.active)
            self.assertEqual("2026-12-28", ti_cross_year.display_start)

            ti_leap = parse_calendar_syntax_time_intent("2月29日发生了什么", now=NOW_AFTERNOON)
            self.assertTrue(ti_leap.active)
            self.assertEqual("2024-02-29", ti_leap.display_start)

    # ------------------------------------------------------------------
    # T14: Point-event (+1s instead of +1d) must NOT bleed into next morning
    # ------------------------------------------------------------------
    def test_t14_point_event_at_2300_does_not_bleed_into_next_morning(self) -> None:
        engine = RetrievalEngine(None, None)
        point_iso = _iso_utc(datetime(2026, 12, 6, 23, 0, 0, tzinfo=TZ_SHANGHAI))
        point_mem = self.make_memory(
            "mem-point-2300",
            "昨夜十一点记录的点事件。",
            datetime(2026, 12, 6, 23, 0, 0, tzinfo=TZ_SHANGHAI),
            metadata={"start_at": point_iso, "end_at": point_iso},
            valid_from=point_iso,
            valid_to=point_iso,
        )
        with patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI):
            morning_ti = time_intent_from_temporal_scope("today_morning", now=NOW_AFTERNOON)
        self.assertFalse(engine._memory_overlaps_time_window(point_mem, morning_ti))

    # ------------------------------------------------------------------
    # T15: Smooth buffer backoff (12:20) & same-day cap (ZERO cross-day leak)
    # ------------------------------------------------------------------
    async def test_t15_buffer_backoff_and_strict_no_cross_day_leak(self) -> None:
        # 15a: Event at 12:20 (outside strict 05:00-12:00, inside buffer 04:00-13:00)
        service = self.make_service()
        m_border = self.make_memory(
            "mem-1220-wzry",
            "刚过十二点打完最后一把王者晋级赛。",
            datetime(2026, 12, 7, 12, 20, tzinfo=TZ_SHANGHAI),
        )
        m_old = self.make_memory(
            "mem-old-morning",
            "三周前早上喝了拿铁。",
            datetime(2026, 11, 16, 8, 30, tzinfo=TZ_SHANGHAI),
        )
        await service.store.insert_memory(m_border)
        await service.store.insert_memory(m_old)

        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ti = time_intent_from_temporal_scope("today_morning", now=NOW_AFTERNOON)
            results, _b, _s, eff = await service._search_time_window_with_backoff(
                self.private_ctx("早上干了什么"),
                "早上干了什么",
                8,
                ti,
                now=NOW_AFTERNOON,
            )
        self.assertEqual("buffer", eff.widened_stage)
        self.assertEqual(["mem-1220-wzry"], [r.memory.id for r in results])
        self.assertIn("tw_fit=0.25", results[0].reason)

        # 15b: Morning+buffer empty, afternoon record exists today -> same_day fallback, 0 cross-day leak
        service2 = self.make_service()
        m_afternoon = self.make_memory(
            "mem-1430",
            "下午两点半去取了快递。",
            datetime(2026, 12, 7, 14, 30, tzinfo=TZ_SHANGHAI),
        )
        m_old2 = self.make_memory(
            "mem-old-2",
            "三周前早上喝了拿铁。",
            datetime(2026, 11, 16, 8, 30, tzinfo=TZ_SHANGHAI),
        )
        await service2.store.insert_memory(m_afternoon)
        await service2.store.insert_memory(m_old2)
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ti2 = time_intent_from_temporal_scope("today_morning", now=NOW_AFTERNOON)
            results2, _b2, _s2, eff2 = await service2._search_time_window_with_backoff(
                self.private_ctx("早上干了什么"),
                "早上干了什么",
                8,
                ti2,
                now=NOW_AFTERNOON,
            )
        self.assertEqual("same_day", eff2.widened_stage)
        self.assertEqual(["mem-1430"], [r.memory.id for r in results2])

        # 15c: Today completely empty -> 0 hits (strictly never leaks old memory)
        service3 = self.make_service()
        await service3.store.insert_memory(m_old2)
        with patch("astrbot_plugin_memory_companion.core.time_intent._now", return_value=NOW_AFTERNOON), patch(
            "astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI
        ), patch("astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI):
            ti3 = time_intent_from_temporal_scope("today_morning", now=NOW_AFTERNOON)
            results3, _b3, _s3, _eff3 = await service3._search_time_window_with_backoff(
                self.private_ctx("早上干了什么"),
                "早上干了什么",
                8,
                ti3,
                now=NOW_AFTERNOON,
            )
        self.assertEqual([], results3)

    # ------------------------------------------------------------------
    # T16: SQL UNION bitemporal index EXPLAIN QUERY PLAN + P95 < 5ms
    # ------------------------------------------------------------------
    async def test_t16_sql_union_bitemporal_index_zero_full_scan_and_p95_under_5ms(self) -> None:
        service = self.make_service()
        base = datetime(2026, 10, 1, 0, 0, tzinfo=TZ_SHANGHAI)
        # Seed 1500 historical rows + 2 in-window rows (1 occurred_at, 1 bitemporal span)
        with service.store._lock:
            rows_to_insert = []
            for idx in range(1500):
                dt = base + timedelta(hours=idx)
                iso = _iso_utc(dt)
                rows_to_insert.append(
                    (
                        f"bulk-{idx}",
                        "explicit_memory",
                        "user",
                        "u1",
                        "阿明",
                        "bot",
                        "b1",
                        "private",
                        "qq:FriendMessage:u1",
                        "qq",
                        "private_pair",
                        "direct",
                        "real_user_fact",
                        "stable_memory",
                        "auto",
                        f"历史记录 {idx}",
                        0.8,
                        0.5,
                        "[]",
                        "{}",
                        iso,
                        iso,
                        iso,
                        "active",
                        "",
                        "",
                        "b1",
                    )
                )
            service.store._conn.executemany(
                """
                INSERT INTO memories (
                    id, memory_type, subject_kind, subject_id, subject_name,
                    object_kind, object_id, scope, session_id, platform,
                    visibility, sayability, reality_level, lifecycle, review_status,
                    content, confidence, importance, tags, metadata,
                    occurred_at, created_at, updated_at, validity_status,
                    valid_from, valid_to, owner_bot_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                rows_to_insert,
            )
            service.store._conn.commit()

        # Insert 1 standard occurred_at memory and 1 bitemporal span memory
        m_occ = self.make_memory(
            "hit-occurred",
            "今早发生了常规事件。",
            datetime(2026, 12, 7, 9, 0, tzinfo=TZ_SHANGHAI),
        )
        m_bitemp = self.make_memory(
            "hit-bitemporal",
            "从昨夜持续到今早十点的项目部署窗口。",
            datetime(2026, 12, 6, 22, 0, tzinfo=TZ_SHANGHAI),
            valid_from=_iso_utc(datetime(2026, 12, 6, 22, 0, tzinfo=TZ_SHANGHAI)),
            valid_to=_iso_utc(datetime(2026, 12, 7, 10, 0, tzinfo=TZ_SHANGHAI)),
        )
        await service.store.insert_memory(m_occ)
        await service.store.insert_memory(m_bitemp)

        start_iso = _iso_utc(datetime(2026, 12, 7, 5, 0, tzinfo=TZ_SHANGHAI))
        end_iso = _iso_utc(datetime(2026, 12, 7, 12, 0, tzinfo=TZ_SHANGHAI))

        # Verify EXPLAIN QUERY PLAN uses both indexes with ZERO SCAN memories
        from astrbot_plugin_memory_companion.core.store import _memory_time_sql

        where = f"lifecycle != 'archived' AND {service.store._recallable_memory_sql()} AND review_status != 'pending'"
        where_m = f"m.lifecycle != 'archived' AND {service.store._recallable_memory_sql('m')} AND m.review_status != 'pending'"
        time_sql = _memory_time_sql(include_updated=False)
        time_sql_m = _memory_time_sql(alias="m", include_updated=False)
        sql = f"""
            WITH cand_ids AS (
                SELECT id FROM memories
                WHERE {where} AND {time_sql} >= julianday(?) AND {time_sql} < julianday(?)
                UNION
                SELECT id FROM memories
                WHERE valid_from != '' AND valid_to != ''
                  AND julianday(valid_from) < julianday(?) AND julianday(valid_to) > julianday(?)
            )
            SELECT m.* FROM memories AS m
            JOIN cand_ids AS c ON m.id = c.id
            WHERE {where_m}
            ORDER BY {time_sql_m} DESC, m.importance DESC
            LIMIT ?
        """
        with service.store._lock:
            plan_lines = [
                str(r[3])
                for r in service.store._conn.execute(
                    "EXPLAIN QUERY PLAN " + sql,
                    [start_iso, end_iso, end_iso, start_iso, 50],
                ).fetchall()
            ]
        plan_text = "\n".join(plan_lines)
        self.assertTrue(
            "idx_memories_archive_time_order_nullif" in plan_text
            or "idx_memories_list_order" in plan_text,
            plan_text,
        )
        self.assertIn("idx_memories_bitemporal_window", plan_text)
        self.assertNotIn("SCAN memories", plan_text)

        # Verify both paths return exact hits and P95 < 5ms
        timings_ms: list[float] = []
        found_ids: set[str] = set()
        for _ in range(30):
            t0 = time.perf_counter()
            rows = service.store._time_window_candidate_rows(
                service.store._conn, start_iso, end_iso, 50, False
            )
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            found_ids = {str(r["id"]) for r in rows}
        self.assertEqual({"hit-occurred", "hit-bitemporal"}, found_ids)
        timings_ms.sort()
        p95_ms = timings_ms[int(len(timings_ms) * 0.95) - 1]
        self.assertLess(p95_ms, 5.0, f"Expected P95 < 5ms, got {p95_ms:.2f}ms")

    # ------------------------------------------------------------------
    # T17: Panel POST /search passes time_intent & returns diagnostics
    # ------------------------------------------------------------------
    async def test_t17_panel_search_passes_time_intent_and_diagnostics(self) -> None:
        service = self.make_service()
        m_today = self.make_memory(
            "mem-panel-morning",
            "今早打了王者荣耀五连胜。",
            datetime(2026, 12, 7, 9, 30, tzinfo=TZ_SHANGHAI),
        )
        m_old = self.make_memory(
            "mem-panel-old",
            "三周前早上喝咖啡。",
            datetime(2026, 11, 16, 8, 30, tzinfo=TZ_SHANGHAI),
        )
        await service.store.insert_memory(m_today)
        await service.store.insert_memory(m_old)

        plugin = SimpleNamespace(service=service)
        api = PluginPageApi(plugin)
        payload = {
            "query": "你早上干了什么",
            "temporal_recall_scope": "today_morning",
            "now": NOW_AFTERNOON.isoformat(),
            "simulate_chat_guards": True,
            "context_mode": "session",
            "scope": "private",
            "session_id": "qq:FriendMessage:u1",
            "user_id": "u1",
            "platform": "qq",
            "bot_id": "b1",
        }

        async def _fake_json():
            return payload

        captured: dict = {}

        def _fake_ok(data, status=200):
            captured["status"] = status
            captured["data"] = data
            return data

        api._json = _fake_json
        api._ok = _fake_ok
        with patch("astrbot_plugin_memory_companion.core.time_intent.local_tz", return_value=TZ_SHANGHAI), patch(
            "astrbot_plugin_memory_companion.core.service.local_tz", return_value=TZ_SHANGHAI
        ):
            await api.search()

        data = captured["data"]
        self.assertTrue(data["time_intent"]["active"])
        self.assertEqual("today_morning", data["time_intent"]["temporal_scope"])
        self.assertEqual("time_window", data["chat_guard_simulation"]["layer"])
        result_ids = [r["id"] for r in data["results"]]
        self.assertIn("mem-panel-morning", result_ids)
        self.assertNotIn("mem-panel-old", result_ids)


if __name__ == "__main__":
    unittest.main()

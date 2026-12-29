"""Regression suite: recall loop breaker, engine-only budget, verifier resilience, and cross-platform map authorization."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import normalize_assertion
from astrbot_plugin_memory_companion.core.first_person_verifier import (
    DEFAULT_FP_LLM_TIMEOUT_SECONDS,
    VERDICT_ADOPTED_CONFIRMATION,
    VERDICT_VERIFIED_SELF,
    verify_first_person_assertions,
)
from astrbot_plugin_memory_companion.core.map_authorization import (
    MapAuthority,
    _is_valid_private_session_id,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.performance_tuning import (
    PERFORMANCE_PARAM_BY_KEY,
    build_performance_config_updates,
    detect_host_hardware,
    resolve_performance_plan,
)
from astrbot_plugin_memory_companion.core.recall_guard import (
    DUPLICATE_RECALL_HINT,
    ENGINE_BUDGET_EXHAUSTED_HINT,
    add_turn_engine_elapsed_ms,
    is_near_identical_query,
    normalize_recall_query,
    query_bigram_jaccard,
)
from astrbot_plugin_memory_companion.core.retrieval import is_transient_provider_failure
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.structured_llm import StructuredJsonResult


def _make_record(mem_id: str, content: str, *, session_id: str = "onebot_qq:FriendMessage:u1") -> MemoryRecord:
    return MemoryRecord(
        id=mem_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id="u1", name="用户"),
        object=EntityRef(kind="bot", id="bot1", name="助手"),
        scope="private",
        session_id=session_id,
        platform="onebot_qq",
        visibility="private_pair",
        lifecycle="stable_memory",
        content=content,
        evidence=content,
        confidence=0.9,
        importance=0.8,
        review_status="auto",
        sensitivity="private",
        owner_bot_id="bot1",
        metadata={"owner_bot_id": "bot1", "persona_id": "persona_a"},
    )


def _make_event(message_id: str = "turn-msg-1") -> SimpleNamespace:
    return SimpleNamespace(
        unified_msg_origin="onebot_qq:FriendMessage:u1",
        get_platform_name=lambda: "onebot_qq",
        get_group_id=lambda: "",
        get_group_name=lambda: "",
        get_sender_id=lambda: "u1",
        get_sender_name=lambda: "用户",
        get_self_id=lambda: "bot1",
        message_obj=SimpleNamespace(message_str="帮我仔细回忆一下", message_id=message_id),
    )


class RecallLoopGuardAndEngineBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_service(self, extra_cfg: dict | None = None) -> MemoryCompanionService:
        cfg = {
            "retrieval": {"mode": "basic", "embedding_enabled": False},
            "startup": {"background_grace_seconds": 0},
        }
        if extra_cfg:
            cfg.update(extra_cfg)
        svc = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=self.tmp_dir / f"db_{id(extra_cfg)}",
        )
        svc.identity.resolve_event_context = AsyncMock(
            return_value=SessionContext(
                scope="private",
                platform="onebot_qq",
                session_id="onebot_qq:FriendMessage:u1",
                user_id="u1",
                user_name="用户",
                bot_id="bot1",
                persona_id="persona_a",
                message_id="turn-msg-1",
                message_text="帮我仔细回忆一下",
            )
        )
        svc._p5_gate = AsyncMock(return_value={"ok": True, "state": "legacy"})
        return svc

    def test_query_normalization_and_similarity_math(self) -> None:
        self.assertEqual("维也纳 钢琴比赛", normalize_recall_query("  维也纳，钢琴比赛？！ "))
        self.assertTrue(is_near_identical_query(
            normalize_recall_query("上次维也纳钢琴演奏会发生了什么"),
            normalize_recall_query("上次维也纳钢琴演奏会发生了什么？"),
        ))
        self.assertFalse(is_near_identical_query(
            normalize_recall_query("维也纳钢琴演奏会"),
            normalize_recall_query("轻井泽温泉旅行约定"),
        ))
        self.assertLess(query_bigram_jaccard("维也纳钢琴演奏会", "轻井泽温泉旅行约定"), 0.2)

    async def test_legitimate_multi_angle_deep_digging_is_never_blocked(self) -> None:
        svc = self._build_service()
        try:
            event = _make_event()
            angle_results = {
                "维也纳 钢琴": [_make_record("m1", "维也纳钢琴比赛")],
                "轻井泽 温泉": [_make_record("m2", "轻井泽温泉旅行")],
                "圣诞夜 约定": [_make_record("m3", "圣诞夜音乐厅约定")],
                "机场 送别": [],
                "海边 日落": [],
                "猫咖 拿铁": [_make_record("m4", "猫咖喝无糖拿铁")],
                "音乐会 安可": [_make_record("m5", "音乐会安可曲")],
                "生日 礼物": [_make_record("m6", "生日送了围巾")],
                "深夜 练琴": [_make_record("m7", "深夜练琴到两点")],
                "冬日 咖啡": [_make_record("m8", "冬日手冲咖啡")],
            }
            calls: list[str] = []

            async def _fake_slots(query, ctx, limit, **kwargs):
                calls.append(query)
                recs = angle_results.get(query, [])
                res = [SearchResult(memory=r, score=0.9, reason="test") for r in recs]
                return res, [], {"stable_memory": res}

            svc.search_context_slots = AsyncMock(side_effect=_fake_slots)

            for q in angle_results:
                out = await svc.tool_recall(event, q, top_k=5)
                self.assertTrue(out["ok"], q)
                self.assertFalse(out.get("short_circuited", False), f"genuine angle {q!r} must NOT be blocked")

            self.assertEqual(len(angle_results), len(calls))
        finally:
            await svc.aclose()

    async def test_duplicate_and_near_identical_queries_short_circuit_with_existing_findings(self) -> None:
        svc = self._build_service()
        try:
            event = _make_event()
            rec = _make_record("m-dup-1", "去年圣诞夜在维也纳音乐厅听了演奏会")
            svc.search_context_slots = AsyncMock(
                return_value=([SearchResult(memory=rec, score=0.95, reason="test")], [], {"stable_memory": []})
            )

            first = await svc.tool_recall(event, "去年圣诞夜维也纳音乐厅演奏会", top_k=5)
            self.assertTrue(first["ok"])
            self.assertFalse(first.get("short_circuited", False))
            self.assertEqual(1, len(first["memories"]))
            self.assertEqual(1, svc.search_context_slots.await_count)

            # Exact repeat -> short-circuits immediately with existing findings + Chinese hint
            second = await svc.tool_recall(event, "去年圣诞夜维也纳音乐厅演奏会", top_k=5)
            self.assertTrue(second["ok"])
            self.assertTrue(second.get("short_circuited"))
            self.assertEqual("duplicate_query", second.get("short_circuit_reason"))
            self.assertEqual(DUPLICATE_RECALL_HINT, second.get("hint"))
            self.assertEqual("m-dup-1", second["memories"][0]["id"])
            self.assertEqual(1, svc.search_context_slots.await_count)

            # Near-identical punctuation/minor tweak -> also short-circuits cleanly
            third = await svc.tool_recall(event, "去年圣诞夜维也纳音乐厅演奏会？", top_k=5)
            self.assertTrue(third["ok"])
            self.assertTrue(third.get("short_circuited"))
            self.assertEqual("duplicate_query", third.get("short_circuit_reason"))
            self.assertEqual(1, svc.search_context_slots.await_count)

            # Explicit scope change is a distinct bucket -> runs normally!
            fourth = await svc.tool_recall(
                event, "去年圣诞夜维也纳音乐厅演奏会", top_k=5, target_scope="private"
            )
            self.assertTrue(fourth["ok"])
            self.assertFalse(fourth.get("short_circuited", False))
            self.assertEqual(2, svc.search_context_slots.await_count)

            # Mutating the store invalidates turn guard cache cleanly
            await svc.store.insert_memory(_make_record("m-dup-2", "新增回忆"))
            fifth = await svc.tool_recall(event, "去年圣诞夜维也纳音乐厅演奏会", top_k=5)
            self.assertTrue(fifth["ok"])
            self.assertFalse(fifth.get("short_circuited", False))
            self.assertEqual(3, svc.search_context_slots.await_count)
        finally:
            await svc.aclose()

    async def test_consecutive_no_progress_streak_short_circuits_and_resets_on_new_scope(self) -> None:
        svc = self._build_service()
        try:
            event = _make_event()
            rec = _make_record("m-same-1", "固定已发现记忆")
            same_hit = ([SearchResult(memory=rec, score=0.88, reason="test")], [], {"stable_memory": []})
            svc.search_context_slots = AsyncMock(return_value=same_hit)

            # Call 1 surfaces m-same-1 -> streak=0
            r1 = await svc.tool_recall(event, "角度甲钢琴", top_k=5)
            self.assertFalse(r1.get("short_circuited", False))
            # Calls 2, 3, 4 are distinct queries returning ONLY already-seen m-same-1 (0 new IDs!)
            r2 = await svc.tool_recall(event, "角度乙小提琴", top_k=5)
            self.assertFalse(r2.get("short_circuited", False))
            r3 = await svc.tool_recall(event, "角度丙大提琴", top_k=5)
            self.assertFalse(r3.get("short_circuited", False))
            self.assertEqual(DUPLICATE_RECALL_HINT, r3.get("hint"))
            r4 = await svc.tool_recall(event, "角度丁交响乐", top_k=5)
            self.assertFalse(r4.get("short_circuited", False))
            self.assertEqual(4, svc.search_context_slots.await_count)

            # Call 5 in same scope bucket after 3 consecutive 0-new calls -> short-circuits!
            r5 = await svc.tool_recall(event, "角度戊独奏会", top_k=5)
            self.assertTrue(r5["ok"])
            self.assertTrue(r5.get("short_circuited"))
            self.assertEqual("no_progress", r5.get("short_circuit_reason"))
            self.assertEqual(DUPLICATE_RECALL_HINT, r5.get("hint"))
            self.assertEqual("m-same-1", r5["memories"][0]["id"])
            self.assertEqual(4, svc.search_context_slots.await_count)

            # Switching to a different scope bucket starts a fresh angle bucket -> NOT blocked!
            r6 = await svc.tool_recall(
                event, "角度戊独奏会", top_k=5, target_scope="private"
            )
            self.assertTrue(r6["ok"])
            self.assertFalse(r6.get("short_circuited", False))
            self.assertEqual(5, svc.search_context_slots.await_count)
        finally:
            await svc.aclose()

    async def test_unrelated_zero_result_queries_never_block_distinct_topic(self) -> None:
        svc = self._build_service()
        try:
            event = _make_event()
            coffee_rec = _make_record("m-coffee-1", "埃塞手冲咖啡偏好浅烘花果香")

            async def _fake_slots(query, ctx, limit, **kwargs):
                if "咖啡" in query:
                    res = [SearchResult(memory=coffee_rec, score=0.92, reason="test")]
                    return res, [], {"stable_memory": res}
                return [], [], {"stable_memory": []}

            svc.search_context_slots = AsyncMock(side_effect=_fake_slots)

            # Three consecutive zero-result queries on completely unrelated absent topics
            for q in ("动物园长颈鹿", "巴黎铁塔门票", "牙医复诊记录"):
                out = await svc.tool_recall(event, q, top_k=5)
                self.assertTrue(out["ok"])
                self.assertFalse(out.get("short_circuited", False))

            # Fourth completely distinct topic MUST NOT be short-circuited and finds its memory!
            hit = await svc.tool_recall(event, "埃塞手冲咖啡", top_k=5)
            self.assertTrue(hit["ok"])
            self.assertFalse(hit.get("short_circuited", False))
            self.assertEqual(1, len(hit["memories"]))
            self.assertEqual("m-coffee-1", hit["memories"][0]["id"])
            self.assertEqual(4, svc.search_context_slots.await_count)
        finally:
            await svc.aclose()

    async def test_turn_engine_budget_counts_only_engine_time_and_zero_is_unlimited(self) -> None:
        hw_mid = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)
        spec = PERFORMANCE_PARAM_BY_KEY["memory_tools.turn_engine_budget_ms"]
        self.assertEqual("latency", spec.group)
        self.assertEqual(60000, spec.schema_default)
        self.assertFalse(spec.zero_means_auto)

        raw, plan_unlimited = build_performance_config_updates(
            {},
            profile="balanced",
            overrides={"memory_tools.turn_engine_budget_ms": 0},
            hardware=hw_mid,
        )
        self.assertEqual(0, plan_unlimited.turn_engine_budget_ms)
        self.assertEqual(0, plan_unlimited.overrides["memory_tools.turn_engine_budget_ms"])
        self.assertEqual((), plan_unlimited.clamped_fields)

        _raw_reset, plan_reset = build_performance_config_updates(
            raw,
            overrides={"memory_tools.turn_engine_budget_ms": None},
            hardware=hw_mid,
        )
        self.assertEqual(60000, plan_reset.turn_engine_budget_ms)
        self.assertNotIn("memory_tools.turn_engine_budget_ms", plan_reset.overrides)

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        budget_schema = schema["memory_tools"]["items"]["turn_engine_budget_ms"]
        self.assertEqual(60000, budget_schema["default"])
        self.assertEqual(0, budget_schema["min"])
        self.assertIn("0", budget_schema["hint"])

        svc = self._build_service({"memory_tools": {"turn_engine_budget_ms": 100}})
        try:
            event = _make_event()
            rec = _make_record("m-eng-1", "引擎预算测试记忆")
            svc.search_context_slots = AsyncMock(
                return_value=([SearchResult(memory=rec, score=0.9, reason="test")], [], {"stable_memory": []})
            )
            r1 = await svc.tool_recall(event, "第一次引擎检索", top_k=5)
            self.assertFalse(r1.get("short_circuited", False))

            key = svc._reconstruction_budget_key(event, await svc.identity.resolve_event_context(event))
            state = svc._reconstruction_states[key]
            state["started_at"] = state.get("last_seen", 0.0) - 120.0
            r2 = await svc.tool_recall(event, "思考两分钟后的第二次检索", top_k=5)
            self.assertFalse(r2.get("short_circuited", False), "LLM thinking time must NEVER exhaust engine budget")

            add_turn_engine_elapsed_ms(state, 120.0)
            r3 = await svc.tool_recall(event, "预算耗尽后的第三次检索", top_k=5)
            self.assertTrue(r3["ok"])
            self.assertTrue(r3.get("short_circuited"))
            self.assertEqual("turn_engine_budget_exhausted", r3.get("short_circuit_reason"))
            self.assertEqual(ENGINE_BUDGET_EXHAUSTED_HINT, r3.get("hint"))
            self.assertEqual("m-eng-1", r3["memories"][0]["id"])

            nav = await svc.tool_navigate(event, "search", query="导航检索")
            self.assertTrue(nav["ok"])
            self.assertEqual("engine_budget_exhausted", nav.get("status"))
            self.assertEqual("m-eng-1", nav["gathered_memories"][0]["id"])

            svc.config.raw["memory_tools"]["turn_engine_budget_ms"] = 0
            svc.refresh_performance_tuning()
            r4 = await svc.tool_recall(event, "不限时长后的第四次检索", top_k=5)
            self.assertTrue(r4["ok"])
            self.assertFalse(r4.get("short_circuited", False))
        finally:
            await svc.aclose()


class FirstPersonVerifierAndEmbeddingResilienceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_verifier_default_timeout_payload_trim_and_fallback_recovery(self) -> None:
        self.assertGreaterEqual(DEFAULT_FP_LLM_TIMEOUT_SECONDS, 25.0)
        self.assertLessEqual(DEFAULT_FP_LLM_TIMEOUT_SECONDS, 30.0)

        rows = [
            {
                "id": f"noise-{i}",
                "event_type": "user_message",
                "subject_id": f"u-noise-{i}",
                "subject_name": f"路人{i}",
                "content": f"无关闲聊消息 {i}",
            }
            for i in range(25)
        ]
        rows.extend([
            {
                "id": "e-ask",
                "event_type": "user_message",
                "subject_id": "u-ask",
                "subject_name": "阿明",
                "content": "林夏你是不是每天都在练习钢琴？",
            },
            {
                "id": "e-ans",
                "event_type": "user_message",
                "subject_id": "u-lin",
                "subject_name": "林夏",
                "content": "对，我每天晚上都会雷打不动练两小时钢琴。",
            },
        ])
        cand = normalize_assertion({
            "subject": "u-lin",
            "predicate": "habit",
            "value": "每天晚上练两小时钢琴",
            "polarity": "positive",
            "durability": "stable",
            "epistemic_stance": "direct_fact",
            "about_who": "speaker_self",
            "refs": ["e-ask", "e-ans"],
        })

        seen_calls: list[dict] = []

        async def _flaky_structured(provider, **kwargs):
            seen_calls.append({"provider": provider, **kwargs})
            if kwargs["provider_id"] == "primary-slow":
                raise TimeoutError("simulated primary timeout")
            return StructuredJsonResult(
                data={
                    "verdicts": [{
                        "candidate_id": "cand_0",
                        "verdict": VERDICT_ADOPTED_CONFIRMATION,
                        "speaker_verified": True,
                        "direct_quote": "我每天晚上都会雷打不动练两小时钢琴",
                        "reason": "本人明确确认",
                    }]
                },
                raw_text="{}",
                response=None,
                tier="L1_json_schema",
                dialect="openai",
            )

        primary = object()
        fallback = object()
        with patch(
            "astrbot_plugin_memory_companion.core.first_person_verifier.call_structured_json",
            new=AsyncMock(side_effect=_flaky_structured),
        ):
            verdicts = await verify_first_person_assertions(
                [cand],
                rows,
                is_group=True,
                provider=primary,
                provider_id="primary-slow",
                fallback_providers=((fallback, "fallback-fast"),),
            )

        self.assertEqual(2, len(seen_calls))
        self.assertEqual(DEFAULT_FP_LLM_TIMEOUT_SECONDS, seen_calls[0]["timeout_seconds"])
        self.assertEqual("fallback-fast", seen_calls[1]["provider_id"])
        self.assertNotIn("u-noise-0", seen_calls[0]["prompt"])
        self.assertIn("u-lin", seen_calls[0]["prompt"])
        self.assertIn("u-ask", seen_calls[0]["prompt"])
        self.assertTrue(verdicts[0].allow_durable_promotion)
        self.assertEqual(VERDICT_ADOPTED_CONFIRMATION, verdicts[0].verdict)

    async def test_verifier_concurrency_is_bounded(self) -> None:
        rows = [
            {"id": "e1", "event_type": "user_message", "subject_id": "u-a", "content": "听说你喜欢滑雪"},
            {"id": "e2", "event_type": "user_message", "subject_id": "u-b", "content": "嗯我超喜欢滑雪"},
        ]
        cand = normalize_assertion({
            "subject": "u-b",
            "predicate": "preference",
            "value": "喜欢滑雪",
            "durability": "stable",
            "epistemic_stance": "direct_fact",
            "about_who": "speaker_self",
            "refs": ["e1", "e2"],
        })
        inflight = 0
        peak = 0

        async def _slow_call(*args, **kwargs):
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.03)
            inflight -= 1
            return StructuredJsonResult(
                data={"verdicts": [{"candidate_id": "cand_0", "verdict": VERDICT_VERIFIED_SELF, "speaker_verified": True, "direct_quote": "我超喜欢滑雪", "reason": "ok"}]},
                raw_text="{}",
                response=None,
                tier="L1_json_schema",
                dialect="openai",
            )

        with patch(
            "astrbot_plugin_memory_companion.core.first_person_verifier.call_structured_json",
            new=AsyncMock(side_effect=_slow_call),
        ):
            await asyncio.gather(*[
                verify_first_person_assertions([cand], rows, is_group=True, provider=object(), provider_id="p")
                for _ in range(5)
            ])
        self.assertLessEqual(peak, 2)

    def test_transient_provider_failure_matches_network_and_rate_limit_errors(self) -> None:
        self.assertTrue(is_transient_provider_failure(RuntimeError("httpx.ReadTimeout: timed out")))
        self.assertTrue(is_transient_provider_failure(RuntimeError("RemoteProtocolError: peer closed")))
        self.assertTrue(is_transient_provider_failure(RuntimeError("RateLimitError: Too Many Requests")))

    async def test_batch_embedding_respects_circuit_breaker_without_hammering(self) -> None:
        svc = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {"embedding_enabled": True, "embedding_timeout_ms": 100},
                "retrieval_advanced": {
                    "embedding_failure_cooldown_threshold": 1,
                    "embedding_failure_cooldown_seconds": 60.0,
                },
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir / "emb_batch_cb",
        )
        try:
            batch_calls = 0
            single_calls = 0

            class _FlakyBatchProvider:
                async def get_embeddings(self, texts: list[str]):
                    nonlocal batch_calls
                    batch_calls += 1
                    raise asyncio.TimeoutError("embedding_provider timeout")

                async def get_embedding(self, text: str):
                    nonlocal single_calls
                    single_calls += 1
                    return [1.0, 0.0]

            prov = _FlakyBatchProvider()
            out1 = await svc._embed_texts_batch_with_provider(
                prov, ["文本甲", "文本乙", "文本丙"], provider_id="test_embedding"
            )
            self.assertEqual([[], [], []], out1)
            self.assertEqual(1, batch_calls)
            self.assertEqual(0, single_calls, "transient batch timeout must NOT hammer single-item calls")

            out2 = await svc._embed_texts_batch_with_provider(
                prov, ["文本丁", "文本戊"], provider_id="test_embedding"
            )
            self.assertEqual([[], []], out2)
            self.assertEqual(1, batch_calls)
            self.assertEqual(0, single_calls)
        finally:
            await svc.aclose()


class CrossPlatformMapAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def _bind(self, *, platform: str, session_id: str, scope: str = "private", group_id: str = "") -> MapAuthority | None:
        proof = {
            "extension_id": "astrbot_plugin_map_companion",
            "authorization_version": "v2-token",
            "account_id": "acc-1",
            "window_id": "win-1",
        }
        identity = {
            "scope": scope,
            "group_id": group_id,
            "platform": platform,
            "persona_id": "persona_a",
            "role_id": "role_a",
            "session_id": session_id,
            "owner_bot_id": "bot-1",
            "user_id": "user-1",
        }
        plugin = SimpleNamespace(context=SimpleNamespace())
        return MapAuthority.bind(plugin, proof, identity)

    def test_accepts_platform_agnostic_private_sessions(self) -> None:
        valid_cases = [
            ("onebot_qq", "onebot_qq:FriendMessage:100000001"),
            ("aiocqhttp", "default:FriendMessage:12345"),
            ("aiocqhttp", "qq_main:FriendMessage:12345"),
            ("qq", "qq:FriendMessage:u1"),
            ("telegram", "telegram:PrivateMessage:987654"),
            ("telegram", "tg_work:FriendMessage:999"),
            ("telegram", "telegram:private:987654"),
            ("telegram", "telegram:dm:987654"),
            ("telegram", "telegram:987654"),
            ("wechat", "wechat:FriendMessage:session-73"),
            ("wecom", "wecom_corp:PrivateMessage:user_88"),
            ("wechat", "wechat:p2p:wxid_abc"),
            ("webchat", "webchat:FriendMessage:webchat!user!uuid-1"),
            ("webchat", "webchat:DirectMessage:webchat!user!uuid-1"),
            ("webchat", "webchat:webchat!user!uuid-1"),
            ("discord", "discord:DirectMessage:555"),
            ("mobile", "mobile:private:device-1"),
            ("mobile", "mobile:win-42"),
        ]
        for platform, session_id in valid_cases:
            with self.subTest(platform=platform, session_id=session_id):
                self.assertTrue(_is_valid_private_session_id(session_id, platform))
                auth = self._bind(platform=platform, session_id=session_id)
                self.assertIsNotNone(auth)
                self.assertTrue(bool(auth.payload), f"Expected valid bind for {platform} / {session_id}")
                self.assertTrue(bool(auth.window_key))

    def test_strictly_denies_group_channel_and_synthetic_sessions(self) -> None:
        invalid_cases = [
            ("onebot_qq", "onebot_qq:GroupMessage:900000001", "private", ""),
            ("telegram", "telegram:GroupMessage:-100123", "private", ""),
            ("telegram", "telegram:supergroup:-100123", "private", ""),
            ("discord", "discord:GuildMessage:12345", "private", ""),
            ("discord", "discord:ChannelMessage:12345", "private", ""),
            ("wechat", "wechat:RoomMessage:123@chatroom", "private", ""),
            ("telegram", "telegram:group_999", "private", ""),
            ("telegram", "map_companion:FriendMessage:u1", "private", ""),
            ("telegram", "external:FriendMessage:u1", "private", ""),
            ("telegram", ":FriendMessage:u1", "private", ""),
            ("qq", "map:role:r1", "private", ""),
            ("telegram", "telegram:private:", "private", ""),
            ("telegram", "telegram:", "private", ""),
            ("telegram", "telegram:PrivateMessage:987654", "group", "g-1"),
            ("telegram", "telegram:PrivateMessage:987654", "private", "g-1"),
        ]
        for platform, session_id, scope, group_id in invalid_cases:
            with self.subTest(platform=platform, session_id=session_id, scope=scope, group_id=group_id):
                auth = self._bind(platform=platform, session_id=session_id, scope=scope, group_id=group_id)
                self.assertIsNotNone(auth)
                self.assertEqual({}, auth.payload)
                self.assertEqual("", auth.window_key)
                self.assertFalse(auth.active())

    async def test_record_external_event_checks_map_authority_off_store_lock_on_event_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loop_thread = threading.current_thread()
            callback_observations: list[tuple[bool, bool]] = []

            svc = MemoryCompanionService(
                context=None,
                config={"startup": {"background_grace_seconds": 0}},
                plugin_root=ROOT,
                data_dir=Path(tmp) / "db",
            )
            try:
                def _authorize(payload: dict) -> bool:
                    on_loop_thread = threading.current_thread() is loop_thread
                    lock_free = svc.store._lock.acquire(blocking=False)
                    if lock_free:
                        svc.store._lock.release()
                    callback_observations.append((on_loop_thread, lock_free))
                    return True

                ext_api = SimpleNamespace(authorize_extension_memory_target=_authorize)
                star_meta = SimpleNamespace(activated=True, star_cls=SimpleNamespace(extension_api=ext_api))
                fake_ctx = SimpleNamespace(
                    get_registered_star=lambda name: star_meta if name == "astrbot_plugin_private_companion" else None
                )
                proof = {
                    "extension_id": "astrbot_plugin_map_companion",
                    "authorization_version": "v2-token",
                    "account_id": "acc-1",
                    "window_id": "win-1",
                }
                identity = {
                    "scope": "private",
                    "group_id": "",
                    "platform": "aiocqhttp",
                    "persona_id": "persona_a",
                    "role_id": "role_a",
                    "session_id": "qq_main:FriendMessage:u1",
                    "owner_bot_id": "bot-1",
                    "user_id": "u1",
                }
                auth = MapAuthority.bind(SimpleNamespace(context=fake_ctx), proof, identity)
                self.assertIsNotNone(auth)
                mem_id = await svc.record_external_event(
                    content="一起逛美术馆",
                    memory_type="important_event",
                    scope="private",
                    session_id="qq_main:FriendMessage:u1",
                    platform="aiocqhttp",
                    visibility="private_pair",
                    source_plugin="astrbot_plugin_map_companion",
                    metadata={"owner_bot_id": "bot-1", "persona_id": "persona_a", "user_id": "u1"},
                    _map_authority=auth,
                )
                self.assertTrue(bool(mem_id))
                self.assertEqual([(True, True)], callback_observations)
            finally:
                await svc.aclose()

    async def test_bridge_capsule_crud_never_calls_map_authority_active_under_store_lock_or_off_loop(self) -> None:
        from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge

        with tempfile.TemporaryDirectory() as tmp:
            loop_thread = threading.current_thread()
            callback_observations: list[tuple[bool, bool]] = []

            def _authorize(payload: dict) -> bool:
                on_loop_thread = threading.current_thread() is loop_thread
                lock_free = svc.store._lock.acquire(blocking=False)
                if lock_free:
                    svc.store._lock.release()
                callback_observations.append((on_loop_thread, lock_free))
                return True

            ext_api = SimpleNamespace(authorize_extension_memory_target=_authorize)
            star_meta = SimpleNamespace(activated=True, star_cls=SimpleNamespace(extension_api=ext_api))
            fake_ctx = SimpleNamespace(
                get_registered_star=lambda name: star_meta if name == "astrbot_plugin_private_companion" else None
            )
            svc = MemoryCompanionService(
                context=fake_ctx,
                config={"startup": {"background_grace_seconds": 0}},
                plugin_root=ROOT,
                data_dir=Path(tmp) / "db",
            )
            try:
                bridge = MemoryCompanionBridge(svc)
                proof = {
                    "extension_id": "astrbot_plugin_map_companion",
                    "authorization_version": "v2-token",
                    "account_id": "acc-1",
                    "window_id": "win-1",
                }
                common = {
                    "target_authorization": proof,
                    "source_plugin": "astrbot_plugin_map_companion",
                    "platform": "aiocqhttp",
                    "session_id": "qq_main:FriendMessage:u1",
                    "owner_bot_id": "bot-1",
                    "user_id": "u1",
                    "persona_id": "persona_a",
                    "role_id": "role_a",
                    "geo_world_id": "world-1",
                }
                rec1 = await bridge.record_capsule(
                    **common,
                    scope="private",
                    visibility="private_pair",
                    title="美术馆散步",
                    content="一起在美术馆喝手冲",
                    idempotency_key="idem-cap-1",
                    return_receipt=True,
                )
                self.assertEqual("recorded", rec1["status"])
                mem_id = rec1["memory_id"]
                self.assertTrue(bool(mem_id))

                # Second record with distinct idempotency/lookup forces _find_existing_capsule_id_sync
                rec_dup = await bridge.record_capsule(
                    **common,
                    scope="private",
                    visibility="private_pair",
                    title="美术馆散步",
                    content="一起在美术馆喝手冲",
                    idempotency_key="idem-cap-1",
                    return_receipt=True,
                )
                self.assertEqual("deduplicated", rec_dup["status"])

                # update_capsule invokes _update_capsule_row_sync under store._lock
                updated = await bridge.update_capsule(
                    **common,
                    memory_id=mem_id,
                    title="美术馆散步（修订）",
                    content="一起在美术馆喝浅烘手冲",
                )
                self.assertTrue(updated)

                # delete_capsule invokes _soft_delete_capsule_row_sync under store._lock
                deleted = await bridge.delete_capsule(
                    **common,
                    memory_id=mem_id,
                )
                self.assertTrue(deleted)

                self.assertGreaterEqual(len(callback_observations), 4)
                for on_loop, lock_free in callback_observations:
                    self.assertTrue(on_loop, "authority.active() must run on the event-loop thread")
                    self.assertTrue(lock_free, "authority.active() must NEVER run while store._lock is held")
            finally:
                await svc.aclose()

    def test_gate_status_snapshot_exposes_first_person_verifier_timeout(self) -> None:
        from astrbot_plugin_memory_companion.core.recall_gate import build_laya_gate_status_snapshot

        snap = build_laya_gate_status_snapshot(
            config={"memory_assertions": {"first_person_verifier_timeout_seconds": 36.0}},
            context=None,
            write_gates=None,
        )
        self.assertEqual(36.0, snap["first_person_verifier_timeout_seconds"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

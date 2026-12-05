from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import (
    ASSERTION_MEMORY_TYPE,
    cardinality_for,
    normalize_assertion,
)
from astrbot_plugin_memory_companion.core.importance import ImportanceEvaluator
from astrbot_plugin_memory_companion.core.local_time import local_now
from astrbot_plugin_memory_companion.core.memory_lifecycle import (
    is_open_loop_candidate,
    is_open_loop_resolved,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.profile_quality import normalize_profile_value
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer


def _base_config() -> dict:
    return {
        "retrieval": {"embedding_enabled": False},
        "memory_summary": {
            "enabled": True,
            "min_events": 1,
            "max_events_per_batch": 20,
            "max_calls_per_batch": 2,
            "hourly_call_limit": 50,
            "enable_auto_summary": False,
        },
        "memory_assertions": {"enabled": True},
        "memory_capture": {"proposal_mode": "hybrid"},
    }


class _RecordingSummaryProvider:
    def __init__(self, payload: dict):
        self.payload = payload
        self.prompts: list[str] = []

    async def text_chat(self, *, prompt: str = "", **_kwargs):
        self.prompts.append(prompt)
        return SimpleNamespace(
            completion_text=json.dumps(self.payload, ensure_ascii=False)
        )


class OpenLoopLexiconAndStructuredScoringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = ImportanceEvaluator()
        self.summarizer = MemorySummarizer()

    def test_false_positive_yawn_and_gaming_not_flagged_as_open_loop(self) -> None:
        record = MemoryRecord(
            id="m-yawn",
            memory_type="conversation_summary",
            scope="private",
            visibility="private_pair",
            content="小陈打了个哈欠，说明天继续肝游戏。",
            metadata={},
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertLessEqual(dims["open_loop_weight"], 0.15)
        self.assertLessEqual(dims["promise_weight"], 0.15)
        self.assertFalse(is_open_loop_candidate(record))

    def test_structured_empty_open_loops_suppresses_casual_wording(self) -> None:
        record = MemoryRecord(
            id="m-casual",
            memory_type="conversation_summary",
            scope="private",
            visibility="private_pair",
            content="我们聊完电影后说下次有空回头再聊。",
            metadata={
                "open_loops_structured": True,
                "open_loops": [],
            },
        )
        self.evaluator.calibrate(record, source="conversation_summary")
        self.assertLessEqual(float(record.metadata["open_loop_weight"]), 0.15)
        self.assertLessEqual(float(record.metadata["promise_weight"]), 0.15)
        self.assertFalse(is_open_loop_candidate(record))

    def test_structured_promise_open_loop_boosts_even_without_lexical_keywords(self) -> None:
        record = MemoryRecord(
            id="m-resume",
            memory_type="conversation_summary",
            scope="private",
            visibility="private_pair",
            content="小陈发来个人简介文档，希望周末一起润色修改。",
            metadata={
                "open_loops_structured": True,
                "open_loops": [
                    {
                        "topic": "周末帮小陈修改润色简历",
                        "kind": "promise",
                        "owner": "bot",
                        "due_at": "2026-12-06",
                        "refs": ["e1"],
                    }
                ],
            },
        )
        self.evaluator.calibrate(record, source="conversation_summary")
        self.assertGreaterEqual(float(record.metadata["open_loop_weight"]), 0.70)
        self.assertGreaterEqual(float(record.metadata["promise_weight"]), 0.70)
        self.assertTrue(is_open_loop_candidate(record))

    def test_structured_emotional_debt_boosts_emotional_debt_weight(self) -> None:
        record = MemoryRecord(
            id="m-debt",
            memory_type="conversation_summary",
            scope="private",
            visibility="private_pair",
            content="之前因为误会忘了赴约，还欠小陈一次认真的当面致歉。",
            metadata={
                "open_loops_structured": True,
                "open_loops": [
                    {
                        "topic": "向小陈当面致歉补上爽约",
                        "kind": "emotional_debt",
                        "owner": "bot",
                        "due_at": "",
                        "refs": ["e1"],
                    }
                ],
            },
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertGreaterEqual(dims["open_loop_weight"], 0.70)
        self.assertGreaterEqual(dims["emotional_debt_weight"], 0.65)

    def test_group_summary_still_caps_open_loop_weight(self) -> None:
        record = MemoryRecord(
            id="m-group-loop",
            memory_type="conversation_summary",
            scope="group",
            visibility="group_public",
            content="群里约定周末一起去爬山。",
            metadata={
                "open_loops_structured": True,
                "open_loops": [
                    {"topic": "周末爬山", "kind": "promise", "owner": "both", "refs": ["e1"]}
                ],
            },
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertLessEqual(dims["open_loop_weight"], 0.25)
        self.assertLessEqual(dims["promise_weight"], 0.25)

    def test_summarizer_open_loop_and_resolution_validation(self) -> None:
        rows = [
            {
                "id": "e1",
                "event_type": "user_message",
                "scope": "private",
                "subject_id": "u1",
                "subject_name": "小陈",
                "content": "周末能帮我看下简历吗，我周六发你",
                "occurred_at": "2026-11-28T10:00:00+00:00",
            },
            {
                "id": "e2",
                "event_type": "user_message",
                "scope": "private",
                "subject_id": "u1",
                "subject_name": "小陈",
                "content": "顺便上次那个书单我已经看完啦",
                "occurred_at": "2026-11-28T10:05:00+00:00",
            },
        ]
        active_loops = [{"memory_id": "mem_old_book", "topic": "看完上次推荐的书单"}]
        prompt_with = self.summarizer._build_prompt(
            rows, "private", active_open_loops=active_loops
        )
        self.assertIn("<active_open_loops", prompt_with)
        self.assertIn("mem_old_book | 看完上次推荐的书单", prompt_with)

        prompt_without = self.summarizer._build_prompt(rows, "private")
        self.assertNotIn("<active_open_loops note=", prompt_without)
        self.assertNotIn("<active_assertions note=", prompt_without)

        payload = {
            "outcome": "memory",
            "summary": "2026-11-28 小陈约好周末发简历让我帮忙看，并表示上次的书单已经看完。",
            "summary_refs": ["e1", "e2"],
            "open_loops": [
                {
                    "topic": "周末帮小陈看简历",
                    "kind": "promise",
                    "owner": "bot",
                    "due_at": "2026-11-30",
                    "refs": ["e1"],
                },
                {
                    "topic": "完全编造的火星旅行计划",
                    "kind": "todo",
                    "owner": "user",
                    "refs": ["e1"],
                },
                {
                    "topic": "周末看简历但引用不存在",
                    "kind": "todo",
                    "owner": "bot",
                    "refs": ["e999"],
                },
            ],
            "resolved_open_loop_ids": [
                {"memory_id": "mem_old_book", "status": "resolved", "refs": ["e2"]},
                {"memory_id": "mem_hallucinated", "status": "resolved", "refs": ["e2"]},
                {"memory_id": "mem_old_book", "status": "resolved", "refs": []},
            ],
        }
        normalized = self.summarizer._normalize_payload(
            payload, rows, active_open_loops=active_loops
        )
        self.assertTrue(normalized["_open_loops_structured"])
        self.assertEqual(1, len(normalized["open_loops"]))
        self.assertEqual("周末帮小陈看简历", normalized["open_loops"][0]["topic"])
        self.assertEqual("promise", normalized["open_loops"][0]["kind"])
        self.assertEqual(1, len(normalized["resolved_open_loop_ids"]))
        self.assertEqual("mem_old_book", normalized["resolved_open_loop_ids"][0]["memory_id"])


class AssertionQualifierAndSupersedesStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = MemoryStore(Path(self._tmp.name) / "memory.db")
        self.store.initialize()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    @staticmethod
    def _assertion(
        dimension: str,
        value: str,
        *,
        user_id: str = "u1",
        polarity: str = "positive",
        qualifier: str = "",
        refs: tuple[str, ...] = ("e1",),
        supersedes_ids: list[str] | None = None,
        merges_with_id: str = "",
        stable: bool = True,
    ) -> MemoryRecord:
        meta = {
            "profile_dimension": dimension,
            "profile_polarity": polarity,
            "profile_value": value,
            "normalized_value": normalize_profile_value(value),
            "profile_cardinality": cardinality_for(dimension),
            "profile_state": "active" if stable else "candidate",
            "assertion_evidence_refs": list(refs),
            "owner_bot_id": "b1",
        }
        if qualifier:
            meta["assertion_qualifier"] = qualifier
        if supersedes_ids:
            meta["assertion_supersedes_ids"] = list(supersedes_ids)
        if merges_with_id:
            meta["assertion_merges_with_id"] = merges_with_id
        return MemoryRecord(
            id=f"asrt_{user_id}_{dimension}_{qualifier}_{value}_{refs[0]}",
            memory_type=ASSERTION_MEMORY_TYPE,
            subject=EntityRef(kind="user", id=user_id, name="测试用户"),
            object=EntityRef.bot_self(bot_id="b1"),
            scope="private",
            session_id=f"qq:FriendMessage:{user_id}",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory" if stable else "short_term_candidate",
            review_status="auto" if stable else "pending",
            content=f"{qualifier}：{value}" if qualifier else value,
            owner_bot_id="b1",
            metadata=meta,
        )

    async def test_single_value_distinct_qualifiers_coexist_while_same_qualifier_supersedes(self) -> None:
        hometown = await self.store.upsert_assertion(
            self._assertion("residence", "四川成都", qualifier="老家", refs=("e1",))
        )
        current = await self.store.upsert_assertion(
            self._assertion("residence", "上海浦东", qualifier="当前居住", refs=("e2",))
        )
        self.assertEqual([], current["superseded"])

        # Both distinct-qualifier single-value assertions stay active!
        hometown_mem = await self.store.get_memory(hometown["memory_id"])
        current_mem = await self.store.get_memory(current["memory_id"])
        self.assertEqual("stable_memory", hometown_mem.lifecycle)
        self.assertEqual("active", hometown_mem.validity_status)
        self.assertEqual("stable_memory", current_mem.lifecycle)
        self.assertEqual("active", current_mem.validity_status)

        # Updating the SAME qualifier ("当前居住") supersedes old "当前居住" while preserving "老家".
        moved = await self.store.upsert_assertion(
            self._assertion("residence", "北京海淀", qualifier="当前居住", refs=("e3",))
        )
        self.assertIn(current["memory_id"], moved["superseded"])
        self.assertNotIn(hometown["memory_id"], moved["superseded"])

        hometown_after = await self.store.get_memory(hometown["memory_id"])
        old_current_after = await self.store.get_memory(current["memory_id"])
        moved_after = await self.store.get_memory(moved["memory_id"])
        self.assertEqual("stable_memory", hometown_after.lifecycle)
        self.assertEqual("archived", old_current_after.lifecycle)
        self.assertEqual("superseded", old_current_after.validity_status)
        self.assertEqual(moved["memory_id"], old_current_after.metadata.get("superseded_by"))
        self.assertTrue(old_current_after.valid_to)
        self.assertEqual(current["memory_id"], moved_after.supersedes_id)
        self.assertTrue(moved_after.valid_from)

    async def test_semantic_merges_with_id_folds_paraphrase_and_blocks_cross_dimension_merge(self) -> None:
        first = await self.store.upsert_assertion(
            self._assertion("preference", "喜欢喝冰美式", refs=("e1",))
        )
        paraphrase_rec = self._assertion(
            "preference",
            "爱喝冰美式咖啡",
            refs=("e2",),
            merges_with_id=first["memory_id"],
        )
        paraphrase_rec.sensitivity = "private"
        merged = await self.store.upsert_assertion(paraphrase_rec)
        self.assertEqual(first["memory_id"], merged["memory_id"])
        self.assertFalse(merged["created"])
        self.assertTrue(merged["semantic_merged"])
        self.assertEqual(2, merged["merged_sources"])

        stored = await self.store.get_memory(first["memory_id"])
        self.assertEqual(2, stored.merged_count)
        self.assertEqual("private", stored.sensitivity)
        self.assertIn("喜欢喝冰美式", stored.metadata.get("assertion_merged_aliases", []))

        # Subsequent lower-sensitivity merge never downgrades canonical.sensitivity.
        lower_repeat = self._assertion("preference", "爱喝冰美式咖啡", refs=("e2b",))
        lower_repeat.sensitivity = "internal"
        await self.store.upsert_assertion(lower_repeat)
        self.assertEqual("private", (await self.store.get_memory(first["memory_id"])).sensitivity)

        # Internal-visibility open loops are excluded from list_active_open_loops.
        internal_loop = MemoryRecord(
            id="mem_internal_vis_loop",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="测试用户"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            platform="qq",
            visibility="internal",
            lifecycle="stable_memory",
            review_status="auto",
            content="内部不可见约定。",
            owner_bot_id="b1",
            metadata={"owner_bot_id": "b1", "open_loop_weight": 0.8},
        )
        await self.store.insert_memory(internal_loop)
        listed = await self.store.list_active_open_loops(
            session_id="qq:FriendMessage:u1", owner_bot_id="b1", scope="private", limit=8
        )
        self.assertNotIn("mem_internal_vis_loop", [item["memory_id"] for item in listed])

        # Cross-dimension merges_with_id must NEVER merge a dislike into a preference!
        cross_dim = await self.store.upsert_assertion(
            self._assertion(
                "dislike",
                "讨厌喝苦瓜汁",
                polarity="negative",
                refs=("e3",),
                merges_with_id=first["memory_id"],
            )
        )
        self.assertNotEqual(first["memory_id"], cross_dim["memory_id"])
        self.assertTrue(cross_dim["created"])
        self.assertFalse(cross_dim["semantic_merged"])

    async def test_explicit_supersedes_ids_cross_dimension_and_domain_isolation(self) -> None:
        other_user = await self.store.upsert_assertion(
            self._assertion("preference", "喜欢喝拿铁咖啡", user_id="u2", refs=("e0",))
        )
        u1_like = await self.store.upsert_assertion(
            self._assertion("preference", "喜欢喝拿铁咖啡", user_id="u1", refs=("e1",))
        )
        # Candidate / non-stable assertion cannot supersede active facts.
        candidate_attempt = await self.store.upsert_assertion(
            self._assertion(
                "dislike",
                "暂时不想喝拿铁",
                user_id="u1",
                polarity="negative",
                refs=("e2",),
                supersedes_ids=[u1_like["memory_id"], other_user["memory_id"]],
                stable=False,
            )
        )
        self.assertEqual([], candidate_attempt["superseded"])
        self.assertEqual("active", (await self.store.get_memory(u1_like["memory_id"])).validity_status)

        # Stable cross-dimension contradiction supersedes u1_like but NEVER other_user!
        u1_dislike = await self.store.upsert_assertion(
            self._assertion(
                "dislike",
                "戒咖啡不再喝拿铁",
                user_id="u1",
                polarity="negative",
                refs=("e3",),
                supersedes_ids=[u1_like["memory_id"], other_user["memory_id"]],
                stable=True,
            )
        )
        self.assertEqual([u1_like["memory_id"]], u1_dislike["superseded"])
        old_u1 = await self.store.get_memory(u1_like["memory_id"])
        new_u1 = await self.store.get_memory(u1_dislike["memory_id"])
        self.assertEqual("archived", old_u1.lifecycle)
        self.assertEqual("superseded", old_u1.validity_status)
        self.assertEqual(u1_dislike["memory_id"], old_u1.metadata.get("superseded_by"))
        self.assertTrue(old_u1.valid_to)
        self.assertEqual(u1_like["memory_id"], new_u1.supersedes_id)
        self.assertTrue(new_u1.valid_from)
        self.assertEqual("llm_explicit_supersedes", old_u1.metadata.get("assertion_superseded_reason"))

        other_after = await self.store.get_memory(other_user["memory_id"])
        self.assertEqual("stable_memory", other_after.lifecycle)
        self.assertEqual("active", other_after.validity_status)


class OpenLoopClosureAndSupersedesEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_e2e_open_loop_extraction_auto_closure_and_expression_exclusion(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            priv_ctx = SessionContext(
                session_id="qq:FriendMessage:u500",
                scope="private",
                platform="qq",
                user_id="u500",
                user_name="小周",
                bot_id="b1",
            )
            # Also seed an unrelated session's open loop to verify cross-session isolation.
            other_loop_mem = MemoryRecord(
                id="mem_other_session_loop",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u999", name="路人"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id="qq:FriendMessage:u999",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                review_status="auto",
                content="约定周末一起整理读书笔记。",
                owner_bot_id="b1",
                occurred_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds"),
                metadata={
                    "owner_bot_id": "b1",
                    "open_loops_structured": True,
                    "open_loops": [{"topic": "周末整理读书笔记", "kind": "promise", "owner": "both", "refs": ["x1"]}],
                    "open_loop_weight": 0.74,
                },
            )
            await service.store.insert_memory(other_loop_mem)

            # Round 1: Extract structured open loop (even with non-keyword prose!).
            now_local = local_now()
            two_days_ago_dt = now_local - timedelta(days=2)
            two_days_ago = two_days_ago_dt.isoformat(timespec="seconds")
            two_days_ago_date = two_days_ago_dt.strftime("%Y-%m-%d")
            today_iso = now_local.isoformat(timespec="seconds")
            today_date = now_local.strftime("%Y-%m-%d")
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u500",
                object_id="b1",
                content="这周六你能帮我看看求职简历给点修改建议吗",
                occurred_at=two_days_ago,
                metadata={"sender_name": "小周"},
            )
            provider1 = _RecordingSummaryProvider(
                {
                    "outcome": "memory",
                    "summary": f"{two_days_ago_date} 小周发来求职简历，希望周六一起看并提修改意见。",
                    "canonical_summary": "小周请角色周六帮忙修改求职简历",
                    "summary_refs": [e1],
                    "topics": ["求职简历"],
                    "key_facts": [],
                    "assertions": [],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "neutral",
                    "emotional_polarity": "neutral",
                    "unresolved_hurt": False,
                    "memory_tier": "important",
                    "tier_reason": "",
                    "sensitivity": "internal",
                    "open_loops": [
                        {
                            "topic": "周六帮小周看求职简历并提修改建议",
                            "kind": "promise",
                            "owner": "bot",
                            "due_at": today_date,
                            "refs": [e1],
                        }
                    ],
                    "resolved_open_loop_ids": [],
                    "importance": 0.7,
                }
            )

            async def _attempts1(*_args, **_kwargs):
                return [{"provider": provider1, "provider_id": "p1", "source": "primary"}]

            service._summary_provider_attempts = _attempts1
            summary1_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(summary1_id)

            summary1 = await service.store.get_memory(summary1_id)
            self.assertTrue(summary1.metadata.get("open_loops_structured"))
            self.assertEqual(1, len(summary1.metadata.get("open_loops") or []))
            self.assertGreaterEqual(float(summary1.metadata.get("open_loop_weight") or 0.0), 0.70)
            self.assertFalse(is_open_loop_resolved(summary1))

            # Proactive bridge search finds it cleanly!
            found_before = await service.bridge_search_open_loops(
                session_id=priv_ctx.session_id, limit=5
            )
            self.assertIn(summary1_id, [item["memory_id"] for item in found_before])

            # Round 2: Follow-up resolves the open loop (and attempts cross-session closure too).
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u500",
                object_id="b1",
                content="求职简历已经按你的建议改完投出去啦，谢谢你帮忙",
                occurred_at=today_iso,
                metadata={"sender_name": "小周"},
            )
            provider2 = _RecordingSummaryProvider(
                {
                    "outcome": "memory",
                    "summary": f"{today_date} 小周说求职简历已经按建议改完并顺利投递，向我道谢。",
                    "canonical_summary": "小周已完成求职简历修改并投递",
                    "summary_refs": [e2],
                    "topics": ["求职简历"],
                    "key_facts": [],
                    "assertions": [],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "positive",
                    "emotional_polarity": "positive",
                    "unresolved_hurt": False,
                    "memory_tier": "normal",
                    "tier_reason": "",
                    "sensitivity": "internal",
                    "open_loops": [],
                    "resolved_open_loop_ids": [
                        {"memory_id": summary1_id, "status": "resolved", "refs": [e2]},
                        {"memory_id": "mem_other_session_loop", "status": "resolved", "refs": [e2]},
                    ],
                    "importance": 0.6,
                }
            )

            async def _attempts2(*_args, **_kwargs):
                return [{"provider": provider2, "provider_id": "p2", "source": "primary"}]

            service._summary_provider_attempts = _attempts2
            summary2_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(summary2_id)
            self.assertIn("<active_open_loops", provider2.prompts[0])
            self.assertIn(summary1_id, provider2.prompts[0])
            self.assertNotIn("mem_other_session_loop", provider2.prompts[0])

            # Summary 1 is softly closed (NOT deleted/archived!), while unrelated session is untouched.
            summary1_after = await service.store.get_memory(summary1_id)
            self.assertEqual("stable_memory", summary1_after.lifecycle)
            self.assertTrue(summary1_after.metadata.get("resolved_at"))
            self.assertEqual("resolved", summary1_after.metadata.get("open_loop_status"))
            self.assertEqual(summary2_id, summary1_after.metadata.get("resolved_by_memory_id"))
            self.assertEqual([e2], summary1_after.metadata.get("resolved_refs"))
            self.assertTrue(is_open_loop_resolved(summary1_after))

            other_after = await service.store.get_memory("mem_other_session_loop")
            self.assertFalse(is_open_loop_resolved(other_after))

            # Immediately excluded from bridge_search_open_loops AND _apply_memory_expression_policy!
            found_after = await service.bridge_search_open_loops(
                session_id=priv_ctx.session_id, limit=5
            )
            self.assertEqual([], found_after)
            filtered_slots = await service._apply_memory_expression_policy(
                priv_ctx,
                {"open_loop": [SearchResult(memory=summary1_after, score=0.95)]},
                SimpleNamespace(layer="open_loop_followup"),
                SimpleNamespace(active=False),
                query_text="简历怎么样了",
            )
            self.assertEqual([], filtered_slots["open_loop"])

            # Cancelled open loops are also immediately excluded by expression policy & bridge search.
            cancelled_mem = MemoryRecord(
                id="mem_cancelled_loop",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u500", name="小周"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id=priv_ctx.session_id,
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                review_status="auto",
                content="之前约好去郊游但后来取消了。",
                owner_bot_id="b1",
                occurred_at=two_days_ago,
                metadata={
                    "owner_bot_id": "b1",
                    "open_loop_weight": 0.74,
                    "open_loop_status": "cancelled",
                },
            )
            await service.store.insert_memory(cancelled_mem)
            self.assertTrue(is_open_loop_resolved(cancelled_mem))
            self.assertEqual(
                [],
                await service.bridge_search_open_loops(session_id=priv_ctx.session_id, limit=5),
            )
            filtered_cancelled = await service._apply_memory_expression_policy(
                priv_ctx,
                {"open_loop": [SearchResult(memory=cancelled_mem, score=0.95)]},
                SimpleNamespace(layer="open_loop_followup"),
                SimpleNamespace(active=False),
                query_text="郊游怎么样了",
            )
            self.assertEqual([], filtered_cancelled["open_loop"])

    async def test_e2e_cross_session_supersedes_merges_and_joke_guardrail(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            priv_ctx = SessionContext(
                session_id="qq:FriendMessage:u600",
                scope="private",
                platform="qq",
                user_id="u600",
                user_name="小赵",
                bot_id="b1",
            )
            # Round 1: Establish 3 initial assertions (latte preference, iced americano preference, sleep habit).
            now_local = local_now()
            round1_dt = now_local - timedelta(days=2)
            round1_iso = round1_dt.isoformat(timespec="seconds")
            round1_date = round1_dt.strftime("%Y-%m-%d")
            round2_iso = now_local.isoformat(timespec="seconds")
            round2_date = now_local.strftime("%Y-%m-%d")
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u600",
                object_id="b1",
                content="我平时很喜欢喝拿铁咖啡，夏天也喜欢喝冰美式，作息比较规律每晚十一点准时睡觉",
                occurred_at=round1_iso,
                metadata={"sender_name": "小赵"},
            )
            provider1 = _RecordingSummaryProvider(
                {
                    "outcome": "memory",
                    "summary": f"{round1_date} 小赵说平时喜欢喝拿铁咖啡和冰美式，且每晚十一点准时睡觉。",
                    "summary_refs": [e1],
                    "topics": ["咖啡", "作息"],
                    "key_facts": [],
                    "assertions": [
                        {
                            "subject": "u600",
                            "predicate": "preference",
                            "value": "喜欢喝拿铁咖啡",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "refs": [e1],
                        },
                        {
                            "subject": "u600",
                            "predicate": "preference",
                            "value": "喜欢喝冰美式",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "refs": [e1],
                        },
                        {
                            "subject": "u600",
                            "predicate": "habit",
                            "value": "每晚十一点准时睡觉",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "refs": [e1],
                        },
                    ],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "neutral",
                    "open_loops": [],
                    "resolved_open_loop_ids": [],
                    "importance": 0.65,
                }
            )

            async def _attempts1(*_args, **_kwargs):
                return [{"provider": provider1, "provider_id": "p1", "source": "primary"}]

            service._summary_provider_attempts = _attempts1
            summary1_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(summary1_id)

            initial_rows = service.store._conn.execute(
                "SELECT id, content FROM memories WHERE memory_type='assertion' "
                "AND subject_id='u600' AND validity_status='active'"
            ).fetchall()
            by_val = {row["content"]: row["id"] for row in initial_rows}
            self.assertEqual(3, len(by_val))
            latte_id = by_val["喜欢喝拿铁咖啡"]
            americano_id = by_val["喜欢喝冰美式"]
            sleep_id = by_val["每晚十一点准时睡觉"]

            # Round 2:
            # - Cross-dimension supersedes (latte preference -> dislike)
            # - Multi-value habit supersedes (11pm sleep -> 2am sleep)
            # - Semantic paraphrase merges_with_id (冰美式 -> 爱喝冰美式咖啡)
            # - Joke attempting to supersede a valid assertion MUST be blocked!
            e2a = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u600",
                object_id="b1",
                content="医生让我戒牛奶，我现在不喝拿铁咖啡了",
                occurred_at=round2_iso,
                metadata={"sender_name": "小赵"},
            )
            e2b = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u600",
                object_id="b1",
                content="不过我还是很爱喝冰美式咖啡，最近改作息每天凌晨两点才睡",
                occurred_at=round2_iso,
                metadata={"sender_name": "小赵"},
            )
            e2c = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u600",
                object_id="b1",
                content="哈哈我以后都不睡觉了",
                occurred_at=round2_iso,
                metadata={"sender_name": "小赵"},
            )
            provider2 = _RecordingSummaryProvider(
                {
                    "outcome": "memory",
                    "summary": f"{round2_date} 小赵说现在不喝拿铁咖啡了但还爱喝冰美式咖啡，作息改成每天凌晨两点才睡。",
                    "summary_refs": [e2a, e2b, e2c],
                    "topics": ["咖啡", "作息"],
                    "key_facts": [],
                    "assertions": [
                        {
                            "subject": "u600",
                            "predicate": "dislike",
                            "value": "现在不喝拿铁咖啡了",
                            "polarity": "negative",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "supersedes_ids": [latte_id],
                            "refs": [e2a],
                        },
                        {
                            "subject": "u600",
                            "predicate": "habit",
                            "value": "每天凌晨两点才睡",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "supersedes_ids": [sleep_id],
                            "refs": [e2b],
                        },
                        {
                            "subject": "u600",
                            "predicate": "preference",
                            "value": "爱喝冰美式咖啡",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "merges_with_id": americano_id,
                            "refs": [e2b],
                        },
                        {
                            "subject": "u600",
                            "predicate": "habit",
                            "value": "以后都不睡觉了",
                            "polarity": "negative",
                            "durability": "stable",
                            "epistemic_stance": "joke_or_sarcasm",
                            "about_who": "speaker_self",
                            "supersedes_ids": [americano_id],
                            "refs": [e2c],
                        },
                    ],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "neutral",
                    "open_loops": [],
                    "resolved_open_loop_ids": [],
                    "importance": 0.65,
                }
            )

            async def _attempts2(*_args, **_kwargs):
                return [{"provider": provider2, "provider_id": "p2", "source": "primary"}]

            service._summary_provider_attempts = _attempts2
            summary2_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(summary2_id)

            # Prompt injected active assertions!
            self.assertIn("<active_assertions", provider2.prompts[0])
            self.assertIn(latte_id, provider2.prompts[0])
            self.assertIn(americano_id, provider2.prompts[0])
            self.assertIn(sleep_id, provider2.prompts[0])

            # Verify old latte & old 11pm sleep are soft-superseded.
            latte_after = await service.store.get_memory(latte_id)
            sleep_after = await service.store.get_memory(sleep_id)
            self.assertEqual("archived", latte_after.lifecycle)
            self.assertEqual("superseded", latte_after.validity_status)
            self.assertEqual("archived", sleep_after.lifecycle)
            self.assertEqual("superseded", sleep_after.validity_status)

            # Verify iced americano merged cleanly into 1 row with 2 sources (and joke did NOT supersede it!).
            americano_after = await service.store.get_memory(americano_id)
            self.assertEqual("stable_memory", americano_after.lifecycle)
            self.assertEqual("active", americano_after.validity_status)
            self.assertEqual(2, americano_after.merged_count)
            self.assertEqual(2, americano_after.metadata.get("assertion_evidence_count"))
            self.assertIn("喜欢喝冰美式", americano_after.metadata.get("assertion_merged_aliases", []))

            # Total active promoted assertions for u600 = 3 (dislike latte, habit 2am, merged iced americano).
            active_promoted = service.store._conn.execute(
                "SELECT id, content FROM memories WHERE memory_type='assertion' "
                "AND subject_id='u600' AND lifecycle='stable_memory' AND validity_status='active'"
            ).fetchall()
            self.assertEqual(3, len(active_promoted))


if __name__ == "__main__":
    unittest.main()

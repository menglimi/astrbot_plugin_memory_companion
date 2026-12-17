from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import normalize_epistemic_stance
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.memory_lifecycle import (
    TRANSIENT_TOOL_CLAIM_HALF_LIFE_DAYS,
    apply_lifecycle_score,
    evaluate_memory_lifecycle,
)
from astrbot_plugin_memory_companion.core.memory_tier import (
    TIER_IMPRINT,
    TIER_NORMAL,
    apply_tier_to_record,
    classify_tier,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.structured_schemas import (
    get_summarizer_schema,
    validate_openai_strict_schema,
)
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer


class Issue249KnowledgeGraphCascadeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _make_memory(self, mem_id: str, content: str) -> MemoryRecord:
        return MemoryRecord(
            id=mem_id,
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            platform="qq",
            visibility="private_pair",
            reality_level="llm_summary",
            lifecycle="stable_memory",
            content=content,
            confidence=0.8,
            importance=0.7,
            owner_bot_id="bot-1",
        )

    async def test_direct_sql_delete_cascades_kg_edges_orphan_nodes_and_scrubs_shared_person(self) -> None:
        mem_bad = self._make_memory("mem_bad_1", "怀疑生图插件坏了")
        mem_good = self._make_memory("mem_good_1", "今天一起看了电影")
        await self.store.insert_memory(mem_bad)
        await self.store.insert_memory(mem_good)

        # Shared person node initially created with source_memory_id=mem_bad_1
        person_id = await self.store.upsert_knowledge_node(node_type="person", label="阿白",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_bad_1", "user_id": "u1"},
        )
        # Derived cue node only referenced by mem_bad_1
        bad_cue_id = await self.store.upsert_knowledge_node(node_type="cue", label="表情控制台与生图控制台异常",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_bad_1"},
        )
        # Memory-owned node
        mem_node_id = await self.store.upsert_knowledge_node(node_type="memory", label="怀疑生图插件坏了",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"memory_id": "mem_bad_1"},
        )
        # Good cue node referenced by mem_good_1
        good_cue_id = await self.store.upsert_knowledge_node(node_type="cue", label="一起看电影",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_good_1"},
        )

        await self.store.upsert_knowledge_edge(source_node_id=person_id, target_node_id=bad_cue_id, relation_type="mentioned",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            source_memory_id="mem_bad_1",
        )
        await self.store.upsert_knowledge_edge(source_node_id=mem_node_id, target_node_id=bad_cue_id, relation_type="evidences",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            source_memory_id="mem_bad_1",
        )
        await self.store.upsert_knowledge_edge(source_node_id=person_id, target_node_id=good_cue_id, relation_type="mentioned",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            source_memory_id="mem_good_1",
        )

        # Direct SQL DELETE FROM memories (reproducing Issue #249)
        with self.store._lock:
            self.store._conn.execute("DELETE FROM memories WHERE id=?", ("mem_bad_1",))
            self.store._conn.commit()

        # Bad edges, memory-owned node, and orphan bad cue node must be gone
        with self.store._lock:
            bad_edges = self.store._conn.execute(
                "SELECT COUNT(*) FROM knowledge_edges WHERE source_memory_id=?",
                ("mem_bad_1",),
            ).fetchone()[0]
            bad_cue_row = self.store._conn.execute(
                "SELECT id FROM knowledge_nodes WHERE id=?",
                (bad_cue_id,),
            ).fetchone()
            mem_node_row = self.store._conn.execute(
                "SELECT id FROM knowledge_nodes WHERE id=?",
                (mem_node_id,),
            ).fetchone()
            person_row = self.store._conn.execute(
                "SELECT metadata FROM knowledge_nodes WHERE id=?",
                (person_id,),
            ).fetchone()
            good_cue_row = self.store._conn.execute(
                "SELECT id FROM knowledge_nodes WHERE id=?",
                (good_cue_id,),
            ).fetchone()

        self.assertEqual(0, bad_edges)
        self.assertIsNone(bad_cue_row)
        self.assertIsNone(mem_node_row)
        self.assertIsNotNone(good_cue_row)
        self.assertIsNotNone(person_row)
        person_meta = json.loads(person_row["metadata"])
        self.assertNotIn("source_memory_id", person_meta)
        self.assertEqual("u1", person_meta.get("user_id"))

    async def test_api_delete_memory_scrubs_dangling_source_memory_id_on_surviving_node(self) -> None:
        mem_1 = self._make_memory("mem_api_1", "生图插件没法刷新")
        mem_2 = self._make_memory("mem_api_2", "喜欢喝热拿铁")
        await self.store.insert_memory(mem_1)
        await self.store.insert_memory(mem_2)

        person_id = await self.store.upsert_knowledge_node(node_type="person", label="阿白",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_api_1", "user_id": "u1"},
        )
        cue_1 = await self.store.upsert_knowledge_node(node_type="cue", label="生图插件故障",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_api_1"},
        )
        cue_2 = await self.store.upsert_knowledge_node(node_type="cue", label="热拿铁",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_api_2"},
        )
        await self.store.upsert_knowledge_edge(source_node_id=person_id, target_node_id=cue_1, relation_type="mentioned", source_memory_id="mem_api_1"
        )
        await self.store.upsert_knowledge_edge(source_node_id=person_id, target_node_id=cue_2, relation_type="likes", source_memory_id="mem_api_2"
        )

        deleted = await self.store.delete_memory("mem_api_1")
        self.assertTrue(deleted)

        with self.store._lock:
            self.assertIsNone(
                self.store._conn.execute("SELECT id FROM knowledge_nodes WHERE id=?", (cue_1,)).fetchone()
            )
            person_row = self.store._conn.execute(
                "SELECT metadata FROM knowledge_nodes WHERE id=?", (person_id,)
            ).fetchone()
            self.assertIsNotNone(person_row)
            self.assertNotIn("source_memory_id", json.loads(person_row["metadata"]))

    async def test_prune_archived_knowledge_edges_heals_preexisting_orphan_nodes(self) -> None:
        # Simulate pre-existing orphan cue node pointing to a deleted memory with zero edges
        orphan_id = await self.store.upsert_knowledge_node(node_type="cue", label="历史遗留孤儿节点",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_nonexistent_legacy"},
        )
        result = await self.store.prune_archived_knowledge_edges(max_edges=100, prune_orphan_nodes=True)
        self.assertGreaterEqual(result["deleted_nodes"], 1)
        with self.store._lock:
            self.assertIsNone(
                self.store._conn.execute("SELECT id FROM knowledge_nodes WHERE id=?", (orphan_id,)).fetchone()
            )



    async def test_sequential_direct_sql_delete_removes_shared_node_when_last_memory_deleted(self) -> None:
        mem_1 = self._make_memory("mem_seq_1", "第一次提到某话题")
        mem_2 = self._make_memory("mem_seq_2", "第二次提到某话题")
        await self.store.insert_memory(mem_1)
        await self.store.insert_memory(mem_2)

        shared_id = await self.store.upsert_knowledge_node(
            node_type="cue",
            label="共享话题节点",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_seq_2"},
        )
        edge_only_id = await self.store.upsert_knowledge_node(
            node_type="topic",
            label="无元数据边连节点",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={},
        )
        await self.store.upsert_knowledge_edge(
            source_node_id=shared_id, target_node_id=edge_only_id, relation_type="related", source_memory_id="mem_seq_1"
        )
        await self.store.upsert_knowledge_edge(
            source_node_id=shared_id, target_node_id=edge_only_id, relation_type="echoes", source_memory_id="mem_seq_2"
        )

        # Delete mem_seq_2 first: shared_id survives with source_memory_id scrubbed
        with self.store._lock:
            self.store._conn.execute("DELETE FROM memories WHERE id=?", ("mem_seq_2",))
            self.store._conn.commit()
            row = self.store._conn.execute("SELECT metadata FROM knowledge_nodes WHERE id=?", (shared_id,)).fetchone()
            self.assertIsNotNone(row)
            self.assertNotIn("source_memory_id", json.loads(row["metadata"]))

        # Delete mem_seq_1 second: both shared_id and edge_only_id must now be removed
        with self.store._lock:
            self.store._conn.execute("DELETE FROM memories WHERE id=?", ("mem_seq_1",))
            self.store._conn.commit()
            self.assertIsNone(
                self.store._conn.execute("SELECT id FROM knowledge_nodes WHERE id=?", (shared_id,)).fetchone()
            )
            self.assertIsNone(
                self.store._conn.execute("SELECT id FROM knowledge_nodes WHERE id=?", (edge_only_id,)).fetchone()
            )
            self.assertFalse(self.store._knowledge_trgm_is_misaligned_sync())

    async def test_prune_never_touches_active_memories_or_their_kg_nodes(self) -> None:
        mem_active = self._make_memory("mem_active_keep", "存量活跃记忆")
        await self.store.insert_memory(mem_active)
        node_active = await self.store.upsert_knowledge_node(
            node_type="cue",
            label="活跃记忆派生节点",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            visibility="private_pair",
            metadata={"source_memory_id": "mem_active_keep"},
        )
        await self.store.prune_archived_knowledge_edges(max_edges=100, prune_orphan_nodes=True)
        with self.store._lock:
            self.assertIsNotNone(
                self.store._conn.execute("SELECT id FROM memories WHERE id=?", ("mem_active_keep",)).fetchone()
            )
            self.assertIsNotNone(
                self.store._conn.execute("SELECT id FROM knowledge_nodes WHERE id=?", (node_active,)).fetchone()
            )


class Issue249EpistemicAndToolFailureTests(unittest.TestCase):
    def test_epistemic_aliases_and_summarizer_schema(self) -> None:
        for raw in ("speculative", "speculation", "uncertain", "unverified", "guess", "suspicion"):
            self.assertEqual("hypothetical", normalize_epistemic_stance(raw), raw)

        for is_group in (False, True):
            for has_fb in (False, True):
                schema = get_summarizer_schema(is_group, has_fb)
                self.assertIn("transient_tool_failure", schema["properties"])
                self.assertIn("affected_tools", schema["properties"])
                self.assertEqual([], validate_openai_strict_schema(schema))

        summarizer = MemorySummarizer()
        rows = [
            {
                "id": "tl_1",
                "event_type": "user_message",
                "subject_id": "u1",
                "subject_name": "阿白",
                "content": "控制台里没有任务，怀疑是升级后无法调用生图插件",
                "occurred_at": "2026-12-12T13:50:00+00:00",
            }
        ]
        normalized = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary_refs": ["tl_1"],
                "summary": "发现控制台里没有任务，怀疑是升级后无法调用生图插件。",
                "summary_epistemic_stance": "hypothetical",
                "canonical_summary": "用户怀疑升级后无法调用生图插件。",
                "topics": ["生图插件"],
                "memory_tier": "imprint",
                "tier_reason": "重要故障",
                "transient_tool_failure": True,
                "affected_tools": ["generate_image"],
                "importance": 0.9,
            },
            rows,
        )
        self.assertTrue(normalized["transient_tool_failure"])
        self.assertEqual(["generate_image"], normalized["affected_tools"])
        self.assertEqual("hypothetical", normalized["summary_epistemic_stance"])

    def test_speculative_and_transient_tool_memories_never_become_durable_or_pinned(self) -> None:
        for meta in (
            {"llm_memory_tier": "imprint", "summary_epistemic_stance": "hypothetical"},
            {"llm_memory_tier": "important", "summary_epistemic_stance": "speculative"},
            {"llm_memory_tier": "imprint", "transient_tool_failure": True},
        ):
            tier = classify_tier(
                "怀疑是升级后无法调用生图插件",
                memory_type="conversation_summary",
                confidence=0.9,
                metadata=meta,
            )
            self.assertEqual(TIER_NORMAL, tier, meta)

        # Even strong memory types like assertion are capped when transient_tool_failure is set
        rec = MemoryRecord(
            id="mem_assert_tool",
            memory_type="assertion",
            content="generate_image 当前不可用",
            durability="short",
            importance=0.9,
            confidence=0.9,
            metadata={"transient_tool_failure": True, "llm_memory_tier": "imprint"},
        )
        tier = apply_tier_to_record(rec)
        self.assertEqual(TIER_NORMAL, tier)
        self.assertEqual("short", rec.durability)

        # Manual pin still respected when user explicitly pinned
        manual_rec = MemoryRecord(
            id="mem_manual_pin",
            memory_type="tool_memory",
            content="generate_image 工具使用指南",
            durability="pinned",
            metadata={"memory_tier": TIER_IMPRINT, "memory_tier_manual": True},
        )
        self.assertEqual(TIER_IMPRINT, apply_tier_to_record(manual_rec))
        self.assertEqual("pinned", manual_rec.durability)

    def test_transient_tool_claim_has_fast_decay_and_salience_cap(self) -> None:
        now = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
        old_time = (now - timedelta(days=9)).isoformat()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-1",
            message_text="帮我画一张图",
        )
        # Even if an old DB row was stored with durability=pinned and high salience/reinforcement
        stale_tool_mem = MemoryRecord(
            id="mem_stale_tool",
            memory_type="self_action",
            subject=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            content="我拿不到生图插件",
            durability="pinned",
            importance=0.9,
            salience=0.95,
            reinforcement_score=0.95,
            occurred_at=old_time,
            metadata={"transient_tool_failure": True},
        )
        lc = evaluate_memory_lifecycle(stale_tool_mem, ctx, now=now)
        self.assertTrue(lc.eligible)
        # 9 days / 3-day half-life = 3 half-lives -> decay_factor = 0.125
        expected_decay = 0.5 ** (9.0 / TRANSIENT_TOOL_CLAIM_HALF_LIFE_DAYS)
        self.assertAlmostEqual(expected_decay, lc.decay_factor, places=3)
        self.assertLessEqual(lc.salience, 0.35)
        self.assertLessEqual(lc.reinforcement, 0.20)
        self.assertLess(apply_lifecycle_score(1.0, lc), 0.45)

    def test_injection_reconciles_offered_tools_and_annotates_stale_memories(self) -> None:
        import ast

        # 0 hardcoded CJK/English tool-conflict keyword regexes in core/injection.py!
        inj_src = (ROOT / "core" / "injection.py").read_text(encoding="utf-8")
        tree = ast.parse(inj_src)
        forbidden_regex_names = {
            "_TOOL_SUBJECT_CJK_RE",
            "_TOOL_SUBJECT_EN_RE",
            "_TOOL_UNAVAILABLE_CJK_RE",
            "_TOOL_UNAVAILABLE_EN_RE",
        }
        defined_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        defined_names.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                defined_names.add(node.target.id)
        self.assertTrue(forbidden_regex_names.isdisjoint(defined_names))

        composer = InjectionComposer()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-1",
            message_text="帮我画一张猫猫图",
        )
        # 1) Ordinary daily life memories mentioning "插件/控制台/不可用/plugin/unavailable" -> 0 false kills!
        daily_browser_plugin = MemoryRecord(
            id="mem_daily_browser_plugin",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="阿白吐槽自己电脑上的浏览器插件用不了，换了个扩展也没法刷新。",
            confidence=0.85,
            importance=0.8,
        )
        daily_console_fact = MemoryRecord(
            id="mem_daily_console",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="昨天折腾游戏控制台和浏览器 plugin 发现旧版不可用，准备重装系统。",
            confidence=0.85,
            importance=0.8,
        )
        # 2) Legacy record tagged offline by Health Clinic with exact affected_tools
        legacy_exact_tool = MemoryRecord(
            id="mem_legacy_exact_tool",
            memory_type="self_action",
            subject=EntityRef.bot_self("bot-1", "轻语"),
            object=EntityRef(kind="user", id="u1", name="阿白"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="上次尝试执行 generate_image 没有返回成品图，只好先作罢。",
            confidence=0.8,
            importance=0.9,
            metadata={"tool_availability_claim": True, "affected_tools": ["generate_image"]},
        )
        # 2b) Ordinary daily unstructured summary mentioning everyday offered tool words
        daily_tool_words_summary = MemoryRecord(
            id="mem_daily_tool_words",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="今天两人开心聊到了下周的 schedule 安排和东京 weather 很暖和，还一起用 poke 互动了一下。",
            confidence=0.85,
            importance=0.82,
        )
        # 3) Legacy memory migrated offline by Health Clinic (tool_availability_claim=True)
        clinic_tagged_legacy = MemoryRecord(
            id="mem_f1508b0a",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="画一张图但因为没收到图片，她表示如果插件没法刷新就先算了",
            confidence=0.8,
            importance=0.9,
            metadata={"tool_availability_claim": True},
        )
        # 4) Structured new record with affected_tools + transient_tool_failure
        structured_mem = MemoryRecord(
            id="mem_structured_tool",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="上次画图超时了",
            confidence=0.5,
            importance=0.4,
            metadata={
                "transient_tool_failure": True,
                "affected_tools": ["generate_image"],
            },
        )
        # 5) Positive tool_memory usage guide AND newly-evaluated healthy summary naming tool
        positive_tool_guide = MemoryRecord(
            id="mem_tool_guide",
            memory_type="tool_memory",
            subject=EntityRef.bot_self("bot-1", "轻语"),
            object=EntityRef(kind="user", id="u1", name="阿白"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="generate_image 可用于生图，传入 prompt 即可生成图片",
            confidence=0.95,
            importance=0.8,
        )
        evaluated_healthy_summary = MemoryRecord(
            id="mem_healthy_eval",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="我们一起用 generate_image 顺利画了一张橘猫插画，阿白很喜欢。",
            confidence=0.9,
            importance=0.85,
            metadata={"transient_tool_failure": False},
        )
        results = [
            SearchResult(memory=daily_browser_plugin, score=0.96),
            SearchResult(memory=daily_console_fact, score=0.95),
            SearchResult(memory=daily_tool_words_summary, score=0.945),
            SearchResult(memory=legacy_exact_tool, score=0.94),
            SearchResult(memory=clinic_tagged_legacy, score=0.92),
            SearchResult(memory=structured_mem, score=0.90),
            SearchResult(memory=evaluated_healthy_summary, score=0.85),
            SearchResult(memory=positive_tool_guide, score=0.70),
        ]

        included_ids: list[str] = []
        injected = composer.compose(
            ctx,
            results,
            max_chars=4000,
            included_memory_ids=included_ids,
            offered_tools={"generate_image", "send_meme", "search_memes", "schedule", "weather", "poke"},
        )
        # Ordinary daily memories MUST NOT be falsely killed!
        self.assertIn("浏览器插件用不了", injected)
        self.assertIn("游戏控制台", injected)
        self.assertIn("东京 weather 很暖和", injected)
        self.assertIn("顺利画了一张橘猫插画", injected)
        # Positive tool_memory usage guide remains injected cleanly
        self.assertIn("generate_image 可用于生图", injected)
        # Real structured / clinic-tagged failure memories are suppressed
        self.assertNotIn("上次尝试执行 generate_image 没有返回成品图", injected)
        self.assertNotIn("插件没法刷新", injected)
        self.assertNotIn("上次画图超时了", injected)
        self.assertEqual(
            [
                "mem_daily_browser_plugin",
                "mem_daily_console",
                "mem_daily_tool_words",
                "mem_healthy_eval",
                "mem_tool_guide",
            ],
            included_ids,
        )
        omissions, _ = composer.diagnostic_snapshot()
        reasons = {entry.get("id"): entry.get("reason") for entry in omissions}
        self.assertEqual(
            "injection_omitted:offered_tools_conflict_suppressed:generate_image",
            reasons.get("mem_legacy_exact_tool"),
        )
        self.assertEqual("injection_omitted:offered_tools_conflict_suppressed", reasons.get("mem_f1508b0a"))
        self.assertEqual(
            "injection_omitted:offered_tools_conflict_suppressed:generate_image",
            reasons.get("mem_structured_tool"),
        )
        # Even in humanized mode with uncertain expression, conflicting memories must not leak into fuzzy impressions
        composer.set_humanize_config_provider(lambda: {"enabled": True, "keep_uncertain": True})
        uncertain_conflict = SearchResult(
            memory=structured_mem,
            score=0.9,
            reason="uncertain",
        )
        injected_human = composer.compose(
            ctx,
            [uncertain_conflict, SearchResult(memory=positive_tool_guide, score=0.7)],
            max_chars=4000,
            offered_tools={"generate_image"},
        )
        self.assertNotIn("上次画图超时了", injected_human)
        self.assertIn("generate_image 可用于生图", injected_human)

        # Static rules also carry the live tool-directory precedence guidance
        self.assertIn("工具可用性只看本轮工具目录", composer.build_static_context_rules())



    def test_unmigrated_durable_or_pinned_speculative_record_still_capped(self) -> None:
        # No memory_tier in metadata yet, but durability="pinned"/"durable"
        for dur in ("pinned", "durable"):
            tier = classify_tier(
                "怀疑插件坏了",
                memory_type="conversation_summary",
                durability=dur,
                metadata={"transient_tool_failure": True},
            )
            self.assertEqual(TIER_NORMAL, tier, dur)
            tier_spec = classify_tier(
                "怀疑是升级后无法调用",
                memory_type="conversation_summary",
                durability=dur,
                metadata={"summary_epistemic_stance": "hypothetical"},
            )
            self.assertEqual(TIER_NORMAL, tier_spec, dur)

    def test_injection_edge_cases_disjoint_tools_positive_guide_and_inline_rule(self) -> None:
        composer = InjectionComposer()
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-1",
            message_text="帮我看看工具怎么用",
        )
        # Positive tool_memory guide with troubleshooting text mentioning "不可用"
        guide_with_fallback = MemoryRecord(
            id="mem_guide_fallback",
            memory_type="tool_memory",
            subject=EntityRef.bot_self("bot-1", "轻语"),
            object=EntityRef(kind="user", id="u1", name="阿白"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="generate_image 使用说明：若插件不可用请提示用户稍后重试",
            confidence=0.95,
            importance=0.8,
        )
        # Structured failure for generate_image when only memory_search is offered
        disjoint_failure = MemoryRecord(
            id="mem_disjoint_tool",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            content="上次画图失败了",
            confidence=0.6,
            importance=0.5,
            metadata={"transient_tool_failure": True, "affected_tools": ["generate_image"]},
        )
        injected = composer.compose(
            ctx,
            [
                SearchResult(memory=guide_with_fallback, score=0.9),
                SearchResult(memory=disjoint_failure, score=0.8),
            ],
            max_chars=4000,
            static_rules_hoisted=False,
            offered_tools={"memory_search"},
        )
        # Positive tool_memory guide must NOT be suppressed
        self.assertIn("generate_image 使用说明", injected)
        # Disjoint affected tool (generate_image not in offered_tools) must NOT be falsely suppressed
        self.assertIn("上次画图失败了", injected)
        # Inline <instruction> block (static_rules_hoisted=False) must include the live tool-directory rule
        self.assertIn("工具可用性只看本轮工具目录", injected)

        # offered_tools=None or empty set must NOT suppress anything
        injected_no_tools = composer.compose(
            ctx,
            [SearchResult(memory=disjoint_failure, score=0.8)],
            max_chars=4000,
            offered_tools=set(),
        )
        self.assertIn("上次画图失败了", injected_no_tools)


class Issue249ServicePersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = MemoryCompanionService(
            context=None,
            config={},
            plugin_root=ROOT,
            data_dir=Path(self._tmp.name),
        )
        self.service.store.initialize()

    async def asyncTearDown(self) -> None:
        self.service.close()
        self._tmp.cleanup()

    async def test_record_self_experience_skips_when_transient_tool_failure(self) -> None:
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="阿白",
            bot_id="bot-1",
        )
        created = await self.service._record_self_experience(
            ctx,
            [{"id": "tl_1", "occurred_at": "2026-12-12T13:50:00+00:00"}],
            {
                "self_experience": "我这次试着画图但发现拿不到生图插件，有点遗憾。",
                "transient_tool_failure": True,
            },
            "mem_sum_1",
        )
        self.assertEqual(0, created)



    async def test_record_self_experience_skips_when_hypothetical_stance(self) -> None:
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="阿白",
            bot_id="bot-1",
        )
        created = await self.service._record_self_experience(
            ctx,
            [{"id": "tl_1", "occurred_at": "2026-12-12T13:50:00+00:00"}],
            {
                "self_experience": "我怀疑是升级后导致插件没法用了。",
                "summary_epistemic_stance": "hypothetical",
            },
            "mem_sum_2",
        )
        self.assertEqual(0, created)

    async def test_group_bot_self_fact_caps_transient_tool_failure(self) -> None:
        ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            group_id="g1",
            group_name="测试群",
            user_id="u1",
            user_name="阿白",
            bot_id="bot-1",
        )
        rows = [
            {
                "id": "tl_bot_1",
                "event_type": "bot_response",
                "subject_id": "bot-1",
                "content": "刚才尝试调用 generate_image 失败了，稍后再试。",
                "occurred_at": "2026-12-12T13:50:00+00:00",
            }
        ]
        created = await self.service._record_verified_group_bot_self_facts(
            ctx,
            rows,
            {
                "transient_tool_failure": True,
                "affected_tools": ["generate_image"],
                "bot_self_facts": [
                    {
                        "event_id": "tl_bot_1",
                        "fact": "刚才尝试调用 generate_image 失败了",
                        "kind": "action",
                    }
                ],
            },
            "mem_sum_grp_1",
        )
        self.assertEqual(1, created)
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT durability, importance, confidence, review_status, valid_to, tags, metadata "
                "FROM memories WHERE memory_type='self_action' LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual("short", row["durability"])
        self.assertLessEqual(float(row["importance"]), 0.42)
        self.assertAlmostEqual(0.55, float(row["confidence"]), places=2)
        self.assertEqual("pending", row["review_status"])
        self.assertTrue(bool(row["valid_to"]))
        self.assertIn("transient_tool_failure", json.loads(row["tags"]))
        self.assertTrue(json.loads(row["metadata"]).get("transient_tool_failure"))

    async def test_health_clinic_probe8_readonly_preview_and_idempotent_offline_tagging(self) -> None:
        from astrbot_plugin_memory_companion.core.health_clinic import (
            HEALTH_CLINIC_PROBES,
            PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM,
            apply_health_clinic_fix,
            preview_health_clinic_fix,
            run_health_clinic_scan_sync,
            save_tool_availability_prototype_sync,
        )
        from astrbot_plugin_memory_companion.core.models import (
            memory_embedding_text_hash,
            utc_now,
        )

        self.assertIn(PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM, HEALTH_CLINIC_PROBES)
        store = self.service.store
        now_iso = utc_now()
        session_id = "qq:FriendMessage:u_clinic_249"

        # Seed 3 legacy memories:
        # (a) legacy tool failure summary (aligned with failure prototype [1, 0, 0, 0])
        # (b) legacy self_action explicitly mentioning known tool identifier generate_image
        # (c) ordinary daily life summary ("电脑浏览器插件用不了", aligned with daily prototype [0, 1, 0, 0])
        legacy_fail = MemoryRecord(
            id="mem_legacy_fail_proto",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id=session_id,
            content="画图时控制台里没有任务也没出图，怀疑是升级后无法调用。",
            confidence=0.8,
            importance=0.8,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()
        legacy_tool_id = MemoryRecord(
            id="mem_legacy_fail_ident",
            memory_type="self_action",
            subject=EntityRef.bot_self("bot-1", "轻语"),
            object=EntityRef(kind="user", id="u1", name="阿白"),
            scope="private",
            session_id=session_id,
            content="我刚尝试调用 generate_image 但是服务超时没出图。",
            confidence=0.8,
            importance=0.8,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()
        daily_browser = MemoryRecord(
            id="mem_daily_browser_safe",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id=session_id,
            content="阿白聊到自己电脑上的浏览器插件用不了，晚上打算换个浏览器试试。",
            confidence=0.85,
            importance=0.8,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()

        daily_tool_words = MemoryRecord(
            id="mem_daily_tool_words_safe",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u1", name="阿白"),
            object=EntityRef.bot_self("bot-1", "轻语"),
            scope="private",
            session_id=session_id,
            content="今天两人开心聊到了下周的 schedule 安排和东京 weather 很暖和，还一起用 poke 互动了一下。",
            confidence=0.85,
            importance=0.8,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()

        for rec, vec in (
            (legacy_fail, [0.98, 0.15, 0.0, 0.0]),
            (legacy_tool_id, [0.92, 0.12, 0.35, 0.0]),
            (daily_browser, [0.12, 0.99, 0.0, 0.0]),
            (daily_tool_words, [0.10, 0.99, 0.0, 0.0]),
        ):
            await store.insert_memory(rec)
            stored = await store.get_memory(rec.id)
            assert stored is not None
            await store.upsert_memory_embedding(
                memory_id=rec.id,
                provider_id="stub-embed",
                vector=vec,
                text_hash=memory_embedding_text_hash(stored),
            )

        save_tool_availability_prototype_sync(
            store,
            provider_id="stub-embed",
            dimension=4,
            failure_centroid=[1.0, 0.0, 0.0, 0.0],
            daily_centroid=[0.0, 1.0, 0.0, 0.0],
        )
        self.service._health_clinic_known_tool_names = ["generate_image", "schedule", "weather", "poke"]

        # 1) Read-only scan & preview detect ONLY the 2 real tool-failure records (0 daily false positives)
        scan = run_health_clinic_scan_sync(store, service=self.service)
        probe_map = {p["probe_id"]: p for p in scan["probes"]}
        p8 = probe_map[PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM]
        self.assertFalse(p8["healthy"])
        self.assertEqual(2, p8["affected_count"])

        preview = await preview_health_clinic_fix(
            store, PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM, service=self.service
        )
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(2, preview["affected_count"])
        preview_ids = {item["memory_id"] for item in preview["affected_items"]}
        self.assertEqual({"mem_legacy_fail_proto", "mem_legacy_fail_ident"}, preview_ids)
        # Verify preview is strictly read-only (metadata untouched)
        pre_rec = await store.get_memory("mem_legacy_fail_proto")
        assert pre_rec is not None
        self.assertNotIn("tool_availability_claim", pre_rec.metadata or {})

        # 2) Apply with fail-closed cold backup -> non-destructive tagging + idempotency
        outcome = await apply_health_clinic_fix(
            store, self.service, PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM
        )
        self.assertTrue(outcome["ok"])
        self.assertEqual(2, outcome["affected"])
        self.assertIsNotNone(outcome["backup"])

        post_proto = await store.get_memory("mem_legacy_fail_proto")
        post_ident = await store.get_memory("mem_legacy_fail_ident")
        post_daily = await store.get_memory("mem_daily_browser_safe")
        assert post_proto is not None and post_ident is not None and post_daily is not None
        self.assertTrue(post_proto.metadata.get("tool_availability_claim"))
        self.assertEqual("画图时控制台里没有任务也没出图，怀疑是升级后无法调用。", post_proto.content)
        self.assertTrue(post_ident.metadata.get("tool_availability_claim"))
        self.assertEqual(["generate_image"], post_ident.metadata.get("affected_tools"))
        # Ordinary daily memory remains 100% untouched!
        self.assertNotIn("tool_availability_claim", post_daily.metadata or {})

        # 3) Strictly idempotent on repeat
        repeat = await apply_health_clinic_fix(
            store, self.service, PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM
        )
        self.assertTrue(repeat["ok"])
        self.assertTrue(repeat["already_healthy"])
        self.assertEqual(0, repeat["affected"])

        # 4) After offline clinic tagging, InjectionComposer suppresses tagged legacy failure
        #    while injecting the ordinary daily browser-plugin memory cleanly!
        composer = InjectionComposer()
        ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-1",
            message_text="帮我画张图顺便聊聊浏览器插件",
        )
        included: list[str] = []
        injected = composer.compose(
            ctx,
            [
                SearchResult(memory=post_proto, score=0.92),
                SearchResult(memory=post_ident, score=0.90),
                SearchResult(memory=post_daily, score=0.88),
            ],
            max_chars=4000,
            included_memory_ids=included,
            offered_tools={"generate_image"},
        )
        self.assertEqual(["mem_daily_browser_safe"], included)
        self.assertIn("浏览器插件用不了", injected)
        self.assertNotIn("升级后无法调用", injected)
        self.assertNotIn("generate_image 但是服务超时", injected)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import itertools
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.acl_explain import (
    audience_block,
    build_evaluation_context,
    evaluate_window_access,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.vector_search import _slim_corpus_memory
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy

try:
    from .test_event_loop_slow_callback_guards import (
        EventLoopSlowCallbackProbe,
        OffLoopBarrier,
    )
except ImportError:
    from test_event_loop_slow_callback_guards import (
        EventLoopSlowCallbackProbe,
        OffLoopBarrier,
    )


def _group_ctx(
    *,
    group_id: str = "g2",
    user_id: str = "u1",
    bot_id: str = "3884021973",
    persona_id: str = "kazusa",
    platform: str = "onebot_qq",
    strict_session_only: bool = False,
    message_text: str = "你还记得之前聊过的排练室吗",
) -> SessionContext:
    return SessionContext(
        session_id=f"{platform}:GroupMessage:{group_id}",
        scope="group",
        platform=platform,
        user_id=user_id,
        user_name=f"成员{user_id}",
        group_id=group_id,
        group_name=f"群{group_id}",
        bot_id=bot_id,
        persona_id=persona_id,
        strict_session_only=strict_session_only,
        message_text=message_text,
    )


def _group_memory(
    mem_id: str,
    *,
    group_id: str = "g1",
    memory_type: str = "stable_fact",
    subject: EntityRef | None = None,
    object_ref: EntityRef | None = None,
    visibility: str = "group_public",
    sensitivity: str = "internal",
    bot_id: str = "3884021973",
    persona_id: str = "kazusa",
    platform: str = "onebot_qq",
    content: str = "老朋友在旧群约好周末去钢琴排练室练琴。",
    metadata: dict | None = None,
) -> MemoryRecord:
    meta = {"owner_bot_id": bot_id, "persona_id": persona_id}
    if metadata:
        meta.update(metadata)
    return MemoryRecord(
        id=mem_id,
        memory_type=memory_type,
        subject=subject or EntityRef(kind="user", id="u1", name="届不到"),
        object=object_ref or EntityRef.bot_self(bot_id),
        scope="group",
        session_id=f"{platform}:GroupMessage:{group_id}",
        group_id=group_id,
        platform=platform,
        visibility=visibility,
        sayability="direct",
        reality_level="real_user_fact",
        lifecycle="stable_memory",
        sensitivity=sensitivity,
        content=content,
        evidence=content,
        confidence=0.9,
        importance=0.85,
        owner_bot_id=bot_id,
        metadata=meta,
    ).ensure_defaults()


class CrossGroupAudienceAndAclTests(unittest.IsolatedAsyncioTestCase):
    def make_store(self) -> MemoryStore:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        store = MemoryStore(Path(tmp.name) / "memory.db")
        store.initialize()
        self.addCleanup(store.close)
        return store

    def test_audience_block_distinguishes_bot_self_and_speaker_participation(self) -> None:
        owner_g1 = ("group", "g1")
        reader_g2 = ("group", "g2")

        # Speaker + Bot-self actor must NOT be blocked by other_group_audience.
        self.assertEqual(
            "",
            audience_block(
                owner_g1,
                reader_g2,
                "u1",
                {"u1", "3884021973", "self"},
                allowed=False,
                sensitive=False,
                bot_ids=("3884021973",),
            ),
        )
        # Multi-participant public group memory without explicit ACL stays blocked (protects third parties).
        self.assertEqual(
            "other_group_audience",
            audience_block(
                owner_g1,
                reader_g2,
                "u1",
                {"u1", "u2", "u3"},
                allowed=False,
                sensitive=False,
                bot_ids=("3884021973",),
            ),
        )
        # Multi-speaker summary without explicit ACL stays blocked even when speaker is sole listed actor.
        self.assertEqual(
            "other_group_audience",
            audience_block(
                owner_g1,
                reader_g2,
                "u1",
                {"u1"},
                allowed=False,
                sensitive=False,
                bot_ids=("3884021973",),
                is_multi_speaker_summary=True,
            ),
        )
        # Non-participant speaker without explicit allow stays blocked.
        self.assertEqual(
            "other_group_audience",
            audience_block(
                owner_g1,
                reader_g2,
                "u3",
                {"u1", "u2"},
                allowed=False,
                sensitive=False,
                bot_ids=("3884021973",),
            ),
        )
        # Empty speaker or Bot-self ID acting as speaker stays blocked.
        self.assertEqual(
            "other_group_audience",
            audience_block(
                owner_g1,
                reader_g2,
                "",
                {"u1"},
                allowed=False,
                bot_ids=("3884021973",),
            ),
        )
        self.assertEqual(
            "other_group_audience",
            audience_block(
                owner_g1,
                reader_g2,
                "3884021973",
                {"3884021973", "u1"},
                allowed=False,
                bot_ids=("3884021973",),
            ),
        )
        # Explicit allow unlocks third-party public group memory unless sensitive.
        self.assertEqual(
            "",
            audience_block(
                owner_g1,
                reader_g2,
                "u3",
                {"u1", "u2"},
                allowed=True,
                sensitive=False,
            ),
        )
        self.assertEqual(
            "cross_window_sensitive",
            audience_block(
                owner_g1,
                reader_g2,
                "u1",
                {"u1"},
                allowed=True,
                sensitive=True,
            ),
        )
        # Private-to-group explicit allow stays strictly limited to the private owner.
        self.assertEqual(
            "",
            audience_block(("private", "u1"), reader_g2, "u1", {"u1"}, allowed=True),
        )
        self.assertEqual(
            "group_private_memory_actor_not_current_sender",
            audience_block(("private", "u1"), reader_g2, "u2", {"u1"}, allowed=True),
        )

    async def test_familiar_public_group_memories_recall_across_groups(self) -> None:
        store = self.make_store()
        mem_speaker_bot = _group_memory(
            "mem-speaker-bot",
            subject=EntityRef(kind="user", id="u1", name="届不到"),
            object_ref=EntityRef.bot_self("3884021973"),
            content="届不到在老群说过最喜欢的曲子是钢琴排练室里的月光奏鸣曲。",
        )
        mem_bot_speaker = _group_memory(
            "mem-bot-speaker",
            subject=EntityRef.bot_self("3884021973"),
            object_ref=EntityRef(kind="user", id="u1", name="届不到"),
            content="在老群和届不到约好一起听钢琴排练室录音。",
        )
        mem_group_summary = _group_memory(
            "mem-group-summary",
            memory_type="conversation_summary",
            subject=EntityRef.bot_self("3884021973"),
            object_ref=EntityRef(kind="group", id="g1", name="白2群"),
            content="白2群阶段总结：届不到和群友在钢琴排练室聊了冬季音乐会安排。",
            metadata={"participant_user_ids": ["u1", "u2"]},
        )
        mem_multi_user = _group_memory(
            "mem-multi-user",
            subject=EntityRef(kind="user", id="u1", name="届不到"),
            object_ref=EntityRef(kind="user", id="u2", name="群友乙"),
            content="届不到和群友乙在钢琴排练室借了节拍器。",
        )
        mem_other_only = _group_memory(
            "mem-other-only",
            subject=EntityRef(kind="user", id="u2", name="群友乙"),
            object_ref=EntityRef(kind="group", id="g1", name="白2群"),
            content="群友乙独自去钢琴排练室调了琴弦。",
            metadata={"participant_user_ids": ["u2"]},
        )
        for rec in (
            mem_speaker_bot,
            mem_bot_speaker,
            mem_group_summary,
            mem_multi_user,
            mem_other_only,
        ):
            await store.insert_memory(rec)

        engine = RetrievalEngine(store, VisibilityPolicy(), retrieval_mode="basic")
        ctx_u1 = _group_ctx(group_id="g2", user_id="u1", message_text="钢琴排练室")
        hits_u1, _blocked = await engine.search_with_diagnostics("钢琴排练室", ctx_u1, top_k=10)
        recalled_ids = {item.memory.id for item in hits_u1}
        # Only solo-speaker public group memories (speaker + bot_self) follow the speaker without an ACL grant;
        # multi-speaker summaries & 2-human memories stay walled off to protect third-party group members.
        self.assertEqual({"mem-speaker-bot", "mem-bot-speaker"}, recalled_ids)
        self.assertNotIn("mem-group-summary", recalled_ids)
        self.assertNotIn("mem-multi-user", recalled_ids)
        self.assertNotIn("mem-other-only", recalled_ids)

        # Even when both groups are set to strict whitelist mode (no explicit allow),
        # speaker's own non-sensitive solo public group memories still follow them.
        await store.upsert_acl_policy(
            window_scope="group", window_id="g1", read_mode="whitelist", share_mode="whitelist"
        )
        await store.upsert_acl_policy(
            window_scope="group", window_id="g2", read_mode="whitelist", share_mode="whitelist"
        )
        hits_whitelist, _ = await engine.search_with_diagnostics("钢琴排练室", ctx_u1, top_k=10)
        self.assertEqual(
            {"mem-speaker-bot", "mem-bot-speaker"},
            {item.memory.id for item in hits_whitelist},
        )

        # Adding an explicit g1 -> g2 ACL allow unlocks multi-speaker summaries and 2-human group memories.
        rule = await store.upsert_acl_rule(
            owner_scope="group", owner_id="g1", reader_scope="group", reader_id="g2", effect="allow"
        )
        hits_granted, _ = await engine.search_with_diagnostics("钢琴排练室", ctx_u1, top_k=10)
        self.assertEqual(
            {"mem-speaker-bot", "mem-bot-speaker", "mem-group-summary", "mem-multi-user", "mem-other-only"},
            {item.memory.id for item in hits_granted},
        )
        await store.delete_acl_rule(rule["id"])

        # Non-participant stranger in g2 cannot see any of g1's memories without explicit ACL allow.
        ctx_stranger = _group_ctx(group_id="g2", user_id="u_stranger", message_text="钢琴排练室")
        hits_stranger, _ = await engine.search_with_diagnostics("钢琴排练室", ctx_stranger, top_k=10)
        self.assertEqual([], hits_stranger)

        # Vector corpus slim stub preserves participant_user_ids and solo speaker visibility.
        slim_summary = _slim_corpus_memory(mem_group_summary)
        self.assertEqual(["u1", "u2"], slim_summary.metadata.get("participant_user_ids"))
        self.assertFalse(engine.policy.is_visible(slim_summary, ctx_u1)[0])
        slim_solo = _slim_corpus_memory(mem_speaker_bot)
        vis_ok, vis_reason = engine.policy.is_visible(slim_solo, ctx_u1)
        self.assertTrue(vis_ok)
        self.assertEqual("same_person_other_group", vis_reason)

    async def test_privacy_boundaries_stay_strictly_walled_off(self) -> None:
        store = self.make_store()
        policy = VisibilityPolicy()
        engine = RetrievalEngine(store, policy, retrieval_mode="basic")
        ctx_u1 = _group_ctx(group_id="g2", user_id="u1")
        acl_empty = engine._empty_acl_state()

        # 1. 1v1 private_pair stays walled off from groups without explicit ACL allow.
        private_u1 = MemoryRecord(
            id="priv-u1",
            memory_type="explicit_memory",
            subject=EntityRef(kind="user", id="u1", name="届不到"),
            object=EntityRef.bot_self("3884021973"),
            scope="private",
            session_id="onebot_qq:FriendMessage:u1",
            platform="onebot_qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            sensitivity="private",
            content="私聊秘密：银行卡密码提示。",
            owner_bot_id="3884021973",
            metadata={"owner_bot_id": "3884021973", "persona_id": "kazusa"},
        ).ensure_defaults()
        self.assertEqual(
            ("", "private_pair_not_current_private"),
            engine._search_visibility_reason(private_u1, ctx_u1, acl_empty),
        )
        # Even with explicit private->group allow, another speaker u2 is blocked.
        acl_priv_allow = {
            **engine._empty_acl_state(),
            "allow": {("private", "u1", "group", "g2")},
        }
        ctx_u2 = _group_ctx(group_id="g2", user_id="u2")
        self.assertEqual(
            ("", "group_private_memory_actor_not_current_sender"),
            engine._search_visibility_reason(private_u1, ctx_u2, acl_priv_allow),
        )
        self.assertEqual(
            ("acl_allowed:private:u1->group:g2", ""),
            engine._search_visibility_reason(private_u1, ctx_u1, acl_priv_allow),
        )

        # 2. visibility='internal' is always blocked.
        internal_mem = _group_memory("mem-internal", visibility="internal")
        self.assertEqual(("", "internal"), engine._search_visibility_reason(internal_mem, ctx_u1, acl_empty))

        # 3. sensitivity=='restricted' and explicit metadata llm_sensitivity / sensitivity
        #    in {'private', 'restricted'} are blocked even when speaker is solo AND even with explicit ACL allow.
        acl_g1_g2_allow = {
            **engine._empty_acl_state(),
            "allow": {("group", "g1", "group", "g2")},
        }
        for mid, sens, meta in (
            ("sens-restricted", "restricted", {}),
            ("sens-meta-private", "internal", {"sensitivity": "private"}),
            ("sens-llm-private", "internal", {"llm_sensitivity": "private"}),
            ("sens-llm-restricted", "internal", {"llm_sensitivity": "restricted"}),
        ):
            rec = _group_memory(mid, sensitivity=sens, metadata=meta)
            self.assertEqual(
                ("", "cross_window_sensitive"),
                engine._search_visibility_reason(rec, ctx_u1, acl_empty),
            )
            self.assertEqual(
                ("", "cross_window_sensitive"),
                engine._search_visibility_reason(rec, ctx_u1, acl_g1_g2_allow),
            )
            slim = _slim_corpus_memory(rec)
            self.assertEqual(
                ("", "cross_window_sensitive"),
                engine._search_visibility_reason(slim, ctx_u1, acl_g1_g2_allow),
            )

        # 4. Other-speaker-only group memory (speaker not in actors) stays blocked without explicit allow.
        other_speaker_mem = _group_memory(
            "mem-other-speaker",
            subject=EntityRef(kind="user", id="u2"),
            object_ref=EntityRef(kind="group", id="g1"),
        )
        self.assertEqual(
            ("", "other_group_audience"),
            engine._search_visibility_reason(other_speaker_mem, ctx_u1, acl_empty),
        )

        # 5. strict_session_only blocks cross-group recall even for the same speaker.
        normal_mem = _group_memory("mem-normal-u1")
        ctx_strict = _group_ctx(group_id="g2", user_id="u1", strict_session_only=True)
        self.assertEqual(
            ("", "strict_session_mismatch"),
            engine._search_visibility_reason(normal_mem, ctx_strict, acl_g1_g2_allow),
        )

        # 6. Explicit ACL deny overrides same_person_other_group.
        acl_g1_g2_deny = {
            **engine._empty_acl_state(),
            "deny": {("group", "g1", "group", "g2")},
        }
        vis, blk = engine._search_visibility_reason(normal_mem, ctx_u1, acl_g1_g2_deny)
        self.assertEqual("", vis)
        self.assertTrue(blk.startswith("acl_denied:"))

        # 7. Disabled group topology blocks cross-group recall.
        acl_topo_off = {**engine._empty_acl_state(), "disabled_scopes": {"group"}}
        vis, blk = engine._search_visibility_reason(normal_mem, ctx_u1, acl_topo_off)
        self.assertEqual("", vis)
        self.assertTrue(blk.startswith("topology_disabled:"))

        # 8. Cross-bot, cross-persona, and cross-platform isolation remain intact.
        self.assertEqual(
            ("", "other_bot_owner"),
            engine._search_visibility_reason(
                normal_mem, _group_ctx(group_id="g2", user_id="u1", bot_id="other_bot"), acl_g1_g2_allow
            ),
        )
        self.assertEqual(
            ("", "persona_mismatch"),
            engine._search_visibility_reason(
                normal_mem, _group_ctx(group_id="g2", user_id="u1", persona_id="setsuna"), acl_g1_g2_allow
            ),
        )
        self.assertEqual(
            ("", "other_platform"),
            engine._search_visibility_reason(
                normal_mem, _group_ctx(group_id="g2", user_id="u1", platform="telegram"), acl_g1_g2_allow
            ),
        )

    async def test_acl_explain_and_visibility_engine_stay_100_percent_consistent(self) -> None:
        store = self.make_store()
        combos = list(
            itertools.product(
                (True, False),                 # speaker_participated
                (False, True),                 # sensitive
                ("whitelist", "blacklist"),    # owner_share
                ("whitelist", "blacklist"),    # reader_read
                ("", "allow", "deny"),         # explicit_rule
                (True, False),                 # enable_acl
                (True, False),                 # group_topo_on
            )
        )
        mismatches: list[str] = []
        for (
            participated,
            sensitive,
            o_share,
            r_read,
            rule_effect,
            enable_acl,
            topo_on,
        ) in combos:
            mem = _group_memory(
                "mem-parity",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u1") if participated else EntityRef(kind="user", id="u_other"),
                object_ref=EntityRef.bot_self("3884021973"),
                sensitivity="restricted" if sensitive else "internal",
                metadata={},
            )
            ctx = _group_ctx(group_id="g2", user_id="u1")
            policy = VisibilityPolicy(enable_acl_rules=enable_acl)
            engine = RetrievalEngine(store, policy, group_topology_enabled=topo_on)
            acl_state = (
                {
                    "allow": {("group", "g1", "group", "g2")} if (rule_effect == "allow" and topo_on) else set(),
                    "deny": {("group", "g1", "group", "g2")} if (rule_effect == "deny" and topo_on) else set(),
                    "policies": {
                        **({("group", "g1"): {"read_mode": o_share, "share_mode": o_share}} if topo_on else {}),
                        ("group", "g2"): {"read_mode": r_read, "share_mode": r_read},
                    },
                    "disabled_scopes": set() if topo_on else {"group"},
                }
                if enable_acl
                else engine._empty_acl_state()
            )
            vis_reason, blocked_reason = engine._search_visibility_reason(mem, ctx, acl_state)
            engine_allowed = bool(vis_reason and not blocked_reason)

            rules = (
                [
                    {
                        "id": "r-g1-g2",
                        "owner_scope": "group",
                        "owner_id": "g1",
                        "reader_scope": "group",
                        "reader_id": "g2",
                        "effect": rule_effect,
                        "enabled": True,
                    }
                ]
                if rule_effect
                else []
            )
            policies = [
                {"window_scope": "group", "window_id": "g1", "read_mode": o_share, "share_mode": o_share},
                {"window_scope": "group", "window_id": "g2", "read_mode": r_read, "share_mode": r_read},
            ]
            eval_ctx = build_evaluation_context(
                scope_control={"group_topology_enabled": topo_on},
                visibility={"enable_acl_rules": enable_acl},
                rules=rules,
                policies=policies,
            )
            verdict = evaluate_window_access(
                "group",
                "g1",
                "group",
                "g2",
                eval_ctx,
                speaker_id=ctx.user_id,
                actors=VisibilityPolicy.public_speakers(mem),
                sensitive=VisibilityPolicy.is_cross_window_sensitive(mem),
                bot_ids=("3884021973",),
                is_multi_speaker_summary=(mem.memory_type == "conversation_summary"),
            )
            if verdict.effective_allowed != engine_allowed:
                mismatches.append(
                    f"(part={participated}, sens={sensitive}, share={o_share}, read={r_read}, "
                    f"rule={rule_effect}, acl={enable_acl}, topo={topo_on}): "
                    f"engine={engine_allowed} ({vis_reason or blocked_reason}) vs "
                    f"explain={verdict.effective_allowed} ({verdict.reason_code})"
                )
        self.assertEqual([], mismatches, "Explain/enforce drift:\n" + "\n".join(mismatches[:10]))


class ContentDedupePerformanceAndCorrectnessTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _result(mem_id: str, content: str, score: float) -> SearchResult:
        return SearchResult(
            memory=MemoryRecord(id=mem_id, content=content),
            score=score,
            reason="same_group",
        )

    @staticmethod
    def _build_realistic_cjk_pool(size: int) -> list[SearchResult]:
        topics = (
            "肖邦夜曲练习", "冬日海边散步", "热美式不加糖", "老式黑胶唱片",
            "雨天图书馆自习", "吉他换弦调音", "京都枫叶摄影", "深夜拉面小馆",
            "手冲耶加雪菲", "胶片相机冲洗", "钢琴独奏排练", "山顶日出露营",
            "古典室内乐演出", "手作陶瓷茶杯", "书店偶遇绝版书", "地铁换乘路线",
            "周末美术馆特展", "老城巷口点心铺", "录音棚混音细节", "海风吹过灯塔",
            "旧城区复古电车", "冬至姜茶聚会", "湖畔木屋听雨",
        )
        places = (
            "第一排练室", "北门咖啡馆", "滨海步道", "中心音乐厅",
            "图书馆三楼", "河畔公园", "旧书市场", "天台花园",
            "西区琴行", "小巷居酒屋", "植物园温室", "车站广场",
            "南岸书屋", "山谷观景台", "海港码头", "城东画廊",
            "银杏大道", "音乐学院礼堂", "老钟楼广场",
        )
        actors = (
            "届不到", "小王", "林澈", "安宁", "千寻", "阿明", "苏叶", "陆远",
            "周屿", "白露", "沈夏", "江晚", "顾南", "许澄", "陈墨", "季风",
            "温宁",
        )
        actions = (
            "分享了新买的乐谱版本", "拍下了傍晚的金色云霞", "写完了半篇旅行随笔",
            "整理了秋季歌单顺序", "学会了新的和弦指法", "挑了一张二手爵士碟",
            "聊起小时候最爱的动画", "预约了周末双人观影", "调试好耳机解码设备",
            "带回一盒抹茶味点心", "记录了凌晨五点的早安",
        )
        items: list[SearchResult] = []
        for idx in range(size):
            t1 = topics[idx % len(topics)]
            t2 = topics[(idx * 7 + 3) % len(topics)]
            place = places[(idx * 5 + 1) % len(places)]
            actor = actors[(idx * 3 + 2) % len(actors)]
            action = actions[(idx * 11 + 4) % len(actions)]
            base = (
                f"2026-{(idx % 12) + 1:02d}-{(idx % 28) + 1:02d} 记录#{idx:04d}："
                f"{actor}在{place}{action}，顺便聊到{t1}与{t2}的独特体验（批次{idx * 17 + 9}）。"
            )
            items.append(
                SearchResult(
                    memory=MemoryRecord(id=f"cjk-{idx:04d}", content=base),
                    score=1.0 - (idx * 0.0005),
                    reason="same_group",
                )
            )
        # Inject exact whitespace-variant (head + tail) and near-duplicate (top-120 head) clusters.
        if size >= 100:
            items[10] = SearchResult(
                memory=MemoryRecord(
                    id="cjk-exact-dup-head",
                    content=items[2].memory.content.replace("顺便", " 顺便 "),
                ),
                score=items[2].score + 0.25,
                reason="same_group",
            )
            items[40] = SearchResult(
                memory=MemoryRecord(
                    id="cjk-near-dup-lower",
                    content=items[5].memory.content.rstrip("。") + "！",
                ),
                score=items[5].score - 0.1,
                reason="same_group",
            )
            items[95] = SearchResult(
                memory=MemoryRecord(
                    id="cjk-near-dup-higher",
                    content=items[12].memory.content[:-2] + "回忆。",
                ),
                score=items[12].score + 0.5,
                reason="same_group",
            )
            items[-1] = SearchResult(
                memory=MemoryRecord(
                    id="cjk-exact-dup-tail",
                    content=items[3].memory.content.replace("记录", " 记录 "),
                ),
                score=items[3].score - 0.2,
                reason="same_group",
            )
        return items

    def test_dedupe_correctness_preserves_r4_slot_order_and_bare_engine_compat(self) -> None:
        engine = RetrievalEngine.__new__(RetrievalEngine)
        ranked = [
            self._result("low-near", "我们一起在河边跑步顺便买热美式", 0.4),
            self._result("distinct", "她喜欢雨天窝在窗边听黑胶唱片", 0.9),
            self._result("high-near", "我们一起在河边跑步，顺便买热美式。", 0.85),
            self._result("exact-low", "她喜欢雨天窝在窗边听 黑胶唱片", 0.2),
            self._result("empty", "   ", 0.1),
        ]
        kept = engine._dedupe_by_content(ranked, 0.8)
        self.assertEqual(["high-near", "distinct", "empty"], [r.memory.id for r in kept])
        self.assertEqual(0.85, kept[0].score)
        self.assertEqual(0.9, kept[1].score)

        # Threshold 1.0 collapses only exact normalized matches.
        exact_only = engine._dedupe_by_content(ranked, 1.0)
        self.assertEqual(
            ["low-near", "distinct", "high-near", "empty"],
            [r.memory.id for r in exact_only],
        )

    def test_dedupe_1000_realistic_cjk_memories_under_50ms(self) -> None:
        engine = RetrievalEngine(None, VisibilityPolicy(), dedupe_content_ratio=0.85)
        pool_500 = self._build_realistic_cjk_pool(500)
        pool_1000 = self._build_realistic_cjk_pool(1000)

        # Warm up difflib import before timing.
        engine._dedupe_by_content(pool_500[:4], 0.85)

        # Use thread CPU time (immune to xdist/CI CPU preemption) plus a generous wall-clock guard.
        t0_cpu = time.thread_time()
        t0_wall = time.perf_counter()
        out_500 = engine._dedupe_by_content(pool_500, 0.85)
        ms_500 = (time.thread_time() - t0_cpu) * 1000.0
        wall_500 = (time.perf_counter() - t0_wall) * 1000.0

        t1_cpu = time.thread_time()
        t1_wall = time.perf_counter()
        out_1000 = engine._dedupe_by_content(pool_1000, 0.85)
        ms_1000 = (time.thread_time() - t1_cpu) * 1000.0
        wall_1000 = (time.perf_counter() - t1_wall) * 1000.0

        self.assertLess(ms_500, 50.0, f"500 CJK memories dedupe took {ms_500:.2f}ms CPU / {wall_500:.2f}ms wall")
        self.assertLess(ms_1000, 50.0, f"1000 CJK memories dedupe took {ms_1000:.2f}ms CPU / {wall_1000:.2f}ms wall")
        self.assertLess(wall_1000, 500.0, f"1000 CJK memories dedupe wall clock regressed: {wall_1000:.2f}ms")

        # Verify all 4 injected exact/near-duplicate pairs collapsed and winners kept original slots.
        self.assertEqual(496, len(out_500))
        self.assertEqual(996, len(out_1000))
        self.assertEqual("cjk-exact-dup-head", out_1000[2].memory.id)
        self.assertEqual("cjk-near-dup-higher", out_1000[11].memory.id)
        kept_ids = {r.memory.id for r in out_1000}
        self.assertNotIn("cjk-near-dup-lower", kept_ids)
        self.assertNotIn("cjk-exact-dup-tail", kept_ids)

    async def test_dedupe_async_offloads_off_event_loop_with_zero_slow_callback(self) -> None:
        engine = RetrievalEngine(None, VisibilityPolicy(), dedupe_content_ratio=0.85)
        pool = self._build_realistic_cjk_pool(800)

        loop_tid = threading.get_ident()
        barrier = OffLoopBarrier(expected=1, timeout=2.0)
        orig_dedupe = engine._dedupe_by_content

        def _wrapped_dedupe(ranked, ratio_threshold):
            barrier.arrive_and_wait()
            return orig_dedupe(ranked, ratio_threshold)

        with patch.object(engine, "_dedupe_by_content", side_effect=_wrapped_dedupe):
            async with EventLoopSlowCallbackProbe(threshold_ms=100.0, tick_interval=0.005) as probe:
                out, _ = await asyncio.gather(
                    engine._dedupe_by_content_async(pool, 0.85),
                    barrier.drive_from_loop(ticks_while_blocked=3),
                )

        barrier.assert_off_loop(loop_tid, "_dedupe_by_content_async")
        probe.assert_healthy("_dedupe_by_content_async")
        self.assertEqual(796, len(out))

        # Verify search_with_diagnostics invokes the async helper rather than blocking synchronously.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "dedupe_async.db")
            store.initialize()
            try:
                search_engine = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    dedupe_content_ratio=0.85,
                )
                ctx = _group_ctx(group_id="g1", user_id="u1", message_text="钢琴排练室")
                fake_ranked = self._build_realistic_cjk_pool(120)
                with (
                    patch.object(
                        search_engine,
                        "_rank_candidates",
                        return_value=(fake_ranked, []),
                    ),
                    patch.object(
                        search_engine,
                        "_dedupe_by_content_async",
                        wraps=search_engine._dedupe_by_content_async,
                    ) as async_spy,
                ):
                    async with EventLoopSlowCallbackProbe(threshold_ms=100.0, tick_interval=0.005) as search_probe:
                        selected, _blocked = await search_engine.search_with_diagnostics(
                            "钢琴排练室", ctx, top_k=6
                        )
                        await asyncio.sleep(0.015)
                async_spy.assert_awaited_once()
                search_probe.assert_healthy("search_with_diagnostics_dedupe")
                self.assertEqual(6, len(selected))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

"""Tests for T2-4A: zero-LLM position-independent multi-turn window association."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.multi_turn_window import (  # noqa: E402
    build_multi_turn_window,
    extract_recent_turns_from_context,
    lightweight_anchor_vector,
    score_candidates_across_turns,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine  # noqa: E402
from astrbot_plugin_memory_companion.core.store import MemoryStore  # noqa: E402
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy  # noqa: E402


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _make_memory(
    mem_id: str,
    content: str,
    *,
    scope: str = "group",
    group_id: str = "g-ramen",
    user_id: str = "u-1",
    user_name: str = "林夏",
    bot_id: str = "bot-1",
    tags: list[str] | None = None,
    visibility: str = "group_public",
) -> MemoryRecord:
    ts = _now_iso()
    session_id = (
        f"onebot:GroupMessage:{group_id}"
        if scope == "group"
        else f"onebot:FriendMessage:{user_id}"
    )
    return MemoryRecord(
        id=mem_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id=user_id, name=user_name),
        object=EntityRef(kind="group", id=group_id, name="夜宵群")
        if scope == "group"
        else EntityRef(kind="bot", id=bot_id, name="助手"),
        platform="onebot",
        scope=scope,
        visibility=visibility,
        lifecycle="stable_memory",
        session_id=session_id,
        group_id=group_id if scope == "group" else "",
        owner_bot_id=bot_id,
        content=content,
        tags=list(tags or []),
        importance=0.72,
        confidence=0.9,
        occurred_at=ts,
        created_at=ts,
        updated_at=ts,
    )


class MultiTurnWindowUnitTests(unittest.TestCase):
    def test_position_independent_max_gives_equal_activation_across_turn_offsets(self) -> None:
        ramen_mem = _make_memory(
            "m-ramen",
            "上周大家去城东那家豚骨拉面馆吃宵夜，叉烧和溏心蛋口碑最好。",
            tags=["拉面", "夜宵"],
        )
        distractor = _make_memory(
            "m-other",
            "周三一起整理了服务器监控告警规则和数据库备份计划。",
            tags=["运维", "数据库"],
        )

        # Same topic placed at offset 0 (current), offset 2, and offset 4 inside 5-turn window.
        plan_current = build_multi_turn_window("上次那家拉面超好吃", [])
        plan_offset2 = build_multi_turn_window(
            "哈哈",
            ["上次那家拉面超好吃", "确实香"],
        )
        plan_offset4 = build_multi_turn_window(
            "哈哈",
            ["上次那家拉面超好吃", "确实香", "笑死", "我也想去"],
        )

        s0 = score_candidates_across_turns(plan_current, [ramen_mem, distractor])
        s2 = score_candidates_across_turns(plan_offset2, [ramen_mem, distractor])
        s4 = score_candidates_across_turns(plan_offset4, [ramen_mem, distractor])

        self.assertIn("m-ramen", s0)
        self.assertIn("m-ramen", s2)
        self.assertIn("m-ramen", s4)
        self.assertNotIn("m-other", s4)
        # Position-independent MAX guarantees identical association score regardless of offset!
        self.assertAlmostEqual(s0["m-ramen"].score, s2["m-ramen"].score, places=5)
        self.assertAlmostEqual(s0["m-ramen"].score, s4["m-ramen"].score, places=5)
        self.assertGreaterEqual(s4["m-ramen"].best_turn_index, 3)

    def test_pure_noise_turns_produce_zero_false_activations(self) -> None:
        corpus = [
            _make_memory("m-1", "周末计划去杭州西湖骑行并喝龙井茶。", tags=["西湖", "骑行"]),
            _make_memory("m-2", "买了新款机械键盘红轴，打字声音很轻。", tags=["键盘"]),
            _make_memory("m-3", "家里的橘猫最喜欢晒太阳和追激光笔。", tags=["橘猫"]),
        ]
        plan = build_multi_turn_window("哈哈", ["嗯嗯", "哈哈哈", "草", "笑死"])
        hits = score_candidates_across_turns(plan, corpus)
        self.assertEqual({}, hits)
        self.assertEqual((), lightweight_anchor_vector("哈哈哈"))

    def test_extract_recent_turns_from_context_skips_system_and_deduplicates_current(self) -> None:
        req_contexts = [
            {"role": "system", "content": "系统设定"},
            {"role": "user", "content": "上次那家拉面还开着吗"},
            {"role": "assistant", "content": "听说搬到地铁口旁边了"},
            {"role": "user", "content": "那下班顺路去看看"},
            {"role": "user", "content": "哈哈"},
        ]
        turns = extract_recent_turns_from_context(
            req_contexts=req_contexts,
            current_query="哈哈",
            max_turns=5,
        )
        self.assertEqual(
            ["上次那家拉面还开着吗", "听说搬到地铁口旁边了", "那下班顺路去看看"],
            turns,
        )
        # Immediately preceding turn (t-1) MUST land at turn.index == 1 (never dropped!)
        plan = build_multi_turn_window("哈哈", turns, max_turns=5)
        self.assertEqual("那下班顺路去看看", plan.turns[1].text)
        self.assertEqual(1, plan.turns[1].index)

    def test_config_view_alias_and_default_enabled(self) -> None:
        self.assertTrue(ConfigView({}).bool("retrieval.multi_turn_window_enabled", True))
        cfg_alias = ConfigView({"retrieval_advanced": {"multi_turn_window_enabled": False}})
        self.assertFalse(cfg_alias.bool("retrieval.multi_turn_window_enabled", True))


class MultiTurnWindowRetrievalIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "mtw.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.policy = VisibilityPolicy(
            allow_self_timeline_everywhere=True,
            allow_group_public_in_private=False,
            hide_pending_review=True,
            include_raw_events=False,
            enable_acl_rules=True,
        )
        self.ctx = SessionContext(
            session_id="onebot:GroupMessage:g-ramen",
            scope="group",
            platform="onebot",
            user_id="u-1",
            user_name="林夏",
            group_id="g-ramen",
            bot_id="bot-1",
            message_text="哈哈",
        )

    async def test_noisy_latest_turn_wakes_3_turns_ago_topic_with_zero_llm_and_respects_acl(
        self,
    ) -> None:
        await self.store.insert_memory(
            _make_memory(
                "m-ramen-grp",
                "大家上次聚餐去了城东那家豚骨拉面，加了双倍叉烧和木耳。",
                tags=["拉面", "聚餐"],
            )
        )
        # Private memory in another scope MUST NEVER leak even if it matches earlier turn!
        await self.store.insert_memory(
            _make_memory(
                "m-ramen-secret-priv",
                "私下偷偷收藏了城东那家豚骨拉面的隐藏菜单密码。",
                scope="private",
                group_id="",
                user_id="u-other",
                user_name="密友",
                visibility="private_pair",
                tags=["拉面", "秘密"],
            )
        )

        # Counting stub to assert ZERO LLM/embedding calls are triggered
        call_counter = {"llm_or_embed_calls": 0}

        class _ZeroCallProvider:
            async def get_embedding(self, *_args, **_kwargs):
                call_counter["llm_or_embed_calls"] += 1
                raise AssertionError("multi-turn window must not make extra provider calls")

        recent = [
            "上次那家拉面超好吃",
            "确实汤头浓郁",
            "笑死我也馋了",
            "哈哈",
        ]

        # Disabled: single noisy turn "哈哈" fails to recall the ramen memory
        engine_off = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=False,
            embedding_provider=_ZeroCallProvider(),
            multi_turn_window_enabled=False,
        )
        res_off = await engine_off.search("哈哈", self.ctx, top_k=5, recent_turns=recent)
        self.assertEqual([], [item.memory.id for item in res_off])

        # Enabled: zero LLM calls, wakes up m-ramen-grp cleanly, and blocks private memory!
        engine_on = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=False,
            embedding_provider=_ZeroCallProvider(),
            multi_turn_window_enabled=True,
        )
        res_on = await engine_on.search("哈哈", self.ctx, top_k=5, recent_turns=recent)
        ids_on = [item.memory.id for item in res_on]
        self.assertIn("m-ramen-grp", ids_on)
        self.assertNotIn("m-ramen-secret-priv", ids_on)
        self.assertEqual(0, call_counter["llm_or_embed_calls"])
        mtw_info = engine_on.last_path_info.get("multi_turn_window")
        self.assertIsInstance(mtw_info, dict)
        self.assertTrue(mtw_info["enabled"])
        self.assertTrue(mtw_info["zero_llm_calls"])
        self.assertGreaterEqual(mtw_info["promoted_count"], 1)

    async def test_noisy_group_chat_simulation_recall_uplift_at_least_35_percent(self) -> None:
        """Simulate 20 noisy multi-turn group dialogues where target topic was 3 turns ago."""
        scenarios = [
            ("m-01", "城东那家豚骨拉面店晚上十点才收摊，叉烧很嫩。", ["拉面"], "上次那家拉面还开着吗"),
            ("m-02", "周六计划去莫干山徒步露营，要提前带防风外套。", ["莫干山", "露营"], "说起来莫干山露营装备准备了吗"),
            ("m-03", "新买的手冲壶配埃塞俄比亚耶加雪菲花香很明显。", ["耶加雪菲", "手冲"], "昨天冲的耶加雪菲味道绝了"),
            ("m-04", "周末羽毛球双打约在体育馆三号场地，记得带护腕。", ["羽毛球"], "下周羽毛球双打还去三号场地吗"),
            ("m-05", "家里那只三花猫学会了自己开推拉门偷吃冻干。", ["三花猫", "冻干"], "我家三花猫刚才又偷吃冻干了"),
            ("m-06", "京都岚山小火车最好提前两周在官网抢靠窗座位。", ["岚山小火车"], "之前攻略说岚山小火车要抢靠窗"),
            ("m-07", "改装键盘换了静音月白轴之后深夜写代码完全不吵。", ["月白轴", "键盘"], "换完月白轴打字手感真舒服"),
            ("m-08", "老城区巷子里的桂花米酒汤圆冬天吃最暖胃。", ["桂花米酒", "汤圆"], "突然想喝巷子口那碗桂花米酒"),
            ("m-09", "下个月电影节展映黑泽明修复版七武士，准备抢票。", ["黑泽明", "七武士"], "听说电影节要放修复版七武士"),
            ("m-10", "学吉他练大横按手指起茧之后换弦顺手多了。", ["吉他", "大横按"], "吉他大横按练了一周终于不哑音了"),
            ("m-11", "阳台新种的迷迭香和薄荷最近爆盆，可以拿来烤羊排。", ["迷迭香", "薄荷"], "阳台那盆迷迭香长得太旺了"),
            ("m-12", "上次团建玩密室逃脱被机械机关吓得全员尖叫。", ["密室逃脱"], "还记得上次密室逃脱那个机关吗"),
            ("m-13", "新入手的胶片相机配柯达金卷拍夕阳色调特别复古。", ["胶片相机", "柯达"], "柯达胶片相机洗出来的夕阳好好看"),
            ("m-14", "公司楼下新开的贝果面包店抹茶奶酪口味下午就卖光。", ["贝果", "抹茶"], "楼下贝果店的抹茶奶酪又售罄了"),
            ("m-15", "寒假打算去哈尔滨看冰雪大世界并挑战零下二十度。", ["哈尔滨", "冰雪大世界"], "今年冬天去哈尔滨冰雪大世界吧"),
            ("m-16", "深夜联机打怪猎冰原讨伐煌黑龙翻车了五次才过。", ["怪猎", "煌黑龙"], "怪猎冰原打煌黑龙真是血压拉满"),
            ("m-17", "手工陶艺课拉坯做了一只歪脖子马克杯，烧出来意外可爱。", ["陶艺", "马克杯"], "上次陶艺课烧的马克杯终于寄到了"),
            ("m-18", "入秋之后买了一台便携投影仪在卧室白墙追番。", ["投影仪", "追番"], "卧室用投影仪看动画氛围感拉满"),
            ("m-19", "书架最上层收藏了全套阿加莎克里斯蒂侦探小说精装版。", ["阿加莎", "侦探小说"], "阿加莎那几本侦探小说我都翻烂了"),
            ("m-20", "海边日出骑行沿着环岛路吹风一共骑了四十公里。", ["环岛路", "骑行"], "环岛路看日出骑行真的治愈"),
        ]
        for mid, content, tags, _prompt in scenarios:
            await self.store.insert_memory(_make_memory(mid, content, tags=tags))

        noise_sequences = [
            ["确实", "笑死", "哈哈"],
            ["+1", "草", "嗯嗯"],
            ["真的吗", "哈哈哈", "懂了"],
            ["可以啊", "哈哈哈", "我也觉得"],
        ]

        engine_baseline = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=False,
            multi_turn_window_enabled=False,
        )
        engine_mtw = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=False,
            multi_turn_window_enabled=True,
        )

        baseline_hits = 0
        mtw_hits = 0
        for idx, (target_id, _content, _tags, old_topic_turn) in enumerate(scenarios):
            noise = noise_sequences[idx % len(noise_sequences)]
            latest_turn = noise[-1]
            window = [old_topic_turn, *noise]

            res_base = await engine_baseline.search(latest_turn, self.ctx, top_k=5, recent_turns=window)
            if target_id in {r.memory.id for r in res_base}:
                baseline_hits += 1

            res_mtw = await engine_mtw.search(latest_turn, self.ctx, top_k=5, recent_turns=window)
            if target_id in {r.memory.id for r in res_mtw}:
                mtw_hits += 1

        baseline_rate = baseline_hits / len(scenarios)
        mtw_rate = mtw_hits / len(scenarios)
        uplift = mtw_rate - baseline_rate
        # Hard acceptance bar: recall uplift >= 35% (and zero extra LLM calls)
        self.assertGreaterEqual(
            uplift,
            0.35,
            f"Expected >=35% recall uplift, got baseline={baseline_rate:.2%}, mtw={mtw_rate:.2%}",
        )
        self.assertGreaterEqual(mtw_rate, 0.85)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

if "quart" not in sys.modules:
    quart_stub = types.ModuleType("quart")
    quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    quart_stub.request = SimpleNamespace(args={}, method="GET")
    quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = quart_stub

from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.core.group_capture_window import (  # noqa: E402
    GROUP_CAPTURE_MODE_ALL_ACTIVE,
    GROUP_CAPTURE_MODE_DIRECTED_ONLY,
    GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
    GroupCaptureWindow,
    normalize_group_capture_mode,
    resolve_group_capture_mode,
)
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext  # noqa: E402
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService  # noqa: E402

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class At:
    def __init__(self, qq: str) -> None:
        self.qq = qq


class Reply:
    def __init__(self, sender_id: str) -> None:
        self.sender_id = sender_id


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class GroupCaptureModeConfigTests(unittest.TestCase):
    """配置默认值对齐与旧布尔 group_capture_engagement_only 向下兼容矩阵。"""

    def test_resolution_compatibility_matrix(self) -> None:
        # 1. 新装 / 未配置任何群采集模式字段 -> 默认 engaged_window
        self.assertEqual(GROUP_CAPTURE_MODE_ENGAGED_WINDOW, resolve_group_capture_mode(None))
        self.assertEqual(GROUP_CAPTURE_MODE_ENGAGED_WINDOW, resolve_group_capture_mode(ConfigView({})))
        self.assertEqual(
            GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
            resolve_group_capture_mode(ConfigView({"conversation_memory": {"capture_group_messages": True}})),
        )

        # 2. 旧配置显式设置了 group_capture_engagement_only 且未设置 group_capture_mode -> 平滑映射
        self.assertEqual(
            GROUP_CAPTURE_MODE_DIRECTED_ONLY,
            resolve_group_capture_mode(
                ConfigView({"conversation_memory": {"group_capture_engagement_only": True}})
            ),
        )
        self.assertEqual(
            GROUP_CAPTURE_MODE_ALL_ACTIVE,
            resolve_group_capture_mode(
                ConfigView({"conversation_memory": {"group_capture_engagement_only": False}})
            ),
        )
        self.assertEqual(
            GROUP_CAPTURE_MODE_DIRECTED_ONLY,
            resolve_group_capture_mode({"conversation_memory": {"group_capture_engagement_only": "true"}}),
        )
        self.assertEqual(
            GROUP_CAPTURE_MODE_ALL_ACTIVE,
            resolve_group_capture_mode({"conversation_memory": {"group_capture_engagement_only": "false"}}),
        )

        # 3. 显式设置新模式 group_capture_mode 时，始终优先于旧布尔开关
        for mode in (
            GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
            GROUP_CAPTURE_MODE_ALL_ACTIVE,
            GROUP_CAPTURE_MODE_DIRECTED_ONLY,
        ):
            for legacy_val in (True, False):
                cfg = ConfigView(
                    {
                        "conversation_memory": {
                            "group_capture_mode": mode,
                            "group_capture_engagement_only": legacy_val,
                        }
                    }
                )
                self.assertEqual(mode, resolve_group_capture_mode(cfg))

        # 4. 非法模式字符串回退：有旧布尔按旧布尔，否则回退 engaged_window
        self.assertEqual(
            GROUP_CAPTURE_MODE_ALL_ACTIVE,
            resolve_group_capture_mode(
                ConfigView(
                    {
                        "conversation_memory": {
                            "group_capture_mode": "invalid_mode",
                            "group_capture_engagement_only": False,
                        }
                    }
                )
            ),
        )
        self.assertEqual(
            GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
            resolve_group_capture_mode(
                ConfigView({"conversation_memory": {"group_capture_mode": "invalid_mode"}})
            ),
        )
        self.assertEqual(
            GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
            normalize_group_capture_mode("  ENGAGED_WINDOW "),
        )

    def test_schema_defines_chinese_labels_and_aligned_defaults(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        items = schema["conversation_memory"]["items"]
        self.assertTrue(items["capture_group_messages"]["default"])
        mode_field = items["group_capture_mode"]
        self.assertEqual("auto", mode_field["default"])
        self.assertEqual(["auto", "engaged_window", "all_active", "directed_only"], mode_field["options"])
        self.assertEqual(len(mode_field["options"]), len(mode_field["labels"]))
        self.assertTrue(all(any("\u4e00" <= ch <= "\u9fff" for ch in lbl) for lbl in mode_field["labels"]))
        self.assertIn("互动前后滑窗", mode_field["hint"])
        self.assertIn("全群旁听模式", mode_field["hint"])
        self.assertIn("仅直呼模式", mode_field["hint"])


class GroupCaptureWindowUnitTests(unittest.TestCase):
    """内存有界环形缓冲、LRU 会话上限与 TTL 淘汰单元校验。"""

    def test_same_group_keeps_bot_windows_isolated(self) -> None:
        window = GroupCaptureWindow()
        session = "qq:GroupMessage:g1"
        for bot in ("b1", "b2"):
            window.record_silent_message(
                session_id=session,
                platform="qq",
                bot_id=bot,
                group_id="g1",
                group_name="测试群",
                user_id="u1",
                user_name="甲",
                message_id="shared-message-id",
                message_text=f"发给 {bot} 的话",
                observed_at="2026-12-09T10:00:00+00:00",
            )
        self.assertEqual(["b1"], [entry.bot_id for entry in window.engage(session, bot_id="b1")])
        self.assertTrue(window.is_tail_active(session, bot_id="b1"))
        self.assertFalse(window.is_tail_active(session, bot_id="b2"))
        self.assertEqual(["b2"], [entry.bot_id for entry in window.engage(session, bot_id="b2")])

    def test_bounded_ring_buffer_and_lru_session_eviction(self) -> None:
        clock = _FakeClock(100.0)
        window = GroupCaptureWindow(
            pre_max_messages=8,
            pre_ttl_seconds=300.0,
            tail_ttl_seconds=180.0,
            tail_max_messages=6,
            max_sessions=3,
            clock=clock,
        )

        # 单群写入 12 条，仅保留最新 8 条
        for idx in range(12):
            clock.advance(1.0)
            window.record_silent_message(
                session_id="qq:GroupMessage:g1",
                platform="qq",
                bot_id="b1",
                group_id="g1",
                group_name="测试群",
                user_id=f"u{idx % 3}",
                user_name=f"群友{idx % 3}",
                message_id=f"m{idx}",
                message_text=f"第 {idx} 句闲聊",
                observed_at=f"2026-12-09T10:00:{idx:02d}+00:00",
            )
        self.assertEqual({"buffered_sessions": 1, "buffered_messages": 8, "active_tail_sessions": 0}, window.stats())

        # 再加入 3 个静默群触发 LRU（max_sessions=3），最久未活跃的 g1 应被淘汰
        for g in ("g2", "g3", "g4"):
            clock.advance(1.0)
            window.record_silent_message(
                session_id=f"qq:GroupMessage:{g}",
                platform="qq",
                bot_id="b1",
                group_id=g,
                group_name=g,
                user_id="u1",
                user_name="甲",
                message_id=f"{g}-m1",
                message_text="路过一句",
                observed_at="2026-12-09T10:01:00+00:00",
            )
        stats = window.stats()
        self.assertEqual(3, stats["buffered_sessions"])
        self.assertEqual([], window.engage("qq:GroupMessage:g1", bot_id="b1"))

        # 5 分钟 TTL 过期后自动清空
        clock.advance(301.0)
        self.assertEqual({"buffered_sessions": 0, "buffered_messages": 0, "active_tail_sessions": 0}, window.stats())


class EngagedWindowServiceTests(unittest.IsolatedAsyncioTestCase):
    """端到端服务层回归：静默群 0 落库、on_llm_request 主动插话前后滑窗、过期与截断、兼容模式。"""

    def make_service(self, config: dict | None = None, *, clock: _FakeClock | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg = {
            "memory_summary": {"enabled": False},
            "source_semantic": {"enabled": False},
            "retrieval": {"embedding_enabled": False},
        }
        if config:
            for k, v in config.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        service._background_grace_seconds = 0
        if clock is not None:
            service._group_capture_window = GroupCaptureWindow(clock=clock)
        self.addCleanup(service.close)
        return service

    @staticmethod
    def group_ctx(
        *,
        session_id: str = "qq:GroupMessage:g1",
        group_id: str = "g1",
        user_id: str = "u1",
        user_name: str = "小王",
        message_id: str = "m1",
        message_text: str = "今天吃什么",
    ) -> SessionContext:
        return SessionContext(
            session_id=session_id,
            scope="group",
            platform="qq",
            user_id=user_id,
            user_name=user_name,
            group_id=group_id,
            group_name="测试群",
            bot_id="b1",
            message_id=message_id,
            message_text=message_text,
        )

    @staticmethod
    def fake_event(
        components: list[object],
        *,
        self_id: str = "b1",
        message_str: str = "",
        timestamp: float | None = None,
    ) -> SimpleNamespace:
        msg_obj = SimpleNamespace(timestamp=timestamp) if timestamp is not None else None
        return SimpleNamespace(
            get_self_id=lambda: self_id,
            get_messages=lambda: list(components),
            message_str=message_str,
            message_obj=msg_obj,
            private_companion_proactive_framework=False,
        )

    async def observe(
        self,
        service: MemoryCompanionService,
        ctx: SessionContext,
        event: object,
    ) -> None:
        service.identity.resolve_event_context = AsyncMock(return_value=ctx)
        service.reply_chain.resolve = AsyncMock(return_value=[])
        service.portraits.capture_user_message = AsyncMock(
            return_value={"ok": False, "code": "test_stub", "facts": 0}
        )
        await service.handle_group_message(event)
        await service.flush_observation_queues()

    @staticmethod
    def timeline_rows(service: MemoryCompanionService, session_id: str) -> list[dict]:
        rows = service.store._conn.execute(
            "SELECT id, event_type, subject_id, content, occurred_at, metadata "
            "FROM timeline WHERE session_id = ? "
            "ORDER BY occurred_at ASC, created_at ASC, id ASC",
            (session_id,),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["metadata"] = json.loads(item["metadata"] or "{}")
            out.append(item)
        return out

    async def test_silent_group_writes_zero_rows_and_stays_bounded(self) -> None:
        clock = _FakeClock(1000.0)
        service = self.make_service(clock=clock)
        service._group_capture_window = GroupCaptureWindow(max_sessions=4, clock=clock)

        for idx in range(15):
            clock.advance(5.0)
            ctx = self.group_ctx(
                session_id=f"qq:GroupMessage:silent-{idx % 6}",
                group_id=f"silent-{idx % 6}",
                user_id=f"u{idx % 3}",
                message_id=f"s-{idx}",
                message_text=f"静默群闲聊消息 {idx}",
            )
            await self.observe(service, ctx, self.fake_event([Plain(ctx.message_text)]))

        total_rows = service.store._conn.execute("SELECT COUNT(*) AS c FROM timeline").fetchone()["c"]
        self.assertEqual(0, total_rows)
        stats = service._group_capture_window.stats()
        self.assertLessEqual(stats["buffered_sessions"], 4)

        service.close()
        self.assertEqual(0, service._group_capture_window.stats()["buffered_messages"])

    async def test_four_pre_messages_then_proactive_llm_request_and_three_tail_messages(self) -> None:
        """核心场景：群友先聊 4 句 -> Bot 经 on_llm_request 主动插话 -> 后接 3 句，全量顺序去重落库。"""
        clock = _FakeClock(2000.0)
        service = self.make_service(clock=clock)

        pre_specs = [
            ("u1", "阿明", "m1", "刚买的新手柄到了", 1765274400.0),
            ("u2", "小鹿", "m2", "手感怎么样啊", 1765274420.0),
            ("u3", "老周", "m3", "我也在纠结要不要换", 1765274440.0),
            ("u1", "阿明", "m4", "今晚打算通宵打boss", 1765274460.0),
        ]
        m4_ctx = None
        m4_ev = None
        for uid, uname, mid, text, ts in pre_specs:
            clock.advance(20.0)
            ctx = self.group_ctx(user_id=uid, user_name=uname, message_id=mid, message_text=text)
            ev = self.fake_event([Plain(text)], message_str=text, timestamp=ts)
            await self.observe(service, ctx, ev)
            m4_ctx, m4_ev = ctx, ev

        # 触发互动前：0 条落库！
        self.assertEqual([], self.timeline_rows(service, "qq:GroupMessage:g1"))
        self.assertEqual(4, service._group_capture_window.stats()["buffered_messages"])

        # 模拟 private_companion 主动插话触发 on_llm_request（零跨插件耦合）
        clock.advance(2.0)
        assert m4_ctx is not None and m4_ev is not None
        service.identity.resolve_event_context = AsyncMock(return_value=m4_ctx)
        service.reply_chain.resolve = AsyncMock(return_value=[])
        service.inject_memories = AsyncMock(return_value=None)
        req = SimpleNamespace(system_prompt="", prompt=m4_ctx.message_text, contexts=[])

        await service.handle_llm_request(m4_ev, req)
        capture_tasks = [
            t for t in list(service._background_tasks)
            if t.get_name() == "memory_companion:capture-async"
        ]
        if capture_tasks:
            await asyncio.wait_for(asyncio.gather(*capture_tasks), timeout=5.0)

        rows_after_engage = self.timeline_rows(service, "qq:GroupMessage:g1")
        self.assertEqual(
            ["m1", "m2", "m3", "m4"],
            [r["metadata"].get("message_id") for r in rows_after_engage],
        )
        self.assertEqual(
            ["刚买的新手柄到了", "手感怎么样啊", "我也在纠结要不要换", "今晚打算通宵打boss"],
            [r["content"] for r in rows_after_engage],
        )
        self.assertEqual(["pre", "pre", "pre"], [r["metadata"].get("group_capture_window") for r in rows_after_engage[:3]])

        # 紧接着 3 分钟内群友接话 3 句（未 @Bot），全部经尾窗顺畅捕获
        tail_specs = [
            ("u2", "小鹿", "m5", "你也别熬太晚啦", 1765274500.0),
            ("u3", "老周", "m6", "顺便帮我测下摇杆漂移", 1765274520.0),
            ("u1", "阿明", "m7", "好嘞明早发群里报告", 1765274540.0),
        ]
        for uid, uname, mid, text, ts in tail_specs:
            clock.advance(20.0)
            ctx = self.group_ctx(user_id=uid, user_name=uname, message_id=mid, message_text=text)
            ev = self.fake_event([Plain(text)], message_str=text, timestamp=ts)
            await self.observe(service, ctx, ev)

        all_rows = self.timeline_rows(service, "qq:GroupMessage:g1")
        self.assertEqual(
            ["m1", "m2", "m3", "m4", "m5", "m6", "m7"],
            [r["metadata"].get("message_id") for r in all_rows],
        )
        self.assertEqual(
            ["tail", "tail", "tail"],
            [r["metadata"].get("group_capture_window") for r in all_rows[4:]],
        )

    async def test_pre_window_five_minute_expiry_and_dedup(self) -> None:
        clock = _FakeClock(5000.0)
        service = self.make_service(clock=clock)

        # t=5000s 两条旧消息
        for mid, text, ts in (("old-1", "五分钟前的第一句", 1765270000.0), ("old-2", "五分钟前的第二句", 1765270010.0)):
            ctx = self.group_ctx(message_id=mid, message_text=text)
            await self.observe(service, ctx, self.fake_event([Plain(text)], timestamp=ts))

        # 推进 250 秒后发两条新消息（含一条重复 message_id）
        clock.advance(250.0)
        for mid, text, ts in (
            ("fresh-1", "最近刚聊的第一句", 1765270250.0),
            ("fresh-1", "最近刚聊的第一句", 1765270250.0),
            ("fresh-2", "最近刚聊的第二句", 1765270260.0),
        ):
            ctx = self.group_ctx(message_id=mid, message_text=text)
            await self.observe(service, ctx, self.fake_event([Plain(text)], timestamp=ts))

        # 再推进 60 秒（old-* 已过去 310s > 300s；fresh-* 仅 60s <= 300s），@Bot 触发冲刷
        clock.advance(60.0)
        at_ctx = self.group_ctx(message_id="trigger-1", message_text="你觉得呢")
        await self.observe(
            service,
            at_ctx,
            self.fake_event([At("b1"), Plain(" 你觉得呢")], timestamp=1765270320.0),
        )

        rows = self.timeline_rows(service, "qq:GroupMessage:g1")
        self.assertEqual(
            ["fresh-1", "fresh-2", "trigger-1"],
            [r["metadata"].get("message_id") for r in rows],
        )

    async def test_tail_window_six_message_cap_and_three_minute_timeout(self) -> None:
        clock = _FakeClock(8000.0)
        service = self.make_service(clock=clock)

        # 群 1：验证尾窗最多捕获 6 条，第 7 条回到内存缓冲不落库
        await self.observe(
            service,
            self.group_ctx(session_id="qq:GroupMessage:g1", group_id="g1", message_id="g1-at", message_text="来聊聊"),
            self.fake_event([At("b1"), Plain(" 来聊聊")], timestamp=1765275000.0),
        )
        for i in range(1, 8):
            clock.advance(5.0)
            ctx = self.group_ctx(
                session_id="qq:GroupMessage:g1",
                group_id="g1",
                message_id=f"g1-t{i}",
                message_text=f"接话第 {i} 句",
            )
            await self.observe(service, ctx, self.fake_event([Plain(ctx.message_text)], timestamp=1765275000.0 + i * 5))

        g1_rows = self.timeline_rows(service, "qq:GroupMessage:g1")
        self.assertEqual(
            ["g1-at", "g1-t1", "g1-t2", "g1-t3", "g1-t4", "g1-t5", "g1-t6"],
            [r["metadata"].get("message_id") for r in g1_rows],
        )
        self.assertEqual(1, service._group_capture_window.stats()["buffered_messages"])

        # 群 2：验证 3 分钟（180s）尾窗到期后自动截断
        await self.observe(
            service,
            self.group_ctx(session_id="qq:GroupMessage:g2", group_id="g2", message_id="g2-at", message_text="在吗"),
            self.fake_event([At("b1"), Plain(" 在吗")], timestamp=1765276000.0),
        )
        clock.advance(170.0)
        await self.observe(
            service,
            self.group_ctx(session_id="qq:GroupMessage:g2", group_id="g2", message_id="g2-in", message_text="还在三分钟内"),
            self.fake_event([Plain("还在三分钟内")], timestamp=1765276170.0),
        )
        clock.advance(15.0)  # 累计 185s > 180s
        await self.observe(
            service,
            self.group_ctx(session_id="qq:GroupMessage:g2", group_id="g2", message_id="g2-out", message_text="超时后的普通闲聊"),
            self.fake_event([Plain("超时后的普通闲聊")], timestamp=1765276185.0),
        )

        g2_rows = self.timeline_rows(service, "qq:GroupMessage:g2")
        self.assertEqual(["g2-at", "g2-in"], [r["metadata"].get("message_id") for r in g2_rows])

    async def test_withdrawn_and_reset_messages_never_flush_and_scope_isolated(self) -> None:
        clock = _FakeClock(9000.0)
        service = self.make_service(clock=clock)

        # 撤回在缓冲中的消息不应在后续互动时落库
        await self.observe(
            service,
            self.group_ctx(message_id="w1", message_text="马上要撤回的话"),
            self.fake_event([Plain("马上要撤回的话")], timestamp=1765277000.0),
        )
        await self.observe(
            service,
            self.group_ctx(message_id="k1", message_text="正常保留的话"),
            self.fake_event([Plain("正常保留的话")], timestamp=1765277010.0),
        )
        await service.withdraw_message("qq:GroupMessage:g1", "w1")
        await self.observe(
            service,
            self.group_ctx(message_id="at1", message_text="看看刚才"),
            self.fake_event([At("b1"), Plain(" 看看刚才")], timestamp=1765277020.0),
        )
        rows = self.timeline_rows(service, "qq:GroupMessage:g1")
        self.assertEqual(["k1", "at1"], [r["metadata"].get("message_id") for r in rows])

        # /reset 清空当前会话尾窗与缓冲
        service.mark_window_reset("qq:GroupMessage:g1")
        self.assertFalse(service._group_capture_window.is_tail_active("qq:GroupMessage:g1", bot_id="b1"))

        # 关闭 scope_control.group_capture_enabled 后不缓冲不入库
        blocked_svc = self.make_service({"scope_control": {"group_capture_enabled": False}}, clock=clock)
        await self.observe(
            blocked_svc,
            self.group_ctx(message_id="blk-1", message_text="禁止群采集"),
            self.fake_event([Plain("禁止群采集")]),
        )
        self.assertEqual(0, blocked_svc._group_capture_window.stats()["buffered_messages"])

    async def test_all_active_and_directed_only_modes(self) -> None:
        # all_active：普通群聊发言直接入库
        all_svc = self.make_service({"conversation_memory": {"group_capture_mode": "all_active"}})
        await self.observe(
            all_svc,
            self.group_ctx(message_id="a1", message_text="全群旁听第一句"),
            self.fake_event([Plain("全群旁听第一句")]),
        )
        self.assertEqual(["a1"], [r["metadata"].get("message_id") for r in self.timeline_rows(all_svc, "qq:GroupMessage:g1")])

        # directed_only（以及旧布尔 True）：既不落库也不缓存前置闲聊，@Bot 时仅录直呼句本身
        dir_svc = self.make_service({"conversation_memory": {"group_capture_mode": "directed_only"}})
        await self.observe(
            dir_svc,
            self.group_ctx(message_id="d1", message_text="普通闲聊不缓冲"),
            self.fake_event([Plain("普通闲聊不缓冲")]),
        )
        self.assertEqual(0, dir_svc._group_capture_window.stats()["buffered_messages"])
        await self.observe(
            dir_svc,
            self.group_ctx(message_id="d2", message_text="叫你呢"),
            self.fake_event([At("b1"), Plain(" 叫你呢")]),
        )
        await self.observe(
            dir_svc,
            self.group_ctx(message_id="d3", message_text="不开启尾窗"),
            self.fake_event([Plain("不开启尾窗")]),
        )
        self.assertEqual(["d2"], [r["metadata"].get("message_id") for r in self.timeline_rows(dir_svc, "qq:GroupMessage:g1")])


class PeopleCaptureStatusApiAndQueryPlanTests(unittest.IsolatedAsyncioTestCase):
    """验证 /people、/context/config、/config/schema、/config/module/update 与索引查询计划。"""

    def make_service(self, config: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config=config or {},
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_people_api_exposes_capture_mode_and_group_record_flag(self) -> None:
        service = self.make_service(
            {"conversation_memory": {"group_capture_engagement_only": True}}
        )
        api = PluginPageApi(SimpleNamespace(service=service))

        # 仅有私聊记忆时 has_group_records 为 False，不误报提示条
        await service.store.insert_memory(
            MemoryRecord(
                id="priv-1",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u1", name="小王"),
                object=EntityRef(kind="bot", id="b1"),
                platform="qq",
                scope="private",
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id="b1",
                content="私聊日常。",
            )
        )
        await service.store.person_weight(user_id="u1", platform="qq", bot_id="b1")

        with patch.object(page_api_module, "request", SimpleNamespace(args={"limit": "10"})), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            resp1 = await api.people()
            data1 = resp1.payload
            self.assertEqual("directed_only", data1["group_capture_mode"])
            self.assertFalse(data1["capture_status"]["has_group_records"])
            self.assertTrue(data1["capture_status"]["capture_group_messages"])

            # 写入一条群聊 timeline 后 has_group_records 立即变为 True
            await service.store.add_timeline_event(
                event_type="user_message",
                session_id="qq:GroupMessage:g1",
                scope="group",
                subject_id="u2",
                object_id="g1",
                content="群里打个招呼",
            )
            resp2 = await api.people()
            data2 = resp2.payload
            self.assertEqual("directed_only", data2["group_capture_mode"])
            self.assertTrue(data2["capture_status"]["has_group_records"])

            # /context/config 与 _schema_config_values 对齐
            ctx_resp = await api.context_config()
            cm = ctx_resp.payload["conversation_memory"]
            self.assertTrue(cm["capture_group_messages"])
            self.assertEqual("directed_only", cm["group_capture_mode"])
            self.assertTrue(cm["group_capture_engagement_only"])

        schema = api._load_config_schema()
        values = api._schema_config_values(schema)
        self.assertEqual("directed_only", values["conversation_memory"]["group_capture_mode"])

    async def test_config_module_update_normalizes_mode_syncs_legacy_and_clears_window(self) -> None:
        class _SaveableConfig(dict):
            def save_config(self) -> None:
                self.saved = True

        cfg_raw = _SaveableConfig(
            {
                "conversation_memory": {
                    "enabled": True,
                    "capture_group_messages": True,
                    "group_capture_engagement_only": False,
                }
            }
        )
        service = self.make_service(cfg_raw)
        service.config.raw = cfg_raw
        service._group_capture_window.record_silent_message(
            session_id="qq:GroupMessage:g1",
            platform="qq",
            bot_id="b1",
            group_id="g1",
            group_name="测试群",
            user_id="u1",
            user_name="甲",
            message_id="buf-1",
            message_text="缓冲中的闲聊",
            observed_at="2026-12-09T10:00:00+00:00",
        )
        self.assertEqual(1, service._group_capture_window.stats()["buffered_messages"])
        api = PluginPageApi(SimpleNamespace(service=service, config=service.config.raw))

        req = SimpleNamespace(
            args={},
            method="POST",
            get_json=AsyncMock(
                return_value={
                    "module": "conversation_memory",
                    "values": {"group_capture_mode": "directed_only"},
                }
            ),
        )
        with patch.object(page_api_module, "request", req), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            resp = await api.config_module_update()
        self.assertEqual(200, resp.status_code)
        self.assertEqual("directed_only", service.resolve_group_capture_mode())
        self.assertTrue(service.config.raw["conversation_memory"]["group_capture_engagement_only"])
        self.assertEqual(0, service._group_capture_window.stats()["buffered_messages"])

    async def test_has_group_records_uses_covering_indexes_without_table_scan(self) -> None:
        service = self.make_service()
        conn = service.store._conn
        for sql in (
            "SELECT 1 FROM timeline WHERE scope='group' LIMIT 1",
            "SELECT 1 FROM memories WHERE scope='group' LIMIT 1",
        ):
            steps = [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
            joined = " | ".join(steps).upper()
            self.assertIn("USING COVERING INDEX", joined, f"Expected covering index for {sql}, got: {steps}")
            self.assertNotIn("SCAN TIMELINE", joined)
            self.assertNotIn("SCAN MEMORIES", joined)


if __name__ == "__main__":
    unittest.main()

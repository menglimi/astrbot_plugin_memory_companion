"""核心记忆面板提炼、边界隔离、幂等保护与 Page API 回归测试。"""

from __future__ import annotations

import importlib
import sqlite3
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
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStoreUnavailableError


class _FakeResponse:
    status_code = 200

    def __init__(self, payload, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class CoreMemoryPanelDistillServiceTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, core_cfg: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg: dict = {
            "retrieval": {"embedding_enabled": False},
            "memory_capture": {"enabled": False},
            "core_memory": {"enabled": True, **(core_cfg or {})},
        }
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    async def _insert_private(
        self,
        service: MemoryCompanionService,
        *,
        record_id: str,
        user_id: str,
        user_name: str = "",
        bot_id: str = "bot1",
        platform: str = "qq",
        persona_id: str = "p1",
        session_id: str = "",
        content: str = "",
        key_facts: list[str] | None = None,
        salience: float = 0.85,
        subject: EntityRef | None = None,
        object_ref: EntityRef | None = None,
        metadata_extra: dict | None = None,
    ) -> None:
        meta = {"persona_id": persona_id, "owner_bot_id": bot_id}
        if key_facts is not None:
            meta["key_facts"] = list(key_facts)
        if metadata_extra:
            meta.update(metadata_extra)
        await service.store.insert_memory(
            MemoryRecord(
                id=record_id,
                subject=subject or EntityRef(kind="user", id=user_id, name=user_name, role="user"),
                object=object_ref or EntityRef.bot_self(bot_id),
                scope="private",
                session_id=session_id or f"{platform}:FriendMessage:{user_id}",
                platform=platform,
                visibility="private_pair",
                lifecycle="stable_memory",
                content=content or f"{user_id} 稳定事实",
                salience=salience,
                owner_bot_id=bot_id,
                metadata=meta,
            )
        )

    async def _insert_group(
        self,
        service: MemoryCompanionService,
        *,
        record_id: str,
        group_id: str,
        group_name: str = "",
        bot_id: str = "bot1",
        platform: str = "qq",
        persona_id: str = "p1",
        session_id: str = "",
        content: str = "",
        key_facts: list[str] | None = None,
        salience: float = 0.85,
    ) -> None:
        meta = {"persona_id": persona_id, "owner_bot_id": bot_id}
        if key_facts is not None:
            meta["key_facts"] = list(key_facts)
        await service.store.insert_memory(
            MemoryRecord(
                id=record_id,
                subject=EntityRef.bot_self(bot_id),
                object=EntityRef(kind="group", id=group_id, name=group_name, role="group"),
                scope="group",
                session_id=session_id or f"{platform}:GroupMessage:{group_id}",
                group_id=group_id,
                platform=platform,
                visibility="group_public",
                lifecycle="stable_memory",
                content=content or f"{group_id} 群聊共识",
                salience=salience,
                owner_bot_id=bot_id,
                metadata=meta,
            )
        )

    async def _insert_global(
        self,
        service: MemoryCompanionService,
        *,
        record_id: str,
        bot_id: str = "bot1",
        platform: str = "qq",
        persona_id: str = "p1",
        content: str = "回复保持简洁温和",
        sensitivity: str = "internal",
        visibility: str = "bot_self",
        subject: EntityRef | None = None,
        object_ref: EntityRef | None = None,
        metadata_extra: dict | None = None,
        salience: float = 0.9,
    ) -> None:
        meta = {"persona_id": persona_id, "owner_bot_id": bot_id}
        if metadata_extra:
            meta.update(metadata_extra)
        await service.store.insert_memory(
            MemoryRecord(
                id=record_id,
                subject=subject or EntityRef.bot_self(bot_id),
                object=object_ref or EntityRef.bot_self(bot_id),
                scope="global",
                session_id="",
                platform=platform,
                visibility=visibility,
                sensitivity=sensitivity,
                lifecycle="stable_memory",
                content=content,
                salience=salience,
                owner_bot_id=bot_id,
                metadata=meta,
            )
        )

    async def test_multi_window_private_group_global_distill_with_strict_isolation(self) -> None:
        service = self.make_service()
        await self._insert_private(
            service,
            record_id="p-u1-1",
            user_id="u1",
            user_name="小明",
            content="小明喜欢手冲浅烘咖啡",
            key_facts=["喜欢手冲浅烘咖啡", "作息偏早起"],
        )
        await self._insert_private(
            service,
            record_id="p-u2-1",
            user_id="u2",
            user_name="小红",
            content="小红对花生过敏",
            key_facts=["对花生过敏"],
        )
        await self._insert_group(
            service,
            record_id="g-100-1",
            group_id="g100",
            group_name="技术闲聊群",
            content="群内约定周五晚开语音复盘",
        )
        await self._insert_group(
            service,
            record_id="g-200-1",
            group_id="g200",
            group_name="读书会",
            content="每周日分享一本非虚构书",
        )
        await self._insert_global(
            service,
            record_id="gl-1",
            content="始终使用自然简洁的中文回应",
        )

        preview = await service.preview_core_memory_distillation()
        self.assertTrue(preview["ok"])
        self.assertEqual(5, preview["summary"]["writable"])
        self.assertEqual(5, preview["summary"]["create"])
        self.assertEqual(0, preview["skipped_memories"])
        by_scope_target = {(c["scope"], c["target_id"]): c for c in preview["candidates"]}
        self.assertEqual("小明", by_scope_target[("private", "u1")]["target_name"])
        self.assertEqual("小红", by_scope_target[("private", "u2")]["target_name"])
        self.assertEqual("技术闲聊群", by_scope_target[("group", "g100")]["target_name"])
        self.assertEqual("读书会", by_scope_target[("group", "g200")]["target_name"])
        self.assertEqual("", by_scope_target[("global", "")]["target_name"])

        # 只读预览不会写入数据库
        self.assertEqual([], await service.list_core_memory_blocks(include_expired=True))

        result = await service.distill_core_memory_blocks()
        self.assertTrue(result["ok"])
        self.assertEqual(5, result["created"])
        self.assertEqual(0, result["updated"])
        self.assertEqual(0, result["failed"])
        self.assertEqual([], result["errors"])

        blocks = await service.list_core_memory_blocks(include_expired=True)
        self.assertEqual(5, len(blocks))
        self.assertTrue(all(b.source_plugin == "memory_companion_core" for b in blocks))
        self.assertTrue(all((b.metadata or {}).get("managed_by") == "memory_panel_distill" for b in blocks))

        # 验证注入严格隔离：u1 只能看到 u1 私聊块 + 全局块，绝看不到 u2 或群聊
        u1_visible = await service.core_memories_for_context(
            SessionContext(
                scope="private",
                user_id="u1",
                bot_id="bot1",
                platform="qq",
                persona_id="p1",
                session_id="qq:FriendMessage:u1",
            )
        )
        u1_contents = "\n".join(b.content for b in u1_visible)
        self.assertIn("手冲浅烘咖啡", u1_contents)
        self.assertIn("自然简洁的中文", u1_contents)
        self.assertNotIn("花生过敏", u1_contents)
        self.assertNotIn("周五晚开语音", u1_contents)

        u2_visible = await service.core_memories_for_context(
            SessionContext(
                scope="private",
                user_id="u2",
                bot_id="bot1",
                platform="qq",
                persona_id="p1",
                session_id="qq:FriendMessage:u2",
            )
        )
        u2_contents = "\n".join(b.content for b in u2_visible)
        self.assertIn("花生过敏", u2_contents)
        self.assertNotIn("手冲浅烘咖啡", u2_contents)

        g100_visible = await service.core_memories_for_context(
            SessionContext(
                scope="group",
                group_id="g100",
                user_id="speaker",
                bot_id="bot1",
                platform="qq",
                persona_id="p1",
                session_id="qq:GroupMessage:g100",
            )
        )
        g100_contents = "\n".join(b.content for b in g100_visible)
        self.assertIn("周五晚开语音", g100_contents)
        self.assertNotIn("非虚构书", g100_contents)
        self.assertNotIn("手冲浅烘咖啡", g100_contents)

    async def test_third_person_mention_and_unsafe_records_are_strictly_isolated_or_skipped(self) -> None:
        service = self.make_service()

        # 私聊窗口是 u1，但 subject 是对话里提及的第三人 u_other
        await self._insert_private(
            service,
            record_id="p-third-person",
            user_id="u1",
            subject=EntityRef(kind="user", id="u_other", name="第三人甲", role="user"),
            object_ref=EntityRef.bot_self("bot1"),
            content="u1 提到同事第三人甲下周休假",
        )

        # 各类不合法/受限/私密全局/非活跃/占位符/已有 core_memory 行
        unsafe_records = [
            MemoryRecord(
                id="bad-unknown-scope",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="unknown",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="孤儿未知作用域记忆",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            MemoryRecord(
                id="bad-internal-vis",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="internal",
                lifecycle="stable_memory",
                content="内部不可见备忘",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            MemoryRecord(
                id="bad-restricted",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                sensitivity="restricted",
                lifecycle="stable_memory",
                content="严格受限隐私",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            # scope=global + bot_self 但 sensitivity=private
            MemoryRecord(
                id="bad-global-private-sens",
                subject=EntityRef.bot_self("bot1"),
                object=EntityRef.bot_self("bot1"),
                scope="global",
                platform="qq",
                visibility="bot_self",
                sensitivity="private",
                lifecycle="stable_memory",
                content="私密 bot_self 不得降级成全局块",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            # scope=global + bot_self 但 subject 绑定到真实用户 ID
            MemoryRecord(
                id="bad-global-user-subject",
                subject=EntityRef(kind="user", id="u99", name="某用户"),
                object=EntityRef.bot_self("bot1"),
                scope="global",
                platform="qq",
                visibility="bot_self",
                sensitivity="internal",
                lifecycle="stable_memory",
                content="带真实用户的 bot_self 记录",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            # scope=global + bot_self 但 metadata.participant_user_id 非占位符
            MemoryRecord(
                id="bad-global-participant",
                subject=EntityRef.bot_self("bot1"),
                object=EntityRef.bot_self("bot1"),
                scope="global",
                platform="qq",
                visibility="bot_self",
                sensitivity="internal",
                lifecycle="stable_memory",
                content="带 participant_user_id 的 bot_self 记录",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1", "participant_user_id": "u88"},
            ),
            # 已归档、已撤回、已过期、已拒绝、候选画像、占位符
            MemoryRecord(
                id="bad-archived",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                lifecycle="archived",
                content="已归档记忆",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            MemoryRecord(
                id="bad-retracted",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                validity_status="retracted",
                lifecycle="stable_memory",
                content="已撤回记忆",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            MemoryRecord(
                id="bad-expired",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                valid_to="2000-01-01T00:00:00+00:00",
                lifecycle="stable_memory",
                content="已过期记忆",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            MemoryRecord(
                id="bad-rejected",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                review_status="rejected",
                lifecycle="stable_memory",
                content="已拒绝记忆",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
            MemoryRecord(
                id="bad-candidate-profile",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="候选画像记忆",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1", "profile_state": "candidate"},
            ),
            MemoryRecord(
                id="bad-placeholder",
                subject=EntityRef.bot_self("bot1"),
                object=EntityRef.bot_self("bot1"),
                scope="global",
                platform="qq",
                visibility="bot_self",
                sensitivity="internal",
                lifecycle="stable_memory",
                content="Bot Personal archive reference [diary]",
                source_plugin="bot_personal_bridge",
                salience=0.95,
                owner_bot_id="bot1",
                metadata={"owner_bot_id": "bot1"},
            ),
        ]
        for rec in unsafe_records:
            await service.store.insert_memory(rec)

        # 同时写入一条既有手工核心块，确认不会被当成普通记忆循环提炼
        saved_manual = await service.save_core_memory_block(
            {
                "label": "manual_rule",
                "scope": "global",
                "bot_id": "bot1",
                "platform": "qq",
                "content": "手工规则不参与循环提炼",
            }
        )
        self.assertTrue(saved_manual["ok"])

        preview = await service.preview_core_memory_distillation()
        self.assertEqual(1, len(preview["candidates"]))
        only = preview["candidates"][0]
        self.assertEqual("private", only["scope"])
        self.assertEqual("u1", only["target_id"])
        # 第三人的名字绝不能泄漏成私聊窗口的 target_name
        self.assertEqual("", only["target_name"])
        self.assertEqual("u1 提到同事第三人甲下周休假", only["content"])

        # 确认跳过原因分类完整，且无任何 global 提权
        self.assertEqual(len(unsafe_records) + 1, preview["skipped_memories"])
        reasons = preview["skipped_reasons"]
        self.assertGreaterEqual(reasons.get("unknown_or_invalid_scope", 0), 1)
        self.assertGreaterEqual(reasons.get("restricted_or_internal", 0), 3)
        self.assertGreaterEqual(reasons.get("unverified_owner", 0), 2)
        self.assertGreaterEqual(reasons.get("inactive_or_core", 0), 7)

        # 后台 auto_distill_core_memory 同样拒绝上述私密/用户绑定的 global 行
        self.assertIsNone(service._core_distill_owner(unsafe_records[3]))
        self.assertIsNone(service._core_distill_owner(unsafe_records[4]))
        self.assertIsNone(service._core_distill_owner(unsafe_records[5]))

    async def test_idempotency_incremental_update_and_manual_edit_protection(self) -> None:
        service = self.make_service()
        await self._insert_private(
            service,
            record_id="p-1",
            user_id="u1",
            user_name="小林",
            content="喜欢晚上散步",
        )
        await self._insert_group(
            service,
            record_id="g-1",
            group_id="g1",
            group_name="同好群",
            content="周末约桌游",
        )

        first = await service.distill_core_memory_blocks()
        self.assertEqual((2, 0, 0, 0, 0), (first["created"], first["updated"], first["unchanged"], first["skipped_manual"], first["failed"]))

        # 连续第二次提炼：零 revision_conflict，全部 unchanged
        second = await service.distill_core_memory_blocks()
        self.assertEqual((0, 0, 2, 0, 0), (second["created"], second["updated"], second["unchanged"], second["skipped_manual"], second["failed"]))

        blocks_before = {b.metadata["core_scope"]: b for b in await service.list_core_memory_blocks(include_expired=True)}
        self.assertEqual(1, blocks_before["private"].metadata["core_revision"])
        self.assertEqual(1, blocks_before["group"].metadata["core_revision"])

        # 私聊新增一条记忆 -> 仅私聊块触发 update，群聊块保持 unchanged
        await self._insert_private(
            service,
            record_id="p-2",
            user_id="u1",
            user_name="小林",
            content="对猫毛不过敏",
            salience=0.95,
        )
        preview_update = await service.preview_core_memory_distillation()
        actions = {c["scope"]: c for c in preview_update["candidates"]}
        self.assertEqual("update", actions["private"]["action"])
        self.assertEqual(blocks_before["private"].id, actions["private"]["id"])
        self.assertEqual(1, actions["private"]["expected_revision"])
        self.assertEqual("unchanged", actions["group"]["action"])

        third = await service.distill_core_memory_blocks()
        self.assertEqual((0, 1, 1, 0, 0), (third["created"], third["updated"], third["unchanged"], third["skipped_manual"], third["failed"]))

        # 用户手工修改私聊提炼块后（managed_by 变为 memory_panel），后续提炼必须保留手工内容
        edited_block = next(
            b for b in await service.list_core_memory_blocks(include_expired=True)
            if b.metadata["core_scope"] == "private"
        )
        manual_save = await service.save_core_memory_block(
            {
                "id": edited_block.id,
                "expected_revision": edited_block.metadata["core_revision"],
                "label": edited_block.metadata["core_label"],
                "scope": "private",
                "target_id": "u1",
                "target_name": "小林",
                "bot_id": "bot1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": edited_block.session_id,
                "content": "用户手工精修后的私聊核心记忆",
            }
        )
        self.assertTrue(manual_save["ok"])

        await self._insert_private(
            service,
            record_id="p-3",
            user_id="u1",
            user_name="小林",
            content="新聊到的偏好",
            salience=0.99,
        )
        fourth = await service.distill_core_memory_blocks()
        self.assertEqual(0, fourth["created"])
        self.assertEqual(0, fourth["updated"])
        self.assertEqual(1, fourth["unchanged"])
        self.assertEqual(1, fourth["skipped_manual"])
        self.assertEqual(0, fourth["failed"])

        reloaded = await service.store.get_memory(edited_block.id)
        self.assertEqual("用户手工精修后的私聊核心记忆", reloaded.content)
        self.assertEqual("memory_panel", reloaded.metadata["managed_by"])

        # 面板提炼块不占用后台自动沉淀配额，也不会被后台自动沉淀覆盖或删除
        await self._insert_group(
            service,
            record_id="g-2",
            group_id="g1",
            group_name="同好群",
            content="周三晚上线上刷题",
            salience=0.92,
        )
        auto_res = await service.auto_distill_core_memory()
        self.assertTrue(auto_res["ok"])
        after_auto = await service.list_core_memory_blocks(include_expired=True)
        panel_group_block = next(
            b for b in after_auto
            if b.metadata.get("managed_by") == "memory_panel_distill" and b.metadata.get("core_scope") == "group"
        )
        self.assertEqual("周末约桌游", panel_group_block.content)
        self.assertEqual("memory_companion_core", panel_group_block.source_plugin)
        self.assertTrue(any(b.source_plugin == "memory_companion_core_auto" for b in after_auto))

    async def test_multi_platform_and_multi_session_labels_do_not_collide(self) -> None:
        service = self.make_service()
        # 同一 (private, u1, bot1, p1) 在 qq 下有两个不同 session_id，另有一个 telegram 窗口
        await self._insert_private(
            service,
            record_id="s-qq-1",
            user_id="u1",
            platform="qq",
            session_id="qq:FriendMessage:u1",
            content="QQ 主窗口事实",
        )
        await self._insert_private(
            service,
            record_id="s-qq-2",
            user_id="u1",
            platform="qq",
            session_id="napcat:FriendMessage:u1",
            content="NapCat 窗口事实",
        )
        await self._insert_private(
            service,
            record_id="s-tg-1",
            user_id="u1",
            platform="telegram",
            session_id="telegram:FriendMessage:u1",
            content="Telegram 窗口事实",
        )

        first = await service.distill_core_memory_blocks()
        self.assertEqual(3, first["created"])
        self.assertEqual(0, first["failed"])
        blocks = await service.list_core_memory_blocks(include_expired=True)
        labels = [b.metadata["core_label"] for b in blocks]
        self.assertEqual(3, len(set(labels)))

        # 再次提炼完全幂等
        second = await service.distill_core_memory_blocks()
        self.assertEqual(0, second["created"])
        self.assertEqual(0, second["updated"])
        self.assertEqual(3, second["unchanged"])

    async def test_guardrails_and_per_block_error_isolation(self) -> None:
        service = self.make_service(
            {
                "content_filter_patterns": "FORBIDDEN_SECRET",
                "max_block_chars": 24,
            }
        )
        # 窗口 1 全部命中过滤词 -> 预览直接跳过并记入 skipped_reasons
        await self._insert_private(
            service,
            record_id="f-only-bad",
            user_id="u_bad",
            content="这句全是 FORBIDDEN_SECRET 需要被滤空",
        )
        # 窗口 2 部分命中 + 超长 -> 预览与落盘一致过滤截断，且二次提炼幂等
        await self._insert_private(
            service,
            record_id="f-partial",
            user_id="u_ok",
            content="喜欢热绿茶。这里含 FORBIDDEN_SECRET 句子。后面还有一段非常长的额外补充文字用于验证截断。",
        )

        preview = await service.preview_core_memory_distillation()
        self.assertEqual(1, len(preview["candidates"]))
        self.assertEqual(1, preview["skipped_reasons"].get("content_filtered_empty"))
        self.assertNotIn("FORBIDDEN_SECRET", preview["candidates"][0]["content"])
        self.assertLessEqual(len(preview["candidates"][0]["content"]), 24)

        first = await service.distill_core_memory_blocks()
        self.assertEqual(1, first["created"])
        self.assertEqual(0, first["failed"])
        second = await service.distill_core_memory_blocks()
        self.assertEqual(0, second["created"])
        self.assertEqual(0, second["updated"])
        self.assertEqual(1, second["unchanged"])

        # 单条写入失败隔离：1 块返回 content_filtered_empty，另一块依然正常写入
        iso_service = self.make_service()
        await self._insert_private(iso_service, record_id="iso-1", user_id="u1", content="第一块内容")
        await self._insert_private(iso_service, record_id="iso-2", user_id="u2", content="第二块内容")

        real_save = iso_service.save_core_memory_block

        async def flaky_save(payload: dict, *, auto_distilled: bool = False):
            if payload.get("target_id") == "u1":
                return {"ok": False, "code": "content_filtered_empty"}
            return await real_save(payload, auto_distilled=auto_distilled)

        iso_service.save_core_memory_block = flaky_save  # type: ignore[method-assign]
        res = await iso_service.distill_core_memory_blocks()
        self.assertTrue(res["ok"])
        self.assertEqual(1, res["created"])
        self.assertEqual(1, res["failed"])
        self.assertEqual(1, len(res["errors"]))
        self.assertEqual("content_filtered_empty", res["errors"][0]["code"])
        self.assertEqual("u1", res["errors"][0]["target_id"])


class CoreMemoryPageApiTests(unittest.IsolatedAsyncioTestCase):
    def make_env(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg = {
            "retrieval": {"embedding_enabled": False},
            "memory_capture": {"enabled": False},
            "core_memory": {"enabled": True},
        }
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        plugin = SimpleNamespace(service=service)
        api = PluginPageApi(plugin)
        return service, api

    async def _call(self, api: PluginPageApi, route: str, *, method: str = "GET", args=None, payload=None, headers=None):
        specs = {path: handler for path, handler, _methods, _desc in api._route_specs()}
        handler = specs[route]
        guarded = api._wrap_route(route, handler)
        req = SimpleNamespace(
            args=args or {},
            method=method,
            get_json=AsyncMock(return_value=payload if payload is not None else {}),
        )
        if headers is not None:
            req.headers = headers
        with (
            patch.object(page_api_module, "request", req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            return await guarded()

    async def test_core_memory_list_exposes_expired_future_and_provenance_fields(self) -> None:
        service, api = self.make_env()
        await service.save_core_memory_block(
            {
                "label": "expired_block",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "content": "旧的临时安排",
                "valid_to": "2000-01-01T00:00:00+00:00",
                "managed_by": "memory_panel_distill",
            }
        )
        await service.save_core_memory_block(
            {
                "label": "future_block",
                "scope": "global",
                "bot_id": "bot1",
                "content": "未来才生效的规则",
                "valid_from": "2099-01-01T00:00:00+00:00",
            }
        )

        resp = await self._call(api, "/core-memory", method="GET")
        self.assertEqual(200, resp.status_code)
        blocks = {b["label"]: b for b in resp.payload["blocks"]}
        self.assertEqual({"expired_block", "future_block"}, set(blocks))
        self.assertTrue(blocks["expired_block"]["expired"])
        self.assertFalse(blocks["expired_block"]["not_yet_active"])
        self.assertEqual("memory_panel_distill", blocks["expired_block"]["managed_by"])
        self.assertEqual("memory_companion_core", blocks["expired_block"]["source_plugin"])
        self.assertFalse(blocks["future_block"]["expired"])
        self.assertTrue(blocks["future_block"]["not_yet_active"])
        self.assertEqual("memory_panel", blocks["future_block"]["managed_by"])

    async def test_distill_preview_and_execute_routes_enforce_csrf_and_force_manual_upsert_tag(self) -> None:
        service, api = self.make_env()
        await service.store.insert_memory(
            MemoryRecord(
                id="m-priv-1",
                subject=EntityRef(kind="user", id="u1", name="阿明", role="user"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="阿明周末常去骑行",
                salience=0.9,
                owner_bot_id="bot1",
                metadata={"persona_id": "p1", "owner_bot_id": "bot1"},
            )
        )

        preview_resp = await self._call(api, "/core-memory/distill/preview", method="GET")
        self.assertEqual(200, preview_resp.status_code)
        self.assertEqual(1, preview_resp.payload["summary"]["writable"])
        self.assertEqual("u1", preview_resp.payload["candidates"][0]["target_id"])

        # 浏览器发起 POST /core-memory/distill 缺少 CSRF 必须被 403 拦截
        browser_headers = {"Origin": "http://127.0.0.1:6185"}
        denied = await self._call(
            api,
            "/core-memory/distill",
            method="POST",
            payload={},
            headers=browser_headers,
        )
        self.assertEqual(403, denied.status_code)
        self.assertEqual("csrf_required", denied.payload["error"])

        csrf_resp = await self._call(api, "/ui/csrf", method="GET", headers=browser_headers)
        token = csrf_resp.payload["token"]
        distill_resp = await self._call(
            api,
            "/core-memory/distill",
            method="POST",
            payload={"csrf_token": token},
            headers=browser_headers,
        )
        self.assertEqual(200, distill_resp.status_code)
        self.assertEqual(1, distill_resp.payload["created"])

        # 通过 /core-memory/upsert 保存时，即使客户端传了伪造的 managed_by 也必须强制记录为 memory_panel
        upsert_resp = await self._call(
            api,
            "/core-memory/upsert",
            method="POST",
            payload={
                "label": "manual_from_panel",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "content": "面板手写块",
                "managed_by": "memory_panel_distill",
                "csrf_token": token,
            },
            headers=browser_headers,
        )
        self.assertEqual(200, upsert_resp.status_code)
        saved = await service.store.get_memory(upsert_resp.payload["id"])
        self.assertEqual("memory_panel", saved.metadata["managed_by"])

    async def test_core_memory_endpoints_return_503_on_store_errors(self) -> None:
        service, api = self.make_env()

        with patch.object(
            service,
            "save_core_memory_block",
            AsyncMock(side_effect=MemoryStoreUnavailableError("store locked", reason="db_locked")),
        ):
            resp = await self._call(
                api,
                "/core-memory/upsert",
                method="POST",
                payload={"label": "a", "content": "b"},
            )
            self.assertEqual(503, resp.status_code)
            self.assertEqual("database_unavailable", resp.payload["code"])

        with patch.object(
            service,
            "save_core_memory_block",
            AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
        ):
            resp = await self._call(
                api,
                "/core-memory/upsert",
                method="POST",
                payload={"label": "a", "content": "b"},
            )
            self.assertEqual(503, resp.status_code)
            self.assertEqual("database_error", resp.payload["code"])

        with patch.object(
            service,
            "distill_core_memory_blocks",
            AsyncMock(side_effect=MemoryStoreUnavailableError("recovering", reason="recovering")),
        ):
            resp = await self._call(api, "/core-memory/distill", method="POST", payload={})
            self.assertEqual(503, resp.status_code)
            self.assertEqual("database_unavailable", resp.payload["code"])

        with patch.object(
            service,
            "preview_core_memory_distillation",
            AsyncMock(side_effect=sqlite3.OperationalError("disk I/O error")),
        ):
            resp = await self._call(api, "/core-memory/distill/preview", method="GET")
            self.assertEqual(503, resp.status_code)
            self.assertEqual("database_error", resp.payload["code"])


if __name__ == "__main__":
    unittest.main()

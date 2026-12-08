"""Session-level <core_memory> KV-Cache freeze, dirty-queue distill, and zero context.rebased tests."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.astrbot_compat import (
    project_sanitized_request_contexts,
    remove_temp_text,
    sanitize_request_history,
)
from astrbot_plugin_memory_companion.core.injection import (
    InjectionComposer,
    MEMORY_COMPANION_INJECTION_FOOTER,
    MEMORY_COMPANION_INJECTION_HEADER,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.query_session import (
    bind_query_tool_schema,
    offer_query_tool,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _FakeTool:
    def __init__(self, name: str, *, description: str = "tool", parameters: dict | None = None) -> None:
        self.name = name
        self.description = description
        self.parameters = deepcopy(parameters) if parameters is not None else {}
        self.handler = None
        self.handler_module_path = "memory.test.main"
        self.active = True


class _FakeToolSet:
    def __init__(self, tools: list[_FakeTool]) -> None:
        self.tools = list(tools)

    def names(self) -> list[str]:
        return [t.name for t in self.tools]


def _tool_hash(toolset: _FakeToolSet) -> str:
    payload = [
        {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
        }
        for t in toolset.tools
    ]
    return _sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True))


class CoreMemorySessionFreezeAndCacheTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, extra_cfg: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg = {
            "retrieval": {"mode": "basic", "embedding_enabled": False},
            "memory_injection": {"enable_injection_logs": False, "max_chars": 4000},
            "core_memory": {"enabled": True, "auto_distill_enabled": True, "auto_distill_min_salience": 0.4},
            "private_companion_bridge": {"clean_proactive_history": True},
        }
        if extra_cfg:
            for k, v in extra_cfg.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **v}
                else:
                    cfg[k] = v
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def private_ctx(text: str = "聊聊今天的计划", *, session_id: str = "qq:FriendMessage:u1") -> SessionContext:
        return SessionContext(
            session_id=session_id,
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="阿明",
            bot_id="b1",
            persona_id="p1",
            message_text=text,
        )

    @staticmethod
    def make_req(prompt: str = "聊聊今天的计划", contexts: list | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            system_prompt="你是温柔的陪伴助手。",
            prompt=prompt,
            contexts=list(contexts) if contexts is not None else [],
            extra_user_content_parts=[],
        )

    async def test_50_turns_zero_system_prompt_drift_with_mid_session_core_distill_and_tail_delta(self) -> None:
        service = self.make_service()
        # Seed initial core memory block
        saved1 = await service.save_core_memory_block(
            {
                "label": "用户称呼",
                "content": "称呼对方为阿明，喜欢黑咖啡。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved1["ok"])
        block1_id = saved1["id"]

        baseline_hash = ""
        block2_id = ""
        tail_delta_seen_add = False
        tail_delta_seen_remove = False

        for turn in range(1, 51):
            # Mid-session turn 10: background auto-distill creates a new core block
            if turn == 10:
                for idx in range(2):
                    rec = MemoryRecord(
                        id=f"salient-{idx}",
                        memory_type="user_preference",
                        subject=EntityRef(kind="user", id="u1", name="阿明"),
                        object=EntityRef.bot_self("b1"),
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        visibility="private_pair",
                        sayability="direct",
                        reality_level="real_user_fact",
                        lifecycle="stable_memory",
                        content=f"长期习惯 {idx}：周末喜欢去旧书店淘书。",
                        confidence=0.95,
                        importance=0.9,
                        salience=0.9,
                        owner_bot_id="b1",
                        metadata={"owner_bot_id": "b1", "persona_id": "p1"},
                    )
                    await service.store.insert_memory(rec)
                    service.mark_core_distill_dirty("qq:FriendMessage:u1", reason="summary")
                distilled = await service.auto_distill_core_memory(only_if_dirty=True)
                self.assertEqual("distilled", distilled["code"])
                self.assertGreaterEqual(distilled["created"], 1)

            # Mid-session turn 25: manual core memory edit
            if turn == 25:
                saved2 = await service.save_core_memory_block(
                    {
                        "label": "新约定",
                        "content": "周五晚上八点一起看新番。",
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "b1",
                        "platform": "qq",
                        "persona_id": "p1",
                        "session_id": "qq:FriendMessage:u1",
                    }
                )
                self.assertTrue(saved2["ok"])
                block2_id = str(saved2["id"])

            # Mid-session turn 40: disable original block (non-destructive -> stays frozen, delta removes)
            if turn == 40:
                disabled = await service.save_core_memory_block(
                    {
                        "id": block1_id,
                        "label": "用户称呼",
                        "content": "称呼对方为阿明，喜欢黑咖啡。",
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "b1",
                        "platform": "qq",
                        "persona_id": "p1",
                        "session_id": "qq:FriendMessage:u1",
                        "enabled": False,
                    }
                )
                self.assertTrue(disabled["ok"])

            msg = "抱抱" if turn == 30 else f"第 {turn} 轮聊聊日常与周末安排"
            ctx = self.private_ctx(msg)
            req = self.make_req(prompt=msg)
            event = SimpleNamespace()
            await service.inject_memories(ctx, req, event=event)

            cur_hash = _sha256(req.system_prompt)
            if turn == 1:
                baseline_hash = cur_hash
                self.assertIn("<core_memory>", req.system_prompt)
                self.assertIn("阿明", req.system_prompt)
            else:
                self.assertEqual(
                    baseline_hash,
                    cur_hash,
                    f"Layer 2 system_prompt drifted on turn {turn}",
                )

            tail_text = "\n".join(getattr(p, "text", str(p)) for p in req.extra_user_content_parts)
            if turn == 26 and "<core_memory_delta>" in tail_text and "周五晚上八点一起看新番" in tail_text:
                tail_delta_seen_add = True
            if turn == 41 and "<core_memory_delta>" in tail_text and "[移除]" in tail_text:
                tail_delta_seen_remove = True

        self.assertTrue(tail_delta_seen_add, "Mid-session addition must surface via Zone C tail delta")
        self.assertTrue(tail_delta_seen_remove, "Mid-session deletion must surface via Zone C tail delta")

        # Next day or new session (after idle expiry / reset) cleanly refreshes Layer 2
        service.mark_window_reset("qq:FriendMessage:u1")
        ctx_new = self.private_ctx("新会话聊聊安排")
        req_new = self.make_req(prompt="新会话聊聊安排")
        await service.inject_memories(ctx_new, req_new, event=SimpleNamespace())
        self.assertNotEqual(baseline_hash, _sha256(req_new.system_prompt))
        self.assertIn("周五晚上八点一起看新番", req_new.system_prompt)
        self.assertNotIn("用户称呼", req_new.system_prompt)

        # Explicit deletion hard-invalidates Layer 2 immediately (zero privacy residue)
        deleted_hard = await service.delete_core_memory_block(block2_id)
        self.assertTrue(deleted_hard["ok"])
        req_after_del = self.make_req(prompt="删除后下一轮")
        await service.inject_memories(self.private_ctx("删除后下一轮"), req_after_del, event=SimpleNamespace())
        self.assertNotIn("周五晚上八点一起看新番", req_after_del.system_prompt)

    async def test_empty_sentinel_freezes_layer2_when_session_starts_without_core_memory(self) -> None:
        service = self.make_service()
        ctx = self.private_ctx("第一句普通聊天")
        req1 = self.make_req(prompt=ctx.message_text)
        await service.inject_memories(ctx, req1, event=SimpleNamespace())
        h1 = _sha256(req1.system_prompt)
        self.assertNotIn("<core_memory>", req1.system_prompt)

        # Mid-session new core block added -> Layer 2 stays empty-frozen; delta goes to tail!
        await service.save_core_memory_block(
            {
                "label": "饮食偏好",
                "content": "不吃香菜。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        req2 = self.make_req(prompt="第二句聊聊午饭")
        await service.inject_memories(self.private_ctx("第二句聊聊午饭"), req2, event=SimpleNamespace())
        self.assertEqual(h1, _sha256(req2.system_prompt))
        tail = "\n".join(getattr(p, "text", str(p)) for p in req2.extra_user_content_parts)
        self.assertIn("<core_memory_delta>", tail)
        self.assertIn("不吃香菜", tail)

    async def test_dirty_queue_prevents_idle_10min_distill_polling(self) -> None:
        service = self.make_service()
        with patch.object(service.store, "list_memories", wraps=service.store.list_memories) as list_mock:
            # 24h idle simulation: 144 ten-minute ticks -> 0 DB scans!
            for _ in range(10):
                res = await service.auto_distill_core_memory(only_if_dirty=True)
                self.assertEqual("skipped_clean_idle", res["code"])
            list_mock.assert_not_called()

            # Real memory write marks dirty queue -> runs exactly once, then returns to idle-skip
            service.mark_core_distill_dirty("qq:FriendMessage:u1", reason="summary")
            res_dirty = await service.auto_distill_core_memory(only_if_dirty=True)
            self.assertEqual("distilled", res_dirty["code"])
            self.assertEqual(1, list_mock.call_count)

            # Subsequent idle tick skips again without scanning
            res_after = await service.auto_distill_core_memory(only_if_dirty=True)
            self.assertEqual("skipped_clean_idle", res_after["code"])
            self.assertEqual(1, list_mock.call_count)

    async def test_zero_req_contexts_inplace_mutation_and_zero_context_rebased(self) -> None:
        service = self.make_service()
        original_items = [
            {"role": "user", "content": "普通历史消息 1"},
            {
                "role": "user",
                "content": (
                    f"{MEMORY_COMPANION_INJECTION_HEADER}\n"
                    "旧记忆包\n"
                    f"{MEMORY_COMPANION_INJECTION_FOOTER}"
                ),
            },
            {
                "role": "user",
                "content": "<!-- private_companion_turn_fragments_start -->内部片段<!-- private_companion_turn_fragments_end -->",
            },
            {"role": "assistant", "content": "正常回复"},
        ]
        snapshot_before = deepcopy(original_items)
        req = self.make_req(prompt="聊聊今天安排", contexts=original_items)
        original_list_ref = req.contexts

        await service.inject_memories(self.private_ctx("聊聊今天安排"), req, event=SimpleNamespace())

        # Zero in-place mutation of req.contexts -> 0 AstrBot context.rebased(origin="plugin")!
        self.assertIs(original_list_ref, req.contexts)
        self.assertEqual(snapshot_before, req.contexts)
        # Read-only wire projection is produced separately when proactive cleanup is enabled
        wire = getattr(req, "_memory_companion_wire_contexts", None)
        self.assertIsNotNone(wire)
        self.assertEqual(3, len(wire))

        # Direct helper verification: object items are never mutated in place
        obj_item = SimpleNamespace(
            role="user",
            content="正文\n<!-- private_companion_turn_fragments_start -->片段<!-- private_companion_turn_fragments_end -->",
        )
        orig_content = obj_item.content
        projected, stats = project_sanitized_request_contexts([obj_item], clean_proactive_guidance=True)
        self.assertEqual(orig_content, obj_item.content)
        self.assertEqual(1, stats["cleaned"])
        self.assertNotIn("private_companion_turn_fragments_start", projected[0].content)

        # remove_temp_text(touch_contexts=False) leaves req.contexts completely untouched
        req2 = self.make_req(
            prompt=f"hello\n{MEMORY_COMPANION_INJECTION_HEADER}\nold\n{MEMORY_COMPANION_INJECTION_FOOTER}",
            contexts=original_items,
        )
        list_ref2 = req2.contexts
        removed = remove_temp_text(
            req2,
            MEMORY_COMPANION_INJECTION_HEADER,
            MEMORY_COMPANION_INJECTION_FOOTER,
            touch_contexts=False,
        )
        self.assertEqual(1, removed)
        self.assertIs(list_ref2, req2.contexts)
        self.assertEqual(snapshot_before, req2.contexts)

    async def test_offer_query_tool_schema_hash_stable_across_event_and_none_fallback(self) -> None:
        service = self.make_service({"memory_tools": {"enable_query_progress": True}})
        ctx = self.private_ctx("查一下")

        def _make_toolset() -> _FakeToolSet:
            tools = [
                _FakeTool("memory_companion_" + op, description=f"{op} tool")
                for op in ("recall", "sources", "navigate", "events")
            ]
            wrapper = _FakeTool("memory_companion_query", description="raw wrapper")
            manager = SimpleNamespace(get_func=lambda name: wrapper if name == wrapper.name else None)
            self.assertTrue(bind_query_tool_schema(manager, "memory.test.main"))
            tools.append(wrapper)
            return _FakeToolSet(tools)

        req_with_event = SimpleNamespace(func_tool=_make_toolset(), system_prompt="")
        req_without_event = SimpleNamespace(func_tool=_make_toolset(), system_prompt="")
        offer_query_tool(service, req_with_event, ctx, SimpleNamespace())
        offer_query_tool(service, req_without_event, ctx, None)
        self.assertEqual(_tool_hash(req_with_event.func_tool), _tool_hash(req_without_event.func_tool))

    async def test_empty_recall_zero_byte_skip_and_explicit_notice_opt_in(self) -> None:
        ctx = self.private_ctx("今天天气真不错")
        composer = InjectionComposer()

        # count == 0 with non-empty intent_context & atmospheric hints MUST emit 0 bytes (no 570-char XML shell).
        for skip_flag in (False, True):
            rendered = composer.compose(
                ctx,
                [],
                max_chars=4000,
                intent_context="- 当前话题：闲聊\n- 对话意图：日常问候\n- Bot当前情绪底色：轻松",
                emotional_tone="warm",
                intimacy_level=0.6,
                companion_bot_mood="轻松",
                time_of_day="afternoon",
                address_hint="阿明",
                recent_fact_context="   \n ",
                static_rules_hoisted=True,
                skip_empty_context=skip_flag,
            )
            self.assertEqual("", rendered)

        # Explicit opt-in empty_recall_notice=True preserves diagnostic notice.
        notice_composer = InjectionComposer(humanize_options={"empty_recall_notice": True})
        rendered_notice = notice_composer.compose(
            ctx,
            [],
            max_chars=4000,
            intent_context="- 当前话题：闲聊",
            skip_empty_context=True,
        )
        self.assertIn(MEMORY_COMPANION_INJECTION_HEADER, rendered_notice)
        self.assertIn("没有检索到足够相关的长期记忆", rendered_notice)

        # Real dynamic fact payload (core_memory_delta / recent_fact_context) still renders when count == 0.
        rendered_delta = composer.compose(
            ctx,
            [],
            max_chars=4000,
            intent_context="- 当前话题：闲聊",
            core_memory_delta="- [新增] 饮食偏好：不吃香菜。",
            skip_empty_context=True,
        )
        self.assertIn("<core_memory_delta>", rendered_delta)
        self.assertIn("不吃香菜", rendered_delta)

        # End-to-end service.inject_memories with 0 recalled memories emits 0 bytes of <MemoryCompanion-Context>.
        service = self.make_service()
        req = self.make_req(prompt="今天天气真不错")
        with patch.object(service, "search_context_slots", new=AsyncMock(return_value=([], [], {}))):
            await service.inject_memories(ctx, req, event=SimpleNamespace())
        tail = "\n".join(getattr(p, "text", str(p)) for p in req.extra_user_content_parts)
        self.assertNotIn(MEMORY_COMPANION_INJECTION_HEADER, tail)
        self.assertNotIn(MEMORY_COMPANION_INJECTION_HEADER, req.prompt)


if __name__ == "__main__":
    unittest.main()

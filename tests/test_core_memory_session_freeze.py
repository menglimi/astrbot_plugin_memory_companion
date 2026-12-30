"""Session-level <core_memory> KV-Cache freeze, dirty-queue distill, and zero context.rebased tests."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import hashlib
import sqlite3
import time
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

from astrbot_plugin_memory_companion.core.injection import (
    CORE_MEMORY_PREFIX_HEADER,
    InjectionComposer,
    MEMORY_COMPANION_INJECTION_FOOTER,
    MEMORY_COMPANION_INJECTION_HEADER,
)
from astrbot_plugin_memory_companion.core.memory_revision import memory_ref
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.query_session import (
    bind_query_tool_schema,
    offer_query_tool,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService, _TURN_INJECTION_MEMO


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

        self.assertTrue(tail_delta_seen_add, "Mid-session addition must surface via Zone C tail delta")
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
        ctx_edit = self.private_ctx("停用后下一轮")
        req_edit = self.make_req(prompt=ctx_edit.message_text)
        await service.inject_memories(ctx_edit, req_edit, event=SimpleNamespace())
        self.assertNotIn("喜欢黑咖啡", req_edit.system_prompt)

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

    async def test_request_history_cleanup_preserves_host_contexts_for_kv_cache(self) -> None:
        service = self.make_service()
        ordinary = {"role": "user", "content": "普通历史消息"}
        obsolete = {
            "role": "user",
            "content": f"{MEMORY_COMPANION_INJECTION_HEADER}\n旧记忆包\n{MEMORY_COMPANION_INJECTION_FOOTER}",
        }
        proactive = {
            "role": "user",
            "content": "<!-- private_companion_turn_fragments_start -->内部片段<!-- private_companion_turn_fragments_end -->",
        }
        original = [ordinary, obsolete, proactive]
        req = self.make_req(contexts=original)

        await service.inject_memories(self.private_ctx(), req, event=SimpleNamespace())

        # req.contexts MUST remain untouched/unreordered to prevent mid-history order_drift KV cache misses
        self.assertEqual(original, req.contexts)
        self.assertEqual(3, len(req.contexts))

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

    async def test_idle_expired_session_retrieval_timeout_preserves_and_re_freezes_core_memory(self) -> None:
        service = self.make_service({"memory_injection": {"hook_request_budget_seconds": 0.2}})
        saved = await service.save_core_memory_block(
            {
                "label": "作息约定",
                "content": "当前为中晚班，下班后不会立刻睡。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved["ok"])

        ctx1 = self.private_ctx("早安呀")
        req1 = self.make_req(prompt=ctx1.message_text)
        ev1 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx1.message_text)
        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx1)):
            await service.handle_llm_request(ev1, req1)
        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req1.system_prompt)
        self.assertIn("中晚班", req1.system_prompt)
        sha1 = _sha256(req1.system_prompt)

        # Simulate idle >= 30 minutes (soft expiry of frozen snapshot).
        for k, snap in list(service._frozen_core_memory_cache.items()):
            service._frozen_core_memory_cache[k] = replace(
                snap, last_active_at=snap.last_active_at - 1805.0
            )

        # Turn 2: slow Layer 4 retrieval gets cancelled by hook budget timeout.
        ctx2 = self.private_ctx("看看宝宝呀")
        req2 = self.make_req(prompt=ctx2.message_text)
        ev2 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx2.message_text)

        async def _slow_retrieve(*_args, **_kwargs):
            await asyncio.sleep(5.0)
            return ([], [], {})

        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx2)):
            with patch.object(service, "search_context_slots", new=_slow_retrieve):
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(service.handle_llm_request(ev2, req2), timeout=0.3)
        service.ensure_request_prefix_contracts_on_fallback(ev2, req2)

        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req2.system_prompt)
        self.assertEqual(1, req2.system_prompt.count(CORE_MEMORY_PREFIX_HEADER))
        self.assertEqual(sha1, _sha256(req2.system_prompt))

        # Turn 3: normal non-timeout turn must remain byte-for-byte identical (zero KV-Cache drift).
        ctx3 = self.private_ctx("现在不饿呢")
        req3 = self.make_req(prompt=ctx3.message_text)
        ev3 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx3.message_text)
        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx3)):
            await service.handle_llm_request(ev3, req3)
        self.assertEqual(sha1, _sha256(req3.system_prompt))

    async def test_cold_start_first_turn_retrieval_timeout_publishes_and_preserves_core_memory(self) -> None:
        service = self.make_service()
        saved = await service.save_core_memory_block(
            {
                "label": "饮食习惯",
                "content": "习惯不吃早餐，爱做家常菜。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved["ok"])
        service._invalidate_frozen_core_memory_cache()
        self.assertEqual(0, len(service._frozen_core_memory_cache))

        # Cold-start Turn 1 times out during Layer 4 retrieval.
        ctx1 = self.private_ctx("重启后第一句话")
        req1 = self.make_req(prompt=ctx1.message_text)
        ev1 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx1.message_text)

        async def _slow_retrieve(*_args, **_kwargs):
            await asyncio.sleep(5.0)
            return ([], [], {})

        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx1)):
            with patch.object(service, "search_context_slots", new=_slow_retrieve):
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(service.handle_llm_request(ev1, req1), timeout=0.3)
        service.ensure_request_prefix_contracts_on_fallback(ev1, req1)

        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req1.system_prompt)
        self.assertIn("习惯不吃早餐", req1.system_prompt)
        self.assertEqual(1, req1.system_prompt.count(CORE_MEMORY_PREFIX_HEADER))
        sha1 = _sha256(req1.system_prompt)

        # Turn 2 succeeds normally -> byte-for-byte identical to Turn 1.
        ctx2 = self.private_ctx("重启后第二句话")
        req2 = self.make_req(prompt=ctx2.message_text)
        ev2 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx2.message_text)
        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx2)):
            await service.handle_llm_request(ev2, req2)
        self.assertEqual(sha1, _sha256(req2.system_prompt))

    async def test_idle_expired_early_timeout_before_core_load_preserves_prefix_without_blocking_next_refresh(self) -> None:
        service = self.make_service()
        saved1 = await service.save_core_memory_block(
            {
                "label": "规则A",
                "content": "原始规则A",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved1["ok"])

        ctx1 = self.private_ctx("先热身")
        req1 = self.make_req(prompt=ctx1.message_text)
        ev1 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx1.message_text)
        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx1)):
            await service.handle_llm_request(ev1, req1)
        sha1 = _sha256(req1.system_prompt)

        # Add a second core memory block during the idle window (new ID does not hard-invalidate existing block A).
        saved2 = await service.save_core_memory_block(
            {
                "label": "规则B",
                "content": "闲置期间新增规则B",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved2["ok"])

        for k, snap in list(service._frozen_core_memory_cache.items()):
            service._frozen_core_memory_cache[k] = replace(
                snap, last_active_at=snap.last_active_at - 1805.0
            )

        # Turn 2 times out BEFORE _load_static_memory_context (e.g. during feedback).
        ctx2 = self.private_ctx("提前超时")
        req2 = self.make_req(prompt=ctx2.message_text)
        ev2 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx2.message_text)

        async def _slow_feedback(*_args, **_kwargs):
            await asyncio.sleep(5.0)

        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx2)):
            with patch.object(service, "_apply_user_reaction_feedback", new=_slow_feedback):
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(service.handle_llm_request(ev2, req2), timeout=0.3)
        service.ensure_request_prefix_contracts_on_fallback(ev2, req2)

        # Prior valid same-day snapshot is preserved on Turn 2 instead of dropping Layer 2.
        self.assertEqual(sha1, _sha256(req2.system_prompt))
        self.assertIn("原始规则A", req2.system_prompt)

        # Turn 3 succeeds normally -> because Turn 2 did not extend last_active_at, Turn 3 cleanly refreshes to include B.
        ctx3 = self.private_ctx("下一轮正常刷新")
        req3 = self.make_req(prompt=ctx3.message_text)
        ev3 = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str=ctx3.message_text)
        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=ctx3)):
            await service.handle_llm_request(ev3, req3)
        self.assertIn("原始规则A", req3.system_prompt)
        self.assertIn("闲置期间新增规则B", req3.system_prompt)

    async def test_normal_turn_publishes_core_memory_once_without_duplicate_logs_or_marks(self) -> None:
        service = self.make_service({"memory_injection": {"enable_injection_logs": True}})
        saved = await service.save_core_memory_block(
            {
                "label": "唯一记账",
                "content": "每轮只发布和记录一次。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved["ok"])
        core_id = saved["id"]

        marked_calls: list[list[str]] = []
        orig_mark = service._mark_injected_memories

        async def _spy_mark(ids: list[str]) -> None:
            marked_calls.append(list(ids))
            await orig_mark(ids)

        service._mark_injected_memories = _spy_mark  # type: ignore[method-assign]
        ctx = self.private_ctx("聊聊今天的工作")
        req = self.make_req(prompt=ctx.message_text)
        with patch.object(service, "_publish_core_memory_prefix", wraps=service._publish_core_memory_prefix) as pub_spy:
            with patch.object(service.store, "add_injection_log", wraps=service.store.add_injection_log) as log_spy:
                await service.inject_memories(ctx, req, event=SimpleNamespace())
                await service.flush_hook_persistence()

        self.assertEqual(1, pub_spy.call_count)
        self.assertEqual(1, log_spy.call_count)
        self.assertEqual(1, req.system_prompt.count(CORE_MEMORY_PREFIX_HEADER))
        core_mark_hits = [call for call in marked_calls if core_id in call]
        self.assertEqual(1, len(core_mark_hits))

    async def test_telemetry_preserves_turn_memo_until_a_real_core_edit(self) -> None:
        service = self.make_service({"memory_injection": {"enable_injection_logs": True}})
        ctx = self.private_ctx()
        saved = await service.save_core_memory_block(
            {
                "label": "称呼",
                "content": "称呼对方为阿明。",
                "scope": ctx.scope,
                "target_id": ctx.user_id,
                "bot_id": ctx.bot_id,
                "platform": ctx.platform,
                "persona_id": ctx.persona_id,
                "session_id": ctx.session_id,
            }
        )
        self.assertTrue(saved["ok"], saved)
        store = service.store
        core_id = saved["id"]
        counter = service._memory_change_counter()
        revision = await store.memory_revision()
        req = self.make_req()
        token = _TURN_INJECTION_MEMO.set({})
        try:
            await service.inject_memories(ctx, req, event=SimpleNamespace())
            self.assertIn("称呼对方为阿明", req.system_prompt)
            key, snapshot = next(iter(service._frozen_core_memory_cache.items()))
            await service.flush_hook_persistence()
            await store.mark_accessed([core_id])
            record = await store.get_memory(core_id)
            self.assertIsNotNone(record)
            self.assertEqual((1, 1), (record.injection_count, record.access_count))
            self.assertEqual(1, len(await store.recent_injection_logs(session_id=ctx.session_id)))
            self.assertIs(snapshot, service._frozen_core_memory_cache.get(key))
            self.assertEqual(counter, service._memory_change_counter())
            self.assertEqual(revision, await store.memory_revision())
            with (
                patch.object(store, "memory_revision", wraps=store.memory_revision) as read_revision,
                patch.object(service, "core_memories_for_context", wraps=service.core_memories_for_context) as read_core,
            ):
                self.assertEqual(revision, await service._turn_memory_revision(fresh_if_untracked=True))
                self.assertEqual([core_id], [item.id for item in await service._turn_core_memories(ctx)])
                read_revision.assert_not_awaited()
                read_core.assert_not_awaited()

            await store.update_memory_payload(core_id, content="称呼对方为小明。")
            self.assertNotIn(key, service._frozen_core_memory_cache)
            self.assertGreater(service._memory_change_counter(), counter)
            self.assertNotEqual(revision, await service._turn_memory_revision())
            self.assertEqual("称呼对方为小明。", (await service._turn_core_memories(ctx))[0].content)
        finally:
            _TURN_INJECTION_MEMO.reset(token)

    async def test_change_counter_tracks_commits_and_survives_reconnect(self) -> None:
        service = self.make_service()
        store = service.store
        initial = service._memory_change_counter()
        memory_id = await store.insert_memory(MemoryRecord(content="测试版本变更"))
        inserted = service._memory_change_counter()
        self.assertGreater(inserted, initial)

        with store._lock, self.assertRaises(ValueError), store._transaction_sync():
            store._conn.execute("UPDATE memories SET content=? WHERE id=?", ("回滚的内容", memory_id))
            self.assertEqual(inserted, service._memory_change_counter())
            raise ValueError("回滚")
        self.assertEqual(inserted, service._memory_change_counter())

        with store._lock, store._conn:
            store._conn.execute("UPDATE memories SET content=? WHERE id=?", ("提交的内容", memory_id))
        edited = service._memory_change_counter()
        self.assertGreater(edited, inserted)
        await asyncio.to_thread(store._recover_connection_sync)
        reopened = service._memory_change_counter()
        self.assertGreater(reopened, edited)
        await store.mark_injected([memory_id])
        self.assertEqual(reopened, service._memory_change_counter())
        await store.upsert_acl_policy(window_scope="private", window_id="u1", recall_enabled=False)
        self.assertGreater(service._memory_change_counter(), reopened)

    async def test_hard_invalidation_and_empty_core_never_bypassed_by_idle_stale_fallback(self) -> None:
        service = self.make_service()
        saved = await service.save_core_memory_block(
            {
                "label": "敏感边界",
                "content": "删除或过期后严禁残留。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved["ok"])
        core_id = saved["id"]
        ctx = self.private_ctx("初始热身")

        def _warm_and_age() -> None:
            service._store_frozen_core_memory_snapshot(
                ctx,
                max_chars=1200,
                prefix_text=f"{CORE_MEMORY_PREFIX_HEADER}\n<core_memory>敏感边界</core_memory>\n</MemoryCompanion-Core-Memory>",
                core_ids=[core_id],
                core_refs=[{"id": core_id}],
            )
            for k, snap in list(service._frozen_core_memory_cache.items()):
                service._frozen_core_memory_cache[k] = replace(
                    snap, last_active_at=snap.last_active_at - 1805.0
                )

        # 1) /reset hard-invalidates even when allow_idle_stale=True
        _warm_and_age()
        service.mark_window_reset(ctx.session_id)
        self.assertIsNone(
            service._get_frozen_core_memory_snapshot(ctx, max_chars=1200, allow_idle_stale=True)
        )

        # 2) Calendar day rollover hard-invalidates even when allow_idle_stale=True
        _warm_and_age()
        self.assertIsNone(
            service._get_frozen_core_memory_snapshot(
                ctx, max_chars=1200, local_date="2099-01-01", allow_idle_stale=True
            )
        )

        # 3) expires_at (valid_to) expiry hard-invalidates even when allow_idle_stale=True
        _warm_and_age()
        for k, snap in list(service._frozen_core_memory_cache.items()):
            service._frozen_core_memory_cache[k] = replace(snap, expires_at=time.time() - 10.0)
        self.assertIsNone(
            service._get_frozen_core_memory_snapshot(ctx, max_chars=1200, allow_idle_stale=True)
        )

        # 4) Concurrent deletion during Layer 4 retrieval revokes early-published Layer 2 prefix
        service._invalidate_frozen_core_memory_cache()
        req_race = self.make_req(prompt="并发删除测试")
        ev_race = SimpleNamespace()

        async def _delete_during_retrieve(*_args, **_kwargs):
            await service.delete_core_memory_block(core_id)
            return ([], [], {})

        with patch.object(service, "search_context_slots", new=_delete_during_retrieve):
            await service.inject_memories(self.private_ctx("并发删除测试"), req_race, event=ev_race)
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_race.system_prompt)
        self.assertNotIn("删除或过期后严禁残留", req_race.system_prompt)

        # 5) Empty core memory clears leftover prefix on a reused req even if retrieval times out
        req_empty = self.make_req(prompt="清空后超时")
        req_empty.system_prompt = (
            f"你是温柔的陪伴助手。\n\n{CORE_MEMORY_PREFIX_HEADER}\n旧残留\n</MemoryCompanion-Core-Memory>"
        )
        ev_empty = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1", message_str="清空后超时")

        async def _slow_retrieve(*_args, **_kwargs):
            await asyncio.sleep(5.0)
            return ([], [], {})

        with patch.object(service.identity, "resolve_event_context", new=AsyncMock(return_value=self.private_ctx("清空后超时"))):
            with patch.object(service, "search_context_slots", new=_slow_retrieve):
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(service.handle_llm_request(ev_empty, req_empty), timeout=0.3)
        service.ensure_request_prefix_contracts_on_fallback(ev_empty, req_empty)
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_empty.system_prompt)
        self.assertNotIn("旧残留", req_empty.system_prompt)

    async def test_concurrent_delete_and_refreeze_during_retrieval_syncs_system_prompt(self) -> None:
        service = self.make_service({"memory_injection": {"enable_injection_logs": True}})
        saved1 = await service.save_core_memory_block(
            {
                "label": "保留块",
                "content": "继续保留的设定M1",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        saved2 = await service.save_core_memory_block(
            {
                "label": "待删块",
                "content": "并发删除的敏感设定M2",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved1["ok"] and saved2["ok"])
        id1, id2 = saved1["id"], saved2["id"]

        ctx_a = self.private_ctx("请求A并发测试")
        req_a = self.make_req(prompt=ctx_a.message_text)
        ev_a = SimpleNamespace()

        async def _delete_and_refreeze_during_retrieve(*_args, **_kwargs):
            # Delete M2 (evicts old snapshot P1) and immediately run concurrent request B to re-freeze P2=[M1].
            await service.delete_core_memory_block(id2)
            req_b = self.make_req(prompt="并发请求B重冻结")
            with patch.object(service, "search_context_slots", new=AsyncMock(return_value=([], [], {}))):
                await service.inject_memories(self.private_ctx("并发请求B重冻结"), req_b, event=SimpleNamespace())
            return ([], [], {})

        with patch.object(service, "search_context_slots", new=_delete_and_refreeze_during_retrieve):
            await service.inject_memories(ctx_a, req_a, event=ev_a)
            await service.flush_hook_persistence()

        # Request A's system_prompt MUST be synced to P2 ([M1] only), never leaking deleted M2!
        self.assertIn("继续保留的设定M1", req_a.system_prompt)
        self.assertNotIn("并发删除的敏感设定M2", req_a.system_prompt)
        self.assertEqual(1, req_a.system_prompt.count(CORE_MEMORY_PREFIX_HEADER))
        ref_ids = [r["id"] for r in ev_a.memory_companion_injection_state["memory_refs"]]
        self.assertIn(id1, ref_ids)
        self.assertNotIn(id2, ref_ids)

    async def test_non_generation_hard_invalidations_during_retrieval_revoke_early_prefix(self) -> None:
        # 1) expires_at expires mid-retrieval (no _frozen_core_generation bump)
        service = self.make_service()
        saved = await service.save_core_memory_block(
            {
                "label": "短期安排",
                "content": "今晚到期不可残留",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved["ok"])

        async def _expire_mid_retrieve(*_args, **_kwargs):
            for k, snap in list(service._frozen_core_memory_cache.items()):
                service._frozen_core_memory_cache[k] = replace(snap, expires_at=time.time() - 5.0)
            return ([], [], {})

        req_exp = self.make_req(prompt="到期测试")
        with patch.object(service, "search_context_slots", new=_expire_mid_retrieve):
            await service.inject_memories(self.private_ctx("到期测试"), req_exp, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_exp.system_prompt)
        self.assertNotIn("今晚到期不可残留", req_exp.system_prompt)

        # 2) Calendar day rollover mid-retrieval (no _frozen_core_generation bump)
        async def _rollover_day_mid_retrieve(*_args, **_kwargs):
            for k, snap in list(service._frozen_core_memory_cache.items()):
                service._frozen_core_memory_cache[k] = replace(snap, frozen_local_date="2000-01-01")
            return ([], [], {})

        req_day = self.make_req(prompt="跨日测试")
        with patch.object(service, "search_context_slots", new=_rollover_day_mid_retrieve):
            await service.inject_memories(self.private_ctx("跨日测试"), req_day, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_day.system_prompt)

        # 3) source_revision mismatch mid-retrieval (no _frozen_core_generation bump)
        async def _bump_source_rev_mid_retrieve(*_args, **_kwargs):
            for k, snap in list(service._frozen_core_memory_cache.items()):
                service._frozen_core_memory_cache[k] = replace(snap, source_revision=-999)
            return ([], [], {})

        req_rev = self.make_req(prompt="源修订测试")
        with patch.object(service, "search_context_slots", new=_bump_source_rev_mid_retrieve):
            await service.inject_memories(self.private_ctx("源修订测试"), req_rev, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_rev.system_prompt)

        # 4) Hot-reload core_memory.enabled=False mid-retrieval (no _frozen_core_generation bump)
        async def _disable_core_mid_retrieve(*_args, **_kwargs):
            from astrbot_plugin_memory_companion.core.config import ConfigView
            service.config = ConfigView({"core_memory": {"enabled": False}})
            return ([], [], {})

        req_dis = self.make_req(prompt="热关开关测试")
        with patch.object(service, "search_context_slots", new=_disable_core_mid_retrieve):
            await service.inject_memories(self.private_ctx("热关开关测试"), req_dis, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_dis.system_prompt)

    async def _seed_manual_and_auto_core(
        self,
        service: MemoryCompanionService,
        *,
        source_id: str = "auto-src-1",
        source_content: str = "长期偏好：喜欢手冲浅烘咖啡。",
        manual_content: str = "手工核心设定：称呼对方为阿明。",
    ) -> tuple[str, str, str]:
        manual_saved = await service.save_core_memory_block(
            {
                "label": "手工称呼",
                "content": manual_content,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
                "priority": 95,
            },
            auto_distilled=False,
        )
        self.assertTrue(manual_saved["ok"])
        src_rec = MemoryRecord(
            id=source_id,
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
            content=source_content,
            confidence=0.95,
            importance=0.9,
            salience=0.9,
            owner_bot_id="b1",
            metadata={"owner_bot_id": "b1", "persona_id": "p1"},
        )
        await service.store.insert_memory(src_rec)
        stored_src = await service.store.get_memory(source_id)
        assert stored_src is not None
        auto_saved = await service.save_core_memory_block(
            {
                "label": "自动提炼习惯",
                "content": service._core_distill_line(stored_src),
                "scope": "private",
                "target_id": "u1",
                "bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
                "priority": 85,
                "core_source_refs": [memory_ref(stored_src)],
            },
            auto_distilled=True,
        )
        self.assertTrue(auto_saved["ok"], auto_saved)
        return str(manual_saved["id"]), str(auto_saved["id"]), source_id

    async def test_unrelated_writes_after_auto_core_freeze_preserve_snapshot_and_kv_sha256(self) -> None:
        service = self.make_service({"memory_injection": {"enable_injection_logs": True}})
        _, _, source_id = await self._seed_manual_and_auto_core(service)

        req1 = self.make_req(prompt="第一轮聊天")
        await service.inject_memories(self.private_ctx("第一轮聊天"), req1, event=SimpleNamespace())
        await service.flush_hook_persistence()
        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req1.system_prompt)
        self.assertIn("手冲浅烘咖啡", req1.system_prompt)
        self.assertIn("称呼对方为阿明", req1.system_prompt)
        sha1 = _sha256(req1.system_prompt)
        gen_before = service._frozen_core_generation
        counter_before = service._memory_change_counter()
        snaps = list(service._frozen_core_memory_cache.values())
        self.assertEqual(1, len(snaps))
        self.assertEqual((source_id,), snaps[0].source_ids)
        self.assertEqual(1, len(snaps[0].source_fingerprints))

        # Execute unrelated writes across multiple tables & another session.
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:other_user",
            scope="private",
            subject_id="u2",
            object_id="b1",
            content="无关会话的时间线消息",
            metadata={"owner_bot_id": "b1", "persona_id": "p1", "platform": "qq"},
        )
        await service.store.add_injection_log(
            session_id="qq:FriendMessage:other_user",
            scope="private",
            query="其他查询",
            selected_memory_ids=[],
            blocked_reasons=[],
            retrieval_info={},
            injection_chars=0,
            user_id="u2",
            bot_id="b1",
        )
        other_mem = MemoryRecord(
            id="other-session-mem-1",
            memory_type="user_preference",
            subject=EntityRef(kind="user", id="u2", name="路人"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id="qq:FriendMessage:other_user",
            platform="qq",
            visibility="private_pair",
            sayability="direct",
            reality_level="real_user_fact",
            lifecycle="stable_memory",
            content="其他会话用户的普通记忆。",
            owner_bot_id="b1",
            metadata={"owner_bot_id": "b1", "persona_id": "p1"},
        )
        await service.store.insert_memory(other_mem)

        self.assertNotEqual(counter_before, service._memory_change_counter())
        self.assertEqual(gen_before, service._frozen_core_generation)
        cached_after = service._get_frozen_core_memory_snapshot(
            self.private_ctx("第二轮聊天"),
            max_chars=service.config.int("core_memory.max_chars", 1200),
            touch=False,
        )
        self.assertIsNotNone(cached_after)

        req2 = self.make_req(prompt="第二轮聊天")
        await service.inject_memories(self.private_ctx("第二轮聊天"), req2, event=SimpleNamespace())
        await service.flush_hook_persistence()
        self.assertEqual(sha1, _sha256(req2.system_prompt))
        self.assertIn("手冲浅烘咖啡", req2.system_prompt)
        self.assertEqual(gen_before, service._frozen_core_generation)

    async def test_concurrent_unrelated_writes_mid_async_never_drop_core_memory(self) -> None:
        service = self.make_service({"memory_injection": {"enable_injection_logs": True}})
        await self._seed_manual_and_auto_core(service)

        # Baseline SHA without concurrent writes
        req_base = self.make_req(prompt="基线轮")
        await service.inject_memories(self.private_ctx("基线轮"), req_base, event=SimpleNamespace())
        await service.flush_hook_persistence()
        baseline_sha = _sha256(req_base.system_prompt)
        self.assertIn("手冲浅烘咖啡", req_base.system_prompt)

        # Clear cache to force cold-start publish + full async I/O path.
        service._invalidate_frozen_core_memory_cache()
        write_seq = 0

        async def _unrelated_write(tag: str) -> None:
            nonlocal write_seq
            write_seq += 1
            await service.store.add_timeline_event(
                event_type="user_message",
                session_id="qq:FriendMessage:other_concurrent",
                scope="private",
                subject_id="u9",
                object_id="b1",
                content=f"并发无关写入 {tag}-{write_seq}",
                metadata={"owner_bot_id": "b1", "persona_id": "p1", "platform": "qq"},
            )
            await service.store.insert_memory(
                MemoryRecord(
                    id=f"other-conc-mem-{write_seq}",
                    memory_type="observation",
                    subject=EntityRef(kind="user", id="u9", name="并发用户"),
                    object=EntityRef.bot_self("b1"),
                    scope="private",
                    session_id="qq:FriendMessage:other_concurrent",
                    platform="qq",
                    visibility="private_pair",
                    sayability="direct",
                    reality_level="real_user_fact",
                    lifecycle="stable_memory",
                    content=f"并发无关记忆内容 {tag}-{write_seq}",
                    owner_bot_id="b1",
                    metadata={"owner_bot_id": "b1", "persona_id": "p1"},
                )
            )

        orig_get_by_ids = service.store.get_memories_by_ids
        get_by_ids_injected = False

        async def _wrapped_get_by_ids(ids):
            nonlocal get_by_ids_injected
            result = await orig_get_by_ids(ids)
            if not get_by_ids_injected and "auto-src-1" in ids:
                get_by_ids_injected = True
                await _unrelated_write("get_memories_by_ids")
            return result

        orig_validate = service._validate_reply_memory_refs
        validate_injected = False

        async def _wrapped_validate(*args, **kwargs):
            nonlocal validate_injected
            if not validate_injected:
                validate_injected = True
                await _unrelated_write("validate_before")
            # Also inject right inside revision check window by wrapping _turn_memory_revision once
            orig_rev = service._turn_memory_revision
            rev_calls = 0

            async def _wrapped_rev(*r_args, **r_kwargs):
                nonlocal rev_calls
                rev_calls += 1
                res = await orig_rev(*r_args, **r_kwargs)
                if rev_calls == 1:
                    await _unrelated_write("validate_mid")
                return res

            with patch.object(service, "_turn_memory_revision", side_effect=_wrapped_rev):
                return await orig_validate(*args, **kwargs)

        async def _wrapped_search(*_args, **_kwargs):
            await _unrelated_write("search_context_slots")
            return ([], [], {})

        req_conc = self.make_req(prompt="并发写入保护测试")
        with (
            patch.object(service.store, "get_memories_by_ids", side_effect=_wrapped_get_by_ids),
            patch.object(service, "_validate_reply_memory_refs", side_effect=_wrapped_validate),
            patch.object(service, "search_context_slots", side_effect=_wrapped_search),
        ):
            await service.inject_memories(self.private_ctx("并发写入保护测试"), req_conc, event=SimpleNamespace())
            await service.flush_hook_persistence()

        self.assertGreaterEqual(write_seq, 3)
        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_conc.system_prompt)
        self.assertIn("手冲浅烘咖啡", req_conc.system_prompt)
        self.assertIn("称呼对方为阿明", req_conc.system_prompt)
        self.assertEqual(baseline_sha, _sha256(req_conc.system_prompt))

    async def test_mutating_referenced_non_core_source_evicts_auto_block_while_keeping_manual_core(self) -> None:
        for mode in ("delete", "archive", "visibility", "edit", "mid_publish_delete", "mid_retrieval_delete"):
            with self.subTest(mode=mode):
                service = self.make_service()
                _, _, source_id = await self._seed_manual_and_auto_core(
                    service,
                    source_id=f"src-{mode}",
                    source_content=f"敏感自动源内容-{mode}",
                    manual_content="常驻手工核心设定-保留",
                )
                if mode == "mid_publish_delete":
                    orig_get_by_ids = service.store.get_memories_by_ids
                    src_calls = 0
                    mutated = False

                    async def _delete_src_mid_publish(ids):
                        nonlocal src_calls, mutated
                        result = await orig_get_by_ids(ids)
                        # Call 1 is core_memories_for_context; Call 2 is inside _publish_core_memory_prefix.
                        if source_id in ids:
                            src_calls += 1
                            if src_calls == 2 and not mutated:
                                mutated = True
                                await service.store.delete_memory(source_id)
                        return result

                    req2 = self.make_req(prompt="发布期删源")
                    with patch.object(service.store, "get_memories_by_ids", side_effect=_delete_src_mid_publish):
                        await service.inject_memories(self.private_ctx("发布期删源"), req2, event=SimpleNamespace())
                    self.assertTrue(mutated)
                    self.assertNotIn(f"敏感自动源内容-{mode}", req2.system_prompt)
                    self.assertIn("常驻手工核心设定-保留", req2.system_prompt)
                    continue

                req1 = self.make_req(prompt="热身冻结")
                await service.inject_memories(self.private_ctx("热身冻结"), req1, event=SimpleNamespace())
                self.assertIn(f"敏感自动源内容-{mode}", req1.system_prompt)
                self.assertIn("常驻手工核心设定-保留", req1.system_prompt)

                if mode == "delete":
                    self.assertTrue(await service.store.delete_memory(source_id))
                    req2 = self.make_req(prompt="变更后下一轮")
                    await service.inject_memories(self.private_ctx("变更后下一轮"), req2, event=SimpleNamespace())
                elif mode == "archive":
                    self.assertTrue(await service.store.update_memory_lifecycle(source_id, "archived"))
                    req2 = self.make_req(prompt="变更后下一轮")
                    await service.inject_memories(self.private_ctx("变更后下一轮"), req2, event=SimpleNamespace())
                elif mode == "visibility":
                    self.assertTrue(await service.store.update_memory_visibility(source_id, "internal"))
                    req2 = self.make_req(prompt="变更后下一轮")
                    await service.inject_memories(self.private_ctx("变更后下一轮"), req2, event=SimpleNamespace())
                elif mode == "edit":
                    self.assertTrue(
                        await service.store.update_memory_payload(source_id, content="已改写的源内容")
                    )
                    req2 = self.make_req(prompt="变更后下一轮")
                    await service.inject_memories(self.private_ctx("变更后下一轮"), req2, event=SimpleNamespace())
                elif mode == "mid_retrieval_delete":
                    async def _delete_src_mid_search(*_args, **_kwargs):
                        await service.store.delete_memory(source_id)
                        return ([], [], {})

                    req2 = self.make_req(prompt="检索中删源")
                    with patch.object(service, "search_context_slots", side_effect=_delete_src_mid_search):
                        await service.inject_memories(self.private_ctx("检索中删源"), req2, event=SimpleNamespace())

                self.assertNotIn(f"敏感自动源内容-{mode}", req2.system_prompt)
                self.assertIn("常驻手工核心设定-保留", req2.system_prompt)

    async def test_transient_db_read_error_falls_back_to_prior_valid_snapshot(self) -> None:
        service = self.make_service()
        manual_id, _, _ = await self._seed_manual_and_auto_core(service)

        # Warm and freeze valid snapshot on Turn 1.
        req1 = self.make_req(prompt="首轮热身")
        await service.inject_memories(self.private_ctx("首轮热身"), req1, event=SimpleNamespace())
        self.assertIn("手冲浅烘咖啡", req1.system_prompt)
        sha1 = _sha256(req1.system_prompt)

        # Age snapshot past soft idle boundary so Turn 2 attempts DB refresh/verification.
        for k, snap in list(service._frozen_core_memory_cache.items()):
            service._frozen_core_memory_cache[k] = replace(
                snap, last_active_at=snap.last_active_at - 1805.0
            )

        # 1) Transient sqlite3.OperationalError during core load -> falls back to prior_valid_snapshot.
        req_load_err = self.make_req(prompt="加载期锁忙")
        with (
            patch.object(
                service.store,
                "list_core_memories",
                new=AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
            ),
            patch.object(service, "search_context_slots", new=AsyncMock(return_value=([], [], {}))),
        ):
            await service.inject_memories(self.private_ctx("加载期锁忙"), req_load_err, event=SimpleNamespace())
        self.assertEqual(sha1, _sha256(req_load_err.system_prompt))
        self.assertIn("手冲浅烘咖啡", req_load_err.system_prompt)

        # 2) Transient sqlite3.OperationalError inside _publish_core_memory_prefix verification
        #    (get_memories_by_ids) -> falls back to prior_valid_snapshot.
        req_pub_err = self.make_req(prompt="校验期锁忙")
        orig_get_by_ids = service.store.get_memories_by_ids
        call_count = 0

        async def _fail_on_publish_get_by_ids(ids):
            nonlocal call_count
            call_count += 1
            # First call is inside core_memories_for_context; fail on second call inside _publish_core_memory_prefix.
            if call_count >= 2:
                raise sqlite3.OperationalError("database is locked")
            return await orig_get_by_ids(ids)

        with (
            patch.object(service.store, "get_memories_by_ids", side_effect=_fail_on_publish_get_by_ids),
            patch.object(service, "search_context_slots", new=AsyncMock(return_value=([], [], {}))),
        ):
            await service.inject_memories(self.private_ctx("校验期锁忙"), req_pub_err, event=SimpleNamespace())
        self.assertEqual(sha1, _sha256(req_pub_err.system_prompt))

        # 3) Security boundary check: once hard-invalidated (e.g. deletion), transient error MUST NOT resurrect!
        await service.delete_core_memory_block(manual_id)
        req_deleted_err = self.make_req(prompt="删除后锁忙")
        req_deleted_err.system_prompt = (
            f"你是温柔的陪伴助手。\n\n{CORE_MEMORY_PREFIX_HEADER}\n旧缓存\n</MemoryCompanion-Core-Memory>"
        )
        with (
            patch.object(
                service.store,
                "list_core_memories",
                new=AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            await service.inject_memories(self.private_ctx("删除后锁忙"), req_deleted_err, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_deleted_err.system_prompt)

    async def test_explicit_deny_empty_expiry_and_reset_strictly_clear_core_memory(self) -> None:
        from astrbot_plugin_memory_companion.core.config import ConfigView

        service = self.make_service()
        manual_id, auto_id, _ = await self._seed_manual_and_auto_core(service)

        def _req_with_stale_prefix(prompt: str) -> SimpleNamespace:
            req = self.make_req(prompt=prompt)
            req.system_prompt = (
                f"你是温柔的陪伴助手。\n\n{CORE_MEMORY_PREFIX_HEADER}\n旧核心内容\n</MemoryCompanion-Core-Memory>"
            )
            return req

        # Warm valid snapshot first
        req_warm = self.make_req(prompt="热身")
        await service.inject_memories(self.private_ctx("热身"), req_warm, event=SimpleNamespace())
        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_warm.system_prompt)

        # 1) memory_injection.enabled = False
        orig_cfg = service.config
        service.config = ConfigView({"memory_injection": {"enabled": False}, "core_memory": {"enabled": True}})
        req_mi_off = _req_with_stale_prefix("关闭总开关")
        await service.inject_memories(self.private_ctx("关闭总开关"), req_mi_off, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_mi_off.system_prompt)

        # 2) core_memory.enabled = False
        service.config = ConfigView({"memory_injection": {"enabled": True}, "core_memory": {"enabled": False}})
        req_cm_off = _req_with_stale_prefix("关闭核心记忆")
        await service.inject_memories(self.private_ctx("关闭核心记忆"), req_cm_off, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_cm_off.system_prompt)
        service.config = orig_cfg

        # 3) _scope_feature_enabled(ctx, "recall") == False
        req_scope_off = _req_with_stale_prefix("关闭recall")
        with patch.object(service, "_scope_feature_enabled", return_value=False):
            await service.inject_memories(self.private_ctx("关闭recall"), req_scope_off, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_scope_off.system_prompt)

        # 4) P5 gate denial
        req_p5 = _req_with_stale_prefix("P5拒绝")
        with patch.object(
            service,
            "_p5_gate",
            new=AsyncMock(return_value={"ok": False, "state": "denied", "error_code": "p5_blocked"}),
        ):
            await service.inject_memories(self.private_ctx("P5拒绝"), req_p5, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_p5.system_prompt)

        # 5) /reset invalidates and clears stale prefix when core is empty or refreshed
        service.mark_window_reset("qq:FriendMessage:u1")
        self.assertIsNone(
            service._get_frozen_core_memory_snapshot(
                self.private_ctx("reset后"),
                max_chars=service.config.int("core_memory.max_chars", 1200),
                allow_idle_stale=True,
            )
        )

        # 6) Expiry hard-clears
        req_warm2 = self.make_req(prompt="再次热身")
        await service.inject_memories(self.private_ctx("再次热身"), req_warm2, event=SimpleNamespace())
        self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_warm2.system_prompt)
        for k, snap in list(service._frozen_core_memory_cache.items()):
            service._frozen_core_memory_cache[k] = replace(snap, expires_at=time.time() - 10.0)
        self.assertIsNone(
            service._get_frozen_core_memory_snapshot(
                self.private_ctx("过期检查"),
                max_chars=service.config.int("core_memory.max_chars", 1200),
                allow_idle_stale=True,
            )
        )

        # 7) Confirmed empty live core memories strictly clear stale prefix
        await service.delete_core_memory_block(manual_id)
        await service.delete_core_memory_block(auto_id)
        req_empty = _req_with_stale_prefix("空核心记忆")
        await service.inject_memories(self.private_ctx("空核心记忆"), req_empty, event=SimpleNamespace())
        self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_empty.system_prompt)
        self.assertNotIn("旧核心内容", req_empty.system_prompt)

    async def test_group_core_memory_freeze_key_excludes_speaker_and_prevents_oscillation(self) -> None:
        """Group chats share one byte-identical <core_memory> prefix across all speakers; daytime auto-updates flow via tail delta."""
        service = self.make_service()

        def group_ctx(
            user_id: str,
            text: str,
            *,
            subject_person_id: str = "",
            identity_assurance: str = "",
            group_id: str = "group_main",
        ) -> SessionContext:
            return SessionContext(
                session_id=f"qq:GroupMessage:{group_id}",
                scope="group",
                platform="qq",
                group_id=group_id,
                user_id=user_id,
                user_name=f"成员_{user_id}",
                bot_id="bot_1",
                persona_id="persona_1",
                subject_person_id=subject_person_id,
                identity_assurance=identity_assurance,
                message_text=text,
            )

        # 1) Frozen key in group scope excludes user_id / subject_person_id / identity_assurance
        key_a = service._frozen_core_memory_key(
            group_ctx("user_a", "大家好", subject_person_id="person_a", identity_assurance="verified"),
            max_chars=1200,
        )
        key_b = service._frozen_core_memory_key(
            group_ctx("user_b", "晚上好", subject_person_id="person_b", identity_assurance="inferred"),
            max_chars=1200,
        )
        self.assertEqual(key_a, key_b)
        self.assertEqual("group_main", key_a[2])

        # Unnormalized scope (empty or uppercase) with group_id must also resolve to group_id, never user_id
        key_empty_scope_a = service._frozen_core_memory_key(
            SessionContext(
                session_id="qq:GroupMessage:group_main",
                scope="",
                platform="qq",
                group_id="group_main",
                user_id="user_a",
                bot_id="bot_1",
                persona_id="persona_1",
                subject_person_id="person_a",
                identity_assurance="verified",
            ),
            max_chars=1200,
        )
        key_upper_scope_b = service._frozen_core_memory_key(
            SessionContext(
                session_id="qq:GroupMessage:group_main",
                scope="GROUP",
                platform="qq",
                group_id="group_main",
                user_id="user_b",
                bot_id="bot_1",
                persona_id="persona_1",
                subject_person_id="person_b",
                identity_assurance="inferred",
            ),
            max_chars=1200,
        )
        self.assertEqual(key_a, key_empty_scope_a)
        self.assertEqual(key_a, key_upper_scope_b)

        # Different groups remain strictly isolated
        key_other_group = service._frozen_core_memory_key(
            group_ctx("user_a", "大家好", group_id="group_other"),
            max_chars=1200,
        )
        self.assertNotEqual(key_a, key_other_group)

        # Private scope still isolates distinct users / subject bindings
        priv_a = SessionContext(
            session_id="qq:FriendMessage:user_a",
            scope="private",
            platform="qq",
            user_id="user_a",
            bot_id="bot_1",
            persona_id="persona_1",
            subject_person_id="person_a",
            identity_assurance="verified",
        )
        priv_b = SessionContext(
            session_id="qq:FriendMessage:user_a",
            scope="private",
            platform="qq",
            user_id="user_b",
            bot_id="bot_1",
            persona_id="persona_1",
            subject_person_id="person_b",
            identity_assurance="inferred",
        )
        self.assertNotEqual(
            service._frozen_core_memory_key(priv_a, max_chars=1200),
            service._frozen_core_memory_key(priv_b, max_chars=1200),
        )

        # 2) Seed initial group salient memories and auto-distill initial group core memory (v1)
        for idx, text in enumerate(("周三晚八点群里一起联机打副本。", "群内讨论技术问题默认先贴复现步骤。")):
            rec = MemoryRecord(
                id=f"grp-src-{idx}",
                memory_type="fact",
                subject=EntityRef(kind="group", id="group_main", name="主群"),
                object=EntityRef.bot_self("bot_1"),
                scope="group",
                group_id="group_main",
                session_id="qq:GroupMessage:group_main",
                platform="qq",
                visibility="group_public",
                sayability="direct",
                reality_level="real_user_fact",
                lifecycle="stable_memory",
                content=text,
                confidence=0.95,
                importance=0.9,
                salience=0.9,
                owner_bot_id="bot_1",
                metadata={"owner_bot_id": "bot_1", "persona_id": "persona_1"},
            )
            await service.store.insert_memory(rec)
        service.mark_core_distill_dirty("qq:GroupMessage:group_main", reason="summary")
        distill_v1 = await service.auto_distill_core_memory(only_if_dirty=True)
        self.assertEqual("distilled", distill_v1["code"])
        self.assertGreaterEqual(distill_v1["created"], 1)

        # Turn 1 (user_a) freezes v1 into the shared group snapshot
        req_t1 = self.make_req(prompt="今晚还联机吗")
        await service.inject_memories(
            group_ctx("user_a", "今晚还联机吗", subject_person_id="person_a", identity_assurance="verified"),
            req_t1,
            event=SimpleNamespace(),
        )
        baseline_hash = _sha256(req_t1.system_prompt)
        self.assertIn("<core_memory>", req_t1.system_prompt)
        self.assertIn("周三晚八点群里一起联机打副本", req_t1.system_prompt)

        # Mid-day daytime auto-distill update appends a new salient group memory (v2)
        rec_new = MemoryRecord(
            id="grp-src-daytime-v2",
            memory_type="fact",
            subject=EntityRef(kind="group", id="group_main", name="主群"),
            object=EntityRef.bot_self("bot_1"),
            scope="group",
            group_id="group_main",
            session_id="qq:GroupMessage:group_main",
            platform="qq",
            visibility="group_public",
            sayability="direct",
            reality_level="real_user_fact",
            lifecycle="stable_memory",
            content="周六下午两点群里组织线上观影会。",
            confidence=0.96,
            importance=0.92,
            salience=0.95,
            owner_bot_id="bot_1",
            metadata={"owner_bot_id": "bot_1", "persona_id": "persona_1"},
        )
        await service.store.insert_memory(rec_new)
        service.mark_core_distill_dirty("qq:GroupMessage:group_main", reason="summary")
        distill_v2 = await service.auto_distill_core_memory(only_if_dirty=True)
        self.assertEqual("distilled", distill_v2["code"])
        self.assertGreaterEqual(distill_v2["updated"], 1)

        # Alternating speakers (user_b, user_a, user_b, user_a, user_c) MUST produce 0 prefix oscillations
        # while delivering the updated group core memory fact via Zone C <core_memory_delta>.
        speaker_sequence = (
            ("user_b", "person_b", "verified", "这周六有什么群活动？"),
            ("user_a", "person_a", "verified", "我周六下午有空"),
            ("user_b", "person_b", "inferred", "那我也一起参加观影"),
            ("user_a", "person_a", "verified", "记得提前发房间链接"),
            ("user_c", "", "", "新人报道，周末也有活动吗？"),
        )
        for speaker_id, spid, assurance, msg in speaker_sequence:
            req = self.make_req(prompt=msg)
            await service.inject_memories(
                group_ctx(speaker_id, msg, subject_person_id=spid, identity_assurance=assurance),
                req,
                event=SimpleNamespace(),
            )
            self.assertEqual(
                baseline_hash,
                _sha256(req.system_prompt),
                f"Group Layer 2 system_prompt oscillated for speaker={speaker_id}",
            )
            self.assertNotIn("周六下午两点群里组织线上观影会", req.system_prompt)
            tail = "\n".join(getattr(p, "text", str(p)) for p in req.extra_user_content_parts)
            self.assertIn("<core_memory_delta>", tail)
            self.assertIn("周六下午两点群里组织线上观影会", tail)

        # After window reset, updated v2 cleanly merges into static prefix and stays identical across speakers
        service.mark_window_reset("qq:GroupMessage:group_main")
        req_reset_a = self.make_req(prompt="新窗口确认周末安排")
        await service.inject_memories(
            group_ctx("user_a", "新窗口确认周末安排", subject_person_id="person_a"),
            req_reset_a,
            event=SimpleNamespace(),
        )
        req_reset_b = self.make_req(prompt="我也确认一下周末安排")
        await service.inject_memories(
            group_ctx("user_b", "我也确认一下周末安排", subject_person_id="person_b"),
            req_reset_b,
            event=SimpleNamespace(),
        )
        self.assertIn("周六下午两点群里组织线上观影会", req_reset_a.system_prompt)
        self.assertEqual(_sha256(req_reset_a.system_prompt), _sha256(req_reset_b.system_prompt))


if __name__ == "__main__":
    unittest.main()

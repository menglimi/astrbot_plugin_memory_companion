"""Session-level <core_memory> KV-Cache freeze, dirty-queue distill, and zero context.rebased tests."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import hashlib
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


if __name__ == "__main__":
    unittest.main()

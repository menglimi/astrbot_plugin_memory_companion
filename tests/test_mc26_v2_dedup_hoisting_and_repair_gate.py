from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.astrbot_compat import detect_private_companion_request
from core.companion_linkage import CompanionMemoryLinkage, REGISTRY_ATTRIBUTE
from core.config import ConfigView
from core.injection import (
    CORE_MEMORY_PREFIX_HEADER,
    MEMORY_COMPANION_INJECTION_HEADER,
    MEMORY_CONTEXT_RULES_HEADER,
    InjectionComposer,
)
from core.models import EntityRef, MemoryRecord, SearchResult, SessionContext
from core.query_session import (
    bind_query_tool_schema,
    bind_query_tool_v3_schema,
    bind_source_query_v2_schema,
)
from core.service import (
    MemoryCompanionService,
    _RECONSTRUCTION_DYNAMIC_HEADER,
    _RECONSTRUCTION_GUIDANCE_HEADER,
    _RECONSTRUCTION_TURN_GUIDANCE,
)
from core.source_discovery import discover_sources as run_source_discovery


class _FakeTextPart:
    def __init__(self, text: str) -> None:
        self.text = text


class _FakeReq:
    def __init__(self, *, system_prompt: str = "Base persona.", prompt: str = "", func_tool=None) -> None:
        self.system_prompt = system_prompt
        self.prompt = prompt
        self.contexts = []
        self.extra_user_content_parts = []
        self.func_tool = func_tool


class _FakeTool:
    def __init__(self, name: str, handler, parameters=None, module_path="mc.test.main") -> None:
        self.name = name
        self.handler = handler
        self.description = f"{name} desc"
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.handler_module_path = module_path
        self.active = True


class _FakeToolSet:
    def __init__(self, tools) -> None:
        self.tools = list(tools)

    def get_tool(self, name: str):
        return next((item for item in self.tools if item.name == name), None)


class _FakeManager:
    def __init__(self, tools) -> None:
        self.func_list = list(tools)

    def get_func(self, name: str):
        return next((item for item in self.func_list if item.name == name), None)


class _FakeEvent:
    def __init__(self, message_str: str = "你好", *, session_id: str = "qq:FriendMessage:u1") -> None:
        self.message_str = message_str
        self.unified_msg_origin = session_id
        self.message_obj = SimpleNamespace(message_id="msg-1", raw_message={})

    def get_platform_name(self) -> str:
        return "qq"

    def get_group_id(self) -> str:
        return ""

    def get_sender_id(self) -> str:
        return "u1"

    def get_sender_name(self) -> str:
        return "小月"

    def get_self_id(self) -> str:
        return "bot1"


class _FakeRegistry:
    def __init__(self) -> None:
        self.registered = {}

    def register(self, provider_id: str, **kwargs):
        self.registered[provider_id] = kwargs
        return f"reg-{provider_id}"

    def unregister(self, registration_id: str) -> None:
        self.registered.clear()


class _QueuedSummaryProvider:
    def __init__(self, payloads: list[dict]) -> None:
        self.payloads = list(payloads)
        self.calls = []

    async def text_chat(self, *, prompt: str = "", system_prompt: str = "", **_kwargs):
        self.calls.append({"prompt": prompt, "system_prompt": system_prompt})
        payload = self.payloads.pop(0)
        return SimpleNamespace(completion_text=json.dumps(payload, ensure_ascii=False))


def _make_v3_toolset():
    async def wrapper(event, operation="status", parameters=None):
        return ""

    async def discover(event, query="", terms=None, start_at="", end_at="", limit=0):
        return ""

    async def sources(event, action="search", terms=None, start_at="", end_at="", source_ref="", direction="around", cursor="", limit=0, excerpt_offset=0):
        return ""

    async def recall(event, query=""):
        return ""

    async def remember(event, content=""):
        return ""

    async def core_memory(event, action="list"):
        return ""

    tools = [
        _FakeTool("memory_companion_query", wrapper),
        _FakeTool("memory_companion_discover_sources", discover),
        _FakeTool("memory_companion_sources", sources),
        _FakeTool("memory_companion_recall", recall),
        _FakeTool("memory_companion_remember", remember),
        _FakeTool("memory_companion_core_memory", core_memory),
    ]
    manager = _FakeManager(tools)
    assert bind_query_tool_schema(manager, "mc.test.main")
    assert bind_query_tool_v3_schema(manager, "mc.test.main")
    assert bind_source_query_v2_schema(manager, "mc.test.main")
    return _FakeToolSet(tools)


class V2DedupAndLinkageTests(unittest.IsolatedAsyncioTestCase):
    def test_detect_private_companion_request_recognizes_v2_sections_and_context(self) -> None:
        req = _FakeReq(
            system_prompt="Persona\n<companion_v2_context>\n【当前会话关系与状态】\n情绪底色：轻松\n【长期用户画像】\n喜欢红茶\n【最近其他窗口对话】\n刚才聊过猫\n称呼：小月\n</companion_v2_context>",
        )
        req._companion_v2_injected_sections = ["state", "self_timeline", "user_profile", "recent_cross_window", "address_hint"]
        state = detect_private_companion_request(req)
        self.assertTrue(state["has_any"])
        self.assertTrue(state["has_v2"])
        self.assertTrue(state["has_state"])
        self.assertTrue(state["has_self_timeline"])
        self.assertTrue(state["has_user_profile"])
        self.assertTrue(state["has_cross_window"])
        self.assertTrue(state["has_address_hint"])
        self.assertIn("user_profile", state["v2_sections"])

    def test_detect_private_companion_request_accepts_pc33_frozenset_without_context_text(self) -> None:
        canonical = frozenset(
            {
                "role_state",
                "cross_window",
                "person_card",
                "relationship_profile",
                "sent_messages",
                "group_context",
                "external_memory",
                "local_calendar_context",
            }
        )
        req = _FakeReq(system_prompt="Plain persona without XML markers.", prompt="你好")
        req._companion_v2_injected_sections = canonical
        state = detect_private_companion_request(req)
        self.assertTrue(state["has_any"])
        self.assertTrue(state["has_v2"])
        self.assertTrue(state["has_state"])
        self.assertTrue(state["has_self_timeline"])
        self.assertTrue(state["has_user_profile"])
        self.assertTrue(state["has_cross_window"])
        self.assertTrue(state["has_address_hint"])
        self.assertTrue(state["has_group_context"])
        self.assertTrue(state["has_external_memory"])
        self.assertEqual(sorted(canonical), state["v2_sections"])

        # Spot-check individual canonical PC V2 sections in isolation.
        req_person = _FakeReq(system_prompt="Plain")
        req_person._companion_v2_injected_sections = frozenset({"person_card"})
        person_state = detect_private_companion_request(req_person)
        self.assertTrue(person_state["has_user_profile"])
        self.assertFalse(person_state["has_self_timeline"])
        self.assertFalse(person_state["has_group_context"])

        req_group = _FakeReq(system_prompt="Plain")
        req_group._companion_v2_injected_sections = frozenset({"group_context"})
        group_state = detect_private_companion_request(req_group)
        self.assertTrue(group_state["has_group_context"])
        self.assertTrue(group_state["has_v2"])
        self.assertFalse(group_state["has_user_profile"])

    async def test_v2_dedup_suppresses_overlapping_slots_and_cross_window_context(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "memory_injection": {"enabled": True, "enable_injection_logs": False},
                    "private_companion_bridge": {
                        "enabled": True,
                        "dedupe_prompt_context": True,
                        "suppress_self_timeline_when_companion_seen": True,
                        "suppress_user_context_when_companion_seen": True,
                    },
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            try:
                req = _FakeReq(
                    system_prompt="Persona\n<companion_v2_context>\n【当前会话关系与状态】\n</companion_v2_context>",
                    prompt="今天怎么样",
                )
                req._companion_v2_injected_sections = [
                    "state",
                    "self_timeline",
                    "user_profile",
                    "recent_cross_window",
                    "address_hint",
                ]
                state = detect_private_companion_request(req)
                self.assertTrue(service._companion_memory_context_present(state, set()))
                self.assertFalse(service._memory_companion_state_is_passive_only(state))

                self_mem = MemoryRecord(id="m_self", memory_type="persona_life", content="上午喝了咖啡", visibility="bot_self")
                profile_mem = MemoryRecord(id="m_prof", memory_type="user_profile", content="用户喜欢红茶", visibility="private_pair")
                conv_mem = MemoryRecord(id="m_conv", memory_type="conversation_summary", content="昨天一起聊电影", visibility="private_pair")
                slot_map = {
                    "self_timeline": [SearchResult(memory=self_mem, score=0.9, reason="hit")],
                    "user_profile": [SearchResult(memory=profile_mem, score=0.9, reason="hit")],
                    "conversation_summary": [SearchResult(memory=conv_mem, score=0.9, reason="hit")],
                }
                blocked = []
                deduped, _ = service._apply_companion_dedupe(slot_map, state, True, set(), blocked)
                self.assertEqual([], deduped["self_timeline"])
                self.assertEqual([], deduped["user_profile"])
                self.assertEqual(1, len(deduped["conversation_summary"]))
            finally:
                service.close()

    async def test_companion_linkage_handles_model_memory_and_delegates_writes(self) -> None:
        registry = _FakeRegistry()
        bridge_calls = []

        class _FakeBridge:
            async def record_persona_life(self, *, content: str, **kwargs):
                bridge_calls.append(("persona_life", content, kwargs))
                return "mem-life-1"

            async def record_proactive_message(self, *, content: str, **kwargs):
                bridge_calls.append(("proactive_message", content, kwargs))
                return "mem-proactive-1"

            async def record_event(self, *, content: str, **kwargs):
                bridge_calls.append(("event", content, kwargs))
                return "mem-shared-1"

        cfg = ConfigView({
            "memory_injection": {"enabled": True},
            "private_companion_bridge": {
                "enabled": True,
                "dedupe_prompt_context": True,
                "prefer_memory_companion_memory": True,
            },
        })
        plugin = SimpleNamespace(
            context=SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry}),
            service=SimpleNamespace(config=cfg),
            memory_companion=_FakeBridge(),
        )
        linkage = CompanionMemoryLinkage(plugin)
        self.assertTrue(linkage.register())
        entry = registry.registered["memory_companion"]
        self.assertTrue(entry["handles_model_memory"])
        self.assertTrue(callable(entry["write"]))

        r1 = await entry["write"]({
            "kind": "persona_life",
            "memory_id": "life-1",
            "content": "下午去散了步",
            "scope": "private",
            "session_id": "qq:FriendMessage:u1",
            "platform": "qq",
            "tags": ["diary"],
            "metadata": {"source": "diary"},
        })
        r2 = await entry["write"]({
            "kind": "proactive_message",
            "memory_id": "pro-1",
            "content": "晚上记得早点睡",
            "scope": "private",
            "session_id": "qq:FriendMessage:u1",
            "platform": "qq",
        })
        r3 = await entry["write"]({
            "kind": "shared_experience",
            "memory_id": "shr-1",
            "content": "一起听了雨声",
            "scope": "private",
            "session_id": "qq:FriendMessage:u1",
            "platform": "qq",
            "metadata": {"bot_id": "bot1", "user_id": "u1", "source": "together_room"},
        })
        self.assertEqual("mem-life-1", r1)
        self.assertEqual("mem-proactive-1", r2)
        self.assertEqual("mem-shared-1", r3)
        self.assertEqual("private_pair", bridge_calls[2][2]["visibility"])
        self.assertEqual("bot1", bridge_calls[2][2]["subject"]["id"])
        self.assertEqual("u1", bridge_calls[2][2]["object"]["id"])

        # When memory_injection is disabled, handles_model_memory flips to False so V2 falls back to read.
        linkage.unregister()
        cfg.raw["memory_injection"]["enabled"] = False
        self.assertTrue(linkage.register())
        self.assertFalse(registry.registered["memory_companion"]["handles_model_memory"])


class HoistingLayer2KV7AndRepairGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_tail_hoisting_layer2_core_memory_and_empty_context_skip(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "retrieval": {"mode": "basic"},
                    "memory_injection": {"enabled": True, "enable_injection_logs": False},
                    "memory_capture": {"enabled": False},
                    "memory_reconstruction": {"enabled": True},
                    "memory_tools": {"enable_reconstruction_tool": True, "enable_recall_tool": True},
                    "source_semantic": {"enabled": True, "provider_id": "emb-1", "model_revision": "v1", "dimensions": 4},
                    "conversation_memory_advanced": {
                        "low_information_guard_enabled": False,
                        "topic_shift_guard_enabled": False,
                    },
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            try:
                # 1. Core memory hoisted into Layer 2 system_prompt, NOT duplicated in Layer 4,
                #    and empty Layer 4 <MemoryCompanion-Context> is skipped!
                saved = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "platform": "qq",
                        "label": "称呼",
                        "content": "始终称呼用户为小月",
                        "kind": "preference",
                        "priority": 90,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved["ok"])
                core_id = saved["id"]

                req_empty_mem = _FakeReq(func_tool=_make_v3_toolset(), prompt="记得上次吗？")
                ev = _FakeEvent("记得上次吗？")
                await service.handle_llm_request(ev, req_empty_mem)

                # Layer 1 hoisted rules & reconstruction guidance live in system_prompt
                self.assertIn(MEMORY_CONTEXT_RULES_HEADER, req_empty_mem.system_prompt)
                self.assertIn(_RECONSTRUCTION_GUIDANCE_HEADER, req_empty_mem.system_prompt)
                self.assertIn(_RECONSTRUCTION_TURN_GUIDANCE, req_empty_mem.system_prompt)
                # Layer 2 core memory lives in system_prompt
                self.assertIn(CORE_MEMORY_PREFIX_HEADER, req_empty_mem.system_prompt)
                self.assertIn("始终称呼用户为小月", req_empty_mem.system_prompt)
                # Layer 4 tail does NOT emit empty <MemoryCompanion-Context> or repeat static guidance!
                tail_text = "\n".join(getattr(p, "text", str(p)) for p in req_empty_mem.extra_user_content_parts)
                self.assertNotIn(MEMORY_COMPANION_INJECTION_HEADER, tail_text)
                self.assertNotIn("<core_memory>", tail_text)
                self.assertIn(_RECONSTRUCTION_DYNAMIC_HEADER, tail_text)
                self.assertNotIn(_RECONSTRUCTION_TURN_GUIDANCE, tail_text)
                self.assertIn("本轮正常检索已选出", tail_text)
                self.assertTrue(ev.memory_companion_injection_state["injected"])
                self.assertIn(core_id, [r["id"] for r in ev.memory_companion_injection_state["memory_refs"]])

                # Prefix sha256 stays byte-identical on a command turn AND a fallback turn!
                req_cmd = _FakeReq(func_tool=_make_v3_toolset(), prompt="/help")
                await service.handle_llm_request(_FakeEvent("/help"), req_cmd)
                self.assertEqual(
                    hashlib.sha256(req_empty_mem.system_prompt.encode("utf-8")).hexdigest(),
                    hashlib.sha256(req_cmd.system_prompt.encode("utf-8")).hexdigest(),
                )

                req_fallback = _FakeReq(func_tool=_make_v3_toolset(), prompt="timeout")
                service.ensure_request_prefix_contracts_on_fallback(_FakeEvent("timeout"), req_fallback)
                self.assertEqual(
                    hashlib.sha256(req_empty_mem.system_prompt.encode("utf-8")).hexdigest(),
                    hashlib.sha256(req_fallback.system_prompt.encode("utf-8")).hexdigest(),
                )

                # 2. When a real memory IS retrieved, Layer 4 emits slim <MemoryCompanion-Context>
                #    WITHOUT duplicated <instruction>, <current_user_message>, or <core_memory>.
                dyn_mem = MemoryRecord(
                    id="dyn_mem_1",
                    memory_type="user_preference",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    owner_bot_id="bot1",
                    subject=EntityRef(kind="user", id="u1", role="current_sender"),
                    object=EntityRef.bot_self("bot1"),
                    visibility="private_pair",
                    sayability="direct",
                    reality_level="real_user_fact",
                    lifecycle="stable_memory",
                    review_status="auto",
                    content="用户养了一只叫布丁的橘猫，最爱吃三文鱼冻干。",
                    tags=["布丁", "橘猫", "三文鱼"],
                    confidence=0.95,
                    importance=0.9,
                    metadata={"owner_bot_id": "bot1", "persona_id": ""},
                )
                await service.store.insert_memory(dyn_mem)
                req_hit = _FakeReq(func_tool=_make_v3_toolset(), prompt="你还记得我家橘猫布丁平时爱吃什么吗？")
                await service.handle_llm_request(_FakeEvent("你还记得我家橘猫布丁平时爱吃什么吗？"), req_hit)
                hit_tail = "\n".join(getattr(p, "text", str(p)) for p in req_hit.extra_user_content_parts)
                self.assertIn(MEMORY_COMPANION_INJECTION_HEADER, hit_tail)
                self.assertIn("布丁", hit_tail)
                self.assertNotIn("<instruction>", hit_tail)
                self.assertNotIn("<current_user_message>", hit_tail)
                self.assertNotIn("<core_memory>", hit_tail)

                # 3. Deleting core memory invalidates the Layer 2 prefix cache immediately,
                #    even when the caller reuses a previous system_prompt on a command turn.
                deleted = await service.delete_core_memory_block(core_id)
                self.assertTrue(deleted["ok"])
                req_after_del = _FakeReq(func_tool=_make_v3_toolset(), prompt="/help")
                req_after_del.system_prompt = req_empty_mem.system_prompt
                await service.handle_llm_request(_FakeEvent("/help"), req_after_del)
                self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_after_del.system_prompt)

                # 4. Direct store deletion (e.g. panel /memory/delete), scoped clear, and full clear
                #    all invalidate _core_memory_prefix_cache via store.register_invalidation & clear hooks.
                saved2 = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "platform": "qq",
                        "label": "隐私测试",
                        "content": "绝密偏好不可在擦除后残留",
                        "kind": "preference",
                        "priority": 90,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved2["ok"])
                req_warm = _FakeReq(func_tool=_make_v3_toolset(), prompt="你好")
                await service.handle_llm_request(_FakeEvent("你好"), req_warm)
                self.assertIn("绝密偏好不可在擦除后残留", req_warm.system_prompt)

                # Direct store.delete_memory bypasses delete_core_memory_block -> store invalidation clears cache.
                await service.store.delete_memory(saved2["id"])
                req_post_store_del = _FakeReq(func_tool=_make_v3_toolset(), prompt="/help")
                req_post_store_del.system_prompt = req_warm.system_prompt
                service.ensure_request_prefix_contracts_on_fallback(_FakeEvent("/help"), req_post_store_del)
                self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_post_store_del.system_prompt)

                # Re-seed & verify clear_scoped_memory and clear_all_memory_data wipe cache cleanly.
                saved3 = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "platform": "qq",
                        "label": "范围清理测试",
                        "content": "范围清理后不能残留在前缀缓存",
                        "kind": "preference",
                        "priority": 90,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved3["ok"])
                req_warm2 = _FakeReq(func_tool=_make_v3_toolset(), prompt="你好")
                await service.handle_llm_request(_FakeEvent("你好"), req_warm2)
                self.assertIn("范围清理后不能残留在前缀缓存", req_warm2.system_prompt)

                await service.clear_scoped_memory(target_type="private", user_id="u1")
                self.assertEqual({}, service._core_memory_prefix_cache)
                req_post_scoped = _FakeReq(func_tool=_make_v3_toolset(), prompt="/help")
                await service.handle_llm_request(_FakeEvent("/help"), req_post_scoped)
                self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_post_scoped.system_prompt)

                # Seed again & verify clear_all_memory_data wipes cache cleanly.
                saved4 = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "platform": "qq",
                        "label": "全量清库测试",
                        "content": "全量清库后不能残留在前缀缓存",
                        "kind": "preference",
                        "priority": 90,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved4["ok"])
                req_warm3 = _FakeReq(func_tool=_make_v3_toolset(), prompt="你好")
                await service.handle_llm_request(_FakeEvent("你好"), req_warm3)
                self.assertIn("全量清库后不能残留在前缀缓存", req_warm3.system_prompt)

                await service.clear_all_memory_data()
                self.assertEqual({}, service._core_memory_prefix_cache)
                req_post_clear_all = _FakeReq(func_tool=_make_v3_toolset(), prompt="/help")
                service.ensure_request_prefix_contracts_on_fallback(_FakeEvent("/help"), req_post_clear_all)
                self.assertNotIn(CORE_MEMORY_PREFIX_HEADER, req_post_clear_all.system_prompt)
            finally:
                service.close()

    async def test_kv7_tool_discovery_pinned_to_static_config_and_graceful_warming(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "memory_reconstruction": {"enabled": True},
                    "memory_tools": {"enable_reconstruction_tool": True, "enable_recall_tool": True},
                    # Intentionally incomplete provider/dimensions so _source_semantic_build_configuration returns None!
                    "source_semantic": {"enabled": True, "provider_id": "", "model_revision": "", "dimensions": 0},
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            try:
                req_normal = _FakeReq(func_tool=_make_v3_toolset())
                req_partial = _FakeReq(func_tool=_make_v3_toolset())
                ctx_normal = SessionContext(
                    session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="bot1"
                )
                ctx_partial = SessionContext(session_id="", scope="unknown")
                service._apply_static_recall_contract(req_normal, ctx_normal, event=_FakeEvent())
                service._apply_static_recall_contract(req_partial, ctx_partial, event=_FakeEvent())

                names_normal = sorted(t.name for t in req_normal.func_tool.tools)
                names_partial = sorted(t.name for t in req_partial.func_tool.tools)
                self.assertIn("memory_companion_discover_sources", names_normal)
                self.assertEqual(names_normal, names_partial)
                self.assertEqual(
                    ["status", "discover"],
                    req_normal.func_tool.get_tool("memory_companion_query").parameters["properties"]["operation"]["enum"],
                )
                self.assertEqual(
                    ["status", "discover"],
                    req_partial.func_tool.get_tool("memory_companion_query").parameters["properties"]["operation"]["enum"],
                )

                # Calling discover_sources while index config is incomplete returns graceful index_warming!
                ev = _FakeEvent("找一下记录")
                res = await run_source_discovery(service, ev, query="苹果")
                self.assertFalse(res["ok"])
                self.assertEqual("index_warming", res["code"])
                self.assertEqual("unavailable", res["status"])
            finally:
                service.close()

    async def test_pr_e_style_repair_skipped_by_default_when_validation_errors_empty(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "memory_summary": {
                        "enabled": True,
                        "min_events": 1,
                        "trigger_event_count": 1,
                        "max_events_per_summary": 20,
                        "max_retries": 3,
                        "retry_backoff_seconds": 0,
                        "max_calls_per_session_hour": 60,
                    },
                },
                data_dir=Path(td),
                plugin_root=Path(td),
            )
            await service.initialize_database()
            try:
                ctx = SessionContext(
                    session_id="onebot_qq:GroupMessage:g_default",
                    scope="group",
                    platform="onebot_qq",
                    user_id="u_alice",
                    user_name="小思",
                    group_id="g_default",
                    bot_id="b_main",
                    persona_id="persona-main",
                )
                ev_id = await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id=ctx.session_id,
                    scope="group",
                    subject_id=ctx.user_id,
                    object_id=ctx.group_id,
                    content="中午要辗转百来公里，晚上还有个饭局",
                    metadata={
                        "bot_id": "b_main",
                        "owner_bot_id": "b_main",
                        "user_id": "u_alice",
                        "sender_name": "小思",
                        "persona_id": "persona-main",
                    },
                    occurred_at="2026-11-22T10:53:36+08:00",
                )
                provider = _QueuedSummaryProvider(
                    [
                        {
                            "outcome": "memory",
                            "summary": "某人说中午要辗转百来公里，晚上还有个饭局。",
                            "summary_refs": [ev_id],
                            "key_facts": [],
                        },
                        {
                            "outcome": "memory",
                            "summary": "不应被调用的第二轮复修",
                            "summary_refs": [ev_id],
                            "key_facts": [],
                        },
                    ]
                )

                async def attempts(_ctx):
                    return [{"provider": provider, "provider_id": "test", "source": "primary"}]

                service._summary_provider_attempts = attempts
                memory_id = await service.maybe_summarize_session(ctx)
                self.assertTrue(memory_id)
                # Default config MUST make ONLY 1 LLM call (zero 2nd-pass style_repair)!
                self.assertEqual(1, len(provider.calls))
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()

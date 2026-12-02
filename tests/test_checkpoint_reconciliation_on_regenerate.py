from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.capture_runtime import CaptureRuntime
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext, json_loads
from astrbot_plugin_memory_companion.core.service import (
    MemoryCompanionService,
    extract_context_checkpoint_ids,
    extract_explicit_rollback_directive,
    extract_llm_checkpoint_id,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summary_batches import SummarySessionRevisionMismatchError


class _FakeLLMResponse:
    def __init__(self, text: str, *, role: str = "assistant") -> None:
        self.role = role
        self.completion_text = text
        self.tools_call_name = None
        self.tools_call_extra_content = None


class _FakeProviderRequest:
    def __init__(self, prompt: str = "", contexts: list | None = None, *, llm_checkpoint_id: str = "") -> None:
        self.prompt = prompt
        self.system_prompt = ""
        self.contexts = contexts if contexts is not None else []
        self.extra_user_content_parts = []
        self.func_tool = None
        if llm_checkpoint_id:
            self.llm_checkpoint_id = llm_checkpoint_id


class _FakePlain:
    def __init__(self, text: str) -> None:
        self.text = text


_FakePlain.__name__ = "Plain"


class _FakeEvent:
    def __init__(
        self,
        *,
        session_id: str,
        user_id: str = "u-1",
        user_name: str = "Alice",
        message_text: str = "hello",
        message_id: str = "",
        platform: str = "webchat",
        bot_id: str = "bot-1",
        group_id: str = "",
        extras: dict | None = None,
    ) -> None:
        self.unified_msg_origin = session_id
        self.session_id = session_id
        self.message_str = message_text
        self._user_id = user_id
        self._user_name = user_name
        self._bot_id = bot_id
        self._group_id = group_id
        self._platform = platform
        self.extra = dict(extras or {})
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            message=[_FakePlain(message_text)],
            timestamp=None,
            sender=SimpleNamespace(user_id=user_id, nickname=user_name),
            self_id=bot_id,
            group_id=group_id,
            session_id=session_id,
        )

    def get_extra(self, key: str, default=None):
        return self.extra.get(key, default)

    def get_sender_id(self) -> str:
        return self._user_id

    def get_sender_name(self) -> str:
        return self._user_name

    def get_self_id(self) -> str:
        return self._bot_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_platform_name(self) -> str:
        return self._platform

    def get_message_str(self) -> str:
        return self.message_str

    def get_messages(self) -> list:
        return list(self.message_obj.message)


class _SummaryResponse:
    def __init__(self, text: str) -> None:
        self.completion_text = text


def _extract_prompt_event_ids(prompt: str) -> list[str]:
    tail = prompt.split("<untrusted_messages_jsonl>")[-1]
    return re.findall(r'"event_id"\s*:\s*"([^"\n]+)"', tail)


class _BasicSummaryProvider:
    def __init__(self, *, summary_text: str = "用户聊到了晚餐计划和咖啡偏好。", no_memory: bool = False) -> None:
        self.summary_text = summary_text
        self.no_memory = no_memory
        self.calls = 0
        self.seen_event_ids: list[list[str]] = []

    async def text_chat(self, **kwargs):
        self.calls += 1
        event_ids = _extract_prompt_event_ids(kwargs.get("prompt", ""))
        self.seen_event_ids.append(event_ids)
        if self.no_memory:
            return _SummaryResponse(
                json.dumps(
                    {
                        "summary": "",
                        "canonical_summary": "",
                        "summary_refs": event_ids,
                        "key_facts": [],
                        "no_memory": True,
                        "no_memory_reason": "casual_chitchat",
                        "importance": 0.1,
                    },
                    ensure_ascii=False,
                )
            )
        return _SummaryResponse(
            json.dumps(
                {
                    "summary": self.summary_text,
                    "canonical_summary": self.summary_text,
                    "summary_refs": event_ids,
                    "key_facts": [
                        {
                            "fact": "用户提到了晚餐计划。",
                            "refs": event_ids[:1],
                        }
                    ]
                    if event_ids
                    else [],
                    "importance": 0.65,
                },
                ensure_ascii=False,
            )
        )


class _BlockingSummaryProvider:
    """Pauses mid-call so a test can trigger checkpoint rollback while LLM is in flight."""

    def __init__(self, *, summary_text: str = "包含回滚前草稿的总结内容。") -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.summary_text = summary_text
        self.seen_event_ids: list[list[str]] = []

    async def text_chat(self, **kwargs):
        self.calls += 1
        event_ids = _extract_prompt_event_ids(kwargs.get("prompt", ""))
        self.seen_event_ids.append(event_ids)
        self.started.set()
        await self.release.wait()
        return _SummaryResponse(
            json.dumps(
                {
                    "summary": self.summary_text,
                    "canonical_summary": self.summary_text,
                    "summary_refs": event_ids,
                    "key_facts": [
                        {
                            "fact": "用户说过一个稍后被撤回的计划。",
                            "refs": event_ids[:1],
                        }
                    ]
                    if event_ids
                    else [],
                    "assertions": [
                        {
                            "dimension": "food_preference",
                            "subject": "user",
                            "value": "草莓蛋糕",
                            "statement": "用户喜欢草莓蛋糕",
                            "refs": event_ids[:1],
                        }
                    ]
                    if event_ids
                    else [],
                    "importance": 0.7,
                },
                ensure_ascii=False,
            )
        )


class CheckpointReconciliationOnRegenerateTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, config: dict | None = None, *, with_capture_runtime: bool = False):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        base_config = {
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "capture_bot_responses": True,
                "extract_stable_facts": False,
                "record_relationship_edges": False,
                "reliable_sources_enabled": with_capture_runtime,
                "source_capture_enabled": with_capture_runtime,
            },
            "conversation_memory": {
                "enabled": True,
                "capture_private_messages": True,
            },
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 2,
                "max_retries": 2,
                "max_concurrent_calls": 1,
                "call_queue_timeout_seconds": 5,
            },
            "portrait": {
                "daily_dispatch_enabled": False,
            },
        }
        if config:
            for section, values in config.items():
                if isinstance(values, dict) and isinstance(base_config.get(section), dict):
                    base_config[section].update(values)
                else:
                    base_config[section] = values
        service = MemoryCompanionService(
            context=None,
            config=base_config,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        service._background_grace_seconds = 0
        if with_capture_runtime:
            service.capture = CaptureRuntime(service)
        self.addCleanup(service.close)
        return service, Path(temp_dir.name)

    async def _flush_background_tasks(self, service: MemoryCompanionService) -> None:
        daemon_attrs = (
            "_wal_checkpoint_task",
            "_acl_reconcile_task",
            "_lifecycle_task",
            "_portrait_dispatch_task",
            "_summary_recovery_task",
        )
        for _ in range(5):
            daemon_tasks = {getattr(service, attr, None) for attr in daemon_attrs}
            capture_obj = getattr(service, "capture", None)
            if capture_obj is not None:
                daemon_tasks.add(getattr(capture_obj, "task", None))
            pending = [
                task
                for task in list(getattr(service, "_background_tasks", set()) or ())
                if not task.done()
                and task not in daemon_tasks
                and "capture-async" in (task.get_name() or "")
            ]
            if not pending:
                await asyncio.sleep(0)
                break
            await asyncio.gather(*pending, return_exceptions=True)

    def _all_timeline_rows(self, store: MemoryStore, session_id: str) -> list[dict]:
        with store._lock:
            rows = store._conn.execute(
                "SELECT * FROM timeline WHERE session_id=? ORDER BY rowid ASC",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _summary_memories(self, store: MemoryStore, session_id: str) -> list[dict]:
        with store._lock:
            rows = store._conn.execute(
                "SELECT * FROM memories WHERE session_id=? AND memory_type='conversation_summary'",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    async def test_checkpoint_helper_extractors(self) -> None:
        event = _FakeEvent(
            session_id="webchat:FriendMessage:s-helper",
            extras={"llm_checkpoint_id": "cp-alpha"},
        )
        self.assertEqual("cp-alpha", extract_llm_checkpoint_id(event))

        req = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
                {"role": "_checkpoint", "content": {"id": "cp-1"}},
                SimpleNamespace(role="assistant", content="next", _checkpoint_after=SimpleNamespace(id="cp-2")),
                SimpleNamespace(role="_checkpoint", content=SimpleNamespace(id="cp-3")),
            ]
        )
        self.assertEqual(["cp-1", "cp-2", "cp-3"], extract_context_checkpoint_ids(req))
        self.assertIsNone(extract_context_checkpoint_ids(None))
        self.assertEqual([], extract_context_checkpoint_ids(_FakeProviderRequest(contexts=[])))

        rb_event = _FakeEvent(
            session_id="webchat:FriendMessage:s-helper",
            extras={"rollback_checkpoint_id": "cp-2"},
        )
        directive = extract_explicit_rollback_directive(rb_event)
        self.assertIsNotNone(directive)
        self.assertEqual("cp-2", directive["checkpoint_id"])
        self.assertTrue(directive["inclusive"])

    async def test_normal_checkpoint_flow_records_metadata_and_commits_summary(self) -> None:
        service, _ = self.make_service({"memory_summary": {"trigger_event_count": 20}})
        provider = _BasicSummaryProvider(
            summary_text="Alice 晚上想吃加溏心蛋的热腾腾拉面，并准备搭配一杯冰美式解腻。"
        )

        async def attempts(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "test", "provider": provider}]

        service._summary_provider_attempts = attempts
        session_id = "webchat:FriendMessage:s-normal"

        # Turn 1: observer -> llm_request -> llm_response (same turn must never rollback).
        ev1 = _FakeEvent(
            session_id=session_id,
            message_id="m-1",
            message_text="今天晚上我想吃热腾腾的拉面。",
            extras={"llm_checkpoint_id": "cp-1"},
        )
        req1 = _FakeProviderRequest(prompt=ev1.message_str, contexts=[])
        await service.handle_group_message(ev1)
        await service.handle_llm_request(ev1, req1)
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev1, _FakeLLMResponse("听起来很香，打算加溏心蛋吗？"))
        await self._flush_background_tasks(service)

        # Turn 2: contexts includes _checkpoint cp-1, current turn is cp-2.
        ev2 = _FakeEvent(
            session_id=session_id,
            message_id="m-2",
            message_text="对的，再来一杯冰美式。",
            extras={"llm_checkpoint_id": "cp-2"},
        )
        req2 = _FakeProviderRequest(
            prompt=ev2.message_str,
            contexts=[
                {"role": "user", "content": ev1.message_str},
                {"role": "assistant", "content": "听起来很香，打算加溏心蛋吗？"},
                {"role": "_checkpoint", "content": {"id": "cp-1"}},
            ],
        )
        await service.handle_group_message(ev2)
        await service.handle_llm_request(ev2, req2)
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev2, _FakeLLMResponse("拉面配冰美式很解腻。"))
        await self._flush_background_tasks(service)

        self.assertEqual(0, await service.store.get_session_revision(session_id))
        rows = self._all_timeline_rows(service.store, session_id)
        self.assertEqual(4, len(rows))
        self.assertEqual(["cp-1", "cp-1", "cp-2", "cp-2"], [r["llm_checkpoint_id"] for r in rows])
        self.assertTrue(all(r["checkpoint_discarded_at"] == "" for r in rows))
        for row in rows:
            meta = json_loads(row["metadata"], {})
            self.assertEqual(row["llm_checkpoint_id"], meta.get("llm_checkpoint_id"))

        # Summary commits normally and marks all 4 rows summarized.
        ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform="webchat",
            user_id="u-1",
            user_name="Alice",
            bot_id="bot-1",
        )
        memory_id = await service.maybe_summarize_session(ctx, force=True)
        self.assertTrue(memory_id)
        self.assertEqual(1, len(self._summary_memories(service.store, session_id)))
        window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(0, window["total"])

    async def test_reseen_checkpoint_id_trims_tail_and_persists_revision_across_restart(self) -> None:
        service, data_dir = self.make_service()
        session_id = "webchat:FriendMessage:s-reseen"

        # Turn 1 (cp-1)
        ev1 = _FakeEvent(
            session_id=session_id,
            message_id="msg-1",
            message_text="第一轮消息：先定下周三见面。",
            extras={"llm_checkpoint_id": "cp-1"},
        )
        await service.handle_llm_request(ev1, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev1, _FakeLLMResponse("好的，记下周三。"))

        # Turn 2 (cp-2)
        ev2 = _FakeEvent(
            session_id=session_id,
            message_id="msg-2",
            message_text="第二轮旧消息：我想去吃麻辣火锅。",
            extras={"llm_checkpoint_id": "cp-2"},
        )
        await service.handle_llm_request(
            ev2,
            _FakeProviderRequest(
                contexts=[
                    {"role": "user", "content": ev1.message_str},
                    {"role": "assistant", "content": "好的，记下周三。"},
                    {"role": "_checkpoint", "content": {"id": "cp-1"}},
                ]
            ),
        )
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev2, _FakeLLMResponse("麻辣火锅安排上！"))
        await self._flush_background_tasks(service)
        self.assertEqual(0, await service.store.get_session_revision(session_id))

        # Regenerate Turn 2 reusing the SAME llm_checkpoint_id="cp-2" and even same message_id="msg-2".
        ev2_regen = _FakeEvent(
            session_id=session_id,
            message_id="msg-2",
            message_text="第二轮重生成：改成清淡的寿喜烧吧。",
            extras={"llm_checkpoint_id": "cp-2"},
        )
        await service.handle_llm_request(ev2_regen, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev2_regen, _FakeLLMResponse("寿喜烧很暖胃。"))
        await self._flush_background_tasks(service)

        self.assertEqual(1, await service.store.get_session_revision(session_id))
        active_window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        active_contents = [row["content"] for row in active_window["rows"]]
        self.assertEqual(4, active_window["total"])
        self.assertIn("第一轮消息：先定下周三见面。", active_contents)
        self.assertIn("第二轮重生成：改成清淡的寿喜烧吧。", active_contents)
        self.assertIn("寿喜烧很暖胃。", active_contents)
        self.assertNotIn("第二轮旧消息：我想去吃麻辣火锅。", active_contents)
        self.assertNotIn("麻辣火锅安排上！", active_contents)

        all_rows = self._all_timeline_rows(service.store, session_id)
        discarded = [r for r in all_rows if r["checkpoint_discarded_at"]]
        self.assertEqual(2, len(discarded))
        for row in discarded:
            meta = json_loads(row["metadata"], {})
            self.assertTrue(meta.get("discarded_by_checkpoint_rollback"))
            self.assertEqual(1, meta.get("checkpoint_rollback_revision"))

        # Regenerate ONLY the assistant reply for cp-2.
        await service.handle_llm_response(ev2_regen, _FakeLLMResponse("寿喜烧配温泉蛋也很棒！"))
        await self._flush_background_tasks(service)
        self.assertEqual(2, await service.store.get_session_revision(session_id))
        active_window_after_bot_regen = await service.store.unsummarized_timeline_window(
            session_id=session_id, scope="private"
        )
        active_contents_after = [row["content"] for row in active_window_after_bot_regen["rows"]]
        self.assertIn("第二轮重生成：改成清淡的寿喜烧吧。", active_contents_after)
        self.assertIn("寿喜烧配温泉蛋也很棒！", active_contents_after)
        self.assertNotIn("寿喜烧很暖胃。", active_contents_after)

        # Restart safety: reopen SQLite store and verify session_revision & discarded filter persist.
        db_path = service.store.db_path
        service.close()
        reopened = MemoryStore(db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        self.assertEqual(2, await reopened.get_session_revision(session_id))
        reopened_window = await reopened.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(4, reopened_window["total"])
        self.assertNotIn("麻辣火锅安排上！", [r["content"] for r in reopened_window["rows"]])

    async def test_earlier_checkpoint_restored_via_context_trail_and_head_truncation_is_safe(self) -> None:
        service, _ = self.make_service()
        session_id = "webchat:FriendMessage:s-trail"

        async def run_turn(cp: str, msg_id: str, user_text: str, bot_text: str, ctx_cps: list[str]) -> None:
            ev = _FakeEvent(
                session_id=session_id,
                message_id=msg_id,
                message_text=user_text,
                extras={"llm_checkpoint_id": cp},
            )
            contexts = [{"role": "_checkpoint", "content": {"id": cid}} for cid in ctx_cps]
            await service.handle_llm_request(ev, _FakeProviderRequest(contexts=contexts))
            await self._flush_background_tasks(service)
            await service.handle_llm_response(ev, _FakeLLMResponse(bot_text))
            await self._flush_background_tasks(service)

        await run_turn("cp-1", "m1", "第一轮：我住在杭州。", "收到，杭州。", [])
        await run_turn("cp-2", "m2", "第二轮：我养了一只橘猫。", "橘猫很可爱。", ["cp-1"])
        await run_turn("cp-3", "m3", "第三轮：明天要去爬山。", "注意防晒。", ["cp-1", "cp-2"])
        self.assertEqual(0, await service.store.get_session_revision(session_id))

        # Sliding-window HEAD truncation drops cp-1 from contexts while retaining cp-2 and cp-3.
        # This is normal context trimming and MUST NOT trigger a rollback.
        await run_turn("cp-4", "m4", "第四轮：顺便带相机。", "带轻便镜头。", ["cp-2", "cp-3"])
        self.assertEqual(0, await service.store.get_session_revision(session_id))
        self.assertEqual(
            8,
            (await service.store.unsummarized_timeline_window(session_id=session_id, scope="private"))["total"],
        )

        # Now restore back to earlier checkpoint cp-1 (AstrBot truncates contexts after cp-1 and
        # issues a new checkpoint cp-5 for the regenerated turn).
        ev_restore = _FakeEvent(
            session_id=session_id,
            message_id="m5",
            message_text="回到第一轮之后的新方向：周末在家看电影。",
            extras={"llm_checkpoint_id": "cp-5"},
        )
        req_restore = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "第一轮：我住在杭州。"},
                {"role": "assistant", "content": "收到，杭州。"},
                SimpleNamespace(role="_checkpoint", content=SimpleNamespace(id="cp-1")),
            ]
        )
        await service.handle_llm_request(ev_restore, req_restore)
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev_restore, _FakeLLMResponse("看什么类型的电影？"))
        await self._flush_background_tasks(service)

        self.assertEqual(1, await service.store.get_session_revision(session_id))
        window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(4, window["total"])
        kept_cps = sorted(r["llm_checkpoint_id"] for r in window["rows"])
        self.assertEqual(["cp-1", "cp-1", "cp-5", "cp-5"], kept_cps)

        recent = await service.store.recent_timeline(limit=20, scope="private", session_id=session_id)
        self.assertEqual(4, len(recent))
        self.assertNotIn("第二轮：我养了一只橘猫。", [r["content"] for r in recent])

    async def test_explicit_rollback_api_idempotent_and_detaches_pending_batches(self) -> None:
        service, _ = self.make_service()
        session_id = "webchat:FriendMessage:s-explicit"

        id1 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="保留的第一轮消息。",
            metadata={"llm_checkpoint_id": "cp-1", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T01:00:00+00:00",
        )
        id2 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="保留的第一轮回复。",
            metadata={"llm_checkpoint_id": "cp-1", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T01:00:05+00:00",
        )
        id3 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="待回滚的第二轮消息。",
            metadata={"llm_checkpoint_id": "cp-2", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T01:01:00+00:00",
        )
        id4 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="待回滚的第二轮回复。",
            metadata={"llm_checkpoint_id": "cp-2", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T01:01:05+00:00",
        )

        # Batch 1 owns only cp-2 rows -> should close cleanly when cp-2 is rolled back.
        tail_batch_id = await service.store.create_summary_batch(
            session_id, "private", [{"id": id3}, {"id": id4}]
        )
        # Batch 2 owns cp-1 rows -> should stay intact.
        head_batch_id = await service.store.create_summary_batch(
            session_id, "private", [{"id": id1}, {"id": id2}]
        )

        res1 = await service.reconcile_checkpoint_rollback(
            session_id, keep_checkpoint_id="cp-1", reason="webchat_rollback"
        )
        self.assertTrue(res1["rolled_back"])
        self.assertEqual(2, res1["discarded_count"])
        self.assertEqual([id3, id4], res1["discarded_ids"])
        self.assertEqual(0, res1["previous_revision"])
        self.assertEqual(1, res1["session_revision"])
        self.assertIn(tail_batch_id, res1["closed_batch_ids"])

        # Re-running the same rollback is strictly idempotent and does NOT advance revision again.
        res2 = await service.reconcile_checkpoint_rollback(
            session_id, keep_checkpoint_id="cp-1", reason="webchat_rollback"
        )
        self.assertFalse(res2["rolled_back"])
        self.assertEqual(0, res2["discarded_count"])
        self.assertEqual(1, res2["session_revision"])

        tail_batch = await service.store.get_summary_batch(tail_batch_id)
        self.assertEqual("completed", tail_batch["state"])
        self.assertEqual("discarded_by_checkpoint_rollback", tail_batch["last_error"])
        self.assertEqual([], await service.store.summary_batch_rows(tail_batch_id))
        self.assertEqual([id1, id2], [r["id"] for r in await service.store.summary_batch_rows(head_batch_id)])

        # Discarded rows cannot be admitted into a new summary batch.
        with self.assertRaises(ValueError):
            await service.store.create_summary_batch(session_id, "private", [{"id": id3}])

    async def test_in_flight_summary_aborts_cleanly_when_session_rolls_back_mid_run(self) -> None:
        service, _ = self.make_service()
        blocking_provider = _BlockingSummaryProvider()

        async def attempts_blocking(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "blocking", "provider": blocking_provider}]

        service._summary_provider_attempts = attempts_blocking
        session_id = "webchat:FriendMessage:s-inflight"
        ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform="webchat",
            user_id="u-1",
            user_name="Alice",
            bot_id="bot-1",
        )

        e1 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="第一轮有效消息：我最近在学吉他。",
            metadata={"llm_checkpoint_id": "cp-1", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T02:00:00+00:00",
        )
        e2 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="木吉他还是电吉他？",
            metadata={"llm_checkpoint_id": "cp-1", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T02:00:05+00:00",
        )
        e3 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="第二轮将被回滚：我其实最爱草莓蛋糕。",
            metadata={"llm_checkpoint_id": "cp-2", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T02:01:00+00:00",
        )
        e4 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="草莓蛋糕很甜。",
            metadata={"llm_checkpoint_id": "cp-2", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T02:01:05+00:00",
        )

        # Kick off background summarization; wait until LLM call is in flight.
        summary_task = asyncio.create_task(service.maybe_summarize_session(ctx))
        await asyncio.wait_for(blocking_provider.started.wait(), timeout=5.0)

        # Roll back cp-2 while the summarizer is still running!
        rollback_res = await service.reconcile_checkpoint_rollback(
            session_id, checkpoint_id="cp-2", inclusive=True, reason="mid_summary_regenerate"
        )
        self.assertTrue(rollback_res["rolled_back"])
        self.assertEqual([e3, e4], rollback_res["discarded_ids"])
        self.assertEqual(1, rollback_res["session_revision"])

        # Release the summarizer to return its stale draft covering [e1, e2, e3, e4].
        blocking_provider.release.set()
        stale_memory_id = await asyncio.wait_for(summary_task, timeout=5.0)
        self.assertEqual("", stale_memory_id)

        # Zero summary memories or assertions were persisted; zero timeline rows marked summarized!
        self.assertEqual([], self._summary_memories(service.store, session_id))
        with service.store._lock:
            total_memories = service.store._conn.execute(
                "SELECT COUNT(*) FROM memories WHERE session_id=?", (session_id,)
            ).fetchone()[0]
        self.assertEqual(0, total_memories)

        all_rows = {row["id"]: row for row in self._all_timeline_rows(service.store, session_id)}
        self.assertEqual("", all_rows[e1]["summarized_at"])
        self.assertEqual("", all_rows[e2]["summarized_at"])
        self.assertEqual("", all_rows[e3]["summarized_at"])
        self.assertEqual("", all_rows[e4]["summarized_at"])
        self.assertEqual("", all_rows[e1]["checkpoint_discarded_at"])
        self.assertTrue(bool(all_rows[e3]["checkpoint_discarded_at"]))
        self.assertTrue(bool(all_rows[e4]["checkpoint_discarded_at"]))

        # Now run a clean summary pass: it MUST summarize ONLY the surviving [e1, e2] rows!
        fresh_provider = _BasicSummaryProvider(
            summary_text="Alice 提到自己最近在学吉他，双方围绕学木吉他还是电吉他进行了交流。"
        )

        async def attempts_fresh(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "fresh", "provider": fresh_provider}]

        service._summary_provider_attempts = attempts_fresh
        clean_memory_id = await service.maybe_summarize_session(ctx)
        self.assertTrue(clean_memory_id)
        self.assertTrue(fresh_provider.seen_event_ids)
        for batch_ids in fresh_provider.seen_event_ids:
            self.assertEqual([e1, e2], batch_ids)
        memories = self._summary_memories(service.store, session_id)
        self.assertEqual(1, len(memories))
        self.assertIn("吉他", memories[0]["content"])
        self.assertNotIn("草莓蛋糕", memories[0]["content"])

    async def test_finish_summary_batch_atomic_revision_guard_covers_normal_no_memory_and_candidate(self) -> None:
        service, _ = self.make_service()
        session_id = "webchat:FriendMessage:s-atomic"
        ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform="webchat",
            user_id="u-1",
            user_name="Alice",
            bot_id="bot-1",
        )

        e1 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="原子门禁测试消息一。",
            metadata={"llm_checkpoint_id": "cp-a", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T03:00:00+00:00",
        )
        e2 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="原子门禁测试回复一。",
            metadata={"llm_checkpoint_id": "cp-a", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T03:00:05+00:00",
        )

        # Case 1: Normal record commit inside finish_summary_batch aborts atomically on revision mismatch.
        batch_id = await service.store.create_summary_batch(session_id, "private", [{"id": e1}, {"id": e2}])
        reserved = await service.store.reserve_summary_call(
            batch_id, max_calls=2, hourly_limit=10, lease_token="tok-1", expected_session_revision=0
        )
        self.assertTrue(reserved)

        # Simulate TOCTOU rollback right before finish_summary_batch commits.
        await service.store.rollback_session_checkpoint(session_id, checkpoint_id="cp-a", inclusive=True)
        record = MemoryRecord(
            id="mem_stale_atomic",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-1", name="Alice"),
            object=EntityRef(kind="bot", id="bot-1", name="Bot"),
            scope="private",
            session_id=session_id,
            content="不应该落库的过期摘要。",
            owner_bot_id="bot-1",
        )
        with self.assertRaises(SummarySessionRevisionMismatchError) as exc_info:
            await service.store.finish_summary_batch(
                batch_id,
                [e1, e2],
                record=record,
                lease_token="tok-1",
                expected_session_revision=0,
            )
        self.assertEqual(0, exc_info.exception.expected_revision)
        self.assertEqual(1, exc_info.exception.current_revision)
        self.assertEqual([], self._summary_memories(service.store, session_id))
        batch_after = await service.store.get_summary_batch(batch_id)
        self.assertEqual("completed", batch_after["state"])
        self.assertEqual("discarded_by_checkpoint_rollback", batch_after["last_error"])
        self.assertEqual("", batch_after["lease_token"])

        # Case 2: Degraded candidate path (_store_summary_evidence_candidate) catches mismatch cleanly.
        e3 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="候选降级路径测试消息。",
            metadata={"llm_checkpoint_id": "cp-b", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T03:02:00+00:00",
        )
        batch2 = await service.store.create_summary_batch(session_id, "private", [{"id": e3}])
        self.assertTrue(
            await service.store.reserve_summary_call(
                batch2, max_calls=2, hourly_limit=10, lease_token="tok-2", expected_session_revision=1
            )
        )
        await service.store.rollback_session_checkpoint(session_id, checkpoint_id="cp-b", inclusive=True)
        rows2 = [{"id": e3, "content": "候选降级路径测试消息。", "occurred_at": "2026-08-20T03:02:00+00:00"}]
        candidate_mid = await service._store_summary_evidence_candidate(
            ctx,
            batch2,
            rows2,
            {"summary": "过期的降级候选摘要。", "summary_refs": []},
            "missing_refs",
            lease_token="tok-2",
            expected_session_revision=1,
        )
        self.assertEqual("", candidate_mid)
        self.assertEqual([], self._summary_memories(service.store, session_id))

        # Case 3: no_memory path aborts atomically without marking batch as no_memory.
        e4 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="无记忆路径测试消息。",
            metadata={"llm_checkpoint_id": "cp-c", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T03:03:00+00:00",
        )
        batch3 = await service.store.create_summary_batch(session_id, "private", [{"id": e4}])
        self.assertTrue(
            await service.store.reserve_summary_call(
                batch3, max_calls=2, hourly_limit=10, lease_token="tok-3", expected_session_revision=2
            )
        )
        await service.store.rollback_session_checkpoint(session_id, checkpoint_id="cp-c", inclusive=True)
        with self.assertRaises(SummarySessionRevisionMismatchError):
            await service.store.finish_summary_batch(
                batch3,
                [e4],
                no_memory=True,
                reason="chitchat",
                lease_token="tok-3",
                expected_session_revision=2,
            )
        batch3_after = await service.store.get_summary_batch(batch3)
        self.assertNotEqual("no_memory", batch3_after["state"])

    async def test_graceful_noop_when_llm_checkpoint_id_is_absent(self) -> None:
        service, _ = self.make_service({"memory_summary": {"trigger_event_count": 20}})
        provider = _BasicSummaryProvider(
            summary_text="Alice 提到今天天气不错，双方觉得很适合出门散步。"
        )

        async def attempts(*_args, **_kwargs):
            return [{"source": "primary", "provider_id": "test", "provider": provider}]

        service._summary_provider_attempts = attempts
        reconcile_spy = AsyncMock(wraps=service.store.reconcile_checkpoint_state)
        rollback_spy = AsyncMock(wraps=service.store.rollback_session_checkpoint)
        service.store.reconcile_checkpoint_state = reconcile_spy
        service.store.rollback_session_checkpoint = rollback_spy

        session_id = "qq:FriendMessage:s-plain-qq"
        ev1 = _FakeEvent(
            session_id=session_id,
            platform="qq",
            message_id="qq-1",
            message_text="今天天气真不错。",
        )
        await service.handle_group_message(ev1)
        await service.handle_llm_request(ev1, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev1, _FakeLLMResponse("确实很适合出门散步。"))
        await self._flush_background_tasks(service)

        # Zero checkpoint reconciliation/rollback DB work on non-checkpoint platforms.
        reconcile_spy.assert_not_awaited()
        rollback_spy.assert_not_awaited()
        self.assertEqual(0, await service.store.get_session_revision(session_id))
        with service.store._lock:
            rev_row = service.store._conn.execute(
                "SELECT * FROM session_revisions WHERE session_id=?", (session_id,)
            ).fetchone()
        self.assertIsNone(rev_row)

        rows = self._all_timeline_rows(service.store, session_id)
        self.assertEqual(2, len(rows))
        self.assertTrue(all(r["llm_checkpoint_id"] == "" for r in rows))
        self.assertTrue(all(r["checkpoint_discarded_at"] == "" for r in rows))

        ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform="qq",
            user_id="u-1",
            user_name="Alice",
            bot_id="bot-1",
        )
        memory_id = await service.maybe_summarize_session(ctx, force=True)
        self.assertTrue(memory_id)

    async def test_capture_runtime_incoming_attaches_checkpoint_and_handles_regenerate_reuse(self) -> None:
        service, _ = self.make_service(with_capture_runtime=True)
        session_id = "webchat:FriendMessage:s-capture"

        ev1 = _FakeEvent(
            session_id=session_id,
            message_id="wc-100",
            message_text="帮我规划周五的杭州行程。",
            extras={"llm_checkpoint_id": "cp-100"},
        )
        await service.handle_llm_request(ev1, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)

        rows_before = self._all_timeline_rows(service.store, session_id)
        self.assertEqual(1, len(rows_before))
        self.assertEqual("cp-100", rows_before[0]["llm_checkpoint_id"])
        self.assertEqual("", rows_before[0]["checkpoint_discarded_at"])

        # Add a bot reply under cp-100 that will be discarded on regenerate.
        bot_old_id = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="旧的周五行程建议。",
            metadata={"llm_checkpoint_id": "cp-100", "owner_bot_id": "bot-1"},
        )
        self.assertTrue(bot_old_id)

        # WebChat regenerate replays the same user message with a new checkpoint id and rollback hint:
        # CaptureRuntime returns the committed source receipt for wc-100, and handle_llm_request
        # re-attaches cp-101 with restore_active=True while old bot reply stays discarded.
        ev1_regen = _FakeEvent(
            session_id=session_id,
            message_id="wc-100",
            message_text="帮我规划周五的杭州行程。",
            extras={
                "llm_checkpoint_id": "cp-101",
                "rollback_checkpoint_id": "cp-100",
            },
        )
        await service.handle_llm_request(ev1_regen, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)

        self.assertEqual(1, await service.store.get_session_revision(session_id))
        window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(1, window["total"])
        self.assertEqual("cp-101", window["rows"][0]["llm_checkpoint_id"])
        self.assertEqual("", window["rows"][0]["checkpoint_discarded_at"])
        all_rows = {r["id"]: r for r in self._all_timeline_rows(service.store, session_id)}
        self.assertTrue(bool(all_rows[bot_old_id]["checkpoint_discarded_at"]))

        # A subsequent edited turn with a new message_id discards cp-101 and commits cp-102 cleanly.
        ev2_edited = _FakeEvent(
            session_id=session_id,
            message_id="wc-102",
            message_text="改成规划周六的苏州行程。",
            extras={
                "llm_checkpoint_id": "cp-102",
                "rollback_checkpoint_id": "cp-101",
            },
        )
        await service.handle_llm_request(ev2_edited, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)

        self.assertEqual(2, await service.store.get_session_revision(session_id))
        window2 = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(1, window2["total"])
        self.assertEqual("cp-102", window2["rows"][0]["llm_checkpoint_id"])
        self.assertIn("苏州行程", window2["rows"][0]["content"])

    async def test_legacy_database_migration_adds_checkpoint_columns_and_session_revisions(self) -> None:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        db_path = Path(temp_dir.name) / "legacy.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE timeline (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                scope TEXT NOT NULL DEFAULT '',
                subject_id TEXT NOT NULL DEFAULT '',
                object_id TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                metadata TEXT NOT NULL DEFAULT '{}',
                message_id TEXT NOT NULL DEFAULT '',
                dedupe_key TEXT NOT NULL DEFAULT '',
                occurred_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                summarized_at TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO timeline(id, event_type, session_id, scope, subject_id, object_id, content, metadata, occurred_at, created_at)
            VALUES('tl_legacy_1', 'user_message', 'webchat:FriendMessage:s-leg', 'private', 'u1', 'u1', 'legacy row', '{"llm_checkpoint_id":"cp-legacy"}', '2026-08-01T00:00:00+00:00', '2026-08-01T00:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()

        store = MemoryStore(db_path)
        store.initialize()
        self.addCleanup(store.close)
        with store._lock:
            row = store._conn.execute(
                "SELECT llm_checkpoint_id, checkpoint_discarded_at FROM timeline WHERE id='tl_legacy_1'"
            ).fetchone()
            batch_cols = {
                r["name"] for r in store._conn.execute("PRAGMA table_info(summary_batches)").fetchall()
            }
        self.assertEqual("cp-legacy", row["llm_checkpoint_id"])
        self.assertEqual("", row["checkpoint_discarded_at"])
        self.assertIn("leased_session_revision", batch_cols)
        self.assertEqual(0, await store.get_session_revision("webchat:FriendMessage:s-leg"))
        with store._lock:
            plan_rows = store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT rowid FROM timeline "
                "WHERE session_id=? AND COALESCE(checkpoint_discarded_at,'')='' "
                "AND llm_checkpoint_id!='' AND llm_checkpoint_id=?",
                ("webchat:FriendMessage:s-leg", "cp-legacy"),
            ).fetchall()
        plan_text = " ".join(str(r[-1]) for r in plan_rows)
        self.assertIn("idx_timeline_session_checkpoint", plan_text)

    async def test_plugin_main_reconcile_checkpoint_rollback_hook_delegates_cleanly(self) -> None:
        from astrbot_plugin_memory_companion.main import MemoryCompanionPlugin

        service, _ = self.make_service()
        session_id = "webchat:FriendMessage:s-plugin-hook"
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="插件入口测试消息。",
            metadata={"llm_checkpoint_id": "cp-hook-1", "owner_bot_id": "bot-1"},
        )

        plugin = object.__new__(MemoryCompanionPlugin)
        plugin._terminated = False
        plugin._init_failed = False
        plugin.service = service
        service.initialize_database = AsyncMock(return_value=True)

        result = await plugin.reconcile_checkpoint_rollback(
            session_id,
            checkpoint_id="cp-hook-1",
            inclusive=True,
            reason="plugin_hook_test",
        )
        self.assertTrue(result["rolled_back"])
        self.assertEqual(1, result["discarded_count"])
        self.assertEqual(1, result["session_revision"])

        plugin._terminated = True
        unavailable = await plugin.reconcile_checkpoint_rollback(session_id, checkpoint_id="cp-hook-1")
        self.assertFalse(unavailable["rolled_back"])
        self.assertEqual("plugin_unavailable", unavailable["reason"])

    async def test_explicit_rollback_directive_runs_once_across_all_three_hooks_preserving_user_message(self) -> None:
        service, _ = self.make_service({"memory_summary": {"trigger_event_count": 20}})
        session_id = "webchat:FriendMessage:s-directive-once"

        # Seed initial completed turn under cp-1.
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="旧的提问内容。",
            metadata={"llm_checkpoint_id": "cp-1", "message_id": "m-old", "owner_bot_id": "bot-1"},
        )
        await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="旧的回答内容。",
            metadata={"llm_checkpoint_id": "cp-1", "message_id": "m-old", "owner_bot_id": "bot-1"},
        )

        # Single regenerated event with rollback_checkpoint_id == llm_checkpoint_id passes through
        # all 3 lifecycle hooks on the same event object.
        ev = _FakeEvent(
            session_id=session_id,
            message_id="m-new",
            message_text="新的重生成提问。",
            extras={"llm_checkpoint_id": "cp-1", "rollback_checkpoint_id": "cp-1"},
        )
        await service.handle_group_message(ev)
        rev_after_obs = await service.store.get_session_revision(session_id)
        await service.handle_llm_request(ev, _FakeProviderRequest(prompt=ev.message_str, contexts=[]))
        await self._flush_background_tasks(service)
        rev_after_req = await service.store.get_session_revision(session_id)
        await service.handle_llm_response(ev, _FakeLLMResponse("新的重生成回答。"))
        await self._flush_background_tasks(service)
        rev_after_resp = await service.store.get_session_revision(session_id)

        self.assertEqual((1, 1, 1), (rev_after_obs, rev_after_req, rev_after_resp))
        window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(2, window["total"])
        self.assertEqual({"新的重生成提问。", "新的重生成回答。"}, {r["content"] for r in window["rows"]})

        # Direct bot_response regeneration on a fresh event carrying rollback_checkpoint_id == cp-1
        # must preserve the turn's user_message and replace only the prior bot_response.
        ev_bot_only = _FakeEvent(
            session_id=session_id,
            message_id="m-new",
            message_text="新的重生成提问。",
            extras={"llm_checkpoint_id": "cp-1", "rollback_checkpoint_id": "cp-1"},
        )
        await service.handle_llm_response(ev_bot_only, _FakeLLMResponse("第二次重生成回答。"))
        await self._flush_background_tasks(service)
        self.assertEqual(2, await service.store.get_session_revision(session_id))
        window2 = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(2, window2["total"])
        self.assertEqual({"新的重生成提问。", "第二次重生成回答。"}, {r["content"] for r in window2["rows"]})

    async def test_signal_b_preserves_ambient_non_checkpoint_rows_and_nonempty_checkpointless_contexts(self) -> None:
        service, _ = self.make_service({"memory_summary": {"trigger_event_count": 20}})
        session_id = "webchat:FriendMessage:s-signal-b-safe"

        # Turn 1 (cp-1)
        ev1 = _FakeEvent(
            session_id=session_id,
            message_id="sb-1",
            message_text="第一轮：计划去海边。",
            extras={"llm_checkpoint_id": "cp-1"},
        )
        await service.handle_llm_request(ev1, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev1, _FakeLLMResponse("海边很舒服。"))

        # Insert an ambient non-checkpoint row (e.g. proactive or non-LLM observer row) between cp-1 and cp-2.
        ambient_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="非检查点环境消息，不应被误删。",
            metadata={"owner_bot_id": "bot-1"},
        )

        # Normal Turn 2 with contexts=[cp-1]: ambient row MUST survive and revision MUST stay 0!
        ev2 = _FakeEvent(
            session_id=session_id,
            message_id="sb-2",
            message_text="第二轮：带上太阳镜。",
            extras={"llm_checkpoint_id": "cp-2"},
        )
        await service.handle_llm_request(
            ev2,
            _FakeProviderRequest(contexts=[{"role": "_checkpoint", "content": {"id": "cp-1"}}]),
        )
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev2, _FakeLLMResponse("记得涂防晒霜。"))

        self.assertEqual(0, await service.store.get_session_revision(session_id))
        active_ids = {
            r["id"]
            for r in (await service.store.unsummarized_timeline_window(session_id=session_id, scope="private"))["rows"]
        }
        self.assertIn(ambient_id, active_ids)

        # Non-empty req.contexts without _checkpoint markers MUST return None (never wipe history!).
        no_marker_req = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "第二轮：带上太阳镜。"},
                {"role": "assistant", "content": "记得涂防晒霜。"},
            ]
        )
        self.assertIsNone(extract_context_checkpoint_ids(no_marker_req))
        self.assertEqual([], extract_context_checkpoint_ids(_FakeProviderRequest(contexts=[])))

        ev3 = _FakeEvent(
            session_id=session_id,
            message_id="sb-3",
            message_text="第三轮：再带一顶草帽。",
            extras={"llm_checkpoint_id": "cp-3"},
        )
        await service.handle_llm_request(ev3, no_marker_req)
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev3, _FakeLLMResponse("草帽很搭。"))

        self.assertEqual(0, await service.store.get_session_revision(session_id))
        window3 = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(7, window3["total"])
        self.assertIn(ambient_id, {r["id"] for r in window3["rows"]})

        # Actual rollback to cp-1 discards cp-2 & cp-3 but still preserves ambient non-checkpoint row.
        ev4 = _FakeEvent(
            session_id=session_id,
            message_id="sb-4",
            message_text="回退到第一轮后的新方向：改去山里避暑。",
            extras={"llm_checkpoint_id": "cp-4"},
        )
        await service.handle_llm_request(
            ev4,
            _FakeProviderRequest(contexts=[{"role": "_checkpoint", "content": {"id": "cp-1"}}]),
        )
        await self._flush_background_tasks(service)
        self.assertEqual(1, await service.store.get_session_revision(session_id))
        window4 = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        kept_ids = {r["id"] for r in window4["rows"]}
        kept_cps = {r["llm_checkpoint_id"] for r in window4["rows"]}
        self.assertIn(ambient_id, kept_ids)
        self.assertEqual({"", "cp-1", "cp-4"}, kept_cps)

    async def test_reconcile_aborted_summary_batch_uses_pk_lookup_without_timeline_scan(self) -> None:
        service, _ = self.make_service()
        with service.store._lock:
            plan_rows = service.store._conn.execute(
                """
                EXPLAIN QUERY PLAN
                DELETE FROM summary_batch_events
                WHERE batch_id=?
                  AND EXISTS (
                      SELECT 1 FROM timeline t
                      WHERE t.id=summary_batch_events.event_id
                        AND COALESCE(t.checkpoint_discarded_at,'')!=''
                  )
                """,
                ("sb_probe",),
            ).fetchall()
        plan_text = " | ".join(str(r[-1]) for r in plan_rows)
        self.assertIn("idx_summary_batch_events_batch", plan_text)
        self.assertIn("SEARCH t USING", plan_text)
        self.assertNotIn("SCAN timeline", plan_text)

        # Verify discarded-row count uses partial covering index idx_timeline_checkpoint_discarded
        # (and total_events count uses covering PK index) with zero full table scan.
        with service.store._lock:
            discarded_plan = " | ".join(
                str(r[-1])
                for r in service.store._conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM timeline WHERE checkpoint_discarded_at!=''"
                ).fetchall()
            )
            total_plan = " | ".join(
                str(r[-1])
                for r in service.store._conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM timeline"
                ).fetchall()
            )
        self.assertIn("idx_timeline_checkpoint_discarded", discarded_plan)
        self.assertIn("COVERING INDEX", total_plan)

    async def test_clear_scoped_memory_and_clear_all_memory_data_clean_session_revisions(self) -> None:
        service, _ = self.make_service()
        s_p1 = "webchat:FriendMessage:u-p1"
        s_p1_opaque = "webchat:FriendMessage:opaque-session-p1"
        s_p2 = "webchat:FriendMessage:u-p2"
        s_g1 = "webchat:GroupMessage:g-100"

        for sid, scope, uid, obj in (
            (s_p1, "private", "u-p1", "u-p1"),
            (s_p1_opaque, "private", "u-p1", "u-p1"),
            (s_p2, "private", "u-p2", "u-p2"),
            (s_g1, "group", "u-p2", "g-100"),
        ):
            await service.store.add_timeline_event(
                event_type="user_message",
                session_id=sid,
                scope=scope,
                subject_id=uid,
                object_id=obj,
                content=f"hello from {sid}",
                metadata={"llm_checkpoint_id": "cp-init", "owner_bot_id": "bot-1"},
            )
            await service.store.rollback_session_checkpoint(sid, checkpoint_id="cp-init", inclusive=True)

        def revision_sessions() -> set[str]:
            with service.store._lock:
                rows = service.store._conn.execute("SELECT session_id FROM session_revisions").fetchall()
            return {str(r["session_id"]) for r in rows}

        self.assertEqual({s_p1, s_p1_opaque, s_p2, s_g1}, revision_sessions())

        # Scoped private clear removes u-p1 (both standard & opaque timeline-linked session_ids), leaves others.
        await service.store.clear_scoped_memory(target_type="private", user_id="u-p1")
        self.assertEqual({s_p2, s_g1}, revision_sessions())

        # Scoped group_member clear MUST NOT wipe the entire group's session_revisions.
        await service.store.clear_scoped_memory(target_type="group_member", group_id="g-100", user_id="u-p2")
        self.assertEqual({s_p2, s_g1}, revision_sessions())

        # Scoped group clear removes g-100's session_revisions, leaves p2.
        await service.store.clear_scoped_memory(target_type="group", group_id="g-100")
        self.assertEqual({s_p2}, revision_sessions())

        # Full clear_all_memory_data removes all remaining session_revisions.
        await service.store.clear_all_memory_data()
        self.assertEqual(set(), revision_sessions())

    async def test_capture_runtime_same_message_id_edited_body_conflict_falls_back_cleanly(self) -> None:
        service, _ = self.make_service({"memory_summary": {"trigger_event_count": 20}}, with_capture_runtime=True)
        session_id = "webchat:FriendMessage:s-capture-edit"

        ev1 = _FakeEvent(
            session_id=session_id,
            message_id="wc-edit-1",
            message_text="旧消息：我想去杭州玩。",
            extras={"llm_checkpoint_id": "cp-1"},
        )
        await service.handle_llm_request(ev1, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        self.assertEqual(1, (await service.store.unsummarized_timeline_window(session_id=session_id, scope="private"))["total"])

        # Edit keeping the EXACT SAME message_id ("wc-edit-1") with changed body ("苏州")!
        # CaptureRuntime returns status="conflict"; handle_llm_request must clear the conflict receipt
        # so _capture_async persists the edited turn under cp-2 instead of dropping it.
        ev1_edited = _FakeEvent(
            session_id=session_id,
            message_id="wc-edit-1",
            message_text="新消息：改成去苏州逛园林。",
            extras={"llm_checkpoint_id": "cp-2", "rollback_checkpoint_id": "cp-1"},
        )
        await service.handle_llm_request(ev1_edited, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev1_edited, _FakeLLMResponse("苏州拙政园很美。"))
        await self._flush_background_tasks(service)

        self.assertEqual(1, await service.store.get_session_revision(session_id))
        window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertEqual(2, window["total"])
        contents = {r["content"] for r in window["rows"]}
        self.assertIn("新消息：改成去苏州逛园林。", contents)
        self.assertIn("苏州拙政园很美。", contents)
        self.assertTrue(all(r["llm_checkpoint_id"] == "cp-2" for r in window["rows"]))

    async def test_rollback_closes_empty_quarantined_batch_and_excludes_discarded_from_raw_events(self) -> None:
        service, _ = self.make_service()
        session_id = "webchat:FriendMessage:s-quarantine-rb"

        keep_id = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="第一轮保留消息。",
            metadata={"llm_checkpoint_id": "cp-1", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T04:00:00+00:00",
        )
        q1 = await service.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u-1",
            object_id="u-1",
            content="第二轮隔离消息一。",
            metadata={"llm_checkpoint_id": "cp-2", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T04:01:00+00:00",
        )
        q2 = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=session_id,
            scope="private",
            subject_id="bot-1",
            object_id="u-1",
            content="第二轮隔离消息二。",
            metadata={"llm_checkpoint_id": "cp-2", "owner_bot_id": "bot-1"},
            occurred_at="2026-08-20T04:01:05+00:00",
        )
        q_batch_id = await service.store.create_summary_batch(session_id, "private", [{"id": q1}, {"id": q2}])
        await service.store.defer_summary_batch(q_batch_id, "provider_down", quarantine=True, delay=0)

        before_progress = await service.store.summary_progress()
        self.assertEqual(1, before_progress["quarantined_batches"])
        self.assertEqual(2, before_progress["frozen_events"])
        self.assertEqual(3, before_progress["raw_events"])

        res = await service.reconcile_checkpoint_rollback(session_id, checkpoint_id="cp-2", inclusive=True)
        self.assertTrue(res["rolled_back"])
        self.assertIn(q_batch_id, res["closed_batch_ids"])

        q_batch_after = await service.store.get_summary_batch(q_batch_id)
        self.assertEqual("completed", q_batch_after["state"])
        self.assertEqual("discarded_by_checkpoint_rollback", q_batch_after["last_error"])

        after_progress = await service.store.summary_progress()
        self.assertEqual(0, after_progress["quarantined_batches"])
        self.assertEqual(0, after_progress["frozen_events"])
        self.assertEqual(1, after_progress["raw_events"])

        snapshot = await service.store.summary_status_snapshot(max_events=20)
        self.assertEqual(1, snapshot["raw_events"])
        self.assertEqual(1, snapshot["originals"][(session_id, "private")]["total"])
        self.assertEqual([keep_id], [r["id"] for r in snapshot["originals"][(session_id, "private")]["rows"]])

    def test_extract_context_checkpoint_ids_filters_static_begin_dialogs(self) -> None:
        # Static persona begin_dialogs (_no_save=True / _is_begin_dialog=True) alone mean empty live history -> [].
        req_only_begin = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "人设示例提问", "_no_save": True},
                {"role": "assistant", "content": "人设示例回答", "_no_save": True},
                SimpleNamespace(role="user", content="对象示例提问", _is_begin_dialog=True),
                SimpleNamespace(role="assistant", content="对象示例回答", _is_begin_dialog=True),
            ]
        )
        self.assertEqual([], extract_context_checkpoint_ids(req_only_begin))

        # Static begin_dialogs + real live turns without _checkpoint markers -> None (must not falsely clear).
        req_live_no_cp = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "人设示例", "_no_save": True},
                {"role": "user", "content": "真实聊天记录"},
            ]
        )
        self.assertIsNone(extract_context_checkpoint_ids(req_live_no_cp))

        # Static begin_dialogs + real _checkpoint markers -> returns only checkpoint IDs.
        req_with_cp = _FakeProviderRequest(
            contexts=[
                {"role": "user", "content": "人设示例", "_no_save": True},
                {"role": "_checkpoint", "content": {"id": "cp-10"}},
                {"role": "user", "content": "第一轮"},
                {"role": "_checkpoint", "content": {"id": "cp-11"}},
            ]
        )
        self.assertEqual(["cp-10", "cp-11"], extract_context_checkpoint_ids(req_with_cp))

    async def test_signal_b_empty_history_and_begin_dialogs_only_trigger_context_history_cleared(self) -> None:
        service, tmp_dir = self.make_service({"memory_summary": {"trigger_event_count": 20}})
        session_id = "webchat:FriendMessage:s-signal-b-cleared"

        # Turn 1 & Turn 2 establish context_checkpoints_seen=True in session_revisions.
        ev1 = _FakeEvent(
            session_id=session_id,
            message_id="cl-1",
            message_text="第一轮：聊聊旅行计划。",
            extras={"llm_checkpoint_id": "cp-1"},
        )
        await service.handle_llm_request(ev1, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev1, _FakeLLMResponse("想去哪里玩？"))

        ev2 = _FakeEvent(
            session_id=session_id,
            message_id="cl-2",
            message_text="第二轮：打算去青岛。",
            extras={"llm_checkpoint_id": "cp-2"},
        )
        await service.handle_llm_request(
            ev2,
            _FakeProviderRequest(
                contexts=[
                    {"role": "user", "content": "静态人设示例", "_no_save": True},
                    {"role": "_checkpoint", "content": {"id": "cp-1"}},
                    {"role": "user", "content": "第一轮：聊聊旅行计划。"},
                ]
            ),
        )
        await self._flush_background_tasks(service)
        await service.handle_llm_response(ev2, _FakeLLMResponse("青岛海风很舒服。"))
        self.assertTrue(service.store.session_has_context_checkpoints(session_id))

        # Case A: History cleared (only static begin_dialogs remain in req.contexts) and NO checkpoint_id on turn!
        # Signal B must NOT be skipped due to falsy [] or static begin_dialogs masking empty history.
        ev_cleared_no_cp = _FakeEvent(
            session_id=session_id,
            message_id="cl-3",
            message_text="重新开始新话题。",
            extras={},
        )
        await service.handle_llm_request(
            ev_cleared_no_cp,
            _FakeProviderRequest(
                contexts=[
                    {"role": "user", "content": "静态人设示例问", "_no_save": True},
                    {"role": "assistant", "content": "静态人设示例答", "_is_begin_dialog": True},
                ]
            ),
        )
        await self._flush_background_tasks(service)
        self.assertEqual(1, await service.store.get_session_revision(session_id))
        rows_after_a = {r["id"]: r for r in self._all_timeline_rows(service.store, session_id)}
        discarded_a = [r for r in rows_after_a.values() if r["checkpoint_discarded_at"]]
        self.assertEqual(4, len(discarded_a))  # cp-1 user/bot + cp-2 user/bot all discarded

        # Case B: Reopen store (simulate restart) -> context_checkpoints_seen reloads from SQLite;
        # explicit empty contexts=[] still triggers context_history_cleared on new checkpointed turn!
        ev4 = _FakeEvent(
            session_id=session_id,
            message_id="cl-4",
            message_text="重启前的检查点消息。",
            extras={"llm_checkpoint_id": "cp-4"},
        )
        await service.handle_llm_request(ev4, _FakeProviderRequest(contexts=[{"role": "_checkpoint", "content": {"id": "cp-3"}}]))
        await self._flush_background_tasks(service)
        db_path = service.store.db_path
        service.store.close()

        reopened = MemoryStore(db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.session_has_context_checkpoints(session_id))
        service.store = reopened

        ev5 = _FakeEvent(
            session_id=session_id,
            message_id="cl-5",
            message_text="重启后清空历史。",
            extras={},
        )
        await service.handle_llm_request(ev5, _FakeProviderRequest(contexts=[]))
        await self._flush_background_tasks(service)
        self.assertEqual(2, await service.store.get_session_revision(session_id))
        active_window = await service.store.unsummarized_timeline_window(session_id=session_id, scope="private")
        self.assertTrue(all(r["llm_checkpoint_id"] != "cp-4" for r in active_window["rows"]))


if __name__ == "__main__":
    unittest.main()

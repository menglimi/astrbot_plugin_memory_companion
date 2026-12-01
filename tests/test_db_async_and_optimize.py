# -*- coding: utf-8 -*-
"""PR mc-10 regressions: off-loop SQLite for source/watch/role ports + bounded PRAGMA optimize."""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import message_sources, role_input_sources, source_watches
from astrbot_plugin_memory_companion.core.memory_revision import digest, memory_ref
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext, json_dumps
from astrbot_plugin_memory_companion.core.scoped_store import (
    DEFAULT_SQLITE_ANALYSIS_LIMIT as SCOPED_ANALYSIS_LIMIT,
    ScopedStore,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.source_evidence import (
    message_source_version,
    read_context,
    read_context_key,
)
from astrbot_plugin_memory_companion.core.store import (
    DEFAULT_SQLITE_ANALYSIS_LIMIT,
    MemoryStore,
)


def _private_ctx() -> SessionContext:
    return SessionContext(
        scope="private",
        platform="qq",
        user_id="u_async_1",
        group_id="",
        bot_id="bot_async_1",
        persona_id="persona_async_1",
        session_id="qq:FriendMessage:u_async_1",
        message_id="msg_async_1",
    )


class DbAsyncAndOptimizeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _make_service(self) -> tuple[MemoryCompanionService, SessionContext]:
        ctx = _private_ctx()
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={"memory_capture": {"enabled": True, "reliable_sources_enabled": True}},
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        service.identity.resolve_event_context = AsyncMock(return_value=ctx)
        service._p5_gate = AsyncMock(return_value={"ok": True})
        return service, ctx

    async def test_message_sources_and_watches_offload_sqlite_and_keep_loop_responsive(self) -> None:
        service, ctx = await self._make_service()
        try:
            tl_id = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=ctx.session_id,
                scope=ctx.scope,
                subject_id=ctx.user_id,
                object_id=ctx.current_target_id,
                content="今天晚上去散步",
                metadata={
                    "platform": ctx.platform,
                    "owner_bot_id": ctx.bot_id,
                    "persona_id": ctx.persona_id,
                    "message_id": "m_async_tl_1",
                },
            )
            row = (await service.store.get_timeline_by_ids([tl_id]))[tl_id]
            src_version = message_source_version(row)

            rec = MemoryRecord(
                id="mem_async_watch_1",
                memory_type="fact",
                scope=ctx.scope,
                platform=ctx.platform,
                session_id=ctx.session_id,
                owner_bot_id=ctx.bot_id,
                subject=EntityRef(kind="user", id=ctx.user_id, name="小夏"),
                object=EntityRef(kind="bot", id=ctx.bot_id, name="小伴"),
                lifecycle="stable_memory",
                visibility="private_pair",
                content="小夏喜欢晚上去公园散步。",
                metadata={"owner_bot_id": ctx.bot_id, "persona_id": ctx.persona_id},
            ).ensure_defaults()
            await service.store.insert_memory(rec)
            mem_ver = memory_ref(rec)["version"]

            event = SimpleNamespace(
                memory_companion_message_sources={
                    "context": read_context_key(ctx),
                    "refs": [{"id": tl_id, "version": src_version}],
                },
                memory_companion_reply_sources={
                    "context": read_context_key(ctx),
                    "refs": [
                        {
                            "id": "reply_ref_1",
                            "version": "a" * 64,
                            "source_id": tl_id,
                            "source_version": src_version,
                        }
                    ],
                },
            )

            loop_tid = threading.get_ident()
            worker_tids: dict[str, int] = {}

            orig_bind_sync = message_sources._bind_sync
            orig_bind_reply_sync = message_sources._bind_reply_sync
            orig_manage_sync = message_sources._manage_sync
            orig_watch_sync = source_watches._bind_memory_refs_sync

            def _spy_bind(*args, **kwargs):
                worker_tids["message_bind"] = threading.get_ident()
                return orig_bind_sync(*args, **kwargs)

            def _spy_bind_reply(*args, **kwargs):
                worker_tids["message_bind_reply"] = threading.get_ident()
                return orig_bind_reply_sync(*args, **kwargs)

            def _spy_manage(*args, **kwargs):
                worker_tids["message_manage"] = threading.get_ident()
                return orig_manage_sync(*args, **kwargs)

            def _spy_watch(*args, **kwargs):
                worker_tids["source_watch_bind"] = threading.get_ident()
                return orig_watch_sync(*args, **kwargs)

            with (
                patch.object(message_sources, "_bind_sync", side_effect=_spy_bind),
                patch.object(message_sources, "_bind_reply_sync", side_effect=_spy_bind_reply),
                patch.object(message_sources, "_manage_sync", side_effect=_spy_manage),
                patch.object(source_watches, "_bind_memory_refs_sync", side_effect=_spy_watch),
            ):
                # Hold store._lock briefly in a background thread and verify the event loop
                # continues advancing while `message_sources.bind` waits off-loop.
                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold_lock() -> None:
                    with service.store._lock:
                        lock_held.set()
                        release_lock.wait(timeout=3.0)

                holder = threading.Thread(target=_hold_lock, daemon=True)
                holder.start()
                self.assertTrue(lock_held.wait(timeout=2.0))
                try:
                    bind_task = asyncio.create_task(message_sources.bind(service, event, "user:async-test"))
                    await asyncio.sleep(0.05)
                    # Event loop is NOT frozen while bind_task waits on store._lock in worker thread.
                    self.assertFalse(bind_task.done())
                    loop_tick_done = False

                    async def _tick() -> None:
                        nonlocal loop_tick_done
                        await asyncio.sleep(0)
                        loop_tick_done = True

                    await asyncio.wait_for(_tick(), timeout=0.5)
                    self.assertTrue(loop_tick_done)
                finally:
                    release_lock.set()
                    holder.join(timeout=2.0)

                bind_res = await asyncio.wait_for(bind_task, timeout=2.0)
                self.assertEqual("current", bind_res["status"])
                self.assertEqual(1, len(bind_res["items"]))

                reply_res = await message_sources.bind_reply(
                    service, event, [{"id": "reply_ref_1", "version": "a" * 64}], "user:async-test"
                )
                self.assertEqual("current", reply_res["status"])

                watch_res = await source_watches.bind(
                    service,
                    event,
                    [
                        {"id": "reply_ref_1", "version": "a" * 64},
                        {"id": rec.id, "version": mem_ver},
                    ],
                    "user:async-test",
                )
                self.assertEqual("current", watch_res["status"])
                self.assertEqual(2, len(watch_res["items"]))

                withdraw_res = await message_sources.manage(
                    service,
                    event,
                    action="withdraw",
                    operation_id="op-async-withdraw-1",
                    source_ref="timeline:" + tl_id,
                    expected_version=src_version,
                )
                self.assertTrue(withdraw_res["ok"])
                self.assertEqual("committed", withdraw_res["status"])

            for name in ("message_bind", "message_bind_reply", "message_manage", "source_watch_bind"):
                self.assertIn(name, worker_tids)
                self.assertNotEqual(loop_tid, worker_tids[name], f"{name} ran on event loop thread")
        finally:
            service.close()

    async def test_role_input_sources_offload_sqlite_operations(self) -> None:
        service, ctx = await self._make_service()
        try:
            owner = role_input_sources.RoleInputSources(service)
            service._role_input_sources = owner

            scope_dict = {
                "user_id": ctx.user_id,
                "persona_id": ctx.persona_id,
                "platform": ctx.platform,
                "conversation_ref": ctx.session_id,
                "bot_id": ctx.bot_id,
                "group_id": None,
            }
            scope_obj = SimpleNamespace(to_dict=lambda: dict(scope_dict))
            context_obj = SimpleNamespace(scope=scope_obj)
            identity_obj = {"owner_ref": "role-owner-1", "kind": "private"}

            producer = SimpleNamespace(
                extension_api=SimpleNamespace(runtime_scope_for_event=lambda _ev: scope_obj)
            )
            capability = SimpleNamespace(_producer=producer)
            bridge = SimpleNamespace(
                _is_valid_private_companion_capability=lambda cap: cap is capability,
                _producer_capability_from=lambda cap: cap,
            )

            # Seed one captured timeline row + capture_sources + committed receipt
            text = "今晚九点一起听音乐"
            identity = service.capture.identity(ctx, direction="incoming", message=ctx.message_id)
            receipt = await service.capture.submit(
                identity,
                {
                    "body": text,
                    "media": [],
                    "source_message_at": "2026-11-29T12:00:00Z",
                    "observed_at": "2026-11-29T12:00:01Z",
                    "evidence": "observed",
                },
            )
            self.assertEqual("committed", receipt["status"])
            event = SimpleNamespace(message_str=text, _memory_capture_receipt=receipt)

            loop_tid = threading.get_ident()
            tids: dict[str, int] = {}

            orig_save = role_input_sources.RoleSourceSession._save_context
            orig_curr = role_input_sources.RoleSourceSession._current_message_sync
            orig_reg = role_input_sources.RoleSourceSession._register_sync
            orig_load_ctx = role_input_sources.RoleTaskSourceSession._load_context_row_sync

            def _spy_save(sess, *args, **kwargs):
                tids["save_context"] = threading.get_ident()
                return orig_save(sess, *args, **kwargs)

            def _spy_curr(sess, *args, **kwargs):
                tids["current_message"] = threading.get_ident()
                return orig_curr(sess, *args, **kwargs)

            def _spy_reg(sess, *args, **kwargs):
                tids["register"] = threading.get_ident()
                return orig_reg(sess, *args, **kwargs)

            def _spy_load(sess, *args, **kwargs):
                tids["task_resolve_context"] = threading.get_ident()
                return orig_load_ctx(sess, *args, **kwargs)

            with (
                patch.object(role_input_sources.RoleSourceSession, "_save_context", _spy_save),
                patch.object(role_input_sources.RoleSourceSession, "_current_message_sync", _spy_curr),
                patch.object(role_input_sources.RoleSourceSession, "_register_sync", _spy_reg),
                patch.object(role_input_sources.RoleTaskSourceSession, "_load_context_row_sync", _spy_load),
            ):
                session = await owner.open(bridge, event, capability, context_obj, identity_obj)
                current = await session.current_message()
                self.assertIsNotNone(current)
                dep = current["dependency"]

                reg_result = await session.register(
                    context_obj,
                    identity_obj,
                    {
                        "registration_id": "reg-async-1",
                        "target": {"owner_ref": "role-owner-1", "kind": "note"},
                        "dependency": dep,
                    },
                )
                self.assertIsNotNone(reg_result)
                self.assertEqual("reg-async-1", reg_result["registration_id"])

                # Verify RoleTaskSourceSession._resolve_context runs SQLite read off-loop
                # and stays non-blocking on the event loop while store._lock is held.
                ctx_key = session.context_key
                grant = {
                    "scope": dict(scope_dict),
                    "identity": dict(identity_obj),
                    "memory_context": {"owner_ref": owner.owner_ref, "context_key": ctx_key},
                    "attestation": {"ok": True},
                    "consumer": "test-consumer",
                }
                manager = SimpleNamespace(
                    context=lambda _ticket: (context_obj, dict(identity_obj)),
                    prepare_memory=lambda _ticket: grant,
                    guard_memory=lambda _ticket, _c, _i: role_input_sources.nullcontext(),
                )

                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold_lock() -> None:
                    with service.store._lock:
                        lock_held.set()
                        release_lock.wait(timeout=3.0)

                holder = threading.Thread(target=_hold_lock, daemon=True)
                holder.start()
                self.assertTrue(lock_held.wait(timeout=2.0))
                try:
                    task_open = asyncio.create_task(
                        owner.open_task(bridge, capability, manager, "ticket-1")
                    )
                    await asyncio.sleep(0.05)
                    self.assertFalse(task_open.done())
                finally:
                    release_lock.set()
                    holder.join(timeout=2.0)

                task_session = await asyncio.wait_for(task_open, timeout=2.0)
                self.assertTrue(task_session.prepared)
                session.close()
                task_session.close()

            for key in ("save_context", "current_message", "register", "task_resolve_context"):
                self.assertIn(key, tids)
                self.assertNotEqual(loop_tid, tids[key], f"{key} ran on event loop thread")
        finally:
            service.close()

    async def test_pragma_analysis_limit_enforced_before_optimize_in_primary_and_scoped_stores(self) -> None:
        self.assertEqual(400, DEFAULT_SQLITE_ANALYSIS_LIMIT)
        self.assertEqual(400, SCOPED_ANALYSIS_LIMIT)

        store = MemoryStore(self.tmp_dir / "primary.db")
        store.initialize()
        try:
            self.assertEqual(400, int(store._conn.execute("PRAGMA analysis_limit").fetchone()[0]))
            # Reset to 0 manually; optimize_and_shrink must re-apply analysis_limit=400 before PRAGMA optimize.
            with store._lock:
                store._conn.execute("PRAGMA analysis_limit=0")
                self.assertEqual(0, int(store._conn.execute("PRAGMA analysis_limit").fetchone()[0]))
            await store.optimize_and_shrink(transcode_limit=0, run_full_vacuum=False)
            self.assertEqual(400, int(store._conn.execute("PRAGMA analysis_limit").fetchone()[0]))
        finally:
            store.close()

        scoped = ScopedStore(self.tmp_dir / "req041_scoped.db")
        try:
            with scoped._connection() as sconn:
                self.assertEqual(400, int(sconn.execute("PRAGMA analysis_limit").fetchone()[0]))
                sconn.execute("PRAGMA analysis_limit=0")
                self.assertEqual(0, int(sconn.execute("PRAGMA analysis_limit").fetchone()[0]))
            scoped.prune_expired_operations(older_than_seconds=30 * 86400.0, limit=10)
            with scoped._connection() as sconn:
                self.assertEqual(400, int(sconn.execute("PRAGMA analysis_limit").fetchone()[0]))
        finally:
            scoped.close()

    def test_ast_no_direct_sqlite_lock_in_async_source_watch_role_ports(self) -> None:
        for rel in ("core/message_sources.py", "core/source_watches.py", "core/role_input_sources.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.AsyncFunctionDef):
                    continue
                direct_hits: list[tuple[int, str]] = []

                def _walk_body(cur: ast.AST) -> None:
                    if isinstance(cur, ast.FunctionDef):
                        return
                    if isinstance(cur, ast.Attribute) and cur.attr in ("_lock", "_conn", "_transaction_sync"):
                        direct_hits.append((cur.lineno, cur.attr))
                    for child in ast.iter_child_nodes(cur):
                        _walk_body(child)

                for stmt in node.body:
                    _walk_body(stmt)
                self.assertEqual(
                    [],
                    direct_hits,
                    f"{rel}:{node.lineno} async def {node.name} directly touches SQLite lock/conn: {direct_hits}",
                )


if __name__ == "__main__":
    unittest.main()

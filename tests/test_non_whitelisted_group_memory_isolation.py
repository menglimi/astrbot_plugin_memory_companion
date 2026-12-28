"""Regression tests for zero-coupling non-whitelisted group read-only memory isolation."""
from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.capture_runtime import (
    COMPANION_GROUP_ACCESS_ORIGIN_EXTRA,
    COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA,
    is_non_whitelisted_group_read_only_isolated,
)
from astrbot_plugin_memory_companion.core.image_memory import record_image_observation
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion import main as main_module


def _make_sample_png(seed: int = 1) -> bytes:
    try:
        from PIL import Image

        img = Image.new("RGB", (16, 16))
        px = img.load()
        for y in range(16):
            for x in range(16):
                px[x, y] = (
                    (x * 13 + seed * 29) % 256,
                    (y * 17 + seed * 7) % 256,
                    ((x + y) * 11) % 256,
                )
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return f"fake-png-payload-{seed}".encode("utf-8") * 16


class _FakeEvent:
    def __init__(
        self,
        *,
        group_id: str = "g_nonwl_01",
        user_id: str = "u_admin_01",
        user_name: str = "管理员甲",
        bot_id: str = "b_main_01",
        platform: str = "qq",
        message_id: str = "msg_001",
        message_str: str = "你还记得我最喜欢的浅烘手冲咖啡吗？",
        extras: dict[str, object] | None = None,
    ) -> None:
        self._group_id = group_id
        self._user_id = user_id
        self._user_name = user_name
        self._bot_id = bot_id
        self._platform = platform
        self.message_str = message_str
        self.extra: dict[str, object] = dict(extras or {})
        scope_kind = "GroupMessage" if group_id else "FriendMessage"
        target_id = group_id or user_id
        self.unified_msg_origin = f"{platform}:{scope_kind}:{target_id}"
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            group_id=group_id,
            self_id=bot_id,
            sender=SimpleNamespace(user_id=user_id, nickname=user_name, card=user_name),
            message=[SimpleNamespace(text=message_str)],
            timestamp=1766800000,
        )

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._user_id

    def get_sender_name(self) -> str:
        return self._user_name

    def get_self_id(self) -> str:
        return self._bot_id

    def get_platform_name(self) -> str:
        return self._platform

    def get_message_str(self) -> str:
        return self.message_str

    def get_messages(self) -> list[object]:
        return list(self.message_obj.message)

    def get_extra(self, key: str, default: object = None) -> object:
        return self.extra.get(key, default)

    def set_extra(self, key: str, value: object) -> None:
        self.extra[key] = value

    def is_stopped(self) -> bool:
        return False


class _FakeReq:
    def __init__(self, prompt: str = "", extra_parts: list[object] | None = None) -> None:
        self.prompt = prompt
        self.system_prompt = ""
        self.contexts: list[dict[str, object]] = []
        self.extra_user_content_parts: list[object] = list(extra_parts or ())
        self.func_tool = None

    def all_text(self) -> str:
        parts = [self.system_prompt, self.prompt]
        for item in self.extra_user_content_parts:
            parts.append(item if isinstance(item, str) else str(getattr(item, "text", item) or ""))
        return "\n".join(parts)


class NonWhitelistedGroupIsolationHelperTests(unittest.TestCase):
    def test_soft_extra_contract_matrix(self) -> None:
        for origin in (
            "admin_bypass",
            "unmanaged",
            "non_whitelisted",
            " ADMIN_BYPASS ",
            "Unmanaged",
            " NON_WHITELISTED ",
        ):
            ev = _FakeEvent(
                group_id="g_nonwl",
                extras={
                    COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: origin,
                    COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
                },
            )
            self.assertTrue(is_non_whitelisted_group_read_only_isolated(ev, scope="group"))
            self.assertTrue(is_non_whitelisted_group_read_only_isolated(ev))

        # UMO-only group event where get_group_id() is empty must still resolve as group
        ev_umo_only = _FakeEvent(
            group_id="",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "non_whitelisted",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
            },
        )
        ev_umo_only.unified_msg_origin = "qq:GroupMessage:g_umo_only"
        self.assertTrue(is_non_whitelisted_group_read_only_isolated(ev_umo_only))
        self.assertTrue(is_non_whitelisted_group_read_only_isolated(ev_umo_only, scope="group"))

        ev_follow = _FakeEvent(
            group_id="g_nonwl",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "follow_memory_plugin",
            },
        )
        self.assertFalse(is_non_whitelisted_group_read_only_isolated(ev_follow, scope="group"))

        self.assertFalse(is_non_whitelisted_group_read_only_isolated(_FakeEvent(group_id="g_plain"), scope="group"))
        self.assertFalse(
            is_non_whitelisted_group_read_only_isolated(
                _FakeEvent(group_id="g_plain", extras={COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass"}),
                scope="group",
            )
        )
        self.assertFalse(
            is_non_whitelisted_group_read_only_isolated(
                _FakeEvent(
                    group_id="g_plain",
                    extras={COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated"},
                ),
                scope="group",
            )
        )
        self.assertFalse(
            is_non_whitelisted_group_read_only_isolated(
                _FakeEvent(
                    group_id="g_wl",
                    extras={
                        COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "whitelisted",
                        COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
                    },
                ),
                scope="group",
            )
        )
        ev_priv = _FakeEvent(
            group_id="",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
            },
        )
        self.assertFalse(is_non_whitelisted_group_read_only_isolated(ev_priv, scope="private"))
        self.assertFalse(is_non_whitelisted_group_read_only_isolated(ev_priv))


class NonWhitelistedGroupMemoryIsolationServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        config = {
            "startup": {"background_grace_seconds": 0},
            "memory_capture": {"enabled": True, "capture_user_messages": True, "capture_bot_responses": True},
            "conversation_memory": {
                "enabled": True,
                "capture_group_messages": True,
                "group_capture_mode": "all_active",
            },
            "memory_injection": {"enabled": True},
            "retrieval": {"mode": "basic", "embedding_enabled": False},
            "memory_summary": {"enabled": False},
        }
        self.service = MemoryCompanionService(
            context=None,
            config=config,
            plugin_root=ROOT,
            data_dir=self.tmp_dir / "data",
        )
        await self.service.store.insert_memory(
            MemoryRecord(
                id="mem_seed_coffee",
                memory_type="fact",
                subject=EntityRef(kind="user", id="u_admin_01", name="管理员甲"),
                object=EntityRef(kind="bot", id="b_main_01", name="助手"),
                scope="group",
                session_id="qq:GroupMessage:g_home_wl",
                group_id="g_home_wl",
                platform="qq",
                visibility="group_public",
                lifecycle="stable_memory",
                importance=0.9,
                confidence=0.95,
                content="管理员甲最喜欢浅烘埃塞手冲咖啡，尤其偏好耶加雪菲花果香。",
                metadata={"owner_bot_id": "b_main_01"},
            )
        )

    async def asyncTearDown(self) -> None:
        await self.service.aclose()
        self.service.close()
        self._tmp.cleanup()

    async def _drain_background(self) -> None:
        await self.service.flush_hook_persistence()
        await self.service.flush_observation_queues(timeout=3.0)
        capture_tasks = [
            task
            for task in list(getattr(self.service, "_background_tasks", set()) or ())
            if not task.done() and "capture" in str(task.get_name() or "").lower()
        ]
        if capture_tasks:
            await asyncio.wait(capture_tasks, timeout=3.0)
        await self.service.flush_hook_persistence()

    def _group_identity_count(self, group_id: str) -> int:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT COUNT(*) FROM identities WHERE entity_kind = 'group' AND entity_id = ?",
                (group_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def _timeline_count(self, session_id: str) -> int:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT COUNT(*) FROM timeline WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def _group_relationship_count(self, group_id: str) -> int:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT COUNT(*) FROM relationship_edges WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def _group_image_asset_count(self, group_id: str) -> int:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT COUNT(*) FROM memory_image_assets WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def _emotion_event_count(self) -> int:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT COUNT(*) FROM emotion_events"
            ).fetchone()
        return int(row[0]) if row else 0

    def _injection_log_count(self) -> int:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT COUNT(*) FROM injection_logs"
            ).fetchone()
        return int(row[0]) if row else 0

    def _memory_injection_stats(self, memory_id: str) -> tuple[int, str]:
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT injection_count, COALESCE(last_injected_at, '') FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
        if not row:
            return 0, ""
        return int(row[0] or 0), str(row[1] or "")

    def _total_db_changes(self) -> int:
        with self.service.store._lock:
            return int(self.service.store._conn.total_changes)

    async def test_read_only_isolated_preserves_recall_and_skips_writes_and_roster(self) -> None:
        for origin, gid, mid in (
            ("admin_bypass", "g_nonwl_bypass", "m_bypass_1"),
            ("unmanaged", "g_nonwl_unmanaged", "m_unmanaged_1"),
            ("non_whitelisted", "g_nonwl_explicit", "m_explicit_1"),
        ):
            with self.subTest(origin=origin):
                changes_before = self._total_db_changes()
                logs_before = self._injection_log_count()
                inj_count_before, last_inj_before = self._memory_injection_stats("mem_seed_coffee")

                event = _FakeEvent(
                    group_id=gid,
                    message_id=mid,
                    message_str="你记得我以前说过喜欢什么手冲咖啡和耶加雪菲吗？顺便测试一下非白名单群",
                    extras={
                        COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: origin,
                        COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
                    },
                )
                req = _FakeReq(prompt=event.message_str)

                await self.service.handle_group_message(event)
                self.assertIsNone(await self.service.capture.incoming(event))
                with patch.object(
                    self.service.group_roster,
                    "patch_member_from_context",
                    wraps=self.service.group_roster.patch_member_from_context,
                ) as roster_spy:
                    await self.service.handle_llm_request(event, req)
                # Empty-query turn in the same isolated group must also execute zero writes
                empty_event = _FakeEvent(
                    group_id=gid,
                    message_id=f"{mid}_empty",
                    message_str="",
                    extras=dict(event.extra),
                )
                await self.service.handle_llm_request(empty_event, _FakeReq(prompt=""))
                # Direct _compose_memory_injection_core with write_log=True must also execute zero writes
                resolved_ctx = await self.service.identity.resolve_event_context(event)
                await self.service._compose_memory_injection_core(
                    resolved_ctx,
                    req=req,
                    event=event,
                    explicit_query="你记得我以前说过喜欢什么手冲咖啡和耶加雪菲吗？",
                    write_log=True,
                )
                resp = SimpleNamespace(
                    role="assistant",
                    completion_text="当然记得，你最喜欢浅烘埃塞手冲咖啡和耶加雪菲花果香。",
                )
                await self.service.handle_llm_response(event, resp)
                await self._drain_background()

                combined_prompt = req.all_text()
                self.assertIn("耶加雪菲", combined_prompt)
                inj_state = getattr(req, "memory_companion_injection_state", {})
                self.assertTrue(inj_state.get("injected"))
                self.assertIn("mem_seed_coffee", inj_state.get("injected_memory_ids", []))

                self.assertEqual(0, self._timeline_count(event.unified_msg_origin))
                self.assertEqual(0, self._group_identity_count(gid))
                self.assertEqual(0, self._group_relationship_count(gid))
                self.assertEqual(0, roster_spy.call_count)
                self.assertEqual(logs_before, self._injection_log_count())
                self.assertEqual(
                    (inj_count_before, last_inj_before),
                    self._memory_injection_stats("mem_seed_coffee"),
                )
                self.assertEqual(changes_before, self._total_db_changes())

    async def test_follow_memory_plugin_and_absent_extras_preserve_normal_capture_and_recall(self) -> None:
        cases = (
            (
                "follow_memory_plugin",
                "g_nonwl_follow",
                "m_follow_1",
                {
                    COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass",
                    COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "follow_memory_plugin",
                },
            ),
            ("standalone_absent_extras", "g_standalone_01", "m_standalone_1", {}),
        )
        for label, gid, mid, extras in cases:
            with self.subTest(case=label):
                event = _FakeEvent(
                    group_id=gid,
                    message_id=mid,
                    message_str="你记得我以前说过喜欢什么手冲咖啡和耶加雪菲吗？今天也想来一杯",
                    extras=extras,
                )
                req = _FakeReq(prompt=event.message_str)

                await self.service.handle_group_message(event)
                with patch.object(
                    self.service.group_roster,
                    "patch_member_from_context",
                    wraps=self.service.group_roster.patch_member_from_context,
                ) as roster_spy:
                    await self.service.handle_llm_request(event, req)
                resp = SimpleNamespace(
                    role="assistant",
                    completion_text="当然记得，你一直偏爱耶加雪菲浅烘手冲。",
                )
                await self.service.handle_llm_response(event, resp)
                await self._drain_background()

                self.assertIn("耶加雪菲", req.all_text())
                inj_state = getattr(req, "memory_companion_injection_state", {})
                self.assertTrue(inj_state.get("injected"))
                self.assertIn("mem_seed_coffee", inj_state.get("injected_memory_ids", []))
                self.assertGreaterEqual(self._timeline_count(event.unified_msg_origin), 2)
                self.assertGreaterEqual(self._group_identity_count(gid), 1)
                self.assertEqual(1, roster_spy.call_count)

    async def test_plugin_hooks_and_write_tools_enforce_read_only_isolation(self) -> None:
        plugin = main_module.MemoryCompanionPlugin.__new__(main_module.MemoryCompanionPlugin)
        plugin._terminated = False
        plugin._init_failed = False
        plugin.service = self.service

        ro_event = _FakeEvent(
            group_id="g_tool_nonwl",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
            },
        )

        plugin.service.initialize_database = AsyncMock(return_value=True)
        plugin.service.handle_group_message = AsyncMock()
        plugin.service.handle_llm_response = AsyncMock()
        await plugin.on_group_message(ro_event)
        await plugin.on_llm_response(ro_event, SimpleNamespace(role="assistant", completion_text="ok"))
        plugin.service.handle_group_message.assert_not_awaited()
        plugin.service.handle_llm_response.assert_not_awaited()

        remember_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_remember_tool(
                plugin, ro_event, content="临时测试记住这句话"
            )
        )
        self.assertFalse(remember_res["ok"])
        self.assertEqual("non_whitelisted_group_read_only", remember_res["code"])

        note_create_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_note_tool(
                plugin, ro_event, action="create", title="测试", content="内容"
            )
        )
        self.assertFalse(note_create_res["ok"])
        self.assertEqual("non_whitelisted_group_read_only", note_create_res["code"])

        core_set_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_core_memory_tool(
                plugin, ro_event, action="set", label="k", content="v"
            )
        )
        self.assertFalse(core_set_res["ok"])
        self.assertEqual("non_whitelisted_group_read_only", core_set_res["code"])

        weight_set_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_person_weight_tool(
                plugin, ro_event, action="set", weight=80, user_explicitly_requested=True
            )
        )
        self.assertFalse(weight_set_res["ok"])
        self.assertEqual("non_whitelisted_group_read_only", weight_set_res["code"])

        correct_apply_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_correct_tool(
                plugin, ro_event, mode="apply", plan_token="tok_1"
            )
        )
        self.assertFalse(correct_apply_res["ok"])
        self.assertEqual("non_whitelisted_group_read_only", correct_apply_res["code"])

        # Defense-in-depth: any non-preview correction mode is blocked
        correct_other_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_correct_tool(
                plugin, ro_event, mode="force_apply", plan_token="tok_1"
            )
        )
        self.assertFalse(correct_other_res["ok"])
        self.assertEqual("non_whitelisted_group_read_only", correct_other_res["code"])

        # UMO-only group event (get_group_id() == "") must be blocked at BOTH main.py and service layers
        umo_ro_event = _FakeEvent(
            group_id="",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "non_whitelisted",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
            },
        )
        umo_ro_event.unified_msg_origin = "qq:GroupMessage:g_tool_umo_only"

        umo_remember = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_remember_tool(
                plugin, umo_ro_event, content="不应写入"
            )
        )
        self.assertFalse(umo_remember["ok"])
        self.assertEqual("non_whitelisted_group_read_only", umo_remember["code"])

        for label, coro in (
            ("tool_remember", self.service.tool_remember(umo_ro_event, "直调不应写入")),
            ("tool_correct_apply", self.service.tool_correct_memory(umo_ro_event, mode="apply", plan_token="t")),
            ("tool_core_set", self.service.tool_core_memory(umo_ro_event, action="set", label="k", content="v")),
            (
                "tool_weight_set",
                self.service.tool_person_weight(
                    umo_ro_event, action="set", weight=10, user_request_confirmed=True
                ),
            ),
            ("tool_note_create", self.service.tool_note_create(umo_ro_event, "标题", "内容")),
            ("tool_note_delete", self.service.tool_note_delete(umo_ro_event, "mem_1")),
        ):
            with self.subTest(direct_service=label):
                res = await coro
                self.assertFalse(res["ok"])
                self.assertEqual("non_whitelisted_group_read_only", res["code"])

        # Hermetic in-memory isolation: decorating_result & tool_people(fresh=True)
        reset_event = _FakeEvent(
            group_id="g_tool_nonwl",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "non_whitelisted",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
                "_clean_group_context_session": True,
            },
        )
        self.assertFalse(await self.service.handle_decorating_result(reset_event))
        self.assertNotIn(reset_event.unified_msg_origin, self.service._window_reset_boundaries)
        with (
            patch.object(
                self.service.group_roster,
                "get_snapshot",
                new=AsyncMock(),
            ) as snap_mock,
            patch.object(
                self.service.group_roster,
                "probe_member",
                new=AsyncMock(),
            ) as probe_mock,
        ):
            # Even when CEP registry provides read_group_roster, read_only_isolated MUST NOT await it.
            cep_roster_spy = AsyncMock(return_value=None)
            orig_context = self.service.context
            self.service.context = SimpleNamespace(
                _private_companion_memory_providers=SimpleNamespace(read_group_roster=cep_roster_spy)
            )
            try:
                people_res = await self.service.tool_people(ro_event, action="summary", fresh=True)
                self.assertTrue(people_res["ok"])
                people_member_res = await self.service.tool_people(
                    ro_event, action="member", user_id="u_admin_01", fresh=True
                )
                self.assertTrue(people_member_res["ok"])
                snap_mock.assert_not_awaited()
                probe_mock.assert_not_awaited()
                cep_roster_spy.assert_not_awaited()

                # Non-isolated group event still invokes CEP shared roster normally
                from astrbot_plugin_memory_companion.core.group_roster import GroupRosterSnapshot

                snap_mock.return_value = GroupRosterSnapshot(
                    platform_family="qq",
                    group_id="g_tool_nonwl",
                    group_name="",
                    completeness="none",
                    source="test",
                    platform_roster_supported=False,
                )
                normal_event = _FakeEvent(group_id="g_tool_nonwl", extras={})
                normal_res = await self.service.tool_people(normal_event, action="summary", fresh=False)
                self.assertTrue(normal_res["ok"])
                cep_roster_spy.assert_awaited_once()
            finally:
                self.service.context = orig_context

        # Allowed read-only tool_person_weight(action="get") AND _compose_memory_injection
        # MUST perform strictly 0 SQLite writes even when the user has seeded memories and no cached person_weights row!
        with self.service.store._lock:
            self.service.store._conn.execute("DELETE FROM person_weights WHERE user_id = ?", ("u_admin_01",))
            self.service.store._conn.commit()
        changes_before_pw = self._total_db_changes()
        pw_res = await self.service.tool_person_weight(ro_event, action="get")
        self.assertTrue(pw_res["ok"])
        self.assertEqual("get", pw_res["action"])
        self.assertGreater(int(pw_res.get("weight") or 0), 0)
        self.assertEqual(changes_before_pw, self._total_db_changes())
        with self.service.store._lock:
            pw_row_count = int(
                self.service.store._conn.execute(
                    "SELECT COUNT(*) FROM person_weights WHERE user_id = ?",
                    ("u_admin_01",),
                ).fetchone()[0]
            )
        self.assertEqual(0, pw_row_count)

        ro_ctx = self.service._normalized_session_context(
            await self.service.identity.resolve_event_context(ro_event)
        )
        await self.service._compose_memory_injection(
            ro_ctx,
            event=ro_event,
            explicit_query="手冲咖啡",
            write_log=False,
        )
        self.assertEqual(changes_before_pw, self._total_db_changes())

        plugin.service.tool_note_read = AsyncMock(return_value={"ok": True, "notes": []})
        note_read_res = json.loads(
            await main_module.MemoryCompanionPlugin.memory_companion_note_tool(
                plugin, ro_event, action="read", query="手冲"
            )
        )
        self.assertTrue(note_read_res["ok"])
        plugin.service.tool_note_read.assert_awaited_once()

    async def test_read_only_isolated_blocks_image_asset_emotion_and_persona_writes_while_preserving_visual_recall(self) -> None:
        known_png = _make_sample_png(1)
        new_png_ro = _make_sample_png(2)
        new_png_follow = _make_sample_png(3)

        seed_ctx = SessionContext(
            session_id="qq:GroupMessage:g_nonwl_img",
            scope="group",
            platform="qq",
            user_id="u_admin_01",
            user_name="管理员甲",
            group_id="g_nonwl_img",
            bot_id="b_main_01",
            persona_id="",
        )
        await record_image_observation(
            self.service.store,
            image_bytes=known_png,
            ctx=seed_ctx,
            caption="海边落日手冲咖啡摊照片",
            visibility="group_public",
        )
        baseline_img_count = self._group_image_asset_count("g_nonwl_img")
        self.assertEqual(1, baseline_img_count)

        ro_event = _FakeEvent(
            group_id="g_nonwl_img",
            message_id="m_img_ro_1",
            message_str="你记得我以前说过喜欢什么手冲咖啡和耶加雪菲吗？看这张图",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "read_only_isolated",
                "_memory_inbound_images": [known_png, new_png_ro],
            },
        )
        ro_req = _FakeReq(
            prompt=ro_event.message_str,
            extra_parts=[
                SimpleNamespace(text="<image_caption>海边落日手冲咖啡摊照片</image_caption>"),
                SimpleNamespace(text="<image_caption>非白名单群临时测试截图</image_caption>"),
            ],
        )

        with (
            patch.object(
                self.service,
                "_collect_and_queue_emotional_events",
                wraps=self.service._collect_and_queue_emotional_events,
            ) as collect_emo_spy,
            patch.object(
                self.service,
                "_detect_and_queue_emotional_events",
                wraps=self.service._detect_and_queue_emotional_events,
            ) as detect_emo_spy,
            patch.object(
                self.service,
                "_maybe_record_persona_touch",
                wraps=self.service._maybe_record_persona_touch,
            ) as touch_spy,
        ):
            await self.service.handle_llm_request(ro_event, ro_req)
            direct_saved = await self.service.observe_inbound_images(
                seed_ctx,
                event=ro_event,
                req=ro_req,
                image_bytes_list=[new_png_ro],
                captions=["直调图片写入"],
            )
            self.assertEqual([], direct_saved)
            await self.service._compose_memory_injection_core(
                seed_ctx,
                req=ro_req,
                event=ro_event,
                explicit_query="你记得我以前说过喜欢什么手冲咖啡和耶加雪菲吗？",
                write_log=False,
            )
            await self._drain_background()

        ro_text = ro_req.all_text()
        self.assertIn("耶加雪菲", ro_text)
        self.assertIn("海边落日手冲咖啡摊照片", ro_text)
        self.assertEqual(baseline_img_count, self._group_image_asset_count("g_nonwl_img"))
        self.assertEqual(0, self._emotion_event_count())
        self.assertEqual(0, collect_emo_spy.call_count)
        self.assertEqual(0, detect_emo_spy.call_count)
        self.assertEqual(0, touch_spy.call_count)

        follow_event = _FakeEvent(
            group_id="g_follow_img",
            message_id="m_img_follow_1",
            message_str="你记得我以前说过喜欢什么手冲咖啡和耶加雪菲吗？看这张图",
            extras={
                COMPANION_GROUP_ACCESS_ORIGIN_EXTRA: "admin_bypass",
                COMPANION_NON_WHITELISTED_MEMORY_MODE_EXTRA: "follow_memory_plugin",
                "_memory_inbound_images": [new_png_follow],
            },
        )
        follow_req = _FakeReq(
            prompt=follow_event.message_str,
            extra_parts=[SimpleNamespace(text="<image_caption>允许写入的新群照片</image_caption>")],
        )
        with (
            patch.object(
                self.service,
                "_collect_and_queue_emotional_events",
                wraps=self.service._collect_and_queue_emotional_events,
            ) as follow_emo_spy,
            patch.object(
                self.service,
                "_maybe_record_persona_touch",
                wraps=self.service._maybe_record_persona_touch,
            ) as follow_touch_spy,
        ):
            await self.service.handle_llm_request(follow_event, follow_req)
            await self._drain_background()

        self.assertIn("耶加雪菲", follow_req.all_text())
        self.assertGreaterEqual(self._group_image_asset_count("g_follow_img"), 1)
        self.assertEqual(1, follow_emo_spy.call_count)
        self.assertEqual(1, follow_touch_spy.call_count)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for cross-platform companion identity alignment, ScopeEnvelope derived aliases,
OneBot group participation alias parity, and Health Clinic Probe 1 preview/apply parity.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.companion_identity import (
    COMPANION_PLUGIN,
    _instance_bot_id,
    is_custom_instance_vs_adapter_pair,
)
from astrbot_plugin_memory_companion.core.companion_linkage import CompanionMemoryLinkage
from astrbot_plugin_memory_companion.core.health_clinic import (
    PROBE_ONEBOT_ALIAS_CONFLICT,
    apply_health_clinic_fix,
    preview_health_clinic_fix,
    run_health_clinic_scan,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.scope_envelope import (
    ScopeEnvelope,
    extract_specific_bot_ids,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _make_service(tmpdir: str) -> MemoryCompanionService:
    root = Path(tmpdir)
    return MemoryCompanionService(
        context=SimpleNamespace(),
        config={"retrieval": {"embedding_enabled": False}},
        plugin_root=root,
        data_dir=root,
        defer_database_initialization=False,
    )


def _make_linkage(service: MemoryCompanionService) -> CompanionMemoryLinkage:
    bridge = MemoryCompanionBridge(service)
    plugin = SimpleNamespace(
        context=service.context,
        service=service,
        memory_companion=bridge,
    )
    return CompanionMemoryLinkage(plugin)


class CrossPlatformIdentityAndProbe1Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.service = _make_service(self._tmp.name)
        self.addAsyncCleanup(self.service.aclose)
        self.store: MemoryStore = self.service.store
        self.linkage = _make_linkage(self.service)

    # ------------------------------------------------------------------
    # 1. Non-QQ custom-instance companion alignment & Probe 1 repair
    # ------------------------------------------------------------------

    async def test_telegram_and_discord_custom_instance_companion_alignment_and_clinic_repair(self) -> None:
        # Telegram ASCII custom instance: pre-existing companion push before first native chat
        tg_session = "tg_mybot:FriendMessage:u_alice"
        tg_derived = _instance_bot_id("tg_mybot")
        await self.linkage._write(
            {
                "kind": "proactive_message",
                "memory_id": "tg_early",
                "content": "早安，记得带伞。",
                "scope": "private",
                "session_id": tg_session,
                "platform": "tg_mybot",
                "subject": {"kind": "bot", "id": "tg_mybot"},
                "object": {"kind": "user", "id": "u_alice"},
                "metadata": {
                    "owner_bot_id": "tg_mybot",
                    "bot_id": tg_derived,
                    "contact_id": "tg_early",
                    "user_id": "u_alice",
                    "persona_id": "p_main",
                },
            }
        )
        # Native Telegram chat arrives with concrete bot owner "tg_bot_1"
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=tg_session,
            scope="private",
            subject_id="u_alice",
            object_id="u_alice",
            content="收到啦，马上出门。",
            metadata={
                "platform": "telegram",
                "owner_bot_id": "tg_bot_1",
                "bot_id": "tg_bot_1",
                "persona_id": "p_main",
                "participant_user_id": "u_alice",
            },
        )
        # Subsequent push aligns immediately on write!
        await self.linkage._write(
            {
                "kind": "proactive_message",
                "memory_id": "tg_live",
                "content": "路上注意安全。",
                "scope": "private",
                "session_id": tg_session,
                "platform": "tg_mybot",
                "subject": {"kind": "bot", "id": "tg_mybot"},
                "object": {"kind": "user", "id": "u_alice"},
                "metadata": {
                    "owner_bot_id": "tg_mybot",
                    "bot_id": tg_derived,
                    "contact_id": "tg_live",
                    "user_id": "u_alice",
                    "persona_id": "p_main",
                },
            }
        )
        live_mem = await self.store.get_memory("tg_live")
        self.assertIsNotNone(live_mem)
        self.assertEqual("tg_bot_1", live_mem.owner_bot_id)
        self.assertEqual("telegram", live_mem.platform)

        # Foreign bot-prefixed id MUST remain untouched (fail-closed)
        await self.linkage._write(
            {
                "kind": "proactive_message",
                "memory_id": "tg_foreign",
                "content": "外源机器人问候。",
                "scope": "private",
                "session_id": tg_session,
                "platform": "tg_mybot",
                "subject": {"kind": "bot", "id": "tg_mybot"},
                "object": {"kind": "user", "id": "u_alice"},
                "metadata": {
                    "owner_bot_id": "tg_mybot",
                    "bot_id": "bot-foreign",
                    "contact_id": "tg_foreign",
                    "user_id": "u_alice",
                    "persona_id": "p_main",
                },
            }
        )
        foreign_mem = await self.store.get_memory("tg_foreign")
        self.assertEqual("bot-foreign", foreign_mem.owner_bot_id)

        # Discord non-ASCII custom instance: Probe 1 recovers historical push cleanly
        dc_session = "星光频道:FriendMessage:u_bob"
        dc_derived = _instance_bot_id("星光频道")
        await self.linkage._write(
            {
                "kind": "proactive_message",
                "memory_id": "dc_early",
                "content": "今晚一起听歌吗？",
                "scope": "private",
                "session_id": dc_session,
                "platform": "星光频道",
                "subject": {"kind": "bot", "id": "星光频道"},
                "object": {"kind": "user", "id": "u_bob"},
                "metadata": {
                    "owner_bot_id": "星光频道",
                    "bot_id": dc_derived,
                    "contact_id": "dc_early",
                    "user_id": "u_bob",
                    "persona_id": "p_main",
                },
            }
        )
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=dc_session,
            scope="private",
            subject_id="u_bob",
            object_id="u_bob",
            content="好呀，九点见。",
            metadata={
                "platform": "discord",
                "owner_bot_id": "dc_bot_99",
                "bot_id": "dc_bot_99",
                "persona_id": "p_main",
                "participant_user_id": "u_bob",
            },
        )
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertFalse(preview["already_healthy"])
        dc_entries = [item for item in preview["affected_items"] if item["session_id"] == dc_session]
        self.assertEqual(1, len(dc_entries))
        self.assertEqual("dc_bot_99", dc_entries[0]["canonical_bot"])
        self.assertEqual("discord", dc_entries[0]["canonical_platform"])
        self.assertEqual(0, dc_entries[0]["timeline_rows_to_update"])

        result = await apply_health_clinic_fix(self.store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(result["ok"])
        dc_fixed = await self.store.get_memory("dc_early")
        self.assertEqual("dc_bot_99", dc_fixed.owner_bot_id)
        self.assertEqual("discord", dc_fixed.platform)

    # ------------------------------------------------------------------
    # 2. Summary platform_conflict recovery & Probe 1 non-OneBot custom instance
    # ------------------------------------------------------------------

    async def test_custom_instance_platform_conflict_recovery_and_fail_closed_guards(self) -> None:
        # Helper guards
        self.assertEqual(
            "telegram",
            is_custom_instance_vs_adapter_pair("tg_mybot:FriendMessage:u1", ["tg_mybot", "telegram"]),
        )
        self.assertEqual(
            "discord",
            is_custom_instance_vs_adapter_pair("dc_custom:GroupMessage:g1", ["dc_custom", "discord"]),
        )
        # Never merge two distinct known adapters or synthetic prefixes
        self.assertEqual(
            "",
            is_custom_instance_vs_adapter_pair("telegram:FriendMessage:u1", ["telegram", "discord"]),
        )
        self.assertEqual(
            "",
            is_custom_instance_vs_adapter_pair("cron:FriendMessage:u1", ["cron", "telegram"]),
        )

        # Summary context reconciles custom instance + telegram cleanly
        session_id = "tg_mybot:FriendMessage:u_alice"
        rows = [
            {
                "session_id": session_id,
                "scope": "private",
                "event_type": "user_message",
                "subject_id": "u_alice",
                "object_id": "u_alice",
                "metadata": {
                    "platform": "tg_mybot",
                    "owner_bot_id": "tg_bot_1",
                    "bot_id": "tg_bot_1",
                    "persona_id": "p_main",
                    "user_id": "u_alice",
                },
            },
            {
                "session_id": session_id,
                "scope": "private",
                "event_type": "user_message",
                "subject_id": "u_alice",
                "object_id": "u_alice",
                "metadata": {
                    "platform": "telegram",
                    "owner_bot_id": "tg_bot_1",
                    "bot_id": "tg_bot_1",
                    "persona_id": "p_main",
                    "user_id": "u_alice",
                },
            },
        ]
        ctx, err = self.service._summary_context_from_sources(session_id, "private", {}, rows)
        self.assertEqual("", err)
        self.assertEqual("telegram", ctx.platform)
        self.assertEqual("tg_bot_1", ctx.bot_id)

        # Two real adapters still fail closed with platform_conflict
        conflict_rows = [
            {
                "session_id": "telegram:FriendMessage:u_alice",
                "scope": "private",
                "event_type": "user_message",
                "subject_id": "u_alice",
                "object_id": "u_alice",
                "metadata": {**rows[0]["metadata"], "platform": "telegram"},
            },
            {
                "session_id": "telegram:FriendMessage:u_alice",
                "scope": "private",
                "event_type": "user_message",
                "subject_id": "u_alice",
                "object_id": "u_alice",
                "metadata": {**rows[1]["metadata"], "platform": "discord"},
            },
        ]
        ctx_bad, err_bad = self.service._summary_context_from_sources(
            "telegram:FriendMessage:u_alice", "private", {}, conflict_rows
        )
        self.assertIsNone(ctx_bad)
        self.assertEqual("platform_conflict", err_bad)

        # Probe 1 scans and repairs non-OneBot custom instance platform conflict cleanly
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u_alice",
            object_id="u_alice",
            content="第一句",
            metadata={
                "platform": "tg_mybot",
                "owner_bot_id": "tg_bot_1",
                "bot_id": "tg_bot_1",
                "persona_id": "p_main",
                "participant_user_id": "u_alice",
            },
        )
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u_alice",
            object_id="u_alice",
            content="第二句",
            metadata={
                "platform": "telegram",
                "owner_bot_id": "tg_bot_1",
                "bot_id": "tg_bot_1",
                "persona_id": "p_main",
                "participant_user_id": "u_alice",
            },
        )
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertEqual(1, preview["affected_count"])
        self.assertEqual(1, preview["counts"]["timeline_rows"])
        applied = await apply_health_clinic_fix(self.store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(applied["ok"])
        self.assertEqual(1, applied["details"]["timeline_rows_updated"])
        self.assertTrue(applied["post_probe"]["healthy"])

    # ------------------------------------------------------------------
    # 3. Probe 1 fast-SQL preview vs full-apply count parity with qq_repairs
    # ------------------------------------------------------------------

    async def test_probe1_fast_sql_preview_matches_apply_counts_with_companion_repair(self) -> None:
        session_id = "小屋一号:FriendMessage:u_alice"
        derived = _instance_bot_id("小屋一号")
        # 1 companion push (owned by repair.timeline_ids, platform="小屋一号")
        await self.linkage._write(
            {
                "kind": "proactive_message",
                "memory_id": "pm_1",
                "content": "主动问候一条。",
                "scope": "private",
                "session_id": session_id,
                "platform": "小屋一号",
                "subject": {"kind": "bot", "id": "小屋一号"},
                "object": {"kind": "user", "id": "u_alice"},
                "metadata": {
                    "owner_bot_id": "小屋一号",
                    "bot_id": derived,
                    "contact_id": "pm_1",
                    "user_id": "u_alice",
                    "persona_id": "p_main",
                },
            }
        )
        # 1 extra native row with custom instance platform="小屋一号" (NOT in repair.timeline_ids)
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u_alice",
            object_id="u_alice",
            content="旧平台标记消息",
            metadata={
                "platform": "小屋一号",
                "owner_bot_id": "unknown_selfid",
                "bot_id": "unknown_selfid",
                "persona_id": "p_main",
                "participant_user_id": "u_alice",
            },
        )
        # 1 native row with canonical platform="qq_official"
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id=session_id,
            scope="private",
            subject_id="u_alice",
            object_id="u_alice",
            content="标准平台标记消息",
            metadata={
                "platform": "qq_official",
                "owner_bot_id": "unknown_selfid",
                "bot_id": "unknown_selfid",
                "persona_id": "p_main",
                "participant_user_id": "u_alice",
            },
        )

        # Preview (fast-SQL path: no open summary_batches) MUST report timeline_rows=1 (NOT 2!)
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertEqual(1, preview["counts"]["qq_proactive_memories"])
        self.assertEqual(1, preview["counts"]["qq_companion_events"])
        self.assertEqual(1, preview["counts"]["timeline_rows"])

        # Apply (full path) MUST update the exact same counts: 1 timeline_row + 1 companion event
        applied = await apply_health_clinic_fix(self.store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(applied["ok"])
        self.assertEqual(preview["counts"]["timeline_rows"], applied["details"]["timeline_rows_updated"])
        self.assertEqual(preview["counts"]["qq_companion_events"], applied["details"]["qq_companion_events"])
        self.assertTrue(applied["post_probe"]["healthy"])

        # Re-scan is completely clean
        scan = await run_health_clinic_scan(self.store)
        probe1 = next(p for p in scan["probes"] if p["probe_id"] == PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(probe1["healthy"])

    # ------------------------------------------------------------------
    # 4. ScopeEnvelope harmless V2 derived meta.bot_id vs multi-bot fail-closed
    # ------------------------------------------------------------------

    def test_scope_envelope_unblocks_harmless_v2_derived_alias_and_blocks_real_bot_conflict(self) -> None:
        derived_hash = "bot-" + ("a1b2c3d4" * 4)
        base_kwargs = dict(
            memory_type="proactive_message",
            subject=EntityRef(kind="bot", id="11111", name="小晴", role="bot"),
            object=EntityRef(kind="user", id="u_alice", name="Alice", role="user"),
            scope="private",
            session_id="my_qq:FriendMessage:u_alice",
            platform="aiocqhttp",
            visibility="private_pair",
            content="记得早点休息。",
            owner_bot_id="11111",
            source_plugin=COMPANION_PLUGIN,
        )

        # Harmless derived aliases of sole real owner "11111" MUST NOT trigger attribution_conflict
        for meta_bot in ("bot-11111", derived_hash, "bot-aiocqhttp", "bot-my_qq"):
            rec = MemoryRecord(
                id=f"rec-{meta_bot}",
                metadata={"owner_bot_id": "11111", "bot_id": meta_bot, "persona_id": "p_main"},
                **base_kwargs,
            )
            env, strict_ids = ScopeEnvelope.from_record_with_bot_ids(rec)
            self.assertFalse(env.has_attribution_conflict, msg=f"unexpected conflict for {meta_bot}")
            self.assertEqual("11111", env.owner_bot_id)
            self.assertEqual(frozenset({"11111"}), strict_ids)
            self.assertEqual(
                frozenset({"11111"}),
                extract_specific_bot_ids(rec, include_metadata_bot_id=True),
            )
            ctx = SessionContext(
                session_id="my_qq:FriendMessage:u_alice",
                scope="private",
                platform="aiocqhttp",
                user_id="u_alice",
                bot_id="11111",
                persona_id="p_main",
            )
            self.assertTrue(VisibilityPolicy().is_visible(rec, ctx)[0])

        # Distinct real bots MUST STILL fail closed with attribution_conflict!
        for bad_bot, plugin_name in (
            ("22222", COMPANION_PLUGIN),
            ("bot-22222", COMPANION_PLUGIN),
            (derived_hash, "other_plugin"),
            ("bot-foreign", COMPANION_PLUGIN),
        ):
            rec_bad = MemoryRecord(
                id=f"bad-{bad_bot}-{plugin_name}",
                memory_type="proactive_message",
                subject=EntityRef(kind="bot", id="11111", name="小晴", role="bot"),
                object=EntityRef(kind="user", id="u_alice", name="Alice", role="user"),
                scope="private",
                session_id="my_qq:FriendMessage:u_alice",
                platform="aiocqhttp",
                visibility="private_pair",
                content="冲突记录",
                owner_bot_id="11111",
                source_plugin=plugin_name,
                metadata={"owner_bot_id": "11111", "bot_id": bad_bot, "persona_id": "p_main"},
            )
            env_bad, _ = ScopeEnvelope.from_record_with_bot_ids(rec_bad)
            self.assertTrue(
                env_bad.has_attribution_conflict,
                msg=f"expected fail-closed conflict for {bad_bot} / {plugin_name}",
            )

        # Distinct bot-prefixed numeric IDs ("bot-11111" vs "bot-22222") MUST ALSO fail closed!
        from astrbot_plugin_memory_companion.core.scope_envelope import _is_harmless_v2_derived_meta_bot_id

        self.assertFalse(
            _is_harmless_v2_derived_meta_bot_id(
                "bot-22222",
                "bot-11111",
                v2_derived_hint="bot-22222",
            )
        )
        self.assertFalse(
            _is_harmless_v2_derived_meta_bot_id(
                "bot-22222",
                "bot-11111",
                source_plugin_cf=COMPANION_PLUGIN,
                session_id="22222:FriendMessage:u_alice",
            )
        )

    # ------------------------------------------------------------------
    # 5. has_group_participation OneBot QQ alias parity & cross-platform isolation
    # ------------------------------------------------------------------

    async def test_has_group_participation_matches_onebot_aliases_and_isolates_other_platforms(self) -> None:
        group_session = "aiocqhttp:GroupMessage:g_demo"
        for idx, alias in enumerate(("llonebot", "lagrange", "onebot11", "onebot_v11", "gocq", "gocqhttp", "go_cqhttp", "napcat", "napcatqq")):
            sid = f"{alias}:GroupMessage:g_alias_{idx}"
            gid = f"g_alias_{idx}"
            await self.store.add_timeline_event(
                event_type="user_message",
                session_id=sid,
                scope="group",
                subject_id="u_alice",
                object_id=gid,
                content="群里打卡",
                metadata={
                    "platform": alias,
                    "owner_bot_id": "11111",
                    "bot_id": "11111",
                    "persona_id": "p_main",
                    "participant_user_id": "u_alice",
                },
            )
            mem = MemoryRecord(
                id=f"m_alias_{idx}",
                memory_type="conversation_summary",
                subject=EntityRef(kind="group", id=gid, name="测试群", role="group"),
                object=EntityRef(kind="group", id=gid, name="测试群", role="group"),
                scope="group",
                session_id=sid,
                platform=alias,
                group_id=gid,
                visibility="group_public",
                content="群聊摘要",
                owner_bot_id="11111",
            )
            ctx_onebot = SessionContext(
                session_id="aiocqhttp:FriendMessage:u_alice",
                scope="private",
                platform="aiocqhttp",
                user_id="u_alice",
                bot_id="11111",
                persona_id="p_main",
            )
            self.assertTrue(
                await self.store.has_group_participation(ctx_onebot, mem),
                msg=f"OneBot alias {alias} should match aiocqhttp private ctx",
            )
            # Non-OneBot platform (telegram) MUST NOT match OneBot group participation!
            ctx_tg = SessionContext(
                session_id="telegram:FriendMessage:u_alice",
                scope="private",
                platform="telegram",
                user_id="u_alice",
                bot_id="11111",
                persona_id="p_main",
            )
            self.assertFalse(await self.store.has_group_participation(ctx_tg, mem))

        # Exact match for non-OneBot group (telegram == telegram, telegram != discord)
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id="telegram:GroupMessage:g_tg",
            scope="group",
            subject_id="u_alice",
            object_id="g_tg",
            content="TG 群消息",
            metadata={
                "platform": "telegram",
                "owner_bot_id": "tg_bot_1",
                "bot_id": "tg_bot_1",
                "persona_id": "p_main",
                "participant_user_id": "u_alice",
            },
        )
        tg_mem = MemoryRecord(
            id="m_tg",
            memory_type="conversation_summary",
            subject=EntityRef(kind="group", id="g_tg", name="TG群", role="group"),
            object=EntityRef(kind="group", id="g_tg", name="TG群", role="group"),
            scope="group",
            session_id="telegram:GroupMessage:g_tg",
            platform="telegram",
            group_id="g_tg",
            visibility="group_public",
            content="TG群聊摘要",
            owner_bot_id="tg_bot_1",
        )
        self.assertTrue(
            await self.store.has_group_participation(
                SessionContext(
                    session_id="telegram:FriendMessage:u_alice",
                    scope="private",
                    platform="telegram",
                    user_id="u_alice",
                    bot_id="tg_bot_1",
                    persona_id="p_main",
                ),
                tg_mem,
            )
        )
        self.assertFalse(
            await self.store.has_group_participation(
                SessionContext(
                    session_id="discord:FriendMessage:u_alice",
                    scope="private",
                    platform="discord",
                    user_id="u_alice",
                    bot_id="tg_bot_1",
                    persona_id="p_main",
                ),
                tg_mem,
            )
        )
        _ = group_session


if __name__ == "__main__":
    unittest.main()

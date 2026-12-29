from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core import companion_identity as companion_identity_mod
from astrbot_plugin_memory_companion.core.companion_identity import (
    COMPANION_PLUGIN,
    _auto_alignment_source,
    _instance_bot_id,
    instance_chat_identity,
    parse_chat_umo_prefix,
    plan_companion_alias_memory_repairs,
    resolve_companion_instance_candidates,
    resolve_configured_companion_alias,
)
from astrbot_plugin_memory_companion.core.companion_linkage import CompanionMemoryLinkage
from astrbot_plugin_memory_companion.core.emotion_event_contract import normalize_emotion_event
from astrbot_plugin_memory_companion.core.health_clinic import (
    PROBE_ONEBOT_ALIAS_CONFLICT,
    apply_health_clinic_fix,
    preview_health_clinic_fix,
)
from astrbot_plugin_memory_companion.core.models import (
    SessionContext,
    json_dumps,
    json_loads,
    stable_fingerprint,
    utc_now,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.scope_envelope import ScopeEnvelope
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _make_service(tmpdir: str, config: dict | None = None) -> MemoryCompanionService:
    base_cfg = {
        "storage": {"db_path": str(Path(tmpdir) / "memory.db")},
        "retrieval": {"embedding_enabled": False},
        "source_semantic": {"enabled": False},
        "private_companion_bridge": {
            "enabled": True,
            "accept_external_records": True,
        },
    }
    if config:
        for key, value in config.items():
            if isinstance(value, dict) and isinstance(base_cfg.get(key), dict):
                base_cfg[key] = {**base_cfg[key], **value}
            else:
                base_cfg[key] = value
    service = MemoryCompanionService(
        context=None,
        config=base_cfg,
        plugin_root=ROOT,
        data_dir=Path(tmpdir),
    )
    service.store.initialize()
    return service


def _make_bridge_and_linkage(
    service: MemoryCompanionService,
    *,
    companion_star: object | None = None,
) -> tuple[MemoryCompanionBridge, CompanionMemoryLinkage]:
    if companion_star is not None:
        service.context = SimpleNamespace(
            get_all_stars=lambda: [
                SimpleNamespace(
                    star_cls=companion_star,
                    root_dir_name=COMPANION_PLUGIN,
                    name="PrivateCompanion",
                    activated=True,
                )
            ]
        )
    bridge = MemoryCompanionBridge(service)
    plugin = SimpleNamespace(
        context=service.context or SimpleNamespace(),
        service=service,
        memory_companion=bridge,
    )
    return bridge, CompanionMemoryLinkage(plugin)


class CompanionIdentityPureUnitTests(unittest.TestCase):
    """Pure unit tests for generic structural chat-UMO vs non-chat namespace resolution."""

    def test_parse_chat_umo_prefix_classifies_generic_chat_vs_synthetic_namespaces(self) -> None:
        self.assertEqual("自定义实例甲", parse_chat_umo_prefix("自定义实例甲:FriendMessage:u_100"))
        self.assertEqual("bot_alpha", parse_chat_umo_prefix("bot_alpha:GroupMessage:g_200"))
        self.assertEqual("qq", parse_chat_umo_prefix("qq:private:u_300"))
        self.assertEqual("", parse_chat_umo_prefix("private_companion_v2:journal:dream"))
        self.assertEqual("", parse_chat_umo_prefix("private_companion_v2:proactive:u_100"))
        self.assertEqual("", parse_chat_umo_prefix("private_companion:qzone"))
        self.assertEqual("", parse_chat_umo_prefix("custom_ns:diary:2026"))
        self.assertEqual("", parse_chat_umo_prefix("external:my_source:u_100"))
        self.assertEqual("", parse_chat_umo_prefix("cron:morning"))
        self.assertEqual("", parse_chat_umo_prefix("bot_alpha:FriendMessage:unknown"))

    def test_instance_candidates_priority_and_backward_compat_fallback(self) -> None:
        cands = resolve_companion_instance_candidates(
            session_id="private_companion_v2:journal:dream",
            platform="自定义实例甲",
            metadata={},
        )
        self.assertEqual(["自定义实例甲", "private_companion_v2"], cands)

        cands_with_preserved = resolve_companion_instance_candidates(
            session_id="private_companion_v2:journal:dream",
            platform="qq_official",
            metadata={"platform_instance_id": "自定义实例甲"},
        )
        self.assertEqual(["自定义实例甲", "qq_official", "private_companion_v2"], cands_with_preserved)

        cands_chat = resolve_companion_instance_candidates(
            session_id="自定义实例甲:FriendMessage:u_100",
            platform="qq_official",
            metadata={},
        )
        self.assertEqual(["自定义实例甲", "qq_official"], cands_chat)

        # Canonical chat UMO MUST NOT fall back to contradicting platform_instance_id
        cands_cross = resolve_companion_instance_candidates(
            session_id="自定义实例乙:FriendMessage:u_100",
            platform="自定义实例乙",
            metadata={"platform_instance_id": "自定义实例甲"},
        )
        self.assertEqual(["自定义实例乙"], cands_cross)

    def test_configured_alias_recognizes_platform_echo_and_fails_closed_on_conflicts(self) -> None:
        derived = _instance_bot_id("自定义实例甲")
        aliases = {
            "自定义实例甲": {derived: "unknown_selfid"},
            "private_companion_v2": {derived: "unknown_selfid"},
        }
        match = resolve_configured_companion_alias(
            aliases,
            session_id="private_companion_v2:journal:dream",
            platform="自定义实例甲",
            metadata={"owner_bot_id": "自定义实例甲", "bot_id": derived},
            owners={derived, "自定义实例甲"},
        )
        self.assertIsNotNone(match)
        self.assertEqual(derived, match.source)
        self.assertEqual("unknown_selfid", match.target)
        self.assertEqual("自定义实例甲", match.matched_key)
        self.assertEqual("自定义实例甲", match.instance)

        # Conflicting third real bot in owners -> fail-closed
        self.assertIsNone(
            resolve_configured_companion_alias(
                aliases,
                session_id="private_companion_v2:journal:dream",
                platform="自定义实例甲",
                metadata={},
                owners={derived, "other_real_bot"},
            )
        )

        # Conflicting targets across candidate keys -> fail-closed
        conflicting_aliases = {
            "自定义实例甲": {derived: "target_a"},
            "private_companion_v2": {derived: "target_b"},
        }
        self.assertIsNone(
            resolve_configured_companion_alias(
                conflicting_aliases,
                session_id="private_companion_v2:journal:dream",
                platform="自定义实例甲",
                metadata={},
                owners={derived, "自定义实例甲"},
            )
        )

    def test_fail_closed_boundaries_cross_instance_spoofed_meta_and_webchat(self) -> None:
        derived_a = _instance_bot_id("自定义实例甲")
        # 1) Canonical chat UMO for inst_B MUST NOT fall back to inst_A's alias table
        self.assertIsNone(
            resolve_configured_companion_alias(
                {"自定义实例甲": {derived_a: "bot_a"}},
                session_id="自定义实例乙:FriendMessage:u_100",
                platform="自定义实例乙",
                metadata={"platform_instance_id": "自定义实例甲"},
                owners={derived_a},
            )
        )

        # 2) Contradicting metadata["platform"] MUST NOT mask a second real bot in owners
        self.assertIsNone(
            resolve_configured_companion_alias(
                {"自定义实例甲": {derived_a: "unknown_selfid"}},
                session_id="private_companion_v2:journal:dream",
                platform="自定义实例甲",
                metadata={"platform": "real_bot_2", "owner_bot_id": "real_bot_2", "bot_id": derived_a},
                owners={derived_a, "real_bot_2"},
            )
        )
        self.assertEqual(
            ("", "", False),
            _auto_alignment_source(
                session_id="private_companion_v2:journal:dream",
                scope="unknown",
                platform="自定义实例甲",
                metadata={"platform": "real_bot_2", "owner_bot_id": "real_bot_2", "bot_id": derived_a},
                owners={derived_a, "real_bot_2"},
            ),
        )

        # 3) Contradicting metadata["platform_instance_id"] on canonical chat UMO MUST NOT mask conflict
        self.assertIsNone(
            resolve_configured_companion_alias(
                {"自定义实例乙": {derived_a: "bot_b"}},
                session_id="自定义实例乙:FriendMessage:u_100",
                platform="自定义实例乙",
                metadata={"platform_instance_id": "real_bot_2", "owner_bot_id": "real_bot_2"},
                owners={derived_a, "real_bot_2"},
            )
        )
        self.assertEqual(
            ("", "", False),
            _auto_alignment_source(
                session_id="自定义实例乙:FriendMessage:u_100",
                scope="private",
                platform="自定义实例乙",
                metadata={"platform_instance_id": "real_bot_2", "owner_bot_id": "real_bot_2"},
                owners={derived_a, "real_bot_2"},
                expected_user_id="u_100",
            ),
        )

        # 4) "webchat" is a valid real owner_bot_id and MUST NOT be ignored as a platform echo
        self.assertIsNone(
            resolve_configured_companion_alias(
                {"webchat": {"bot-other": "target_x"}},
                session_id="webchat:FriendMessage:u_100",
                platform="webchat",
                metadata={"owner_bot_id": "webchat", "bot_id": "bot-other"},
                owners={"webchat", "bot-other"},
            )
        )
        self.assertEqual(
            ("", "", False),
            _auto_alignment_source(
                session_id="webchat:FriendMessage:u_100",
                scope="private",
                platform="webchat",
                metadata={"owner_bot_id": "webchat", "bot_id": "bot-other"},
                owners={"webchat", "bot-other"},
                expected_user_id="u_100",
            ),
        )
        # Legitimate mapping whose target IS "webchat" still succeeds
        webchat_ok = resolve_configured_companion_alias(
            {"webchat": {"bot-webchat": "webchat"}},
            session_id="webchat:FriendMessage:u_100",
            platform="webchat",
            metadata={"owner_bot_id": "webchat", "bot_id": "bot-webchat"},
            owners={"webchat", "bot-webchat"},
        )
        self.assertIsNotNone(webchat_ok)
        self.assertEqual("webchat", webchat_ok.target)


class PersonaLifeAndCompanionAliasWriteTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end write + recall tests for persona_life, auto-alignment, and all write hooks."""

    instance = "自定义实例甲"
    derived = _instance_bot_id("自定义实例甲")
    private_session = "自定义实例甲:FriendMessage:user_alpha"
    group_session = "自定义实例甲:GroupMessage:group_alpha"

    async def _seed_native_chat(
        self,
        service: MemoryCompanionService,
        *,
        session_id: str | None = None,
        scope: str = "private",
        owner: str = "unknown_selfid",
        platform: str = "qq_official",
        user_id: str = "user_alpha",
    ) -> str:
        sid = session_id or self.private_session
        return await service.store.add_timeline_event(
            event_type="user_message",
            session_id=sid,
            scope=scope,
            subject_id=user_id,
            object_id=user_id if scope == "private" else "group_alpha",
            content="今天天气不错",
            metadata={
                "platform": platform,
                "owner_bot_id": owner,
                "bot_id": owner,
                "persona_id": "persona_main",
                "participant_user_id": user_id,
            },
        )

    def _dream_payload(self, memory_id: str = "dream_1") -> dict:
        return {
            "kind": "persona_life",
            "memory_id": memory_id,
            "content": "昨晚梦见在海边看流星雨。",
            "scope": "unknown",
            "session_id": "private_companion_v2:journal:dream",
            "platform": self.instance,
            "subject": {"kind": "bot", "id": self.instance, "role": "companion"},
            "metadata": {
                "owner_bot_id": self.instance,
                "bot_id": self.derived,
                "persona_id": "persona_main",
                "journal_kind": "dream",
                "sensitivity": "internal",
            },
        }

    def _qq_ctx(self, *, bot_id: str = "unknown_selfid", platform: str = "qq_official") -> SessionContext:
        return SessionContext(
            session_id=self.private_session,
            scope="private",
            platform=platform,
            user_id="user_alpha",
            bot_id=bot_id,
            persona_id="persona_main",
        )

    async def test_dream_repro_with_and_without_synthetic_alias_key_and_recall_visibility(self) -> None:
        configs = (
            # 1. Both instance key and synthetic fallback key (reported user config)
            {
                self.instance: {self.derived: "unknown_selfid"},
                "private_companion_v2": {self.derived: "unknown_selfid"},
            },
            # 2. Documented instance key ONLY (without synthetic fallback key)
            {
                self.instance: {self.derived: "unknown_selfid"},
            },
            # 3. Synthetic namespace fallback key ONLY (backward compatibility)
            {
                "private_companion_v2": {self.derived: "unknown_selfid"},
            },
        )
        for idx, alias_cfg in enumerate(configs):
            with self.subTest(case=idx, keys=sorted(alias_cfg.keys())):
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
                    service = _make_service(
                        tmpdir,
                        {"identity": {"companion_bot_aliases": json_dumps(alias_cfg)}},
                    )
                    try:
                        bridge, linkage = _make_bridge_and_linkage(service)
                        await self._seed_native_chat(service)

                        # Path A: via CompanionMemoryLinkage._write
                        mid_linkage = await linkage._write(self._dream_payload(f"dream_link_{idx}"))
                        self.assertEqual(f"dream_link_{idx}", mid_linkage)

                        # Path B: direct MemoryCompanionBridge.record_persona_life (echo short-circuit test!)
                        mid_bridge = await bridge.record_persona_life(
                            memory_id=f"dream_bridge_{idx}",
                            content="直接调用桥接写入的梦境片段。",
                            scope="unknown",
                            session_id="private_companion_v2:journal:dream",
                            platform=self.instance,
                            subject={"kind": "bot", "id": self.instance, "role": "companion"},
                            metadata={
                                "owner_bot_id": self.instance,
                                "bot_id": self.derived,
                                "persona_id": "persona_main",
                                "sensitivity": "internal",
                            },
                            source_plugin=COMPANION_PLUGIN,
                        )
                        self.assertEqual(f"dream_bridge_{idx}", mid_bridge)

                        policy = VisibilityPolicy()
                        engine = RetrievalEngine(service.store, policy)
                        ctx = self._qq_ctx()
                        other_bot_ctx = self._qq_ctx(bot_id="another_bot")

                        for mid in (mid_linkage, mid_bridge):
                            mem = await service.store.get_memory(mid)
                            self.assertIsNotNone(mem)
                            self.assertEqual("unknown_selfid", mem.owner_bot_id)
                            self.assertEqual("unknown_selfid", mem.subject.id)
                            self.assertEqual("qq_official", mem.platform)
                            self.assertEqual("unknown_selfid", mem.metadata.get("owner_bot_id"))
                            self.assertEqual("unknown_selfid", mem.metadata.get("bot_id"))
                            self.assertEqual(self.derived, mem.metadata.get("companion_original_bot_id"))
                            self.assertEqual("qq_official", mem.metadata.get("platform"))
                            self.assertEqual(self.instance, mem.metadata.get("platform_instance_id"))

                            visible, reason = policy.is_visible(mem, ctx)
                            self.assertTrue(visible, f"Expected dream visible in qq_official chat, got {reason}")
                            visible_items, blocked = await engine.filter_visible_candidates([mem], ctx)
                            self.assertEqual([mid], [item.memory.id for item in visible_items])
                            self.assertEqual([], blocked)

                            other_ok, other_reason = policy.is_visible(mem, other_bot_ctx)
                            self.assertFalse(other_ok)
                            self.assertEqual("other_bot_owner", other_reason)
                    finally:
                        await service.aclose()

    async def test_zero_config_single_bot_auto_alignment_and_like_escape_and_multibot_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                _, linkage = _make_bridge_and_linkage(service)
                await self._seed_native_chat(service)

                # Zero config: single native bot under 自定义实例甲 -> auto-aligns dream!
                mid = await linkage._write(self._dream_payload("dream_zero_cfg"))
                mem = await service.store.get_memory(mid)
                self.assertEqual("unknown_selfid", mem.owner_bot_id)
                self.assertEqual("unknown_selfid", mem.subject.id)
                self.assertEqual("qq_official", mem.platform)
                self.assertEqual(self.instance, mem.metadata.get("platform_instance_id"))
                self.assertEqual(self.derived, mem.metadata.get("companion_original_bot_id"))
                ok, reason = VisibilityPolicy().is_visible(mem, self._qq_ctx())
                self.assertTrue(ok, reason)

                # Binary range prefix isolation check: "bot_alpha" must NOT match "botXalpha"
                await self._seed_native_chat(
                    service,
                    session_id="botXalpha:FriendMessage:u2",
                    owner="wrong_bot",
                    platform="telegram",
                    user_id="u2",
                )
                with service.store._read_conn_sync() as conn:
                    self.assertEqual(
                        ("", ""),
                        instance_chat_identity(conn, "bot_alpha", _instance_bot_id("bot_alpha")),
                    )
                await self._seed_native_chat(
                    service,
                    session_id="bot_alpha:FriendMessage:u2",
                    owner="alpha_self",
                    platform="telegram",
                    user_id="u2",
                )
                with service.store._read_conn_sync() as conn:
                    self.assertEqual(
                        ("alpha_self", "telegram"),
                        instance_chat_identity(conn, "bot_alpha", _instance_bot_id("bot_alpha")),
                    )
                    # Verify B-tree index range seek (no full table scan, no idx_timeline_import_batch)
                    plan_sql = """
                        EXPLAIN QUERY PLAN
                        SELECT DISTINCT session_id, bot_id,
                               json_extract(metadata, '$.bot_id'),
                               json_extract(metadata, '$.owner_bot_id'),
                               json_extract(metadata, '$.platform')
                        FROM timeline
                        WHERE session_id >= ?
                          AND session_id < ?
                          AND scope IN ('private', 'group')
                          AND event_type = 'user_message'
                          AND +import_batch_id = ''
                          AND +checkpoint_discarded_at = ''
                          AND json_valid(metadata)
                          AND COALESCE(json_extract(metadata, '$.source_plugin'), '') = ''
                    """
                    plan_before = " ".join(
                        str(row[3]) for row in conn.execute(plan_sql, ("bot_alpha:", "bot_alpha;")).fetchall()
                    )
                    self.assertIn("SEARCH timeline USING INDEX", plan_before)
                    self.assertIn("session_id>?", plan_before)
                    self.assertNotIn("SCAN timeline", plan_before)
                    self.assertNotIn("idx_timeline_import_batch", plan_before)

                # Ambiguity check: add a second real bot under 自定义实例甲 -> zero-config MUST fail closed!
                await self._seed_native_chat(
                    service,
                    session_id="自定义实例甲:FriendMessage:user_beta",
                    owner="second_real_bot",
                    platform="qq_official",
                    user_id="user_beta",
                )
                mid_ambig = await linkage._write(self._dream_payload("dream_ambig"))
                mem_ambig = await service.store.get_memory(mid_ambig)
                self.assertEqual(self.derived, mem_ambig.owner_bot_id)
                self.assertEqual(self.instance, mem_ambig.platform)
            finally:
                await service.aclose()

    async def test_top_level_canonical_runtime_self_id_and_owner_bot_id_preferred_over_scope_bot_id(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                _, linkage = _make_bridge_and_linkage(service)
                mid = await linkage._write(
                    {
                        "kind": "persona_life",
                        "memory_id": "dream_runtime_self",
                        "content": "带显式 runtime_self_id 的日记。",
                        "scope": "unknown",
                        "session_id": "private_companion_v2:journal:diary",
                        "platform": "qq_official",
                        "subject": {"kind": "bot", "id": self.derived, "role": "companion"},
                        "context": {
                            "scope": {
                                "platform": "qq_official",
                                "bot_id": self.derived,
                            }
                        },
                        "metadata": {
                            "runtime_self_id": "unknown_selfid",
                            "bot_id": self.derived,
                            "persona_id": "persona_main",
                            "sensitivity": "internal",
                        },
                    }
                )
                mem = await service.store.get_memory(mid)
                self.assertEqual("unknown_selfid", mem.owner_bot_id)
                self.assertEqual("unknown_selfid", mem.subject.id)
                self.assertEqual("unknown_selfid", mem.metadata.get("owner_bot_id"))
                self.assertEqual("unknown_selfid", mem.metadata.get("bot_id"))
                self.assertEqual(self.derived, mem.metadata.get("companion_original_bot_id"))
                ok, reason = VisibilityPolicy().is_visible(mem, self._qq_ctx())
                self.assertTrue(ok, reason)

                # Shared experience with explicit top-level owner_bot_id over raw context.scope.bot_id
                mid_share = await linkage._write(
                    {
                        "kind": "shared_experience",
                        "memory_id": "share_top_owner",
                        "content": "一起听了雨声白噪音。",
                        "scope": "private",
                        "session_id": self.private_session,
                        "platform": "qq_official",
                        "owner_bot_id": "unknown_selfid",
                        "context": {
                            "scope": {
                                "platform": "qq_official",
                                "bot_id": self.derived,
                                "native_scope_id": "user_alpha",
                            }
                        },
                        "metadata": {
                            "bot_id": self.derived,
                            "user_id": "user_alpha",
                            "persona_id": "persona_main",
                        },
                    }
                )
                mem_share = await service.store.get_memory(mid_share)
                self.assertEqual("unknown_selfid", mem_share.owner_bot_id)
                self.assertEqual("unknown_selfid", mem_share.subject.id)
                self.assertEqual("unknown_selfid", mem_share.metadata.get("bot_id"))
                self.assertEqual(self.derived, mem_share.metadata.get("companion_original_bot_id"))
            finally:
                await service.aclose()

    async def test_all_companion_write_boundaries_canonicalize_consistently(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(
                tmpdir,
                {
                    "identity": {
                        "companion_bot_aliases": json_dumps(
                            {self.instance: {self.derived: "unknown_selfid"}}
                        )
                    }
                },
            )
            try:
                companion_star = object()
                bridge, linkage = _make_bridge_and_linkage(service, companion_star=companion_star)
                await self._seed_native_chat(service)
                await self._seed_native_chat(
                    service,
                    session_id=self.group_session,
                    scope="group",
                    owner="unknown_selfid",
                    platform="qq_official",
                    user_id="user_alpha",
                )

                # 1. Direct record_shared_experience (with echo short-circuit payload!)
                mid_shared = await bridge.record_shared_experience(
                    memory_id="shared_echo",
                    content="一起看了一场日落直播。",
                    experience_type="watch",
                    user_id="user_alpha",
                    platform=self.instance,
                    session_id=self.private_session,
                    source_plugin=COMPANION_PLUGIN,
                    metadata={
                        "owner_bot_id": self.instance,
                        "bot_id": self.derived,
                        "persona_id": "persona_main",
                    },
                )
                mem_shared = await service.store.get_memory(mid_shared)
                self.assertEqual("unknown_selfid", mem_shared.owner_bot_id)
                self.assertEqual("qq_official", mem_shared.platform)

                # 2. Schedule fragment & Qzone action (non-chat synthetic sessions)
                mid_sched = await bridge.record_schedule_fragment(
                    memory_id="sched_1",
                    content="下午三点准备整理书桌。",
                    session_id="private_companion_v2:schedule:daily",
                    platform=self.instance,
                    source_plugin=COMPANION_PLUGIN,
                    metadata={"owner_bot_id": self.instance, "bot_id": self.derived, "persona_id": "persona_main"},
                )
                mid_qzone = await bridge.record_qzone_action(
                    memory_id="qzone_1",
                    content="发了一条关于热可可的动态。",
                    session_id="private_companion:qzone",
                    platform=self.instance,
                    source_plugin=COMPANION_PLUGIN,
                    metadata={"owner_bot_id": self.instance, "bot_id": self.derived, "persona_id": "persona_main"},
                )
                for mid in (mid_sched, mid_qzone):
                    mem = await service.store.get_memory(mid)
                    self.assertEqual("unknown_selfid", mem.owner_bot_id)
                    self.assertEqual("qq_official", mem.platform)
                    self.assertEqual(self.instance, mem.metadata.get("platform_instance_id"))

                # 3. Private & Group proactive_message
                mid_priv_pro = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "memory_id": "pro_priv_1",
                        "content": "记得按时吃晚饭哦。",
                        "scope": "private",
                        "session_id": self.private_session,
                        "platform": self.instance,
                        "subject": {"kind": "bot", "id": self.instance},
                        "object": {"kind": "user", "id": "user_alpha"},
                        "metadata": {
                            "owner_bot_id": self.instance,
                            "bot_id": self.derived,
                            "user_id": "user_alpha",
                            "persona_id": "persona_main",
                        },
                    }
                )
                mid_grp_pro = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "memory_id": "pro_grp_1",
                        "content": "大家晚上好呀。",
                        "scope": "group",
                        "group_id": "group_alpha",
                        "session_id": self.group_session,
                        "platform": self.instance,
                        "subject": {"kind": "bot", "id": self.instance},
                        "object": {"kind": "group", "id": "group_alpha"},
                        "metadata": {
                            "owner_bot_id": self.instance,
                            "bot_id": self.derived,
                            "group_id": "group_alpha",
                            "persona_id": "persona_main",
                        },
                    }
                )
                for mid in (mid_priv_pro, mid_grp_pro):
                    mem = await service.store.get_memory(mid)
                    self.assertEqual("unknown_selfid", mem.owner_bot_id)
                    self.assertEqual("unknown_selfid", mem.subject.id)
                    self.assertEqual("qq_official", mem.platform)
                    self.assertEqual(self.instance, mem.metadata.get("platform_instance_id"))

                # 4. record_external_memory preserves empty platform while mapping owner_bot_id
                ext_res = await bridge.record_external_memory(
                    user_id="user_alpha",
                    content="用户最近在学尤克里里。",
                    source_plugin=COMPANION_PLUGIN,
                    metadata={
                        "bot_id": self.derived,
                        "platform_instance_id": self.instance,
                    },
                )
                self.assertTrue(ext_res["ok"])
                mem_ext = await service.store.get_memory(ext_res["memory_id"])
                self.assertEqual("unknown_selfid", mem_ext.owner_bot_id)
                self.assertEqual("", mem_ext.platform)
                self.assertEqual(self.derived, mem_ext.metadata.get("companion_original_bot_id"))

                # 5. record_visible_turn canonicalizes bot_id, subject_id, and platform on timeline
                turn_id = await bridge.record_visible_turn(
                    role="assistant",
                    content="刚给你发了晚安提醒。",
                    scope="private",
                    session_id=self.private_session,
                    platform=self.instance,
                    user_id="user_alpha",
                    source=COMPANION_PLUGIN,
                    metadata={
                        "owner_bot_id": self.instance,
                        "bot_id": self.derived,
                        "persona_id": "persona_main",
                    },
                )
                self.assertTrue(turn_id)
                tl_row = service.store._conn.execute(
                    "SELECT bot_id, subject_id, metadata FROM timeline WHERE id = ?",
                    (turn_id,),
                ).fetchone()
                tl_meta = json_loads(tl_row["metadata"], {})
                self.assertEqual("unknown_selfid", tl_row["bot_id"])
                self.assertEqual("unknown_selfid", tl_row["subject_id"])
                self.assertEqual("unknown_selfid", tl_meta.get("bot_id"))
                self.assertEqual("qq_official", tl_meta.get("platform"))
                self.assertEqual(self.derived, tl_meta.get("companion_original_bot_id"))

                # 6. Emotion producer & delivery contexts canonicalize bot_id + platform cleanly
                cap = bridge.register_emotion_producer(companion_star)
                self.assertIsNotNone(cap)
                producer_ctx = bridge.create_emotion_producer_context(
                    cap,
                    bot_id=self.derived,
                    scope="private",
                    platform=self.instance,
                    user_id="user_alpha",
                    session_id=self.private_session,
                )
                self.assertIsNotNone(producer_ctx)
                self.assertEqual("unknown_selfid", producer_ctx.bot_id)
                self.assertEqual("qq_official", producer_ctx.platform)

                emo_evt = await bridge.record_emotion_event(
                    {"event_type": "comfort", "dedupe_key": "emo_1", "trace_id": "trace_alias_1"},
                    producer_context=producer_ctx,
                )
                self.assertEqual("unknown_selfid", emo_evt["bot_id"])
                self.assertEqual("qq_official", emo_evt["platform"])

                revised = await bridge.revise_emotion_event(
                    {
                        "event_id": emo_evt["event_id"],
                        "revision": 2,
                        "status": "revised",
                        "event_type": "warm",
                        "dedupe_key": "emo_1",
                        "trace_id": "trace_alias_1",
                    },
                    producer_context=producer_ctx,
                )
                self.assertEqual("unknown_selfid", revised["bot_id"])
                self.assertEqual(2, revised["revision"])

                # Internal memory_recall event stored under canonical (unknown_selfid, qq_official)
                # must be visible to Companion's delivery context created with (derived, instance)!
                recall_evt = normalize_emotion_event(
                    {
                        "event_id": "emo_recall_1",
                        "trace_id": "trace_recall_1",
                        "origin_kind": "memory_recall",
                        "bot_id": "unknown_selfid",
                        "scope": "private",
                        "platform": "qq_official",
                        "session_id": self.private_session,
                        "actor_ref": {"kind": "user", "id": "user_alpha", "role": "speaker"},
                        "target_ref": {"kind": "bot", "id": "unknown_selfid", "role": "bot_self"},
                        "event_type": "warm_memory",
                        "dedupe_key": "recall_1",
                    },
                    producer_plugin="memory_companion",
                )
                await service.store.upsert_emotion_event(recall_evt)
                delivery_ctx = bridge.create_emotion_delivery_context(
                    cap,
                    bot_id=self.derived,
                    scope="private",
                    platform=self.instance,
                    user_id="user_alpha",
                    session_id=self.private_session,
                )
                self.assertIsNotNone(delivery_ctx)
                page = await bridge.list_emotion_events(delivery_context=delivery_ctx)
                self.assertEqual(["emo_recall_1"], [item["event_id"] for item in page["events"]])

                # 7. Unrelated plugin stays strictly untouched
                mid_other = await bridge.record_event(
                    memory_id="other_plugin_1",
                    content="其他插件写入的数据。",
                    memory_type="persona_life",
                    scope="unknown",
                    session_id="private_companion_v2:journal:dream",
                    platform=self.instance,
                    subject={"kind": "bot", "id": self.derived},
                    metadata={"owner_bot_id": self.derived, "bot_id": self.derived},
                    source_plugin="another_plugin",
                )
                mem_other = await service.store.get_memory(mid_other)
                self.assertEqual(self.derived, mem_other.owner_bot_id)
                self.assertEqual(self.instance, mem_other.platform)
            finally:
                await service.aclose()

    async def test_top_owner_bot_id_and_runtime_self_id_canonicalize_platform_without_attribution_conflict(
        self,
    ) -> None:
        """Top-level owner_bot_id & runtime_self_id never split fields AND still canonicalize custom platform."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                bridge, linkage = _make_bridge_and_linkage(service)
                await self._seed_native_chat(service)
                policy = VisibilityPolicy()
                ctx = self._qq_ctx()

                # 1) linkage._write(persona_life) with top-level owner_bot_id + custom platform
                mid_pl = await linkage._write(
                    {
                        "kind": "persona_life",
                        "memory_id": "top_owner_pl",
                        "content": "带顶层 owner_bot_id 与自定义实例平台的日记。",
                        "scope": "unknown",
                        "session_id": "private_companion_v2:journal:dream",
                        "platform": self.instance,
                        "owner_bot_id": "unknown_selfid",
                        "subject": {"kind": "bot", "id": self.derived, "role": "companion"},
                        "metadata": {
                            "bot_id": self.derived,
                            "persona_id": "persona_main",
                            "sensitivity": "internal",
                        },
                    }
                )
                # 2) linkage._write(proactive_message) with top-level owner_bot_id + custom platform
                mid_pro = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "memory_id": "top_owner_pro",
                        "content": "带顶层 owner_bot_id 与自定义实例平台的主动问候。",
                        "scope": "private",
                        "session_id": self.private_session,
                        "platform": self.instance,
                        "owner_bot_id": "unknown_selfid",
                        "subject": {"kind": "bot", "id": self.derived},
                        "object": {"kind": "user", "id": "user_alpha"},
                        "metadata": {
                            "bot_id": self.derived,
                            "user_id": "user_alpha",
                            "persona_id": "persona_main",
                        },
                    }
                )
                # 3) bridge.record_persona_life with top-level owner_bot_id + custom platform
                mid_bpl = await bridge.record_persona_life(
                    memory_id="bridge_top_owner_pl",
                    content="桥接直接写入顶层 owner_bot_id 的梦境。",
                    scope="unknown",
                    session_id="private_companion_v2:journal:dream",
                    platform=self.instance,
                    owner_bot_id="unknown_selfid",
                    subject={"kind": "bot", "id": self.derived, "role": "companion"},
                    metadata={
                        "bot_id": self.derived,
                        "persona_id": "persona_main",
                        "sensitivity": "internal",
                    },
                    source_plugin=COMPANION_PLUGIN,
                )
                # 4) linkage._write(persona_life) with runtime_self_id + custom platform
                mid_rt = await linkage._write(
                    {
                        "kind": "persona_life",
                        "memory_id": "runtime_self_custom_plat",
                        "content": "带 runtime_self_id 与自定义实例平台的日记。",
                        "scope": "unknown",
                        "session_id": "private_companion_v2:journal:diary",
                        "platform": self.instance,
                        "subject": {"kind": "bot", "id": self.derived, "role": "companion"},
                        "metadata": {
                            "runtime_self_id": "unknown_selfid",
                            "bot_id": self.derived,
                            "persona_id": "persona_main",
                            "sensitivity": "internal",
                        },
                    }
                )

                for mid in (mid_pl, mid_pro, mid_bpl, mid_rt):
                    mem = await service.store.get_memory(mid)
                    self.assertIsNotNone(mem, mid)
                    self.assertEqual("unknown_selfid", mem.owner_bot_id, mid)
                    self.assertEqual("unknown_selfid", mem.subject.id, mid)
                    self.assertEqual("unknown_selfid", mem.metadata.get("owner_bot_id"), mid)
                    self.assertEqual("unknown_selfid", mem.metadata.get("bot_id"), mid)
                    self.assertEqual(self.derived, mem.metadata.get("companion_original_bot_id"), mid)
                    self.assertEqual("qq_official", mem.platform, mid)
                    self.assertEqual(self.instance, mem.metadata.get("platform_instance_id"), mid)
                    self.assertFalse(ScopeEnvelope.from_record(mem).has_attribution_conflict, mid)
                    ok, reason = policy.is_visible(mem, ctx)
                    self.assertTrue(ok, f"{mid}: expected visible, got {reason}")
            finally:
                await service.aclose()

    async def test_emotion_context_no_sync_sqlite_io_cold_cache_non_bot_and_projection_sealing(
        self,
    ) -> None:
        """Sync emotion context factories never run SQLite I/O; cold-cache async boundaries, non-bot owners, and projection sealing all work."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(
                tmpdir,
                {
                    "identity": {
                        "companion_bot_aliases": json_dumps(
                            {self.instance: {self.derived: "unknown_selfid"}}
                        )
                    }
                },
            )
            try:
                companion_star = object()
                summary_star = object()
                service.context = SimpleNamespace(
                    get_all_stars=lambda: [
                        SimpleNamespace(
                            star_cls=companion_star,
                            root_dir_name=COMPANION_PLUGIN,
                            name="PrivateCompanion",
                            activated=True,
                        ),
                        SimpleNamespace(
                            star_cls=summary_star,
                            root_dir_name="astrbot_plugin_private_companion_v2",
                            name="PrivateCompanionV2",
                            activated=True,
                        ),
                    ]
                )
                bridge = MemoryCompanionBridge(service)
                await self._seed_native_chat(service)

                # Clear in-memory cache to simulate cold process restart against existing SQLite DB
                service.store.invalidate_companion_identity_cache()
                cap = bridge.register_emotion_producer(companion_star)
                sum_cap = bridge.register_private_companion_memory_summary_reader(summary_star)
                self.assertIsNotNone(cap)
                self.assertIsNotNone(sum_cap)

                orig_read_conn = service.store._read_conn_sync

                def _forbid_sync_db(*_args, **_kwargs):
                    raise AssertionError("sync context factory must never touch SQLite on event loop")

                service.store._read_conn_sync = _forbid_sync_db
                try:
                    cold_producer = bridge.create_emotion_producer_context(
                        cap,
                        bot_id=self.derived,
                        scope="private",
                        platform=self.instance,
                        user_id="user_alpha",
                        session_id=self.private_session,
                    )
                    cold_delivery = bridge.create_emotion_delivery_context(
                        cap,
                        bot_id="unknown_selfid",  # canonical non-bot-* owner with custom platform
                        scope="private",
                        platform=self.instance,
                        user_id="user_alpha",
                        session_id=self.private_session,
                    )
                    cold_summary = bridge.create_private_companion_memory_summary_context(
                        sum_cap,
                        bot_id=self.derived,
                        scope="private",
                        platform=self.instance,
                        user_id="user_alpha",
                        session_id=self.private_session,
                    )
                finally:
                    service.store._read_conn_sync = orig_read_conn

                self.assertIsNotNone(cold_producer)
                self.assertIsNotNone(cold_delivery)
                self.assertIsNotNone(cold_summary)
                # Explicit alias resolved purely in memory even with cold cache
                self.assertEqual("unknown_selfid", cold_producer.bot_id)
                self.assertEqual(self.derived, cold_producer.original_bot_id)

                # Async boundary resolves platform off-loop from SQLite & warms the cache
                emo_evt = await bridge.record_emotion_event(
                    {"event_type": "comfort", "dedupe_key": "emo_cold_1", "trace_id": "trace_cold_1"},
                    producer_context=cold_producer,
                )
                self.assertEqual("unknown_selfid", emo_evt["bot_id"])
                self.assertEqual("qq_official", emo_evt["platform"])

                recall_evt = normalize_emotion_event(
                    {
                        "event_id": "emo_recall_cold_1",
                        "trace_id": "trace_recall_cold_1",
                        "origin_kind": "memory_recall",
                        "bot_id": "unknown_selfid",
                        "scope": "private",
                        "platform": "qq_official",
                        "session_id": self.private_session,
                        "actor_ref": {"kind": "user", "id": "user_alpha", "role": "speaker"},
                        "target_ref": {"kind": "bot", "id": "unknown_selfid", "role": "bot_self"},
                        "event_type": "warm_memory",
                        "dedupe_key": "recall_cold_1",
                    },
                    producer_plugin="memory_companion",
                )
                await service.store.upsert_emotion_event(recall_evt)

                # Non-bot-* delivery context with custom platform resolves off-loop to qq_official!
                page = await bridge.list_emotion_events(delivery_context=cold_delivery)
                self.assertEqual(["emo_recall_cold_1"], [item["event_id"] for item in page["events"]])

                # Now cache is warm -> sync factory resolves BOTH bot_id & platform with 0 DB calls!
                service.store._read_conn_sync = _forbid_sync_db
                try:
                    warm_producer = bridge.create_emotion_producer_context(
                        cap,
                        bot_id=self.derived,
                        scope="private",
                        platform=self.instance,
                        user_id="user_alpha",
                        session_id=self.private_session,
                    )
                    warm_non_bot = bridge.create_emotion_producer_context(
                        cap,
                        bot_id="unknown_selfid",
                        scope="private",
                        platform=self.instance,
                        user_id="user_alpha",
                        session_id=self.private_session,
                    )
                finally:
                    service.store._read_conn_sync = orig_read_conn

                self.assertEqual("unknown_selfid", warm_producer.bot_id)
                self.assertEqual("qq_official", warm_producer.platform)
                self.assertEqual(self.instance, warm_producer.platform_instance_id)
                self.assertEqual("qq_official", warm_non_bot.platform)

                # _seal_companion_projection accepts raw (derived, instance) matching warm_producer
                # while strictly rejecting any unrelated bot_id/platform
                sample_proj = {
                    "schema_version": "chat.relationship_projection.v1",
                    "authority": "private_companion.relationship_score",
                    "read_only": True,
                    "phase_key": "close",
                    "score": 320,
                    "soft_behaviors": {"allow_followup": True},
                }
                sealed_raw = bridge.consume_relationship_projection(
                    sample_proj,
                    producer_context=warm_producer,
                    bot_id=self.derived,
                    platform=self.instance,
                )
                self.assertEqual("accepted", sealed_raw["status"])
                sealed_bad = bridge.consume_relationship_projection(
                    sample_proj,
                    producer_context=warm_producer,
                    bot_id="rogue_bot",
                    platform=self.instance,
                )
                self.assertEqual("projection_context_mismatch", sealed_bad.get("error_code"))
            finally:
                await service.aclose()

    async def test_explicit_alias_known_adapter_routing_platform_and_visible_turn_meta_platform(
        self,
    ) -> None:
        """Explicit alias with known-adapter platform keeps proactive eligible for summary; visible turns fall back to metadata platform."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(
                tmpdir,
                {
                    "identity": {
                        "companion_bot_aliases": json_dumps(
                            {self.instance: {self.derived: "unknown_selfid"}}
                        )
                    }
                },
            )
            try:
                bridge, linkage = _make_bridge_and_linkage(service)
                await self._seed_native_chat(service)

                # proactive_message arriving with custom UMO + already-known adapter platform="qq_official"
                mid_pro = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "memory_id": "pro_known_adapter_1",
                        "content": "记得喝温水哦。",
                        "scope": "private",
                        "session_id": self.private_session,
                        "platform": "qq_official",
                        "subject": {"kind": "bot", "id": self.derived},
                        "object": {"kind": "user", "id": "user_alpha"},
                        "metadata": {
                            "bot_id": self.derived,
                            "user_id": "user_alpha",
                            "persona_id": "persona_main",
                        },
                    }
                )
                self.assertEqual("pro_known_adapter_1", mid_pro)
                tl = service.store._conn.execute(
                    "SELECT summarized_at, bot_id FROM timeline WHERE json_extract(metadata, '$.memory_id') = ?",
                    (mid_pro,),
                ).fetchone()
                self.assertIsNotNone(tl)
                self.assertEqual("", tl["summarized_at"])
                self.assertEqual("unknown_selfid", tl["bot_id"])

                # record_visible_turn with empty platform="" falls back to metadata["platform"] for echo cleanup
                turn_id = await bridge.record_visible_turn(
                    role="assistant",
                    content="晚安，好梦。",
                    scope="private",
                    session_id="未配置实例:FriendMessage:user_alpha",
                    platform="",
                    user_id="user_alpha",
                    source=COMPANION_PLUGIN,
                    metadata={
                        "platform": "未配置实例",
                        "owner_bot_id": "未配置实例",
                        "bot_id": "bot-unmapped123",
                        "persona_id": "persona_main",
                    },
                )
                self.assertTrue(turn_id)
                row = service.store._conn.execute(
                    "SELECT bot_id, subject_id, metadata FROM timeline WHERE id = ?",
                    (turn_id,),
                ).fetchone()
                meta = json_loads(row["metadata"], {})
                self.assertEqual("bot-unmapped123", row["bot_id"])
                self.assertEqual("bot-unmapped123", row["subject_id"])
                self.assertEqual("bot-unmapped123", meta.get("owner_bot_id"))
            finally:
                await service.aclose()


class HealthClinicProbe1CompanionAliasRepairTests(unittest.IsolatedAsyncioTestCase):
    """Health Clinic Probe 1 preview/apply parity, atomic repair, and idempotency tests."""

    instance = "自定义实例甲"
    derived = _instance_bot_id("自定义实例甲")
    private_session = "自定义实例甲:FriendMessage:user_alpha"

    def _seed_historical_split_rows(self, service: MemoryCompanionService) -> dict[str, str]:
        conn = service.store._conn
        now = utc_now()
        ids = {
            "dream": "hist_dream_1",
            "schedule": "hist_sched_1",
            "qzone": "hist_qzone_1",
            "archived": "hist_archived_1",
            "foreign": "hist_foreign_1",
        }

        # Historical split dream (with stale echo subject_id and metadata.owner_bot_id!)
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, sensitivity, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, source_plugin, metadata, created_at, updated_at
            ) VALUES (
                ?, 'persona_life', 'unknown', 'bot_self', 'internal',
                'private_companion_v2:journal:dream', ?, ?,
                'bot', ?, '', 'session', 'private_companion_v2:journal:dream', '',
                '历史梦境：梦见在云端种满向日葵。', 'stable_memory', ?, ?, ?, ?
            )
            """,
            (
                ids["dream"],
                self.instance,
                self.derived,
                self.instance,
                COMPANION_PLUGIN,
                json_dumps(
                    {
                        "owner_bot_id": self.instance,
                        "bot_id": self.derived,
                        "persona_id": "persona_main",
                        "sensitivity": "internal",
                    }
                ),
                now,
                now,
            ),
        )
        # Attach a memory_person_links row to confirm atomic update
        conn.execute(
            """
            INSERT INTO memory_person_links (
                memory_id, user_id, platform, bot_id, scope, link_role, created_at, updated_at
            ) VALUES (?, 'user_alpha', ?, ?, 'unknown', 'participant', ?, ?)
            """,
            (ids["dream"], self.instance, self.derived, now, now),
        )

        # Historical schedule_fragment
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, sensitivity, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, source_plugin, metadata, created_at, updated_at
            ) VALUES (
                ?, 'schedule_fragment', 'unknown', 'bot_self', 'internal',
                'private_companion_v2:schedule:daily', ?, ?,
                'bot', ?, '', 'session', 'private_companion_v2:schedule:daily', '',
                '历史日程：晚上八点泡一杯洋甘菊茶。', 'stable_memory', ?, ?, ?, ?
            )
            """,
            (
                ids["schedule"],
                self.instance,
                self.derived,
                self.derived,
                COMPANION_PLUGIN,
                json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived, "persona_id": "persona_main", "sensitivity": "internal"}),
                now,
                now,
            ),
        )

        # Historical qzone_action WITH mirror timeline row
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, sensitivity, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, source_plugin, metadata, created_at, updated_at
            ) VALUES (
                ?, 'qzone_action', 'unknown', 'bot_self', 'internal',
                'private_companion:qzone', ?, ?,
                'bot', ?, '', 'session', 'private_companion:qzone', '',
                '历史动态：分享了一张晚霞照片。', 'stable_memory', ?, ?, ?, ?
            )
            """,
            (
                ids["qzone"],
                self.instance,
                self.derived,
                self.derived,
                COMPANION_PLUGIN,
                json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived, "persona_id": "persona_main", "sensitivity": "internal"}),
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO timeline (
                id, event_type, session_id, scope, subject_id, object_id,
                content, bot_id, message_id, metadata, created_at, occurred_at, summarized_at
            ) VALUES (
                'tl_hist_qzone_1', 'qzone_action', 'private_companion:qzone', 'unknown',
                ?, 'private_companion:qzone', '历史动态：分享了一张晚霞照片。',
                ?, 'external:hist_qzone_1', ?, ?, ?, 'external:hist_qzone_1'
            )
            """,
            (
                self.derived,
                self.derived,
                json_dumps(
                    {
                        "memory_id": ids["qzone"],
                        "source_plugin": COMPANION_PLUGIN,
                        "platform": self.instance,
                        "bot_id": self.derived,
                        "owner_bot_id": self.derived,
                    }
                ),
                now,
                now,
            ),
        )

        # Archived row MUST NOT be repaired
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, source_plugin, metadata, created_at, updated_at
            ) VALUES (
                ?, 'persona_life', 'unknown', 'bot_self',
                'private_companion_v2:journal:dream', ?, ?,
                'bot', ?, '', 'session', 'private_companion_v2:journal:dream', '',
                '已归档旧梦境。', 'archived', ?, ?, ?, ?
            )
            """,
            (
                ids["archived"],
                self.instance,
                self.derived,
                self.derived,
                COMPANION_PLUGIN,
                json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived}),
                now,
                now,
            ),
        )

        # Non-companion plugin row MUST NOT be repaired
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, source_plugin, metadata, created_at, updated_at
            ) VALUES (
                ?, 'persona_life', 'unknown', 'bot_self',
                'private_companion_v2:journal:dream', ?, ?,
                'bot', ?, '', 'session', 'private_companion_v2:journal:dream', '',
                '其他插件数据。', 'stable_memory', 'another_plugin', ?, ?, ?
            )
            """,
            (
                ids["foreign"],
                self.instance,
                self.derived,
                self.derived,
                json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived}),
                now,
                now,
            ),
        )
        conn.commit()
        return ids

    async def test_clinic_probe1_preview_and_apply_repair_historical_persona_life_zero_config(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id=self.private_session,
                    scope="private",
                    subject_id="user_alpha",
                    object_id="user_alpha",
                    content="你好呀",
                    metadata={
                        "platform": "qq_official",
                        "owner_bot_id": "unknown_selfid",
                        "bot_id": "unknown_selfid",
                        "persona_id": "persona_main",
                    },
                )
                ids = self._seed_historical_split_rows(service)

                preview = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertFalse(preview["already_healthy"])
                self.assertEqual(3, preview["counts"]["companion_alias_memories"])
                self.assertEqual(1, preview["counts"]["companion_alias_events"])

                applied = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(applied["ok"])
                self.assertTrue(applied["backup"])
                self.assertTrue(applied["post_probe"]["healthy"])
                # Exact preview/apply parity
                self.assertEqual(
                    preview["counts"]["companion_alias_memories"],
                    applied["details"]["companion_alias_memories"],
                )
                self.assertEqual(
                    preview["counts"]["companion_alias_events"],
                    applied["details"]["companion_alias_events"],
                )

                ctx = SessionContext(
                    session_id=self.private_session,
                    scope="private",
                    platform="qq_official",
                    user_id="user_alpha",
                    bot_id="unknown_selfid",
                    persona_id="persona_main",
                )
                for key in ("dream", "schedule", "qzone"):
                    mem = await service.store.get_memory(ids[key])
                    self.assertEqual("unknown_selfid", mem.owner_bot_id)
                    self.assertEqual("unknown_selfid", mem.subject.id)
                    self.assertEqual("qq_official", mem.platform)
                    self.assertEqual("unknown_selfid", mem.metadata.get("owner_bot_id"))
                    self.assertEqual("unknown_selfid", mem.metadata.get("bot_id"))
                    self.assertEqual(self.derived, mem.metadata.get("companion_original_bot_id"))
                    self.assertEqual(self.instance, mem.metadata.get("platform_instance_id"))
                    ok, reason = VisibilityPolicy().is_visible(mem, ctx)
                    self.assertTrue(ok, f"{key} should be recallable after repair, got {reason}")

                # Check memory_person_links updated atomically
                link_row = service.store._conn.execute(
                    "SELECT bot_id, platform FROM memory_person_links WHERE memory_id = ?",
                    (ids["dream"],),
                ).fetchone()
                self.assertEqual(("unknown_selfid", "qq_official"), tuple(link_row))

                # Check FTS updated (contentless FTS5 indexed with CJK bigrams) and schedule SQL recall!
                if service.store._fts_enabled:
                    fts_hits = service.store._conn.execute(
                        """
                        SELECT m.id FROM memory_fts f
                        JOIN memories m ON m.rowid = f.rowid
                        WHERE memory_fts MATCH ?
                        """,
                        ("向日",),
                    ).fetchall()
                    self.assertIn(ids["dream"], [row[0] for row in fts_hits])
                sched_hits = await service.store.list_schedule_context_memories(
                    session_id=self.private_session,
                    user_id="user_alpha",
                    bot_id="unknown_selfid",
                )
                self.assertIn(ids["dream"], [item.id for item in sched_hits])

                # Check canonical_key & content_fingerprint were recomputed
                repaired_row = service.store._conn.execute(
                    "SELECT canonical_key, content_fingerprint FROM memories WHERE id = ?",
                    (ids["dream"],),
                ).fetchone()
                self.assertTrue(bool(repaired_row["canonical_key"]))
                self.assertTrue(bool(repaired_row["content_fingerprint"]))

                # Check mirror timeline row updated atomically
                tl = service.store._conn.execute(
                    "SELECT bot_id, subject_id, metadata FROM timeline WHERE id = 'tl_hist_qzone_1'"
                ).fetchone()
                tl_meta = json_loads(tl["metadata"], {})
                self.assertEqual("unknown_selfid", tl["bot_id"])
                self.assertEqual("unknown_selfid", tl["subject_id"])
                self.assertEqual("qq_official", tl_meta.get("platform"))
                self.assertEqual(self.derived, tl_meta.get("companion_original_bot_id"))

                # Archived & foreign plugin rows untouched
                self.assertEqual(self.derived, (await service.store.get_memory(ids["archived"])).owner_bot_id)
                self.assertEqual(self.derived, (await service.store.get_memory(ids["foreign"])).owner_bot_id)

                # Idempotency check
                again = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(again["already_healthy"])
                self.assertIsNone(again["backup"])
            finally:
                await service.aclose()

    async def test_clinic_probe1_repairs_via_explicit_alias_even_under_multibot_instance(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(
                tmpdir,
                {
                    "identity": {
                        "companion_bot_aliases": json_dumps(
                            {self.instance: {self.derived: "unknown_selfid"}}
                        )
                    }
                },
            )
            try:
                # Two distinct real bots under the same instance -> auto-align refuses, explicit alias drives repair!
                for uid, bot in (("user_alpha", "unknown_selfid"), ("user_beta", "second_bot")):
                    await service.store.add_timeline_event(
                        event_type="user_message",
                        session_id=f"{self.instance}:FriendMessage:{uid}",
                        scope="private",
                        subject_id=uid,
                        object_id=uid,
                        content="在吗",
                        metadata={
                            "platform": "qq_official",
                            "owner_bot_id": bot,
                            "bot_id": bot,
                            "persona_id": "persona_main",
                        },
                    )
                ids = self._seed_historical_split_rows(service)

                preview = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertEqual(3, preview["counts"]["companion_alias_memories"])
                applied = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(applied["ok"])
                self.assertEqual(3, applied["details"]["companion_alias_memories"])
                dream = await service.store.get_memory(ids["dream"])
                self.assertEqual("unknown_selfid", dream.owner_bot_id)
                self.assertEqual("qq_official", dream.platform)
            finally:
                await service.aclose()

    async def test_clinic_probe1_memoizes_instance_chat_identity_and_repairs_premapped_records(
        self,
    ) -> None:
        """Probe 1 memoizes instance_chat_identity lookups (O(1) per instance) and repairs pre-mapped custom-platform records."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id=self.private_session,
                    scope="private",
                    subject_id="user_alpha",
                    object_id="user_alpha",
                    content="你好呀",
                    metadata={
                        "platform": "qq_official",
                        "owner_bot_id": "unknown_selfid",
                        "bot_id": "unknown_selfid",
                        "persona_id": "persona_main",
                    },
                )
                conn = service.store._conn
                now = utc_now()
                # Seed 10 unmapped split dreams + 1 pre-mapped record carrying companion_original_bot_id
                for idx in range(10):
                    conn.execute(
                        """
                        INSERT INTO memories (
                            id, memory_type, scope, visibility, sensitivity, session_id, platform, owner_bot_id,
                            subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                            content, lifecycle, source_plugin, metadata, created_at, updated_at
                        ) VALUES (
                            ?, 'persona_life', 'unknown', 'bot_self', 'internal',
                            'private_companion_v2:journal:dream', ?, ?,
                            'bot', ?, '', 'session', 'private_companion_v2:journal:dream', '',
                            ?, 'stable_memory', ?, ?, ?, ?
                        )
                        """,
                        (
                            f"memo_dream_{idx}",
                            self.instance,
                            self.derived,
                            self.derived,
                            f"梦境记录 {idx}",
                            COMPANION_PLUGIN,
                            json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived, "persona_id": "persona_main"}),
                            now,
                            now,
                        ),
                    )
                # Pre-mapped historical record (owner already unknown_selfid, platform still custom instance!)
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, memory_type, scope, visibility, sensitivity, session_id, platform, owner_bot_id,
                        subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                        content, lifecycle, source_plugin, metadata, created_at, updated_at
                    ) VALUES (
                        'premapped_dream_1', 'persona_life', 'unknown', 'bot_self', 'internal',
                        'private_companion_v2:journal:dream', ?, 'unknown_selfid',
                        'bot', 'unknown_selfid', '', 'session', 'private_companion_v2:journal:dream', '',
                        '旧版已映射但平台未规范的梦境。', 'stable_memory', ?, ?, ?, ?
                    )
                    """,
                    (
                        self.instance,
                        COMPANION_PLUGIN,
                        json_dumps(
                            {
                                "owner_bot_id": "unknown_selfid",
                                "bot_id": "unknown_selfid",
                                "companion_original_bot_id": self.derived,
                                "persona_id": "persona_main",
                                "sensitivity": "internal",
                            }
                        ),
                        now,
                        now,
                    ),
                )
                conn.commit()

                # Before repair, pre-mapped record is blocked by VisibilityPolicy due to other_platform
                ctx = SessionContext(
                    session_id=self.private_session,
                    scope="private",
                    platform="qq_official",
                    user_id="user_alpha",
                    bot_id="unknown_selfid",
                    persona_id="persona_main",
                )
                premapped_before = await service.store.get_memory("premapped_dream_1")
                ok_before, reason_before = VisibilityPolicy().is_visible(premapped_before, ctx)
                self.assertFalse(ok_before)
                self.assertEqual("other_platform", reason_before)

                # Spy on instance_chat_identity call count during Probe 1 planning -> memoized!
                call_count = 0
                orig_fn = companion_identity_mod.instance_chat_identity

                def _counting_lookup(*args, **kwargs):
                    nonlocal call_count
                    call_count += 1
                    return orig_fn(*args, **kwargs)

                companion_identity_mod.instance_chat_identity = _counting_lookup
                try:
                    plans = plan_companion_alias_memory_repairs(conn, {})
                finally:
                    companion_identity_mod.instance_chat_identity = orig_fn

                total_items = sum(len(p.items) for p in plans.values())
                self.assertEqual(11, total_items)
                # 1 lookup for (inst, derived, "") + 1 lookup for (inst, "", "unknown_selfid"), NOT 11!
                self.assertLessEqual(call_count, 2)

                applied = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(applied["ok"])
                self.assertEqual(11, applied["details"]["companion_alias_memories"])

                premapped_after = await service.store.get_memory("premapped_dream_1")
                self.assertEqual("qq_official", premapped_after.platform)
                self.assertEqual(self.instance, premapped_after.metadata.get("platform_instance_id"))
                self.assertEqual(self.derived, premapped_after.metadata.get("companion_original_bot_id"))
                ok_after, reason_after = VisibilityPolicy().is_visible(premapped_after, ctx)
                self.assertTrue(ok_after, reason_after)

                # Second preview MUST be completely healthy (idempotent!)
                second = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertTrue(second["already_healthy"])
            finally:
                await service.aclose()

    async def test_clinic_probe1_dedupe_key_unique_collision_safety(self) -> None:
        """Intra-plan and pre-existing timeline.dedupe_key collisions never raise IntegrityError and use lowercase platform keys."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id=self.private_session,
                    scope="private",
                    subject_id="user_alpha",
                    object_id="user_alpha",
                    content="你好",
                    metadata={
                        "platform": "qq_official",
                        "owner_bot_id": "unknown_selfid",
                        "bot_id": "unknown_selfid",
                        "persona_id": "persona_main",
                    },
                )
                conn = service.store._conn
                now = utc_now()

                # Pre-existing discarded row holding the exact post-repair dedupe_key for msg_pre_dup
                pre_dedupe = stable_fingerprint(
                    "timeline",
                    "qzone_action",
                    "qq_official",
                    "private_companion:qzone",
                    "unknown_selfid",
                    "msg_pre_dup",
                )
                conn.execute(
                    """
                    INSERT INTO timeline (
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, bot_id, message_id, dedupe_key, metadata,
                        created_at, occurred_at, summarized_at, checkpoint_discarded_at
                    ) VALUES (
                        'tl_pre_discarded', 'qzone_action', 'private_companion:qzone', 'unknown',
                        'unknown_selfid', 'private_companion:qzone', '旧丢弃记录',
                        'unknown_selfid', 'msg_pre_dup', ?, '{}', ?, ?, 'external:old', ?
                    )
                    """,
                    (pre_dedupe, now, now, now),
                )

                # Two intra-plan colliding memories sharing message_id='msg_intra_dup'
                # plus one colliding with tl_pre_discarded (message_id='msg_pre_dup')
                for idx, (mid, tl_id, msg_id, tl_plat) in enumerate(
                    (
                        ("mem_dup_1", "tl_dup_1", "msg_intra_dup", self.instance),
                        ("mem_dup_2", "tl_dup_2", "msg_intra_dup", "qq_official"),
                        ("mem_pre_1", "tl_pre_1", "msg_pre_dup", self.instance),
                    )
                ):
                    conn.execute(
                        """
                        INSERT INTO memories (
                            id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                            subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                            content, lifecycle, source_plugin, metadata, created_at, updated_at
                        ) VALUES (
                            ?, 'qzone_action', 'unknown', 'bot_self',
                            'private_companion:qzone', ?, ?,
                            'bot', ?, '', 'session', 'private_companion:qzone', '',
                            ?, 'stable_memory', ?, ?, ?, ?
                        )
                        """,
                        (
                            mid,
                            self.instance,
                            self.derived,
                            self.derived,
                            f"碰撞测试动态 {idx}",
                            COMPANION_PLUGIN,
                            json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived, "persona_id": "persona_main"}),
                            now,
                            now,
                        ),
                    )
                    orig_dk = stable_fingerprint(
                        "timeline",
                        "qzone_action",
                        tl_plat.lower(),
                        "private_companion:qzone",
                        self.derived,
                        f"{msg_id}_{idx}",
                    )
                    conn.execute(
                        """
                        INSERT INTO timeline (
                            id, event_type, session_id, scope, subject_id, object_id,
                            content, bot_id, message_id, dedupe_key, metadata,
                            created_at, occurred_at, summarized_at
                        ) VALUES (
                            ?, 'qzone_action', 'private_companion:qzone', 'unknown',
                            ?, 'private_companion:qzone', ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            tl_id,
                            self.derived,
                            f"碰撞测试动态 {idx}",
                            self.derived,
                            msg_id,
                            orig_dk,
                            json_dumps(
                                {
                                    "memory_id": mid,
                                    "source_plugin": COMPANION_PLUGIN,
                                    "platform": tl_plat,
                                    "bot_id": self.derived,
                                    "owner_bot_id": self.derived,
                                }
                            ),
                            now,
                            now,
                            f"external:{mid}",
                        ),
                    )
                conn.commit()

                preview = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertEqual(3, preview["counts"]["companion_alias_memories"])
                self.assertEqual(3, preview["counts"]["companion_alias_events"])

                applied = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(applied["ok"])
                self.assertEqual(3, applied["details"]["companion_alias_memories"])
                self.assertEqual(3, applied["details"]["companion_alias_events"])

                # Verify dedupe_key collision resolution: first intra row keeps canonical lowercase key,
                # second intra row & pre-existing colliding row cleanly get dedupe_key = ''
                expected_intra = stable_fingerprint(
                    "timeline",
                    "qzone_action",
                    "qq_official",
                    "private_companion:qzone",
                    "unknown_selfid",
                    "msg_intra_dup",
                )
                dk_map = {
                    row["id"]: (row["bot_id"], row["dedupe_key"])
                    for row in conn.execute(
                        "SELECT id, bot_id, dedupe_key FROM timeline WHERE id IN ('tl_dup_1', 'tl_dup_2', 'tl_pre_1')"
                    ).fetchall()
                }
                self.assertEqual(("unknown_selfid", expected_intra), dk_map["tl_dup_1"])
                self.assertEqual(("unknown_selfid", ""), dk_map["tl_dup_2"])
                self.assertEqual(("unknown_selfid", ""), dk_map["tl_pre_1"])

                second = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertTrue(second["already_healthy"])
            finally:
                await service.aclose()

    async def test_clinic_probe1_mixed_session_multibot_split_and_platform_alias_and_mixed_batch(
        self,
    ) -> None:
        """Mixed sessions never spawn bot-* split batches, never double-count platform rows, and never un-quarantine mixed batches."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(
                tmpdir,
                {
                    "identity": {
                        "companion_bot_aliases": json_dumps(
                            {
                                self.instance: {self.derived: "bot_a"},
                                "aiocqhttp": {"bot-ob1": "bot_ob"},
                            }
                        )
                    }
                },
            )
            try:
                conn = service.store._conn
                now = utc_now()

                # --- Session A: multi_real_bot_split (bot_a + bot_b) + alias_repair (derived -> bot_a) ---
                for uid, bot_id in (("user_alpha", "bot_a"), ("user_alpha", "bot_b")):
                    await service.store.add_timeline_event(
                        event_type="user_message",
                        session_id=self.private_session,
                        scope="private",
                        subject_id=uid,
                        object_id=uid,
                        content=f"原生消息给 {bot_id}",
                        metadata={
                            "platform": "qq_official",
                            "owner_bot_id": bot_id,
                            "bot_id": bot_id,
                            "persona_id": "persona_main",
                            "user_id": uid,
                        },
                    )
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                        subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                        content, lifecycle, source_plugin, metadata, created_at, updated_at
                    ) VALUES (
                        'mem_mix_pro_1', 'proactive_message', 'private', 'private_pair',
                        ?, ?, ?, 'bot', ?, '', 'user', 'user_alpha', '',
                        '混合会话里的主动问候。', 'stable_memory', ?, ?, ?, ?
                    )
                    """,
                    (
                        self.private_session,
                        self.instance,
                        self.derived,
                        self.derived,
                        COMPANION_PLUGIN,
                        json_dumps(
                            {
                                "owner_bot_id": self.derived,
                                "bot_id": self.derived,
                                "user_id": "user_alpha",
                                "persona_id": "persona_main",
                            }
                        ),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO timeline (
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, bot_id, message_id, metadata, created_at, occurred_at, summarized_at
                    ) VALUES (
                        'tl_mix_pro_1', 'proactive_message', ?, 'private',
                        ?, 'user_alpha', '混合会话里的主动问候。', ?, 'mix_pro_1', ?, ?, ?, ''
                    )
                    """,
                    (
                        self.private_session,
                        self.derived,
                        self.derived,
                        json_dumps(
                            {
                                "memory_id": "mem_mix_pro_1",
                                "source_plugin": COMPANION_PLUGIN,
                                "platform": self.instance,
                                "bot_id": self.derived,
                                "owner_bot_id": self.derived,
                                "user_id": "user_alpha",
                                "persona_id": "persona_main",
                            }
                        ),
                        now,
                        now,
                    ),
                )

                # --- Session B: OneBot platform_alias + alias_repair (a_plat == "" because no native user_message)
                #     with single-bot quarantined batch whose platform_conflict MUST still be fixed ---
                ob_sid = "aiocqhttp:FriendMessage:u_ob"
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                        subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                        content, lifecycle, source_plugin, metadata, created_at, updated_at
                    ) VALUES (
                        'mem_ob_pro_1', 'proactive_message', 'private', 'private_pair',
                        ?, 'onebot_v11', 'bot-ob1', 'bot', 'bot-ob1', '', 'user', 'u_ob', '',
                        'OneBot 主动问候。', 'stable_memory', ?, ?, ?, ?
                    )
                    """,
                    (
                        ob_sid,
                        COMPANION_PLUGIN,
                        json_dumps({"owner_bot_id": "bot-ob1", "bot_id": "bot-ob1", "user_id": "u_ob", "persona_id": "main"}),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO timeline (
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, bot_id, message_id, metadata, created_at, occurred_at, summarized_at
                    ) VALUES
                        ('tl_ob_native', 'bot_response', ?, 'private', 'bot_ob', 'u_ob',
                         '原生回复', 'bot_ob', 'ob_msg_1', ?, ?, ?, ''),
                        ('tl_ob_pro', 'proactive_message', ?, 'private', 'bot-ob1', 'u_ob',
                         'OneBot 主动问候。', 'bot-ob1', 'ob_pro_1', ?, ?, ?, '')
                    """,
                    (
                        ob_sid,
                        json_dumps({"platform": "aiocqhttp", "bot_id": "bot_ob", "owner_bot_id": "bot_ob", "user_id": "u_ob"}),
                        now,
                        now,
                        ob_sid,
                        json_dumps(
                            {
                                "memory_id": "mem_ob_pro_1",
                                "source_plugin": COMPANION_PLUGIN,
                                "platform": "onebot_v11",
                                "bot_id": "bot-ob1",
                                "owner_bot_id": "bot-ob1",
                                "user_id": "u_ob",
                            }
                        ),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO summary_batches (
                        id, session_id, scope, state, automatic_calls, repair_used,
                        lease_token, last_error, metadata, memory_id, created_at, updated_at
                    ) VALUES (
                        'sb_ob_single', ?, 'private', 'quarantined', 1, 0,
                        '', 'platform_conflict', ?, '', ?, ?
                    )
                    """,
                    (
                        ob_sid,
                        json_dumps({"platform": "onebot_v11", "bot_id": "bot-ob1", "owner_bot_id": "bot-ob1"}),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO summary_batch_events (event_id, batch_id) VALUES ('tl_ob_pro', 'sb_ob_single')"
                )
                conn.commit()

                preview = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertFalse(preview["already_healthy"])
                # Session A must plan EXACTLY 2 split batches (bot_a, bot_b), NEVER 3 (no bot-* batch!)
                self.assertEqual(2, preview["counts"]["multi_bot_splits"])
                # Session B's tl_ob_pro must NOT be double-counted in timeline_rows!
                self.assertEqual(0, preview["counts"]["timeline_rows"])
                self.assertEqual(2, preview["counts"]["companion_alias_memories"])
                self.assertEqual(2, preview["counts"]["companion_alias_events"])

                applied = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(applied["ok"])
                self.assertEqual(2, applied["details"]["multi_bot_batches_created"])
                self.assertEqual(0, applied["details"]["timeline_rows_updated"])
                self.assertEqual(2, applied["details"]["companion_alias_memories"])
                self.assertEqual(2, applied["details"]["companion_alias_events"])

                # Confirm NO bot-* summary batch was created on Session A, and tl_mix_pro_1 joined bot_a
                sess_a_batches = conn.execute(
                    "SELECT id, metadata FROM summary_batches WHERE session_id = ?",
                    (self.private_session,),
                ).fetchall()
                self.assertEqual(2, len(sess_a_batches))
                batch_bots = {json_loads(r["metadata"], {}).get("bot_id") for r in sess_a_batches}
                batch_plats = {json_loads(r["metadata"], {}).get("platform") for r in sess_a_batches}
                self.assertEqual({"bot_a", "bot_b"}, batch_bots)
                self.assertEqual({"qq_official"}, batch_plats)

                # Confirm Session B's quarantined batch fixed BOTH bot_id AND platform_conflict!
                ob_batch = conn.execute(
                    "SELECT state, last_error, metadata FROM summary_batches WHERE id = 'sb_ob_single'"
                ).fetchone()
                ob_meta = json_loads(ob_batch["metadata"], {})
                self.assertEqual("pending", ob_batch["state"])
                self.assertEqual("", ob_batch["last_error"])
                self.assertEqual("bot_ob", ob_meta.get("bot_id"))
                self.assertEqual("aiocqhttp", ob_meta.get("platform"))

                # Idempotence: second preview MUST show 0 repairs!
                second = await preview_health_clinic_fix(
                    service.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=service
                )
                self.assertTrue(second["already_healthy"], second)

                # --- Session C: Quarantined batch mixing alias_repair (derived -> bot_a) + native bot_b
                #     MUST NEVER be un-quarantined into bot_a! ---
                mix_sid = f"{self.instance}:FriendMessage:user_mix_batch"
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                        subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                        content, lifecycle, source_plugin, metadata, created_at, updated_at
                    ) VALUES (
                        'mem_mix_b_1', 'proactive_message', 'private', 'private_pair',
                        ?, ?, ?, 'bot', ?, '', 'user', 'user_mix_batch', '',
                        '混批主动消息。', 'stable_memory', ?, ?, ?, ?
                    )
                    """,
                    (
                        mix_sid,
                        self.instance,
                        self.derived,
                        self.derived,
                        COMPANION_PLUGIN,
                        json_dumps({"owner_bot_id": self.derived, "bot_id": self.derived, "user_id": "user_mix_batch"}),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO timeline (
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, bot_id, message_id, metadata, created_at, occurred_at, summarized_at
                    ) VALUES
                        ('tl_mix_b_pro', 'proactive_message', ?, 'private', ?, 'user_mix_batch',
                         '混批主动消息。', ?, 'mb_pro_1', ?, ?, ?, ''),
                        ('tl_mix_b_other', 'user_message', ?, 'private', 'user_mix_batch', 'user_mix_batch',
                         '另一个 bot 的消息', 'bot_b', 'mb_other_1', ?, ?, ?, '')
                    """,
                    (
                        mix_sid,
                        self.derived,
                        self.derived,
                        json_dumps(
                            {
                                "memory_id": "mem_mix_b_1",
                                "source_plugin": COMPANION_PLUGIN,
                                "platform": self.instance,
                                "bot_id": self.derived,
                                "owner_bot_id": self.derived,
                                "user_id": "user_mix_batch",
                            }
                        ),
                        now,
                        now,
                        mix_sid,
                        json_dumps({"platform": "qq_official", "bot_id": "bot_b", "owner_bot_id": "bot_b", "user_id": "user_mix_batch"}),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO summary_batches (
                        id, session_id, scope, state, automatic_calls, repair_used,
                        lease_token, last_error, metadata, memory_id, created_at, updated_at
                    ) VALUES (
                        'sb_mixed_multibot', ?, 'private', 'quarantined', 1, 0,
                        '', 'bot_conflict', ?, '', ?, ?
                    )
                    """,
                    (
                        mix_sid,
                        json_dumps({"platform": "qq_official", "bot_id": "bot_b", "owner_bot_id": "bot_b"}),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO summary_batch_events (event_id, batch_id) VALUES ('tl_mix_b_pro', 'sb_mixed_multibot'), ('tl_mix_b_other', 'sb_mixed_multibot')"
                )
                conn.commit()

                applied_c = await apply_health_clinic_fix(
                    service.store, service, PROBE_ONEBOT_ALIAS_CONFLICT
                )
                self.assertTrue(applied_c["ok"])
                mix_batch = conn.execute(
                    "SELECT state, last_error, metadata FROM summary_batches WHERE id = 'sb_mixed_multibot'"
                ).fetchone()
                # Mixed bot_a + bot_b batch MUST stay quarantined!
                self.assertEqual("quarantined", mix_batch["state"])
                self.assertEqual("bot_conflict", mix_batch["last_error"])
            finally:
                await service.aclose()


if __name__ == "__main__":
    unittest.main()

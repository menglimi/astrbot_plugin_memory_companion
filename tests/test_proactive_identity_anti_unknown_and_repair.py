"""Comprehensive tests for PR mc-34:
1. Canonical proactive_message / persona_life ingestion contract & defensive normalization.
2. Backlog drain synthetic exclusion, context enrichment, & strict visibility ACLs.
3. Anti-'unknown' SessionContext labels, prompt rules, & validator guardrails.
4. Lossless reversible proactive identity repair, startup auto-heal, & Page API endpoint.
"""

from __future__ import annotations

import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

page_api = importlib.import_module("astrbot_plugin_memory_companion.page_api")
from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.classifier import MemoryClassifier
from astrbot_plugin_memory_companion.core.companion_linkage import (
    CompanionMemoryLinkage,
)
from astrbot_plugin_memory_companion.core.health_clinic import (
    PROBE_ONEBOT_ALIAS_CONFLICT,
    apply_health_clinic_fix,
    preview_health_clinic_fix,
)
from astrbot_plugin_memory_companion.core.identity import (
    normalize_session_context_fields,
    parse_scope_from_session,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    json_dumps,
    json_loads,
    utc_now,
)
from astrbot_plugin_memory_companion.core.proactive_identity_repair import (
    BACKUP_META_KEY,
    STARTUP_MARKER_KEY,
    run_startup_auto_heal_sync,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _make_store(tmpdir: str) -> MemoryStore:
    store = MemoryStore(Path(tmpdir) / "memory.db")
    store.initialize()
    return store


def _make_service(tmpdir: str, raw_cfg: dict | None = None) -> MemoryCompanionService:
    root = Path(tmpdir)
    service = MemoryCompanionService(
        context=SimpleNamespace(),
        config=raw_cfg or {},
        plugin_root=root,
        data_dir=root,
        defer_database_initialization=False,
    )
    return service


def _make_linkage(service: MemoryCompanionService) -> CompanionMemoryLinkage:
    bridge = MemoryCompanionBridge(service)
    plugin = SimpleNamespace(
        context=service.context,
        service=service,
        memory_companion=bridge,
    )
    return CompanionMemoryLinkage(plugin)


class QQCompanionOwnerTests(unittest.IsolatedAsyncioTestCase):
    # V2 derive_bot_id("小屋一号"), from the host's ASCII-escaped account digest.
    derived = "bot-b91967cf45d2f8e35b3454cb3cb42d53"
    session = "小屋一号:FriendMessage:user_alpha"

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.service = _make_service(tmp.name, {"retrieval": {"embedding_enabled": False}})
        self.addAsyncCleanup(self.service.aclose)
        self.store = self.service.store
        self.linkage = _make_linkage(self.service)

    async def chat(self, owner="unknown_selfid", platform="qq_official"):
        return await self.store.add_timeline_event(
            event_type="user_message", session_id=self.session, scope="private",
            subject_id="user_alpha", object_id="user_alpha", content="我回来了。",
            metadata={"platform": platform, "owner_bot_id": owner, "bot_id": owner,
                      "persona_id": "main", "participant_user_id": "user_alpha"},
        )

    async def push(self, contact, *, bot=None, session=None):
        return await self.linkage._write({
            "kind": "proactive_message", "memory_id": contact, "content": f"主动问候 {contact}",
            "scope": "private", "session_id": session or self.session, "platform": "小屋一号",
            "subject": {"kind": "bot", "id": "小屋一号"},
            "object": {"kind": "user", "id": "user_alpha"},
            "metadata": {"owner_bot_id": "小屋一号", "bot_id": bot or self.derived,
                         "contact_id": contact, "user_id": "user_alpha", "persona_id": "main"},
        })

    async def test_native_chat_and_repeated_pushes_share_summary_and_recall(self):
        await self.chat()
        for contact in ("first", "first", "second"):
            self.assertEqual(contact, await self.push(contact))
        self.assertEqual({"unknown_selfid": 2}, await self.store.owner_bot_counts())
        window = await self.store.unsummarized_timeline_window(session_id=self.session, scope="private", limit=10)
        self.assertEqual(3, window["total"])
        ctx, error = self.service._summary_context_from_sources(self.session, "private", {}, window["rows"])
        self.assertEqual("", error)
        self.assertEqual(("unknown_selfid", "qq_official"), (ctx.bot_id, ctx.platform))
        memory = await self.store.get_memory("first")
        self.assertEqual(self.derived, memory.metadata["companion_original_bot_id"])
        self.assertEqual("unknown_selfid", memory.subject.id)
        self.assertTrue(VisibilityPolicy().is_visible(memory, ctx)[0])
        ctx.bot_id = "another-bot"
        self.assertFalse(VisibilityPolicy().is_visible(memory, ctx)[0])
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(preview["already_healthy"])

    async def test_clinic_recovers_already_split_and_pending_pushes_once(self):
        await self.push("old")
        await self.push("pending")
        old = self.store._conn.execute("SELECT id FROM timeline WHERE message_id='old'").fetchone()
        batch_id = await self.store.create_summary_batch(
            self.session, "private", [old],
            {"platform": "小屋一号", "bot_id": self.derived, "owner_bot_id": self.derived,
             "persona_id": "main", "user_id": "user_alpha"},
        )
        await self.chat()
        await self.push("pending")
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertEqual(2, preview["counts"]["qq_proactive_memories"])
        self.assertEqual(0, preview["counts"]["multi_bot_splits"])
        self.assertEqual({self.derived: 2}, await self.store.owner_bot_counts())
        result = await apply_health_clinic_fix(self.store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(result["ok"])
        self.assertTrue(result["backup"])
        self.assertTrue(result["post_probe"]["healthy"])
        self.assertEqual({"unknown_selfid": 2}, await self.store.owner_bot_counts())
        batch = await self.store.summary_batch_context(batch_id)
        self.assertEqual("unknown_selfid", batch["batch_metadata"]["owner_bot_id"])
        self.assertEqual("qq_official", batch["batch_metadata"]["platform"])
        self.assertEqual("unknown_selfid", batch["events"][0]["subject_id"])
        await self.push("old")
        await self.push("new")
        self.assertEqual(4, self.store._conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0])
        again = await apply_health_clinic_fix(self.store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(again["already_healthy"])
        self.assertIsNone(again["backup"])

    async def test_no_cross_window_guess_or_override_of_explicit_owners(self):
        await self.chat()
        await self.push("foreign", bot="bot-foreign")
        await self.push("other", session="小屋一号:FriendMessage:user_beta")
        self.assertEqual("bot-foreign", (await self.store.get_memory("foreign")).owner_bot_id)
        self.assertEqual(self.derived, (await self.store.get_memory("other")).owner_bot_id)
        await self.chat(owner="real-bot")
        await self.push("ambiguous")
        self.assertEqual(self.derived, (await self.store.get_memory("ambiguous")).owner_bot_id)
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertEqual(0, preview["counts"]["qq_proactive_memories"])
        self.assertGreaterEqual(preview["counts"]["multi_bot_splits"], 2)

    async def test_configured_owner_wins_for_writes_and_historical_preview(self):
        await self.push("earlier")
        await self.chat()
        self.service.config.raw["identity"] = {
            "companion_bot_aliases": json_dumps({"小屋一号": {self.derived: "chosen-owner"}})
        }
        preview = await preview_health_clinic_fix(
            self.store, PROBE_ONEBOT_ALIAS_CONFLICT, service=self.service
        )
        self.assertEqual(0, preview["counts"]["qq_proactive_memories"])
        await self.push("manual")
        self.assertEqual("chosen-owner", (await self.store.get_memory("manual")).owner_bot_id)

    async def test_onebot_shared_experience_requires_the_same_native_login(self):
        async def share(mid, account):
            return await self.linkage._write({
                "kind": "shared_experience", "memory_id": mid, "content": f"一起看的电影 {mid}",
                "scope": "private", "session_id": self.session, "platform": "小屋一号",
                "metadata": {"owner_bot_id": account, "bot_id": "bot-" + account,
                             "user_id": "user_alpha", "persona_id": "main"},
            })

        await share("early", "123456")
        await self.chat(owner="123456", platform="aiocqhttp")
        await self.chat(owner="123456", platform="小屋一号")
        await share("recent", "123456")
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertEqual(1, preview["counts"]["qq_shared_experiences"])
        self.assertEqual(0, preview["counts"]["qq_proactive_memories"])
        result = await apply_health_clinic_fix(self.store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(result["post_probe"]["healthy"])
        for mid in ("early", "recent"):
            memory = await self.store.get_memory(mid)
            self.assertEqual("123456", memory.owner_bot_id)
            self.assertEqual("123456", memory.subject.id)
            self.assertEqual("aiocqhttp", memory.platform)
        await share("other", "654321")
        self.assertEqual("bot-654321", (await self.store.get_memory("other")).owner_bot_id)


class Pillar1IngestionContractTests(unittest.IsolatedAsyncioTestCase):
    """Pillar 1: Companion linkage, bridge, classifier, & external timeline pre-settle."""

    async def test_proactive_push_with_pc41_canonical_payload_preserves_full_identity_and_presettles_timeline(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                linkage = _make_linkage(service)
                mem_id = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "content": "今晚风有点凉，记得把窗户关好早点睡。",
                        "session_id": "demo_platform:FriendMessage:user_alpha",
                        "user_id": "user_alpha",
                        "user_name": "阿禾",
                        "platform": "demo_platform",
                        "scope": "private",
                        "visibility": "private_pair",
                        "owner_bot_id": "bot_primary",
                        "persona_id": "persona_main",
                        "subject": {"kind": "bot", "id": "bot_primary", "name": "小伴", "role": "assistant"},
                        "object": {"kind": "user", "id": "user_alpha", "name": "阿禾", "role": "user"},
                        "metadata": {"synthetic_session_id": "private_companion_v2:proactive:user_alpha"},
                    }
                )
                self.assertTrue(mem_id)

                row = service.store._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (mem_id,)
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual("demo_platform:FriendMessage:user_alpha", row["session_id"])
                self.assertEqual("private", row["scope"])
                self.assertEqual("private_pair", row["visibility"])
                self.assertEqual("demo_platform", row["platform"])
                self.assertEqual("bot_primary", row["owner_bot_id"])
                self.assertEqual("user", row["object_kind"])
                self.assertEqual("user_alpha", row["object_id"])
                self.assertEqual("阿禾", row["object_name"])

                tl_row = service.store._conn.execute(
                    "SELECT * FROM timeline WHERE session_id=?",
                    ("demo_platform:FriendMessage:user_alpha",),
                ).fetchone()
                self.assertIsNotNone(tl_row)
                # Verified chat-window proactive messages with valid platform + owner_bot_id +
                # persona_id + canonical UMO stay unsummarized so conversation_summary batches
                # include the proactive opener once the user replies.
                self.assertEqual("", tl_row["summarized_at"])
                self.assertEqual("bot_primary", tl_row["bot_id"])
                self.assertEqual("user_alpha", tl_row["object_id"])
                tl_meta = json_loads(tl_row["metadata"], {})
                self.assertEqual("persona_main", tl_meta.get("persona_id"))
                self.assertEqual("阿禾", tl_meta.get("user_name"))

                # Standalone proactive timeline rows must still NEVER trigger orphan summary backlog drains.
                backlog = await service.store.list_summary_backlog_sessions(limit=10)
                self.assertEqual([], backlog)
            finally:
                await service.aclose()

    async def test_legacy_synthetic_proactive_payload_is_defensively_canonicalized_in_linkage_and_bridge(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                linkage = _make_linkage(service)
                mem_id = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "content": "午休结束了吗？",
                        "session_id": "private_companion_v2:proactive:user_alpha",
                        "platform": "demo_platform",
                        "user_name": "unknown",
                        "owner_bot_id": "bot_primary",
                    }
                )
                row = service.store._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (mem_id,)
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", row["session_id"])
                self.assertEqual("private", row["scope"])
                self.assertEqual("private_pair", row["visibility"])
                self.assertEqual("user_alpha", row["object_id"])
                self.assertEqual("", row["object_name"])
                meta = json_loads(row["metadata"], {})
                self.assertEqual("private_companion_v2:proactive:user_alpha", meta.get("synthetic_session_id"))

                bridge = MemoryCompanionBridge(service)
                bridge_id = await bridge.record_proactive_message(
                    session_id="private_companion_v2:proactive:user_beta",
                    content="下午记得喝水哦。",
                    platform="demo_platform",
                    user_name="unknown",
                    metadata={"owner_bot_id": "bot_primary"},
                )
                brow = service.store._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (bridge_id,)
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_beta", brow["session_id"])
                self.assertEqual("private", brow["scope"])
                self.assertEqual("private_pair", brow["visibility"])
                self.assertEqual("user_beta", brow["object_id"])
                self.assertEqual("", brow["object_name"])
                self.assertEqual("bot_primary", brow["owner_bot_id"])
            finally:
                await service.aclose()

    async def test_group_proactive_message_preserves_group_id_and_never_pollutes_user_id(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                linkage = _make_linkage(service)
                mem_id = await linkage._write(
                    {
                        "kind": "proactive_message",
                        "content": "大家下午好，记得起来活动一下！",
                        "scope": "group",
                        "session_id": "demo_platform:GroupMessage:group_42",
                        "platform": "demo_platform",
                        "group_id": "group_42",
                        "owner_bot_id": "bot_primary",
                        "persona_id": "persona_main",
                        "object": {"kind": "group", "id": "group_42", "role": "proactive_target"},
                        "context": {
                            "scope": {
                                "kind": "group",
                                "native_scope_id": "group_42",
                                "platform": "demo_platform",
                                "account_id": "bot_primary",
                            }
                        },
                    }
                )
                row = service.store._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (mem_id,)
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual("group", row["scope"])
                self.assertEqual("demo_platform:GroupMessage:group_42", row["session_id"])
                self.assertEqual("group_42", row["group_id"])
                self.assertEqual("group", row["object_kind"])
                self.assertEqual("group_42", row["object_id"])
                self.assertEqual("bot_primary", row["owner_bot_id"])
                meta = json_loads(row["metadata"], {})
                self.assertEqual("group_42", meta.get("group_id"))
                self.assertNotEqual("group_42", meta.get("user_id", ""))
                self.assertNotIn("user_id", meta)

                # Legacy bridge path for group proactive message also fills group_id & avoids user_id pollution
                bridge = MemoryCompanionBridge(service)
                b_id = await bridge.record_proactive_message(
                    scope="group",
                    session_id="demo_platform:GroupMessage:group_99",
                    platform="demo_platform",
                    content="晚安群友们！",
                    metadata={"owner_bot_id": "bot_primary"},
                )
                brow = service.store._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (b_id,)
                ).fetchone()
                self.assertEqual("group", brow["scope"])
                self.assertEqual("group_99", brow["group_id"])
                self.assertEqual("group", brow["object_kind"])
                self.assertEqual("group_99", brow["object_id"])
                bmeta = json_loads(brow["metadata"], {})
                self.assertEqual("group_99", bmeta.get("group_id"))
                self.assertNotIn("user_id", bmeta)
            finally:
                await service.aclose()

    async def test_persona_life_keeps_journal_session_and_forwards_owner_bot_id(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                linkage = _make_linkage(service)
                mem_id = await linkage._write(
                    {
                        "kind": "persona_life",
                        "content": "今天整理书架时翻到了旧歌单。",
                        "session_id": "private_companion_v2:journal:daily",
                        "platform": "demo_platform",
                        "owner_bot_id": "bot_primary",
                        "persona_id": "persona_main",
                    }
                )
                row = service.store._conn.execute(
                    "SELECT * FROM memories WHERE id=?", (mem_id,)
                ).fetchone()
                self.assertEqual("private_companion_v2:journal:daily", row["session_id"])
                self.assertEqual("bot_primary", row["owner_bot_id"])
                self.assertEqual("bot_self", row["visibility"])
                meta = json_loads(row["metadata"], {})
                self.assertEqual("persona_main", meta.get("persona_id"))
            finally:
                await service.aclose()

    def test_classifier_external_record_populates_owner_bot_id_and_ignores_placeholders(self) -> None:
        clf = MemoryClassifier(capture_min_chars=2)
        rec = clf.external_record(
            source_plugin="private_companion_v2",
            memory_type="proactive_message",
            content="晚上好",
            session_id="demo_platform:FriendMessage:user_alpha",
            scope="private",
            platform="demo_platform",
            subject={"kind": "bot", "id": "bot_primary", "name": "小伴"},
            object={"kind": "user", "id": "user_alpha", "name": "阿禾"},
        )
        self.assertEqual("bot_primary", rec.owner_bot_id)

        rec_placeholder = clf.external_record(
            source_plugin="private_companion_v2",
            memory_type="proactive_message",
            content="晚上好",
            session_id="demo_platform:FriendMessage:user_alpha",
            scope="private",
            subject={"kind": "bot", "id": "self"},
            metadata={"owner_bot_id": "unknown"},
        )
        self.assertEqual("", rec_placeholder.owner_bot_id)


class Pillar2BacklogAndVisibilityTests(unittest.IsolatedAsyncioTestCase):
    """Pillar 2: Synthetic session parsing, strict ACLs, backlog exclusion & enrichment."""

    def test_parse_and_normalize_synthetic_proactive_session_never_leaks_prefix_as_platform(self) -> None:
        self.assertEqual(
            ("private", "user_alpha"),
            parse_scope_from_session("private_companion_v2:proactive:user_alpha"),
        )
        self.assertEqual(
            ("unknown", ""),
            parse_scope_from_session("private_companion_v2:proactive:unknown"),
        )
        norm = normalize_session_context_fields(
            session_id="private_companion_v2:proactive:user_alpha",
            scope="unknown",
        )
        self.assertEqual("private", norm["scope"])
        self.assertEqual("user_alpha", norm["user_id"])
        self.assertEqual("", norm["platform"])

    def test_visibility_policy_allows_matching_pair_and_strictly_blocks_cross_user_bot_platform_group(self) -> None:
        policy = VisibilityPolicy()
        mem = MemoryRecord(
            id="mem_synth_legacy",
            memory_type="conversation_summary",
            scope="private",
            visibility="private_pair",
            session_id="private_companion_v2:proactive:user_alpha",
            platform="demo_platform",
            owner_bot_id="bot_primary",
            subject=EntityRef(kind="bot", id="bot_primary"),
            object=EntityRef(kind="user", id="user_alpha"),
            content="主动提醒阿禾按时吃饭。",
            metadata={"owner_bot_id": "bot_primary"},
        )

        # Matching private context -> ALLOWED
        ok_ctx = SessionContext(
            session_id="demo_platform:FriendMessage:user_alpha",
            scope="private",
            platform="demo_platform",
            user_id="user_alpha",
            bot_id="bot_primary",
        )
        ok, reason = policy.is_visible(mem, ok_ctx)
        self.assertTrue(ok, f"Expected visible for matching pair, got reason={reason}")

        # Different user -> STRICTLY DENIED
        other_user_ctx = SessionContext(
            session_id="demo_platform:FriendMessage:user_beta",
            scope="private",
            platform="demo_platform",
            user_id="user_beta",
            bot_id="bot_primary",
        )
        ok_u, _ = policy.is_visible(mem, other_user_ctx)
        self.assertFalse(ok_u)

        # Different bot -> STRICTLY DENIED
        other_bot_ctx = SessionContext(
            session_id="demo_platform:FriendMessage:user_alpha",
            scope="private",
            platform="demo_platform",
            user_id="user_alpha",
            bot_id="bot_other",
        )
        ok_b, _ = policy.is_visible(mem, other_bot_ctx)
        self.assertFalse(ok_b)

        # Different platform -> STRICTLY DENIED
        other_plat_ctx = SessionContext(
            session_id="other_platform:FriendMessage:user_alpha",
            scope="private",
            platform="other_platform",
            user_id="user_alpha",
            bot_id="bot_primary",
        )
        ok_p, _ = policy.is_visible(mem, other_plat_ctx)
        self.assertFalse(ok_p)

        # Group context -> STRICTLY DENIED
        group_ctx = SessionContext(
            session_id="demo_platform:GroupMessage:group_100",
            scope="group",
            platform="demo_platform",
            group_id="group_100",
            user_id="user_alpha",
            bot_id="bot_primary",
        )
        ok_g, _ = policy.is_visible(mem, group_ctx)
        self.assertFalse(ok_g)

    async def test_backlog_excludes_synthetic_and_proactive_rows_and_enriches_real_sessions(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                now = utc_now()
                # Register real identity for user_alpha
                service.store._conn.execute(
                    """
                    INSERT INTO identities (
                        id, entity_kind, entity_id, platform, display_name,
                        aliases, confidence, created_at, updated_at
                    ) VALUES (?, 'user', ?, ?, ?, '[]', 0.95, ?, ?)
                    """,
                    ("id_alpha", "user_alpha", "demo_platform", "阿禾", now, now),
                )
                service.store._conn.commit()

                # Synthetic channels & non-chat event types -> MUST be excluded from backlog
                await service.store.add_timeline_event(
                    event_type="proactive_message",
                    session_id="private_companion_v2:proactive:user_alpha",
                    scope="private",
                    subject_id="self",
                    object_id="",
                    content="合成主动消息",
                )
                await service.store.add_timeline_event(
                    event_type="qzone_action",
                    session_id="private_companion:qzone",
                    scope="bot_self",
                    subject_id="self",
                    object_id="",
                    content="空间动态",
                )
                await service.store.add_timeline_event(
                    event_type="proactive_message",
                    session_id="demo_platform:FriendMessage:user_beta",
                    scope="private",
                    subject_id="bot_primary",
                    object_id="user_beta",
                    content="单独主动消息",
                )
                # Real private chat event -> MUST be included and enriched!
                await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id="demo_platform:FriendMessage:user_alpha",
                    scope="private",
                    subject_id="user_alpha",
                    object_id="bot_primary",
                    content="今天练完琴很开心",
                    metadata={
                        "platform": "demo_platform",
                        "bot_id": "bot_primary",
                        "owner_bot_id": "bot_primary",
                        "persona_id": "persona_main",
                        "user_id": "user_alpha",
                    },
                )

                backlog = await service.store.list_summary_backlog_sessions(limit=10)
                self.assertEqual(1, len(backlog))
                self.assertEqual("demo_platform:FriendMessage:user_alpha", backlog[0]["session_id"])

                # Enrich rejects synthetic channel
                self.assertIsNone(
                    await service._enrich_backlog_summary_context(
                        session_id="private_companion_v2:proactive:user_alpha",
                        scope="private",
                        bot_id="bot_primary",
                    )
                )
                # Enrich populates full SessionContext including identities display_name!
                ctx = await service._enrich_backlog_summary_context(
                    session_id="demo_platform:FriendMessage:user_alpha",
                    scope="private",
                    bot_id="bot_primary",
                )
                self.assertIsNotNone(ctx)
                self.assertEqual("demo_platform", ctx.platform)
                self.assertEqual("user_alpha", ctx.user_id)
                self.assertEqual("阿禾", ctx.user_name)
                self.assertEqual("bot_primary", ctx.bot_id)
                self.assertEqual("persona_main", ctx.persona_id)
            finally:
                await service.aclose()


class Pillar3AntiUnknownGuardrailsTests(unittest.TestCase):
    """Pillar 3: SessionContext.label, prompt rules, & validator ungrounded-'unknown' checks."""

    def test_session_context_label_never_emits_literal_unknown(self) -> None:
        private_empty = SessionContext(session_id="s1", scope="private")
        group_empty = SessionContext(session_id="g1", scope="group")
        unknown_empty = SessionContext(session_id="u1", scope="unknown")
        for ctx in (private_empty, group_empty, unknown_empty):
            self.assertNotIn("unknown", ctx.label.lower())
        self.assertIn("私聊", private_empty.label)
        self.assertIn("群聊", group_empty.label)

    def test_summarizer_omits_unknown_speaker_id_and_flags_ungrounded_unknown_only(self) -> None:
        summarizer = MemorySummarizer()
        ctx = SessionContext(session_id="demo_platform:FriendMessage:user_alpha", scope="private")
        rows = [
            {
                "event_type": "bot_reply",
                "subject_id": "unknown",
                "content": "记得早点休息哦",
                "metadata": {"sender_id": "unknown"},
            }
        ]
        prompt_rows = summarizer.rows_for_prompt(rows)
        transcript_lines, _ = summarizer._transcript_lines_and_rows(prompt_rows)
        self.assertEqual(1, len(transcript_lines))
        parsed_line = json.loads(transcript_lines[0])
        self.assertEqual("", parsed_line["speaker_id"])

        prompt = summarizer._build_prompt(prompt_rows, ctx.label)
        self.assertIn("unknown", prompt)  # rule 6 explicitly forbids fabricating 'unknown'
        self.assertNotIn('"speaker_id": "unknown"', prompt)

        # Ungrounded 'unknown' in summary / canonical_summary / key_facts MUST be flagged
        for summary_text, canon_text, facts in (
            ("向 unknown 道了晚安。", "", []),
            ("正常总结", "unknown 今天很累", []),
            ("正常总结", "", ["提醒 unknown 喝水"]),
        ):
            warning = summarizer._detect_generic_person_style_warning(
                summary_text,
                prompt_rows,
                canonical_summary=canon_text,
                key_facts=facts,
            )
            self.assertTrue(warning, f"Expected ungrounded unknown warning for {(summary_text, canon_text, facts)}")

        # Grounded 'unknown' literally present in raw source text MUST be allowed
        grounded_rows = [
            {
                "event_type": "user_message",
                "subject_id": "user_alpha",
                "content": "程序报错显示 unknown error 了",
                "metadata": {},
            }
        ]
        grounded_warning = summarizer._detect_generic_person_style_warning(
            "阿禾反馈程序报错显示 unknown error。",
            grounded_rows,
            canonical_summary="排查 unknown error 报错",
            key_facts=["遇到 unknown error"],
        )
        self.assertEqual("", grounded_warning)


class Pillar4LosslessRepairAndApiTests(unittest.IsolatedAsyncioTestCase):
    """Pillar 4: Lossless repair, byte-for-byte revert, startup auto-heal, & Page API."""

    def _seed_historical_corrupted_db(self, store: MemoryStore) -> dict[str, str]:
        now = utc_now()
        conn = store._conn
        ids: dict[str, str] = {}

        # Canonical identity & private FriendMessage history for user_alpha ("阿禾")
        conn.execute(
            """
            INSERT INTO identities (
                id, entity_kind, entity_id, platform, display_name,
                aliases, confidence, created_at, updated_at
            ) VALUES (?, 'user', 'user_alpha', 'demo_platform', '阿禾', '[]', 0.95, ?, ?)
            """,
            ("id_alpha", now, now),
        )
        # Ambiguous user_ambig with two tied top-confidence names across platforms ("甲", "乙")
        conn.execute(
            """
            INSERT INTO identities (
                id, entity_kind, entity_id, platform, display_name,
                aliases, confidence, created_at, updated_at
            ) VALUES
                ('id_ambig_1', 'user', 'user_ambig', 'demo_platform', '甲', '[]', 0.9, ?, ?),
                ('id_ambig_2', 'user', 'user_ambig', 'alt_platform', '乙', '[]', 0.9, ?, ?)
            """,
            (now, now, now, now),
        )

        # Existing canonical private memories so resolver learns FriendMessage + platform + bot_id
        for mem_id, uid, uname in (
            ("mem_canon_alpha", "user_alpha", "阿禾"),
            ("mem_canon_ambig", "user_ambig", "甲"),
        ):
            conn.execute(
                """
                INSERT INTO memories (
                    id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                    subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                    content, lifecycle, metadata, created_at, updated_at
                ) VALUES (
                    ?, 'conversation_summary', 'private', 'private_pair',
                    ?, 'demo_platform', 'bot_primary',
                    'bot', 'bot_primary', '小伴', 'user', ?, ?,
                    '正常私聊对话记忆', 'active', '{}', ?, ?
                )
                """,
                (mem_id, f"demo_platform:FriendMessage:{uid}", uid, uname, now, now),
            )

        # Raw timeline events: one clean, one literally mentioning 'unknown error'
        conn.execute(
            """
            INSERT INTO timeline (
                id, event_type, session_id, scope, subject_id, object_id,
                content, bot_id, metadata, created_at, occurred_at, summarized_at
            ) VALUES
                ('tl_clean_1', 'proactive_message', 'private_companion_v2:proactive:user_alpha',
                 'private', 'self', '', '晚上记得早点睡哦', '', '{}', ?, ?, 'mem_sum_ungrounded'),
                ('tl_grounded_1', 'user_message', 'private_companion_v2:proactive:user_alpha',
                 'private', 'user_alpha', 'bot_primary', '刚才控制台报错 unknown error', '', '{}', ?, ?, 'mem_sum_grounded'),
                ('tl_unsumm_1', 'proactive_message', 'private_companion_v2:proactive:user_alpha',
                 'private', 'self', '', '午安问候', '', '{}', ?, ?, '')
            """,
            (now, now, now, now, now, now),
        )

        # 1) Historical proactive_message on synthetic channel
        ids["proactive"] = "mem_synth_proactive"
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_synth_proactive', 'proactive_message', 'private', 'bot_self',
                'private_companion_v2:proactive:user_alpha', 'demo_platform', '',
                'bot', 'self', '', 'user', '', '',
                '晚上记得早点睡哦', 'active', '{}', ?, ?
            )
            """,
            (now, now),
        )

        # 2) Historical conversation_summary with ungrounded 'unknown'
        ids["sum_ungrounded"] = "mem_sum_ungrounded"
        sum_meta = json_dumps(
            {
                "summary": "主动给 unknown 发了晚安提醒。",
                "canonical_summary": "提醒 unknown 早点睡",
                "key_facts": ["关心 unknown 的作息"],
                "source_event_ids": ["tl_clean_1"],
            }
        )
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_sum_ungrounded', 'conversation_summary', 'private', 'private_pair',
                'private_companion_v2:proactive:user_alpha', '', '',
                'bot', 'self', '', 'user', '', '',
                '主动给 unknown 发了晚安提醒。', 'active', ?, ?, ?
            )
            """,
            (sum_meta, now, now),
        )
        # Seed a stale embedding for mem_sum_ungrounded to confirm deletion on content change
        conn.execute(
            """
            INSERT INTO memory_embeddings (
                memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
            ) VALUES ('mem_sum_ungrounded', 'p1', 'h1', 2, '[0.1, 0.2]', ?, ?)
            """,
            (now, now),
        )

        # 3) Historical conversation_summary where 'unknown' IS grounded in raw source event
        ids["sum_grounded"] = "mem_sum_grounded"
        grounded_meta = json_dumps(
            {
                "summary": "讨论了控制台报错 unknown error。",
                "canonical_summary": "报错 unknown error",
                "key_facts": ["出现 unknown error"],
                "source_event_ids": ["tl_grounded_1"],
            }
        )
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_sum_grounded', 'conversation_summary', 'private', 'private_pair',
                'private_companion_v2:proactive:user_alpha', '', '',
                'bot', 'self', '', 'user', '', '',
                '讨论了控制台报错 unknown error。', 'active', ?, ?, ?
            )
            """,
            (grounded_meta, now, now),
        )

        # 4) Historical self_action under synthetic channel (plus grounded 'unknown error' + scope='unknown')
        ids["self_action"] = "mem_synth_self_action"
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_synth_self_action', 'self_action', 'unknown', 'bot_self',
                'private_companion_v2:proactive:user_alpha', '', '',
                'bot', 'self', '', 'user', '', '',
                '主动发消息关心 unknown', 'active', '{}', ?, ?
            )
            """,
            (now, now),
        )
        ids["self_action_grounded"] = "mem_self_action_grounded"
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_self_action_grounded', 'self_action', 'unknown', 'bot_self',
                'private_companion_v2:proactive:user_alpha', '', '',
                'bot', 'self', '', 'user', '', '',
                '提醒排查 unknown error 问题', 'active', ?, ?, ?
            )
            """,
            (json_dumps({"source_event_ids": ["tl_grounded_1"]}), now, now),
        )
        # Historical conversation_summary with scope='unknown' and visibility='bot_self'
        ids["sum_unknown_scope"] = "mem_sum_unknown_scope"
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_sum_unknown_scope', 'conversation_summary', 'unknown', 'bot_self',
                'private_companion_v2:proactive:user_alpha', '', '',
                'bot', 'self', '', 'user', '', '',
                '提醒 unknown 记得带伞。', 'active', ?, ?, ?
            )
            """,
            (json_dumps({"source_event_ids": ["tl_clean_1"]}), now, now),
        )

        # 5) Ambiguous-name synthetic summary -> repair routing, do NOT guess text replacement
        ids["sum_ambig"] = "mem_sum_ambig"
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_sum_ambig', 'conversation_summary', 'private', 'private_pair',
                'private_companion_v2:proactive:user_ambig', '', '',
                'bot', 'self', '', 'user', '', '',
                '给 unknown 发了消息', 'active', '{}', ?, ?
            )
            """,
            (now, now),
        )

        # 6) Orphan non-private synthetic conversation_summary stub (private_companion:qzone)
        ids["orphan_qzone"] = "mem_orphan_qzone"
        conn.execute(
            """
            INSERT INTO memories (
                id, memory_type, scope, visibility, session_id, platform, owner_bot_id,
                subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                content, lifecycle, metadata, created_at, updated_at
            ) VALUES (
                'mem_orphan_qzone', 'conversation_summary', 'bot_self', 'bot_self',
                'private_companion:qzone', '', '',
                'bot', 'self', '', 'topic', '', '',
                '空间动态摘要占位', 'active', '{}', ?, ?
            )
            """,
            (now, now),
        )

        # 7) Knowledge nodes (1 person node 'unknown' + 1 colliding bot node) and edge
        conn.execute(
            """
            INSERT INTO knowledge_nodes (
                id, node_type, node_key, label, scope, session_id, metadata, created_at, updated_at
            ) VALUES
                ('kn_canon_bot', 'bot', 'bot:self', '小伴', 'private', 'demo_platform:FriendMessage:user_alpha', '{}', ?, ?),
                ('kn_synth_bot', 'bot', 'bot:self', '小伴', 'private', 'private_companion_v2:proactive:user_alpha', '{}', ?, ?),
                ('kn_synth_person', 'person', 'person:user_alpha', 'unknown', 'private', 'private_companion_v2:proactive:user_alpha', '{}', ?, ?)
            """,
            (now, now, now, now, now, now),
        )
        conn.execute(
            """
            INSERT INTO knowledge_edges (
                id, source_node_id, target_node_id, relation_type, scope, session_id, metadata, created_at, updated_at
            ) VALUES (
                'ke_synth_1', 'kn_synth_bot', 'kn_synth_person', 'cares_about',
                'private', 'private_companion_v2:proactive:user_alpha', '{}', ?, ?
            )
            """,
            (now, now),
        )
        conn.commit()
        return ids

    async def test_lossless_preview_apply_idempotency_recall_and_byte_exact_revert(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            store = _make_store(tmpdir)
            try:
                self._seed_historical_corrupted_db(store)

                # Snapshot exact pre-repair rows for byte-exact revert verification
                before_memories = {
                    r["id"]: dict(r)
                    for r in store._conn.execute("SELECT * FROM memories ORDER BY id").fetchall()
                }
                before_nodes = {
                    r["id"]: dict(r)
                    for r in store._conn.execute("SELECT * FROM knowledge_nodes ORDER BY id").fetchall()
                }
                before_edges = {
                    r["id"]: dict(r)
                    for r in store._conn.execute("SELECT * FROM knowledge_edges ORDER BY id").fetchall()
                }
                before_tl = {
                    r["id"]: r["summarized_at"]
                    for r in store._conn.execute("SELECT id, summarized_at FROM timeline").fetchall()
                }

                # 1) PREVIEW (dry_run=True): must report targets & mutate ZERO rows
                preview = await store.repair_synthetic_proactive_unknown_records(action="preview")
                self.assertTrue(preview["ok"])
                self.assertTrue(preview["dry_run"])
                self.assertGreater(preview["affected_total"], 0)
                self.assertEqual(0, preview["repaired_total"])
                after_preview_sum = store._conn.execute(
                    "SELECT session_id, content FROM memories WHERE id='mem_sum_ungrounded'"
                ).fetchone()
                self.assertEqual("private_companion_v2:proactive:user_alpha", after_preview_sum["session_id"])
                self.assertIn("unknown", after_preview_sum["content"])

                # 2) APPLY: lossless repair across all tables
                applied = await store.repair_synthetic_proactive_unknown_records(action="apply")
                self.assertTrue(applied["ok"])
                self.assertFalse(applied["dry_run"])
                self.assertTrue(Path(applied["backup_path"]).is_file())
                self.assertGreater(applied["repaired_total"], 0)
                self.assertIn("mem_sum_ungrounded", applied["repaired_memory_ids"])

                # Check proactive_message repaired losslessly
                p_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_synth_proactive'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", p_row["session_id"])
                self.assertEqual("private_pair", p_row["visibility"])
                self.assertEqual("bot_primary", p_row["owner_bot_id"])
                self.assertEqual("user_alpha", p_row["object_id"])
                self.assertEqual("阿禾", p_row["object_name"])
                self.assertEqual("active", p_row["lifecycle"])

                # Check ungrounded summary repaired losslessly (text + JSON meta + FTS + stale embedding deleted)
                u_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_sum_ungrounded'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", u_row["session_id"])
                self.assertEqual("demo_platform", u_row["platform"])
                self.assertEqual("bot_primary", u_row["owner_bot_id"])
                self.assertEqual("private_pair", u_row["visibility"])
                self.assertEqual("active", u_row["lifecycle"])
                self.assertEqual("主动给 阿禾 发了晚安提醒。", u_row["content"])
                u_meta = json_loads(u_row["metadata"], {})
                self.assertEqual("主动给 阿禾 发了晚安提醒。", u_meta["summary"])
                self.assertEqual("提醒 阿禾 早点睡", u_meta["canonical_summary"])
                self.assertEqual(["关心 阿禾 的作息"], u_meta["key_facts"])
                self.assertIn(BACKUP_META_KEY, u_meta)
                emb_left = store._conn.execute(
                    "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id='mem_sum_ungrounded'"
                ).fetchone()[0]
                self.assertEqual(0, emb_left)

                # Verify repaired summary is immediately visible in canonical private recall & blocked for other user!
                policy = VisibilityPolicy()
                repaired_mem = await store.get_memory("mem_sum_ungrounded")
                self.assertIsNotNone(repaired_mem)
                vis_ok, _ = policy.is_visible(
                    repaired_mem,
                    SessionContext(
                        session_id="demo_platform:FriendMessage:user_alpha",
                        scope="private",
                        platform="demo_platform",
                        user_id="user_alpha",
                        bot_id="bot_primary",
                    ),
                )
                self.assertTrue(vis_ok)
                vis_other, _ = policy.is_visible(
                    repaired_mem,
                    SessionContext(
                        session_id="demo_platform:FriendMessage:user_beta",
                        scope="private",
                        platform="demo_platform",
                        user_id="user_beta",
                        bot_id="bot_primary",
                    ),
                )
                self.assertFalse(vis_other)

                # Check grounded 'unknown error' summary kept verbatim text while fixing identity/session!
                g_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_sum_grounded'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", g_row["session_id"])
                self.assertEqual("bot_primary", g_row["owner_bot_id"])
                self.assertIn("unknown error", g_row["content"])

                # Check ambiguous-name user kept 'unknown' text untouched (no guessing) while fixing session!
                a_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_sum_ambig'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_ambig", a_row["session_id"])
                self.assertIn("unknown", a_row["content"])

                # Check historical scope='unknown' + visibility='bot_self' summary repaired & visible
                us_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_sum_unknown_scope'"
                ).fetchone()
                self.assertEqual("private", us_row["scope"])
                self.assertEqual("private_pair", us_row["visibility"])
                self.assertEqual("demo_platform:FriendMessage:user_alpha", us_row["session_id"])
                self.assertEqual("提醒 阿禾 记得带伞。", us_row["content"])
                us_mem = await store.get_memory("mem_sum_unknown_scope")
                self.assertIsNotNone(us_mem)
                us_ok, _ = policy.is_visible(
                    us_mem,
                    SessionContext(
                        session_id="demo_platform:FriendMessage:user_alpha",
                        scope="private",
                        platform="demo_platform",
                        user_id="user_alpha",
                        bot_id="bot_primary",
                    ),
                )
                self.assertTrue(us_ok)

                # Check self_action: ungrounded repaired + scope='private', grounded 'unknown error' preserved!
                sa_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_synth_self_action'"
                ).fetchone()
                self.assertEqual("private", sa_row["scope"])
                self.assertEqual("private_pair", sa_row["visibility"])
                self.assertEqual("主动发消息关心 阿禾", sa_row["content"])

                sag_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_self_action_grounded'"
                ).fetchone()
                self.assertEqual("private", sag_row["scope"])
                self.assertEqual("private_pair", sag_row["visibility"])
                self.assertIn("unknown error", sag_row["content"])

                # Check orphan qzone summary was soft-archived (not deleted!)
                q_row = store._conn.execute(
                    "SELECT * FROM memories WHERE id='mem_orphan_qzone'"
                ).fetchone()
                self.assertIsNotNone(q_row)
                self.assertEqual("archived", q_row["lifecycle"])

                # Check KG person node repaired cleanly & colliding bot node skipped without error
                kn_person = store._conn.execute(
                    "SELECT * FROM knowledge_nodes WHERE id='kn_synth_person'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", kn_person["session_id"])
                self.assertEqual("阿禾", kn_person["label"])
                ke_row = store._conn.execute(
                    "SELECT * FROM knowledge_edges WHERE id='ke_synth_1'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", ke_row["session_id"])

                # Check unsummarized synthetic timeline row was pre-settled
                tl_unsumm = store._conn.execute(
                    "SELECT summarized_at FROM timeline WHERE id='tl_unsumm_1'"
                ).fetchone()
                self.assertTrue(tl_unsumm["summarized_at"].startswith("external:"))

                # 3) IDEMPOTENCY: second apply must report 0 changes
                second_apply = await store.repair_synthetic_proactive_unknown_records(action="apply")
                self.assertEqual(0, second_apply["repaired_total"])

                # 4) REVERT: byte-for-byte restoration of all repaired records
                reverted = await store.repair_synthetic_proactive_unknown_records(action="revert")
                self.assertTrue(reverted["ok"])
                self.assertGreater(reverted["reverted_total"], 0)

                compare_mem_cols = (
                    "scope",
                    "session_id",
                    "platform",
                    "owner_bot_id",
                    "visibility",
                    "subject_kind",
                    "subject_id",
                    "subject_name",
                    "object_kind",
                    "object_id",
                    "object_name",
                    "content",
                    "lifecycle",
                )
                for mid, orig in before_memories.items():
                    cur = dict(store._conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone())
                    for col in compare_mem_cols:
                        self.assertEqual(orig[col], cur[col], f"Mismatch on memory {mid}.{col}")
                    self.assertEqual(json_loads(orig["metadata"], {}), json_loads(cur["metadata"], {}))

                for nid, orig in before_nodes.items():
                    cur = dict(store._conn.execute("SELECT * FROM knowledge_nodes WHERE id=?", (nid,)).fetchone())
                    self.assertEqual(orig["session_id"], cur["session_id"])
                    self.assertEqual(orig["label"], cur["label"])
                    self.assertEqual(json_loads(orig["metadata"], {}), json_loads(cur["metadata"], {}))

                for eid, orig in before_edges.items():
                    cur = dict(store._conn.execute("SELECT * FROM knowledge_edges WHERE id=?", (eid,)).fetchone())
                    self.assertEqual(orig["session_id"], cur["session_id"])
                    self.assertEqual(json_loads(orig["metadata"], {}), json_loads(cur["metadata"], {}))

                for tid, orig_sum in before_tl.items():
                    cur_sum = store._conn.execute(
                        "SELECT summarized_at FROM timeline WHERE id=?", (tid,)
                    ).fetchone()["summarized_at"]
                    self.assertEqual(orig_sum, cur_sum)

                # 5) Startup auto-heal MUST respect explicit revert marker and NOT re-apply!
                auto_after_revert = run_startup_auto_heal_sync(store)
                self.assertTrue(auto_after_revert.get("skipped"))
                self.assertEqual("already_completed", auto_after_revert.get("reason"))
                self.assertIn("reverted", auto_after_revert.get("marker", ""))
            finally:
                store.close()

    async def test_startup_auto_heal_runs_once_on_dirty_db_and_is_noop_on_clean_db(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            db_path = Path(tmpdir) / "clean.db"
            store = MemoryStore(db_path)
            store.initialize()
            marker = store._conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?", (STARTUP_MARKER_KEY,)
            ).fetchone()
            self.assertIsNotNone(marker)
            self.assertTrue(marker["value"].startswith("v1:noop:"))
            store.close()

            # Simulate an upgrade from older version with historical corrupted rows (no marker/trigger yet)
            dirty_path = Path(tmpdir) / "dirty.db"
            dirty = MemoryStore(dirty_path)
            dirty.initialize()
            self._seed_historical_corrupted_db(dirty)
            dirty._conn.execute("DELETE FROM schema_metadata WHERE key=?", (STARTUP_MARKER_KEY,))
            dirty._conn.execute("DROP TRIGGER IF EXISTS trg_memories_retrieval_revision_update")
            rev_before = int(
                dirty._conn.execute(
                    "SELECT revision FROM retrieval_revision WHERE singleton=1"
                ).fetchone()[0]
                or 0
            )
            dirty._conn.commit()
            dirty.close()

            # Re-open & initialize -> triggers initialize first, then startup self-healing runs automatically!
            reopened = MemoryStore(dirty_path)
            reopened.initialize()
            try:
                u_row = reopened._conn.execute(
                    "SELECT session_id, content, owner_bot_id FROM memories WHERE id='mem_sum_ungrounded'"
                ).fetchone()
                self.assertEqual("demo_platform:FriendMessage:user_alpha", u_row["session_id"])
                self.assertEqual("bot_primary", u_row["owner_bot_id"])
                self.assertEqual("主动给 阿禾 发了晚安提醒。", u_row["content"])

                rev_after = int(
                    reopened._conn.execute(
                        "SELECT revision FROM retrieval_revision WHERE singleton=1"
                    ).fetchone()[0]
                    or 0
                )
                self.assertGreater(rev_after, rev_before)

                marker2 = reopened._conn.execute(
                    "SELECT value FROM schema_metadata WHERE key=?", (STARTUP_MARKER_KEY,)
                ).fetchone()
                self.assertTrue(marker2["value"].startswith("v1:applied:"))

                # Subsequent call is a zero-scan skip
                again = run_startup_auto_heal_sync(reopened)
                self.assertTrue(again.get("skipped"))
            finally:
                reopened.close()

    async def test_page_api_repair_proactive_identity_endpoint_guards_and_actions(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            service = _make_service(tmpdir)
            try:
                self._seed_historical_corrupted_db(service.store)
                plugin = SimpleNamespace(
                    context=SimpleNamespace(),
                    service=service,
                    memory_companion=None,
                )
                api = page_api.PluginPageApi(plugin)

                orig_jsonify = page_api.jsonify
                orig_request = getattr(page_api, "request", None)

                class _DummyResponse:
                    def __init__(self, payload: dict):
                        self.payload = payload
                        self.status_code = 200

                def fake_jsonify(data: dict):
                    return _DummyResponse(data)

                page_api.jsonify = fake_jsonify
                try:
                    # 1) Non-admin rejected 403
                    api._dashboard_admin_state = lambda: "denied"
                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"action": "preview"}))
                    resp_denied = await api.repair_proactive_identity()
                    self.assertEqual(403, resp_denied.status_code)

                    # 2) Admin: invalid action -> 400
                    api._dashboard_admin_state = lambda: "allowed"
                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"action": "delete_all"}))
                    resp_bad = await api.repair_proactive_identity()
                    self.assertEqual(400, resp_bad.status_code)

                    # 3) Admin: preview -> apply -> revert all 200 OK
                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"action": "preview"}))
                    resp_prev = await api.repair_proactive_identity()
                    self.assertEqual(200, resp_prev.status_code)
                    self.assertTrue(resp_prev.payload["success"])
                    self.assertGreater(resp_prev.payload["data"]["affected_total"], 0)

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"action": "apply"}))
                    resp_app = await api.repair_proactive_identity()
                    self.assertEqual(200, resp_app.status_code)
                    self.assertGreater(resp_app.payload["data"]["repaired_total"], 0)

                    page_api.request = SimpleNamespace(get_json=AsyncMock(return_value={"action": "revert"}))
                    resp_rev = await api.repair_proactive_identity()
                    self.assertEqual(200, resp_rev.status_code)
                    self.assertGreater(resp_rev.payload["data"]["reverted_total"], 0)
                finally:
                    page_api.jsonify = orig_jsonify
                    page_api.request = orig_request
            finally:
                await service.aclose()


if __name__ == "__main__":
    unittest.main()

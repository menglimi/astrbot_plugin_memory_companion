from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.bridge import (
    MemoryCompanionBridge,
    _clean_identity_token,
)
from astrbot_plugin_memory_companion.core.classifier import MemoryClassifier
from astrbot_plugin_memory_companion.core.memory_lifecycle import (
    evaluate_memory_lifecycle,
    is_memory_lifecycle_eligible,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.scope_envelope import (
    ScopeEnvelope,
    normalize_owner_bot_id,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.webchat_hygiene import (
    is_native_webchat_owner_bot,
    is_webchat_window_identity,
)

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class WebChatOwnerIdentityPreservationTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, config_overrides: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        cfg = {"retrieval": {"mode": "basic"}}
        if config_overrides:
            cfg.update(config_overrides)
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    def test_native_webchat_owner_bot_id_preserved_while_other_platforms_unchanged(self) -> None:
        self.assertTrue(is_native_webchat_owner_bot("webchat", "webchat"))
        self.assertTrue(is_native_webchat_owner_bot("WebChat", "webchat"))
        self.assertFalse(is_native_webchat_owner_bot("webchat", "aiocqhttp"))
        self.assertFalse(is_native_webchat_owner_bot("webchat", ""))
        self.assertFalse(is_native_webchat_owner_bot("aiocqhttp", "aiocqhttp"))
        self.assertFalse(is_native_webchat_owner_bot("telegram", "telegram"))
        self.assertFalse(is_native_webchat_owner_bot("self", "webchat"))

        # bridge._clean_identity_token
        self.assertEqual("webchat", _clean_identity_token("webchat", platform="webchat"))
        self.assertEqual("", _clean_identity_token("aiocqhttp", platform="aiocqhttp"))
        self.assertEqual("", _clean_identity_token("telegram", platform="telegram"))
        self.assertEqual("", _clean_identity_token("self", platform="webchat"))
        self.assertEqual("10001", _clean_identity_token("10001", platform="aiocqhttp"))

        # scope_envelope.normalize_owner_bot_id
        self.assertEqual("webchat", normalize_owner_bot_id("webchat", platform="webchat"))
        self.assertEqual("", normalize_owner_bot_id("aiocqhttp", platform="aiocqhttp"))
        self.assertEqual("", normalize_owner_bot_id("telegram", platform="telegram"))
        self.assertEqual("", normalize_owner_bot_id("QQ", platform="qq"))
        self.assertEqual("", normalize_owner_bot_id("qq", platform="onebot_qq"))
        self.assertEqual("bot-qq-1", normalize_owner_bot_id("bot-qq-1", platform="aiocqhttp"))

        # classifier.external_record preserves webchat owner_bot_id
        classifier = MemoryClassifier()
        rec_web = classifier.external_record(
            content="小白金喜欢喝乌龙茶",
            memory_type="proactive_message",
            scope="private",
            session_id="webchat:FriendMessage:webchat!小白金!11223344",
            platform="webchat",
            metadata={"owner_bot_id": "webchat", "user_id": "小白金"},
        )
        self.assertEqual("webchat", rec_web.owner_bot_id)
        self.assertEqual("webchat", rec_web.metadata.get("owner_bot_id"))

        # Other platforms still strip platform-echo owner_bot_id
        rec_qq = classifier.external_record(
            content="群测试",
            memory_type="proactive_message",
            scope="private",
            session_id="aiocqhttp:FriendMessage:456",
            platform="aiocqhttp",
            metadata={"owner_bot_id": "aiocqhttp", "user_id": "456"},
        )
        self.assertEqual("", rec_qq.owner_bot_id)

        # ScopeEnvelope & memory_lifecycle honor webchat native owner_bot_id
        env_rec = ScopeEnvelope.from_record(rec_web)
        ctx_web = SessionContext(
            scope="private",
            session_id="webchat:FriendMessage:webchat!小白金!11223344",
            platform="webchat",
            user_id="小白金",
            bot_id="webchat",
        )
        env_ctx = ScopeEnvelope.from_context(ctx_web)
        self.assertEqual("webchat", env_rec.owner_bot_id)
        self.assertEqual("webchat", env_ctx.owner_bot_id)
        self.assertTrue(is_memory_lifecycle_eligible(rec_web, ctx_web))
        self.assertTrue(evaluate_memory_lifecycle(rec_web, ctx_web).eligible)

        # Core memory distillation owner check accepts native webchat owner_bot_id
        rec_web_distill = MemoryRecord(
            id="m-web-distill",
            memory_type="user_preference",
            subject=EntityRef(kind="user", id="小白金", name="小白金"),
            object=EntityRef.bot_self("webchat"),
            scope="private",
            session_id="webchat:FriendMessage:webchat!小白金!11223344",
            platform="webchat",
            visibility="private_pair",
            lifecycle="stable_memory",
            owner_bot_id="webchat",
            content="小白金喜欢在晚上听轻音乐。",
            metadata={"owner_bot_id": "webchat", "persona_id": "default"},
        )
        owner_tuple = MemoryCompanionService._core_distill_owner(rec_web_distill)
        self.assertIsNotNone(owner_tuple)
        self.assertEqual("webchat", owner_tuple[2])

    async def test_bridge_proactive_push_preserves_webchat_owner_bot_id(self) -> None:
        recorded: list[dict] = []

        async def _fake_record_event(**kwargs):
            recorded.append(dict(kwargs))
            return "mem-1"

        plugin = SimpleNamespace(
            service=SimpleNamespace(config=SimpleNamespace(bool=lambda *_a, **_kw: False)),
            context=None,
        )
        bridge = MemoryCompanionBridge(plugin)
        bridge.record_event = _fake_record_event  # type: ignore[method-assign]

        await bridge.record_proactive_message(
            content="晚上好，记得早点休息。",
            platform="webchat",
            scope="private",
            session_id="webchat:FriendMessage:webchat!小白金!11223344",
            metadata={"owner_bot_id": "webchat", "user_id": "小白金", "user_name": "小白金"},
        )
        await bridge.record_proactive_message(
            content="QQ 测试",
            platform="aiocqhttp",
            scope="private",
            session_id="aiocqhttp:FriendMessage:456",
            metadata={"owner_bot_id": "aiocqhttp", "user_id": "456"},
        )

        self.assertEqual(2, len(recorded))
        self.assertEqual("bot", recorded[0]["subject"]["kind"])
        self.assertEqual("webchat", recorded[0]["subject"]["id"])
        self.assertNotIn("subject", recorded[1])

    async def test_resolve_search_window_context_preserves_native_webchat_bot_id(self) -> None:
        service = self.make_service()
        store = service.store
        await store.insert_memory(
            MemoryRecord(
                id="m-web-search-ctx",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="webchat!小白金!11223344", name="小白金"),
                object=EntityRef.bot_self("webchat"),
                scope="private",
                session_id="webchat:FriendMessage:webchat!小白金!11223344",
                platform="webchat",
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id="webchat",
                content="小白金喜欢喝乌龙茶。",
                metadata={"owner_bot_id": "webchat", "persona_id": "default"},
                occurred_at="2026-12-20T10:00:00+00:00",
            )
        )
        ctx = await store.resolve_search_window_context(
            scope="private",
            session_id="webchat:FriendMessage:webchat!小白金!11223344",
            user_id="webchat!小白金!11223344",
        )
        self.assertEqual("webchat", ctx["bot_id"])
        self.assertEqual("default", ctx["persona_id"])

        # Misattributed owner_bot_id="webchat" on non-webchat platform (aiocqhttp) is STILL rejected
        service_qq = self.make_service()
        await service_qq.store.insert_memory(
            MemoryRecord(
                id="m-qq-bad-bot",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="456", name="QQ用户"),
                object=EntityRef.bot_self("webchat"),
                scope="private",
                session_id="aiocqhttp:FriendMessage:456",
                platform="aiocqhttp",
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id="webchat",
                content="测试条目。",
                metadata={"owner_bot_id": "webchat", "persona_id": "p1"},
                occurred_at="2026-12-20T10:00:00+00:00",
            )
        )
        ctx_qq = await service_qq.store.resolve_search_window_context(
            scope="private",
            session_id="aiocqhttp:FriendMessage:456",
            user_id="456",
        )
        self.assertEqual("", ctx_qq["bot_id"])


class WebChatSmartWindowTieringTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, config_overrides: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        cfg = {"retrieval": {"mode": "basic"}}
        if config_overrides:
            cfg.update(config_overrides)
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    async def _insert_webchat_memory(
        self,
        store: MemoryStore,
        *,
        mem_id: str,
        target_id: str,
        username: str,
        session_id: str | None = None,
        source_plugin: str = "",
        occurred_at: str = "2026-12-24T12:00:00+00:00",
    ) -> None:
        sid = session_id or f"webchat:FriendMessage:{target_id}"
        await store.insert_memory(
            MemoryRecord(
                id=mem_id,
                memory_type="user_preference",
                subject=EntityRef(kind="user", id=target_id, name=username),
                object=EntityRef.bot_self("webchat"),
                scope="private",
                session_id=sid,
                platform="webchat",
                visibility="private_pair",
                lifecycle="stable_memory",
                owner_bot_id="webchat",
                source_plugin=source_plugin,
                content=f"{username} 的网页聊天记录 {mem_id}",
                metadata={"owner_bot_id": "webchat", "persona_id": "default"},
                occurred_at=occurred_at,
            )
        )

    async def test_scenario_a_pure_webchat_user_promotes_active_windows_to_first_class(self) -> None:
        service = self.make_service()
        store = service.store
        tid = "webchat!小白金!11223344-5566-7788-99aa-bbccddeeff00"
        await self._insert_webchat_memory(
            store,
            mem_id="m-xbj-1",
            target_id=tid,
            username="小白金",
        )
        # System bot_personal archive and legacy raw UUID must STILL stay system windows
        await store.insert_memory(
            MemoryRecord(
                id="m-bp-sys",
                memory_type="bot_detail_fragment",
                subject=EntityRef(kind="bot", id="bot_self"),
                object=EntityRef(kind="bot", id="bot_self"),
                scope="private",
                session_id="bot_personal:aa11bb22cc33dd44",
                visibility="bot_self",
                lifecycle="planned_projection",
                source_plugin="bot_personal_bridge",
                content="Bot Personal archive reference [bot_detail_fragment]",
                occurred_at="2026-12-24T11:00:00+00:00",
            )
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-legacy-uuid",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="deadbeef-1111-2222-3333-444455556666"),
                object=EntityRef.bot_self("self"),
                scope="private",
                session_id="deadbeef-1111-2222-3333-444455556666",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="旧版裸 UUID 临时会话",
                occurred_at="2026-12-20T10:00:00+00:00",
            )
        )

        api = PluginPageApi(SimpleNamespace(service=service, context=None))
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            acl_resp = await api.acl_matrix()
            buckets_resp = await api.buckets()

        self.assertEqual(200, acl_resp.status_code)
        self.assertEqual(200, buckets_resp.status_code)

        windows = {(w["scope"], w["id"]): w for w in acl_resp.json["windows"]}
        self.assertIn(("private", tid), windows)
        w_xbj = windows[("private", tid)]
        self.assertEqual("private", w_xbj["window_category"])
        self.assertFalse(w_xbj["is_system"])
        self.assertEqual("WebChat · 小白金", w_xbj["display_name"])
        self.assertEqual("webchat", w_xbj["target_kind"])

        # Legacy bare UUID remains ephemeral system window even in pure-WebChat DB
        w_uuid = windows[("private", "deadbeef-1111-2222-3333-444455556666")]
        self.assertEqual("webchat_ephemeral", w_uuid["window_category"])
        self.assertTrue(w_uuid["is_system"])

        # /buckets (feeding Microscope microBucketSuggestions) also promotes 小白金
        bucket_map = {b["target_id"]: b for b in buckets_resp.json["buckets"]}
        self.assertIn(tid, bucket_map)
        self.assertFalse(bucket_map[tid]["is_system"])
        self.assertEqual("private", bucket_map[tid]["window_category"])
        self.assertEqual("WebChat · 小白金", bucket_map[tid]["display_name"])

        # Adding a 2nd WebChat thread for 小白金 cleanly disambiguates both titles
        tid2 = "webchat!小白金!99887766-aaaa-bbbb-cccc-ddddeeeeffff"
        await self._insert_webchat_memory(store, mem_id="m-xbj-2", target_id=tid2, username="小白金")
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            acl_resp2 = await api.acl_matrix()
        windows2 = {w["id"]: w for w in acl_resp2.json["windows"]}
        self.assertEqual("WebChat · 小白金 (112233)", windows2[tid]["display_name"])
        self.assertEqual("WebChat · 小白金 (998877)", windows2[tid2]["display_name"])

    async def test_scenario_b_existing_qq_user_keeps_stray_webchat_100_percent_hidden(self) -> None:
        service = self.make_service()
        store = service.store
        await store.insert_memory(
            MemoryRecord(
                id="m-qq-grp",
                memory_type="stable_fact",
                subject=EntityRef.bot_self("900001"),
                object=EntityRef(kind="group", id="123", name="日常主群"),
                scope="group",
                session_id="aiocqhttp:GroupMessage:123",
                group_id="123",
                platform="aiocqhttp",
                owner_bot_id="900001",
                visibility="group_public",
                lifecycle="stable_memory",
                content="群里讨论了周末计划。",
                occurred_at="2026-12-24T09:00:00+00:00",
            )
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-qq-priv",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="456", name="老朋友"),
                object=EntityRef.bot_self("900001"),
                scope="private",
                session_id="aiocqhttp:FriendMessage:456",
                platform="aiocqhttp",
                owner_bot_id="900001",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="老朋友喜欢拿铁。",
                occurred_at="2026-12-24T09:30:00+00:00",
            )
        )
        stray_tid = "webchat!admin!test-throwaway-001"
        await self._insert_webchat_memory(
            store,
            mem_id="m-web-stray",
            target_id=stray_tid,
            username="admin",
        )

        api = PluginPageApi(SimpleNamespace(service=service, context=None))
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            acl_resp = await api.acl_matrix()
            buckets_resp = await api.buckets()

        windows = {(w["scope"], w["id"]): w for w in acl_resp.json["windows"]}
        self.assertFalse(windows[("group", "123")]["is_system"])
        self.assertFalse(windows[("private", "456")]["is_system"])

        stray_win = windows[("private", stray_tid)]
        self.assertEqual("webchat_ephemeral", stray_win["window_category"])
        self.assertTrue(stray_win["is_system"])
        self.assertNotIn("webchat_bound", stray_win)

        bucket_map = {b["target_id"]: b for b in buckets_resp.json["buckets"]}
        self.assertTrue(bucket_map[stray_tid]["is_system"])
        self.assertEqual("webchat_ephemeral", bucket_map[stray_tid]["window_category"])

    async def test_scenario_c_multi_platform_promotes_only_explicitly_bound_webchat_window(self) -> None:
        # Sub-case 1: Companion-bound record (source_plugin=astrbot_plugin_private_companion)
        service = self.make_service()
        store = service.store
        await store.insert_memory(
            MemoryRecord(
                id="m-qq-grp-c",
                memory_type="stable_fact",
                subject=EntityRef.bot_self("900001"),
                object=EntityRef(kind="group", id="123", name="主群"),
                scope="group",
                session_id="aiocqhttp:GroupMessage:123",
                group_id="123",
                platform="aiocqhttp",
                owner_bot_id="900001",
                visibility="group_public",
                lifecycle="stable_memory",
                content="主群日常。",
                occurred_at="2026-12-24T08:00:00+00:00",
            )
        )
        bound_tid = "webchat!小白金!bound-01"
        stray_tid = "webchat!admin!stray-99"
        await self._insert_webchat_memory(
            store,
            mem_id="m-web-bound-comp",
            target_id=bound_tid,
            username="小白金",
            source_plugin="astrbot_plugin_private_companion",
        )
        await self._insert_webchat_memory(
            store,
            mem_id="m-web-stray-c",
            target_id=stray_tid,
            username="admin",
        )

        api = PluginPageApi(SimpleNamespace(service=service, context=None))
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            acl_resp = await api.acl_matrix()
        windows = {w["id"]: w for w in acl_resp.json["windows"]}
        self.assertFalse(windows[bound_tid]["is_system"])
        self.assertEqual("private", windows[bound_tid]["window_category"])
        self.assertEqual("WebChat · 小白金", windows[bound_tid]["display_name"])
        self.assertTrue(windows[bound_tid].get("webchat_bound"))
        # Stray webchat stays 100% hidden!
        self.assertTrue(windows[stray_tid]["is_system"])
        self.assertEqual("webchat_ephemeral", windows[stray_tid]["window_category"])

        # Sub-case 2: Explicit ACL policy override promotes ONLY the overridden window (even after bucket cache warm-up!)
        service2 = self.make_service()
        store2 = service2.store
        await store2.insert_memory(
            MemoryRecord(
                id="m-qq-priv-c2",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="456", name="老用户"),
                object=EntityRef.bot_self("900001"),
                scope="private",
                session_id="aiocqhttp:FriendMessage:456",
                platform="aiocqhttp",
                owner_bot_id="900001",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="QQ 私聊。",
                occurred_at="2026-12-24T08:00:00+00:00",
            )
        )
        acl_bound_tid = "webchat!Alice!acl-bound-02"
        await self._insert_webchat_memory(store2, mem_id="m-alice-1", target_id=acl_bound_tid, username="Alice")
        await self._insert_webchat_memory(store2, mem_id="m-stray-2", target_id=stray_tid, username="admin")

        # Warm buckets cache first: both webchat windows hidden initially
        before_buckets = {b["target_id"]: b for b in await store2.list_memory_buckets(limit=None, include_archive=True)}
        self.assertTrue(before_buckets[acl_bound_tid]["is_system"])
        self.assertTrue(before_buckets[stray_tid]["is_system"])

        # Add explicit ACL policy override for Alice's webchat window (no memories table mutation!)
        await store2.upsert_acl_policy(
            window_scope="private",
            window_id=acl_bound_tid,
            read_mode="whitelist",
            share_mode="whitelist",
            capture_enabled=True,
            recall_enabled=True,
        )
        after_buckets = {b["target_id"]: b for b in await store2.list_memory_buckets(limit=None, include_archive=True)}
        self.assertFalse(after_buckets[acl_bound_tid]["is_system"])
        self.assertEqual("private", after_buckets[acl_bound_tid]["window_category"])
        self.assertEqual("WebChat · Alice", after_buckets[acl_bound_tid]["display_name"])
        self.assertTrue(after_buckets[stray_tid]["is_system"])
        self.assertEqual("webchat_ephemeral", after_buckets[stray_tid]["window_category"])

        # Sub-case 3: Live registered private_companion target binding promotes ONLY that WebChat user
        service3 = self.make_service()
        store3 = service3.store
        await store3.insert_memory(
            MemoryRecord(
                id="m-qq-grp-c3",
                memory_type="stable_fact",
                subject=EntityRef.bot_self("900001"),
                object=EntityRef(kind="group", id="789", name="协作群"),
                scope="group",
                session_id="aiocqhttp:GroupMessage:789",
                group_id="789",
                platform="aiocqhttp",
                owner_bot_id="900001",
                visibility="group_public",
                lifecycle="stable_memory",
                content="协作群消息。",
                occurred_at="2026-12-24T08:00:00+00:00",
            )
        )
        live_bound_tid = "webchat!小白金!live-cid-03"
        await self._insert_webchat_memory(store3, mem_id="m-live-1", target_id=live_bound_tid, username="小白金")
        await self._insert_webchat_memory(store3, mem_id="m-live-stray", target_id=stray_tid, username="admin")

        fake_pc_star = SimpleNamespace(
            activated=True,
            root_dir_name="astrbot_plugin_private_companion",
            name="private_companion",
            star_cls=SimpleNamespace(
                config={
                    "multi_host": {
                        "targets": [
                            {"platform_id": "webchat", "participant_id": "小白金"},
                        ]
                    }
                }
            ),
        )
        fake_ctx = SimpleNamespace(get_all_stars=lambda: [fake_pc_star])
        api3 = PluginPageApi(SimpleNamespace(service=service3, context=fake_ctx))
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            acl_resp3 = await api3.acl_matrix()
            buckets_resp3 = await api3.buckets()
        win3 = {w["id"]: w for w in acl_resp3.json["windows"]}
        bkt3 = {b["target_id"]: b for b in buckets_resp3.json["buckets"]}
        self.assertFalse(win3[live_bound_tid]["is_system"])
        self.assertEqual("WebChat · 小白金", win3[live_bound_tid]["display_name"])
        self.assertFalse(bkt3[live_bound_tid]["is_system"])
        self.assertTrue(win3[stray_tid]["is_system"])
        self.assertTrue(bkt3[stray_tid]["is_system"])

    def test_is_webchat_window_identity_boundary_cases(self) -> None:
        self.assertTrue(is_webchat_window_identity("private", "webchat!小白金!cid1"))
        self.assertTrue(is_webchat_window_identity("private", "小白金", "webchat:FriendMessage:webchat!小白金!cid1"))
        self.assertFalse(is_webchat_window_identity("group", "webchat!小白金!cid1"))
        self.assertFalse(is_webchat_window_identity("private", "bot_personal:abc", "webchat:FriendMessage:abc"))
        self.assertFalse(is_webchat_window_identity("private", "private_companion_v2:proactive:小白金", "webchat:FriendMessage:小白金"))
        self.assertFalse(is_webchat_window_identity("private", "11223344-5566-7788-99aa-bbccddeeff00"))
        self.assertFalse(is_webchat_window_identity("private", "456", "aiocqhttp:FriendMessage:456"))


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""Regression suite for Wave 2C bridge capsule CRUD v1, _active gate, and bot_self privacy."""
from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _make_service(tmp_dir: str) -> MemoryCompanionService:
    return MemoryCompanionService(
        context=None,
        plugin_root=ROOT,
        data_dir=Path(tmp_dir),
        config={
            "retrieval": {"mode": "basic", "embedding_enabled": False},
            "visibility": {
                "enable_acl_rules": True,
                "allow_self_timeline_everywhere": True,
                "allow_group_public_in_private": False,
            },
            "memory_injection": {"enable_injection_logs": False},
        },
    )


class BridgeCapsuleV1ContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_map_receipts_only_acknowledge_a_matching_durable_target(self):
        import asyncio

        with tempfile.TemporaryDirectory() as directory:
            service = _make_service(directory)
            try:
                bridge = MemoryCompanionBridge(service)
                payload = dict(role_id="r1", user_id="u1", owner_bot_id="b1", platform="qq", persona_id="p1",
                               session_id="qq:FriendMessage:u1", scope="private", geo_world_id="w1",
                               content="同一张照片", idempotency_key="cap_1234567890abcdef",
                               geo_place_id="place", metadata={"furniture_id":"desk"}, return_receipt=True)
                for patch in ({"user_id": ""}, {"role_id": ""}, {"persona_id": ""}, {"session_id": "map:role:r1"},
                              {"session_id": "qq:FriendMessage:u2"}, {"metadata": {"persona_id": "p2"}},
                              {"visibility": "group_public"}, {"bot_id": "other"}):
                    result = await bridge.record_capsule(**{**payload, **patch})
                    self.assertEqual("rejected", result["status"], patch)
                    self.assertFalse(result["memory_id"])
                self.assertEqual([], await service.store.list_memories())
                first, repeat = await asyncio.gather(bridge.record_capsule(**payload), bridge.record_capsule(**payload))
                self.assertEqual("recorded", first["status"])
                self.assertEqual("deduplicated", repeat["status"])
                self.assertEqual(first["memory_id"], repeat["memory_id"])
                saved = await service.store.get_memory(first["memory_id"])
                policy = VisibilityPolicy()
                reader = SessionContext(platform="qq", session_id="qq:FriendMessage:u1", scope="private",
                                        bot_id="b1", persona_id="p1", user_id="u1")
                self.assertTrue(policy.is_visible(saved, reader)[0])
                saved.owner_bot_id = ""
                saved.metadata.pop("owner_bot_id", None)
                saved.metadata.pop("persona_id", None)
                self.assertEqual((False, "map_scope_unverified"), policy.is_visible(saved, reader))
                for patch in ({"role_id": "r2"}, {"persona_id": "p2"}, {"geo_world_id": "w2"}):
                    another = await bridge.record_capsule(**{**payload, **patch})
                    self.assertEqual("recorded", another["status"])
                    self.assertNotEqual(first["memory_id"], another["memory_id"])
                self.assertEqual(4, len(await service.store.list_memories()))
                query = {k: payload[k] for k in ("user_id", "role_id", "owner_bot_id", "platform", "persona_id",
                                                  "session_id", "geo_world_id", "geo_place_id")}
                [match] = await bridge.query_geo_memories(**query)
                self.assertEqual("cap_1234567890abcdef", match["external_event_id"])
                self.assertEqual("desk", match["furniture_id"])
                self.assertFalse(await bridge.delete_capsule(memory_id=first["memory_id"], user_id="u1", owner_bot_id="b1"))
            finally:
                await service.aclose()

    async def test_host_verified_private_session_can_use_a_non_user_route_key(self):
        from types import SimpleNamespace as NS

        with tempfile.TemporaryDirectory() as directory:
            service = _make_service(directory)
            try:
                bridge = MemoryCompanionBridge(service)
                proof = {"extension_id":"astrbot_plugin_map_companion", "authorization_version":"opaque-1",
                         "account_id":"account-a","window_id":"window-a"}
                scope = {"user_id":"u1", "role_id":"role-a", "persona_id":"persona-a", "platform":"wechat",
                         "owner_bot_id":"login-a", "session_id":"wechat:FriendMessage:session-73"}
                verified = {**scope, **proof}
                accept = NS(allowed=True)
                def authorize(payload):
                    return accept.allowed and payload == verified
                ext = NS(authorize_extension_memory_target=authorize)
                service.context = NS(get_registered_star=lambda name: NS(activated=True,star_cls=NS(extension_api=ext)))
                target = {**scope, "geo_world_id":"world-a"}
                request = {**target, "content":"今天看了展览。", "idempotency_key":"cap_0000000000000001",
                           "return_receipt":True}
                for bad in (None, {}, {**proof,"window_id":"other"}, {**proof,"authorization_version":"invalid"}):
                    rejected = await bridge.record_capsule(**request,target_authorization=bad)
                    self.assertFalse(rejected["ok"])
                self.assertEqual([],await service.store.list_memories())
                response = await bridge.record_capsule(**request,target_authorization=proof)
                self.assertTrue(response["ok"], response["reason"])
                key = response["memory_id"]
                row = await service.store.get_memory(key)
                self.assertNotIn("opaque-1",str(row.metadata))
                self.assertNotIn("window-a",str(row.metadata))
                self.assertEqual([],await bridge.query_geo_memories(**target))
                self.assertEqual(1,len(await bridge.query_geo_memories(**target,target_authorization=proof)))
                self.assertFalse(await bridge.delete_capsule(**target,memory_id=key))
                self.assertTrue(await bridge.update_capsule(**target,memory_id=key,target_authorization=proof,
                                                            content="又去了公园。"))
                accept.allowed = False
                self.assertEqual([],await bridge.query_geo_memories(**target,target_authorization=proof))
                self.assertFalse(await bridge.delete_capsule(**target,memory_id=key,target_authorization=proof))
                accept.allowed = True
                self.assertTrue(await bridge.soft_delete_capsule(**target,memory_id=key,target_authorization=proof))
            finally:
                await service.aclose()

    def test_capsule_methods_declare_explicit_keywords_without_var_keyword(self) -> None:
        bridge = MemoryCompanionBridge(object())
        expected = {
            "record_capsule": {
                "role_id", "user_id", "bot_id", "owner_bot_id", "platform", "persona_id",
                "session_id", "group_id", "scope", "visibility", "title", "content",
                "capsule_kind", "metadata", "source_plugin", "source_surface",
                "durability", "importance", "idempotency_key", "geo_place_id",
                "geo_place_name", "geo_world_id", "geo_city", "geo_room_id",
                "geo_room_name", "geo_event_kind", "lat", "lng", "mood", "photo_url",
            },
            "update_capsule": {
                "memory_id", "pin_id", "idempotency_key", "role_id", "user_id",
                "bot_id", "owner_bot_id", "platform", "persona_id", "session_id",
                "title", "content", "metadata", "source_plugin", "source_surface",
            },
            "delete_capsule": {
                "memory_id", "id", "pin_id", "idempotency_key", "role_id", "user_id",
                "bot_id", "owner_bot_id", "geo_world_id", "geo_place_id",
                "source_plugin", "source_surface",
            },
            "soft_delete_capsule": {
                "memory_id", "id", "pin_id", "idempotency_key", "role_id", "user_id",
                "bot_id", "owner_bot_id", "geo_world_id", "geo_place_id",
                "source_plugin", "source_surface",
            },
            "query_geo_memories": {
                "user_id", "role_id", "bot_id", "owner_bot_id", "platform", "persona_id",
                "session_id", "scope", "group_id", "geo_world_id", "geo_place_id",
                "geo_city", "geo_room_id", "query", "limit",
            },
        }
        for name, required_params in expected.items():
            fn = getattr(bridge, name)
            sig = inspect.signature(fn)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            self.assertFalse(has_var_kw, f"{name} must not declare **kwargs")
            self.assertTrue(
                required_params.issubset(set(sig.parameters.keys())),
                f"{name} missing params: {required_params - set(sig.parameters.keys())}",
            )

    async def test_p0_1_private_capsule_and_legacy_bridges_zero_leak_across_group_user_bot_persona(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(tmp)
            self.addCleanup(service.close)
            bridge = MemoryCompanionBridge(service)

            # 1) Full-attributed private capsule
            cap_id = await bridge.record_capsule(
                role_id="companion",
                user_id="10086999",
                owner_bot_id="38890001",
                platform="onebot_qq",
                persona_id="persona_aria",
                session_id="onebot_qq:FriendMessage:10086999",
                scope="private",
                title="京都塔夜景",
                content="SECRET_COUPLE_TOKEN_991 和你一起看京都塔点灯",
                capsule_kind="landmark_visit",
                geo_world_id="world_main",
                geo_place_id="place_kyoto_tower",
                geo_place_name="京都塔",
                geo_city="京都",
                geo_room_id="obs_deck",
                geo_room_name="展望台",
                geo_event_kind="journey_milestone",
                lat=34.9875,
                lng=135.7593,
                mood="happy",
                photo_url="https://example.local/kyoto.jpg",
                idempotency_key="cap_kyoto_991",
            )
            self.assertTrue(cap_id.startswith("cap_"))
            row = await service.store.get_memory(cap_id)
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual("private", row.scope)
            self.assertEqual("private_pair", row.visibility)
            self.assertEqual("38890001", row.owner_bot_id)
            self.assertEqual("onebot_qq", row.platform)
            self.assertEqual("onebot_qq:FriendMessage:10086999", row.session_id)
            self.assertEqual("persona_aria", row.metadata.get("persona_id"))
            self.assertEqual("durable", row.durability)
            self.assertEqual("slow_decay", row.metadata.get("decay_mode"))
            self.assertFalse(any(t.startswith(("geo:", "geo_", "place:", "world:")) for t in row.tags))

            # 2) Private capsule with empty user_id NEVER falls back to bot_self
            anon_id = await bridge.record_capsule(
                role_id="companion",
                user_id="",
                owner_bot_id="38890001",
                platform="onebot_qq",
                persona_id="persona_aria",
                scope="private",
                content="SECRET_NO_UID_CAPSULE_777",
                geo_world_id="world_main",
                geo_place_id="place_kyoto_tower",
                geo_city="京都",
            )
            # Unattributed data cannot be reconstructed from an arbitrary role.
            self.assertEqual("", anon_id)
            with service.store._lock:
                self.assertEqual(0, service.store._conn.execute(
                    "SELECT count(*) FROM memories WHERE content LIKE '%SECRET_NO_UID_CAPSULE_777%'"
                ).fetchone()[0])

            # 3) Hardened record_shared_experience & record_persona_life NEVER write bot_self for private/user
            shared_id = await bridge.record_shared_experience(
                content="SECRET_SHARED_EXPERIENCE_555 在京都一起听雨",
                experience_type="journey",
                owner_bot_id="38890001",
                user_id="10086999",
                persona_id="persona_aria",
                role_id="companion",
                platform="onebot_qq",
                scope="private",
                source_plugin="astrbot_plugin_map_companion",
            )
            shared_row = await service.store.get_memory(shared_id)
            self.assertIsNotNone(shared_row)
            assert shared_row is not None
            self.assertEqual("private_pair", shared_row.visibility)
            self.assertEqual("38890001", shared_row.owner_bot_id)
            self.assertEqual("persona_aria", shared_row.metadata.get("persona_id"))

            life_id = await bridge.record_persona_life(
                content="SECRET_PERSONA_LIFE_444 私下写给你的随记",
                scope="private",
                user_id="10086999",
                owner_bot_id="38890001",
                persona_id="persona_aria",
                role_id="companion",
                platform="onebot_qq",
                source_plugin="astrbot_plugin_map_companion",
            )
            life_row = await service.store.get_memory(life_id)
            self.assertIsNotNone(life_row)
            assert life_row is not None
            self.assertEqual("private", life_row.scope)
            self.assertEqual("private_pair", life_row.visibility)
            self.assertEqual("38890001", life_row.owner_bot_id)

            # Owner private search & geo query MUST find their own capsule
            owner_geo = await bridge.query_geo_memories(
                user_id="10086999",
                owner_bot_id="38890001",
                persona_id="persona_aria",
                platform="onebot_qq",
                session_id="onebot_qq:FriendMessage:10086999",
                scope="private",
                geo_place_id="place_kyoto_tower",
            )
            self.assertEqual([cap_id], [item["id"] for item in owner_geo])

            # Stranger group chat -> ZERO leakage across search & query_geo_memories
            stranger_group_ctx = SessionContext(
                session_id="onebot_qq:GroupMessage:999888777",
                scope="group",
                platform="onebot_qq",
                user_id="stranger_007",
                group_id="999888777",
                bot_id="38890001",
                persona_id="persona_aria",
            )
            group_search = await service.search(
                "SECRET_COUPLE_TOKEN_991 SECRET_SHARED_EXPERIENCE_555 SECRET_PERSONA_LIFE_444 SECRET_NO_UID_CAPSULE_777",
                stranger_group_ctx,
                top_k=10,
            )
            self.assertEqual([], group_search)
            group_geo = await bridge.query_geo_memories(
                user_id="stranger_007",
                owner_bot_id="38890001",
                persona_id="persona_aria",
                platform="onebot_qq",
                scope="group",
                group_id="999888777",
                geo_place_id="place_kyoto_tower",
            )
            self.assertEqual([], group_geo)

            # Other user private chat on same bot -> ZERO leakage
            other_user_geo = await bridge.query_geo_memories(
                user_id="other_user_888",
                owner_bot_id="38890001",
                persona_id="persona_aria",
                platform="onebot_qq",
                scope="private",
                geo_place_id="place_kyoto_tower",
            )
            self.assertEqual([], other_user_geo)

            # Cross-Bot query -> ZERO leakage
            other_bot_geo = await bridge.query_geo_memories(
                user_id="10086999",
                owner_bot_id="99990002",
                persona_id="persona_aria",
                platform="onebot_qq",
                scope="private",
                geo_place_id="place_kyoto_tower",
            )
            self.assertEqual([], other_bot_geo)

            # Cross-Persona query -> ZERO leakage
            other_persona_geo = await bridge.query_geo_memories(
                user_id="10086999",
                owner_bot_id="38890001",
                persona_id="persona_other",
                platform="onebot_qq",
                scope="private",
                geo_place_id="place_kyoto_tower",
            )
            self.assertEqual([], other_persona_geo)

    def test_visibility_policy_bot_self_defense_in_depth(self) -> None:
        policy = VisibilityPolicy(allow_self_timeline_everywhere=True)
        group_ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:999",
            scope="group",
            platform="onebot_qq",
            user_id="stranger_007",
            group_id="999",
            bot_id="bot_a",
        )
        other_private_ctx = SessionContext(
            session_id="onebot_qq:FriendMessage:u_other",
            scope="private",
            platform="onebot_qq",
            user_id="u_other",
            bot_id="bot_a",
        )
        owner_private_ctx = SessionContext(
            session_id="onebot_qq:FriendMessage:u_owner",
            scope="private",
            platform="onebot_qq",
            user_id="u_owner",
            bot_id="bot_a",
        )

        # 1) scope='private' bot_self cannot escape to group or other user
        priv_scope_mem = MemoryRecord(
            id="bs_priv_scope",
            scope="private",
            session_id="onebot_qq:FriendMessage:u_owner",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot_a"),
            object=EntityRef.bot_self("bot_a"),
            visibility="bot_self",
            owner_bot_id="bot_a",
            metadata={"owner_bot_id": "bot_a"},
        )
        self.assertFalse(policy.is_visible(priv_scope_mem, group_ctx)[0])
        self.assertFalse(policy.is_visible(priv_scope_mem, other_private_ctx)[0])
        self.assertTrue(policy.is_visible(priv_scope_mem, owner_private_ctx)[0])

        # 2) object.kind=='user' (non-self) bot_self cannot escape to group or other user
        user_obj_mem = MemoryRecord(
            id="bs_user_obj",
            scope="unknown",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot_a"),
            object=EntityRef(kind="user", id="u_owner"),
            visibility="bot_self",
            sensitivity="public",
            owner_bot_id="bot_a",
            metadata={"owner_bot_id": "bot_a"},
        )
        self.assertFalse(policy.is_visible(user_obj_mem, group_ctx)[0])
        self.assertFalse(policy.is_visible(user_obj_mem, other_private_ctx)[0])
        self.assertTrue(policy.is_visible(user_obj_mem, owner_private_ctx)[0])

        # 3) sensitivity=='private' bot_self cannot escape to group chat OR stranger private chat (Penetration A)
        priv_sens_mem = MemoryRecord(
            id="bs_priv_sens",
            scope="unknown",
            session_id="",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot_a"),
            object=EntityRef.bot_self("bot_a"),
            visibility="bot_self",
            sensitivity="private",
            owner_bot_id="bot_a",
            metadata={"owner_bot_id": "bot_a"},
        )
        self.assertFalse(policy.is_visible(priv_sens_mem, group_ctx)[0])
        self.assertFalse(policy.is_visible(priv_sens_mem, other_private_ctx)[0])
        self.assertFalse(policy.is_visible(priv_sens_mem, owner_private_ctx)[0])

        # 3b) metadata.user_id / FriendMessage session_id on sensitivity='internal' bot_self cannot escape (Penetration B)
        meta_bound_mem = MemoryRecord(
            id="bs_meta_bound",
            scope="unknown",
            session_id="onebot_qq:FriendMessage:u_owner",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot_a"),
            object=EntityRef.bot_self("bot_a"),
            visibility="bot_self",
            sensitivity="internal",
            owner_bot_id="bot_a",
            metadata={"owner_bot_id": "bot_a", "user_id": "u_owner"},
        )
        self.assertFalse(policy.is_visible(meta_bound_mem, group_ctx)[0])
        self.assertFalse(policy.is_visible(meta_bound_mem, other_private_ctx)[0])
        self.assertTrue(policy.is_visible(meta_bound_mem, owner_private_ctx)[0])

        # 4) Public bot_self (non-private scope, sensitivity='public', non-user object) stays visible everywhere
        pub_bot_mem = MemoryRecord(
            id="bs_public",
            scope="bot_self",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot_a"),
            object=EntityRef.bot_self("bot_a"),
            visibility="bot_self",
            sensitivity="public",
            owner_bot_id="bot_a",
            metadata={"owner_bot_id": "bot_a"},
        )
        self.assertTrue(policy.is_visible(pub_bot_mem, group_ctx)[0])
        self.assertTrue(policy.is_visible(pub_bot_mem, other_private_ctx)[0])

    async def test_p1_1_update_in_place_zero_dup_and_delete_zero_ghost_plus_ledger_compat(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(tmp)
            self.addCleanup(service.close)
            bridge = MemoryCompanionBridge(service)

            # Create mutation_ledger table to prove safe compatibility on delete
            with service.store._lock, service.store._conn:
                service.store._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memory_mutation_ledger (
                        batch_id TEXT PRIMARY KEY,
                        op_kind TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        summary_text TEXT NOT NULL,
                        affected_count INTEGER NOT NULL DEFAULT 0,
                        before_json TEXT NOT NULL,
                        after_ids_json TEXT NOT NULL,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        rolled_back_at TEXT
                    )
                    """
                )

            first_id = await bridge.record_capsule(
                role_id="companion",
                user_id="10086999",
                owner_bot_id="38890001",
                platform="onebot_qq",
                persona_id="persona_aria",
                session_id="onebot_qq:FriendMessage:10086999",
                title="海边写真",
                content="ORIGINAL_PHOTO_CAPTION_664",
                capsule_kind="photo_pin",
                geo_world_id="world_main",
                geo_place_id="place_beach",
                geo_city="镰仓",
                geo_event_kind="photo_pin",
                idempotency_key="cap_pin_664",
                metadata={"pin_id": "pin_664", "wishlist_status": "visited"},
            )
            # Duplicate retry with same idempotency_key is idempotent (no second row)
            retry_id = await bridge.record_capsule(
                role_id="companion",
                user_id="10086999",
                owner_bot_id="38890001",
                platform="onebot_qq",
                persona_id="persona_aria",
                session_id="onebot_qq:FriendMessage:10086999",
                title="海边写真",
                content="ORIGINAL_PHOTO_CAPTION_664",
                capsule_kind="photo_pin",
                geo_world_id="world_main",
                geo_place_id="place_beach",
                geo_city="镰仓",
                geo_event_kind="photo_pin",
                idempotency_key="cap_pin_664",
                metadata={"pin_id": "pin_664", "wishlist_status": "visited"},
            )
            self.assertEqual(first_id, retry_id)
            stored_before = await service.store.get_memory(first_id)
            assert stored_before is not None
            self.assertEqual("durable", stored_before.durability)
            self.assertEqual("slow_decay", stored_before.metadata.get("decay_mode"))

            # Cross-user / cross-bot / cross-plugin update attempts MUST fail closed
            self.assertFalse(
                await bridge.update_capsule(
                    idempotency_key="cap_pin_664",
                    user_id="intruder_1",
                    owner_bot_id="38890001",
                    content="HACKED",
                )
            )
            self.assertFalse(
                await bridge.update_capsule(
                    idempotency_key="cap_pin_664",
                    user_id="10086999",
                    owner_bot_id="99990002",
                    content="HACKED",
                )
            )
            self.assertFalse(
                await bridge.update_capsule(
                    idempotency_key="cap_pin_664",
                    user_id="10086999",
                    owner_bot_id="38890001",
                    source_plugin="other_plugin",
                    content="HACKED",
                )
            )

            # Owner in-place update by external_event_id: zero duplicates, zero silent drop, FTS5 refreshed
            updated = await bridge.update_capsule(
                external_event_id="cap_pin_664",
                role_id="companion",
                user_id="10086999",
                owner_bot_id="38890001",
                persona_id="persona_aria",
                session_id="onebot_qq:FriendMessage:10086999",
                platform="onebot_qq", geo_world_id="world_main",
                title="镰仓日落写真",
                content="EDITED_PHOTO_CAPTION_999",
                metadata={"mood": "warm", "geo_city": "镰仓"},
            )
            self.assertTrue(updated)
            with service.store._lock:
                total_rows = service.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            self.assertEqual(1, total_rows)
            refreshed = await service.store.get_memory(first_id)
            assert refreshed is not None
            self.assertIn("EDITED_PHOTO_CAPTION_999", refreshed.content)
            self.assertNotIn("ORIGINAL_PHOTO_CAPTION_664", refreshed.content)
            self.assertEqual("warm", refreshed.metadata.get("mood"))

            owner_ctx = SessionContext(
                session_id="onebot_qq:FriendMessage:10086999",
                scope="private",
                platform="onebot_qq",
                user_id="10086999",
                bot_id="38890001",
                persona_id="persona_aria",
            )
            self.assertEqual(1, len(await service.search("EDITED_PHOTO_CAPTION_999", owner_ctx, top_k=5)))
            self.assertEqual(0, len(await service.search("ORIGINAL_PHOTO_CAPTION_664", owner_ctx, top_k=5)))

            # Cross-owner delete MUST fail closed
            self.assertFalse(
                await bridge.delete_capsule(
                    idempotency_key="cap_pin_664",
                    user_id="intruder_1",
                    owner_bot_id="38890001",
                )
            )

            # Owner soft_delete_capsule -> deleted + archived + FTS5 removed + ledger snapshot + zero ghost
            deleted = await bridge.soft_delete_capsule(
                idempotency_key="cap_pin_664",
                role_id="companion",
                user_id="10086999",
                owner_bot_id="38890001", persona_id="persona_aria",
                session_id="onebot_qq:FriendMessage:10086999",
                platform="onebot_qq", geo_world_id="world_main",
            )
            self.assertTrue(deleted)
            deleted_row = await service.store.get_memory(first_id)
            assert deleted_row is not None
            self.assertEqual("deleted", deleted_row.validity_status)
            self.assertEqual("archived", deleted_row.lifecycle)

            with service.store._lock:
                fts_left = service.store._conn.execute(
                    "SELECT COUNT(*) FROM memory_fts WHERE search_text LIKE '%EDITED_PHOTO_CAPTION_999%'"
                ).fetchone()[0]
                ledger_rows = service.store._conn.execute(
                    "SELECT COUNT(*) FROM memory_mutation_ledger"
                ).fetchone()[0]
            self.assertEqual(0, fts_left)
            self.assertEqual(1, ledger_rows)

            self.assertEqual([], await service.search("EDITED_PHOTO_CAPTION_999", owner_ctx, top_k=5))
            self.assertEqual(
                [],
                await bridge.query_geo_memories(
                    user_id="10086999",
                    owner_bot_id="38890001",
                    persona_id="persona_aria",
                    geo_place_id="place_beach",
                ),
            )

    async def test_p1_4_group_public_capsule_and_fail_closed_missing_group_id(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(tmp)
            self.addCleanup(service.close)
            bridge = MemoryCompanionBridge(service)

            # Missing group_id MUST fail closed (never write bot_self)
            rejected_id = await bridge.record_capsule(
                role_id="companion",
                owner_bot_id="38890001",
                platform="onebot_qq",
                scope="group",
                visibility="public",
                group_id="",
                content="SHOULD_NOT_WRITE_WITHOUT_GROUP_ID",
                geo_world_id="world_main",
                geo_place_id="place_plaza",
            )
            self.assertEqual("", rejected_id)

            # Valid group_id -> scope='group', visibility='group_public'
            grp_id = await bridge.record_capsule(
                role_id="companion",
                owner_bot_id="38890001",
                platform="onebot_qq",
                persona_id="persona_aria",
                scope="group",
                visibility="public",
                group_id="grp_100",
                user_id="u1", session_id="onebot_qq:GroupMessage:grp_100",
                content="PUBLIC_PLAZA_GIG_772 广场音乐会演出",
                geo_world_id="world_main",
                geo_place_id="place_plaza",
                geo_city="东京",
            )
            self.assertTrue(grp_id)
            row = await service.store.get_memory(grp_id)
            assert row is not None
            self.assertEqual("group", row.scope)
            self.assertEqual("group_public", row.visibility)
            self.assertEqual("grp_100", row.group_id)

            # Visible inside grp_100, hidden in grp_other
            same_grp = await bridge.query_geo_memories(
                owner_bot_id="38890001",
                persona_id="persona_aria",
                platform="onebot_qq",
                scope="group",
                group_id="grp_100",
                geo_place_id="place_plaza",
            )
            other_grp = await bridge.query_geo_memories(
                owner_bot_id="38890001",
                persona_id="persona_aria",
                platform="onebot_qq",
                scope="group",
                group_id="grp_other",
                geo_place_id="place_plaza",
            )
            self.assertEqual([grp_id], [item["id"] for item in same_grp])
            self.assertEqual([], other_grp)

    async def test_p1_5_deactivate_blocks_all_writes_and_reads(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(tmp)
            self.addCleanup(service.close)
            bridge = MemoryCompanionBridge(service)

            active_id = await bridge.record_capsule(
                role_id="companion",
                user_id="u1",
                owner_bot_id="b1",
                platform="onebot_qq",
                persona_id="p1", session_id="onebot_qq:FriendMessage:u1",
                content="BEFORE_SHUTDOWN",
                geo_place_id="p1",
            )
            self.assertTrue(active_id)

            bridge.deactivate()

            self.assertEqual("", await bridge.record_event(content="AFTER_EVENT"))
            self.assertEqual("", await bridge.record_persona_life(content="AFTER_LIFE", user_id="u1"))
            self.assertEqual(
                "",
                await bridge.record_shared_experience(
                    content="AFTER_SHARED", experience_type="journey", user_id="u1", bot_id="b1"
                ),
            )
            self.assertEqual("", await bridge.record_proactive_message(content="AFTER_PROACTIVE"))
            self.assertEqual(
                "",
                await bridge.record_capsule(
                    user_id="u1", owner_bot_id="b1", content="AFTER_CAPSULE", geo_place_id="p1"
                ),
            )
            self.assertFalse(
                await bridge.update_capsule(
                    memory_id=active_id, user_id="u1", owner_bot_id="b1", content="MUTATED"
                )
            )
            self.assertFalse(
                await bridge.delete_capsule(memory_id=active_id, user_id="u1", owner_bot_id="b1")
            )
            self.assertFalse(
                await bridge.soft_delete_capsule(memory_id=active_id, user_id="u1", owner_bot_id="b1")
            )
            self.assertEqual(
                [],
                await bridge.query_geo_memories(user_id="u1", owner_bot_id="b1", geo_place_id="p1"),
            )
            self.assertEqual([], await bridge.search("BEFORE_SHUTDOWN"))
            self.assertEqual("", await bridge.compose_injection("BEFORE_SHUTDOWN"))
            self.assertEqual("", await bridge.compose_context(query="BEFORE_SHUTDOWN"))
            for res in (
                await bridge.run_unified_profile_portrait_batch("p1"),
                await bridge.read_unified_profile_portrait({"person_id": "p1"}),
                await bridge.unified_profile_portrait_status("p1"),
                await bridge.read_bot_personal_profile("q"),
                await bridge.read_bot_profile("daily_schedule", "q"),
            ):
                self.assertFalse(res.get("ok"))
                self.assertEqual("bridge_inactive", res.get("error_code"))

            with service.store._lock:
                count = service.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            self.assertEqual(1, count)
            stored = await service.store.get_memory(active_id)
            assert stored is not None
            self.assertEqual("BEFORE_SHUTDOWN", stored.content)
            self.assertEqual("active", stored.validity_status)

    async def test_query_geo_memories_filtering_and_throttled_last_accessed_touch(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(tmp)
            self.addCleanup(service.close)
            bridge = MemoryCompanionBridge(service)

            m_kyoto = await bridge.record_capsule(
                role_id="role_a",
                user_id="u1",
                owner_bot_id="b1",
                platform="onebot_qq",
                persona_id="p1",
                session_id="onebot_qq:FriendMessage:u1",
                title="清水寺枫叶",
                content="一起在清水寺看红叶",
                geo_world_id="world_jp",
                geo_place_id="place_kiyomizu",
                geo_place_name="清水寺",
                geo_city="京都",
                geo_room_id="balcony",
                geo_room_name="木质舞台",
                geo_event_kind="co_build_milestone",
            )
            m_osaka = await bridge.record_capsule(
                role_id="role_b",
                user_id="u1",
                owner_bot_id="b1",
                platform="onebot_qq",
                persona_id="p1",
                session_id="onebot_qq:FriendMessage:u1",
                title="道顿堀章鱼烧",
                content="吃热乎乎的章鱼烧",
                geo_world_id="world_jp",
                geo_place_id="place_dotonbori",
                geo_place_name="道顿堀",
                geo_city="大阪",
                geo_room_id="street",
                geo_room_name="美食街",
                geo_event_kind="footprint",
            )

            before = await service.store.get_memory(m_kyoto)
            assert before is not None
            self.assertEqual("", before.last_accessed_at)
            self.assertEqual(0, before.access_count)

            # Query by city + text + role_id
            hits = await bridge.query_geo_memories(
                user_id="u1",
                owner_bot_id="b1",
                persona_id="p1",
                platform="onebot_qq",
                role_id="role_a",
                geo_world_id="world_jp",
                geo_city="京都",
                geo_room_id="balcony",
                query="红叶",
                limit=5,
            )
            self.assertEqual([m_kyoto], [item["id"] for item in hits])
            self.assertEqual("京都", hits[0]["geo"]["geo_city"])

            # First hit touched last_accessed_at and bumped access_count to 1
            after_first = await service.store.get_memory(m_kyoto)
            assert after_first is not None
            self.assertTrue(bool(after_first.last_accessed_at))
            self.assertEqual(1, after_first.access_count)

            # Immediate repeat within throttle window does NOT increment access_count again
            hits_again = await bridge.query_geo_memories(
                user_id="u1",
                owner_bot_id="b1",
                persona_id="p1",
                platform="onebot_qq",
                geo_place_id="place_kiyomizu",
            )
            self.assertEqual([m_kyoto], [item["id"] for item in hits_again])
            after_second = await service.store.get_memory(m_kyoto)
            assert after_second is not None
            self.assertEqual(1, after_second.access_count)

            # Role filter isolates role_b from role_a
            role_b_hits = await bridge.query_geo_memories(
                user_id="u1",
                owner_bot_id="b1",
                persona_id="p1",
                platform="onebot_qq",
                role_id="role_b",
                geo_world_id="world_jp",
            )
            self.assertEqual([m_osaka], [item["id"] for item in role_b_hits])


if __name__ == "__main__":
    unittest.main()

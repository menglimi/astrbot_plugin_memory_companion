from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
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
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.memory_lifecycle import evaluate_memory_lifecycle
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    """Minimal jsonify stand-in so tests run identically with or without Quart installed."""

    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload

    async def get_json(self):
        return self.payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class _StubEmbeddingProvider:
    """Deterministic unit-vector stub to exercise vector search eligibility without network."""

    async def get_embedding(self, text: str) -> list[float]:
        if "钢琴" in text or "音乐会" in text or "曲目" in text:
            return [1.0, 0.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0, 0.0]


class MicroscopeContextAndBlockedDetailsTests(unittest.IsolatedAsyncioTestCase):
    def make_env(self, *, embedding_enabled: bool = False):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        cfg = {
            "retrieval": {
                "mode": "basic",
                "embedding_enabled": embedding_enabled,
                "embedding_provider_id": "stub-embed" if embedding_enabled else "",
            },
            "visibility": {
                "enable_acl_rules": True,
                "allow_group_public_in_private": False,
            },
            "memory_tools": {"enable_query_progress": False},
        }
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        if embedding_enabled:
            stub_provider = _StubEmbeddingProvider()
            service._resolve_embedding_provider = AsyncMock(return_value=(stub_provider, "stub-embed"))
        plugin = SimpleNamespace(service=service, context=None, config=cfg)
        api = PluginPageApi(plugin)
        return service, api, None

    async def _post_search(self, api: PluginPageApi, _app, body: dict) -> tuple[int, dict]:
        fake_req = SimpleNamespace(
            args={},
            method="POST",
            headers={},
            remote_addr="127.0.0.1",
            get_json=AsyncMock(return_value=body),
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            resp = await api.search()
        if isinstance(resp, tuple):
            response_obj, status = resp[0], int(resp[1])
        else:
            response_obj, status = resp, int(getattr(resp, "status_code", 200))
        data = await response_obj.get_json()
        return status, data

    def test_evaluate_memory_lifecycle_admin_read_all_skips_missing_context_only(self) -> None:
        now = datetime.now(timezone.utc)
        owned_record = MemoryRecord(
            id="m-owned",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
            object=EntityRef.bot_self("bot-main"),
            scope="private",
            session_id="qq:FriendMessage:u-test-1",
            platform="qq",
            visibility="private_pair",
            owner_bot_id="bot-main",
            lifecycle="stable_memory",
            validity_status="active",
            content="测试用户甲聊到了周末的室内乐排练。",
            occurred_at=now.isoformat(),
            metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
        ).ensure_defaults()
        expired_record = MemoryRecord(
            id="m-expired",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
            object=EntityRef.bot_self("bot-main"),
            scope="private",
            visibility="private_pair",
            owner_bot_id="bot-main",
            lifecycle="stable_memory",
            validity_status="active",
            valid_to=(now - timedelta(hours=1)).isoformat(),
            content="一条已经过期的旧提醒。",
            occurred_at=(now - timedelta(days=5)).isoformat(),
            metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
        ).ensure_defaults()
        restricted_record = MemoryRecord(
            id="m-restricted",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
            object=EntityRef.bot_self("bot-main"),
            scope="private",
            visibility="private_pair",
            owner_bot_id="bot-main",
            lifecycle="stable_memory",
            validity_status="active",
            sensitivity="restricted",
            content="敏感记录。",
            occurred_at=now.isoformat(),
            metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
        ).ensure_defaults()

        empty_ctx = SessionContext(scope="unknown", bot_id="", persona_id="")

        # Non-admin mode keeps strict fail-closed context enforcement
        non_admin = evaluate_memory_lifecycle(owned_record, empty_ctx, now=now)
        self.assertFalse(non_admin.eligible)
        self.assertEqual("owner_bot_context_missing", non_admin.reason)

        # Admin mode with empty bot_id/persona_id allows owned records
        admin_all = evaluate_memory_lifecycle(owned_record, empty_ctx, now=now, admin_read_all=True)
        self.assertTrue(admin_all.eligible)

        # Admin mode STILL enforces genuine lifecycle guards (expired / restricted)
        admin_expired = evaluate_memory_lifecycle(expired_record, empty_ctx, now=now, admin_read_all=True)
        self.assertFalse(admin_expired.eligible)
        self.assertEqual("validity=expired", admin_expired.reason)
        admin_restricted = evaluate_memory_lifecycle(restricted_record, empty_ctx, now=now, admin_read_all=True)
        self.assertFalse(admin_restricted.eligible)
        self.assertEqual("sensitivity=restricted", admin_restricted.reason)

        # Admin mode STILL honors explicit bot_id / persona_id filters when provided
        mismatch_bot = evaluate_memory_lifecycle(
            owned_record,
            SessionContext(scope="unknown", bot_id="bot-alt", persona_id=""),
            now=now,
            admin_read_all=True,
        )
        self.assertFalse(mismatch_bot.eligible)
        self.assertEqual("owner_bot_mismatch", mismatch_bot.reason)
        mismatch_persona = evaluate_memory_lifecycle(
            owned_record,
            SessionContext(scope="unknown", bot_id="bot-main", persona_id="persona-beta"),
            now=now,
            admin_read_all=True,
        )
        self.assertFalse(mismatch_persona.eligible)
        self.assertEqual("persona_mismatch", mismatch_persona.reason)

    async def test_search_all_mode_sees_owned_bot_and_persona_memories_incl_vector_and_explicit_filters(self) -> None:
        service, api, app = self.make_env(embedding_enabled=True)
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        mem_alpha = MemoryRecord(
            id="m-bot-main-alpha",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
            object=EntityRef.bot_self("bot-main"),
            scope="private",
            session_id="qq:FriendMessage:u-test-1",
            platform="qq",
            visibility="private_pair",
            owner_bot_id="bot-main",
            lifecycle="stable_memory",
            content="测试用户甲说晚上要准备古典曲目排练，练琴安排很满。",
            importance=0.9,
            confidence=0.9,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
        )
        mem_beta = MemoryRecord(
            id="m-bot-alt-beta",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-test-2", name="测试用户乙"),
            object=EntityRef.bot_self("bot-alt"),
            scope="group",
            group_id="g-test-1",
            session_id="qq:GroupMessage:g-test-1",
            platform="qq",
            visibility="group_public",
            owner_bot_id="bot-alt",
            lifecycle="stable_memory",
            content="群聊里大家讨论周末的古典音乐会曲目。",
            importance=0.85,
            confidence=0.88,
            occurred_at=now_iso,
            created_at=now_iso,
            metadata={"owner_bot_id": "bot-alt", "persona_id": "persona-beta"},
        )
        mem_expired = MemoryRecord(
            id="m-expired-piano",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
            object=EntityRef.bot_self("bot-main"),
            scope="private",
            session_id="qq:FriendMessage:u-test-1",
            platform="qq",
            visibility="private_pair",
            owner_bot_id="bot-main",
            lifecycle="stable_memory",
            valid_to=(now - timedelta(hours=2)).isoformat(),
            content="过期的钢琴演奏会通知。",
            importance=0.8,
            confidence=0.8,
            occurred_at=(now - timedelta(days=3)).isoformat(),
            created_at=(now - timedelta(days=3)).isoformat(),
            metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
        )
        for rec in (mem_alpha, mem_beta, mem_expired):
            await service.store.insert_memory(rec)
            stored = await service.store.get_memory(rec.id)
            assert stored is not None
            await service.store.upsert_memory_embedding(
                memory_id=rec.id,
                provider_id="stub-embed",
                vector=[1.0, 0.0, 0.0, 0.0],
                text_hash=memory_embedding_text_hash(stored),
            )

        # 1) "all" mode with empty bot_id/persona_id sees BOTH owned bot+persona records via semantic vector hit
        #    even when literal query "钢琴" is absent from mem_alpha ("练琴"/"古典曲目")!
        status, payload = await self._post_search(
            api, app, {"query": "钢琴", "scope": "unknown", "context_mode": "all", "top_k": 8}
        )
        self.assertEqual(200, status)
        self.assertIn("results", payload)
        hit_ids = [item["id"] for item in payload["results"]]
        self.assertIn("m-bot-main-alpha", hit_ids)
        self.assertIn("m-bot-alt-beta", hit_ids)
        self.assertNotIn("m-expired-piano", hit_ids)
        self.assertEqual("all", payload["search_context"]["mode"])
        self.assertEqual("", payload["search_context"]["bot_id"])
        self.assertEqual("", payload["search_context"]["persona_id"])
        self.assertFalse(payload["search_context"]["auto_resolved"])

        # Prefilter aggregate row must contain structured breakdown showing validity=expired (zero owner_bot_context_missing)
        prefilter_rows = [
            item for item in payload["blocked"] if item.get("rule_code") == "prefiltered_out_of_search_range"
        ]
        self.assertEqual(1, len(prefilter_rows))
        breakdown_map = {entry["code"]: entry for entry in prefilter_rows[0]["breakdown"]}
        self.assertIn("validity=expired", breakdown_map)
        self.assertEqual("lifecycle", breakdown_map["validity=expired"]["stage"])
        self.assertNotIn("owner_bot_context_missing", breakdown_map)
        self.assertNotIn("persona_context_missing", breakdown_map)

        # 2) "all" mode with EXPLICIT bot_id + persona_id filters strictly to bot-main / persona-alpha
        status_f, payload_f = await self._post_search(
            api,
            app,
            {
                "query": "钢琴",
                "scope": "unknown",
                "context_mode": "all",
                "bot_id": "bot-main",
                "persona_id": "persona-alpha",
                "top_k": 8,
            },
        )
        self.assertEqual(200, status_f)
        filtered_ids = [item["id"] for item in payload_f["results"]]
        self.assertEqual(["m-bot-main-alpha"], filtered_ids)
        self.assertEqual("bot-main", payload_f["search_context"]["bot_id"])
        self.assertEqual("persona-alpha", payload_f["search_context"]["persona_id"])
        self.assertFalse(payload_f["search_context"]["auto_resolved"])

    async def test_search_session_mode_auto_resolves_window_bot_and_persona_safely(self) -> None:
        service, api, app = self.make_env(embedding_enabled=False)
        now_iso = datetime.now(timezone.utc).isoformat()

        await service.store.insert_memory(
            MemoryRecord(
                id="m-u1-priv",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
                object=EntityRef.bot_self("bot-main"),
                scope="private",
                session_id="qq:FriendMessage:u-test-1",
                platform="qq",
                visibility="private_pair",
                owner_bot_id="bot-main",
                lifecycle="stable_memory",
                content="测试用户甲私聊约定周末去逛二手黑胶唱片店。",
                importance=0.9,
                confidence=0.9,
                occurred_at=now_iso,
                created_at=now_iso,
                metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
            )
        )
        await service.store.insert_memory(
            MemoryRecord(
                id="m-u2-priv",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-test-2", name="测试用户乙"),
                object=EntityRef.bot_self("bot-alt"),
                scope="private",
                session_id="qq:FriendMessage:u-test-2",
                platform="qq",
                visibility="private_pair",
                owner_bot_id="bot-alt",
                lifecycle="stable_memory",
                content="测试用户乙私聊也聊过黑胶唱片店。",
                importance=0.9,
                confidence=0.9,
                occurred_at=now_iso,
                created_at=now_iso,
                metadata={"owner_bot_id": "bot-alt", "persona_id": "persona-beta"},
            )
        )

        # Omitting bot_id & persona_id in session mode auto-resolves window's dominant bot-main & persona-alpha
        status, payload = await self._post_search(
            api,
            app,
            {
                "query": "黑胶唱片店",
                "scope": "private",
                "user_id": "u-test-1",
                "context_mode": "session",
                "top_k": 8,
            },
        )
        self.assertEqual(200, status)
        self.assertEqual(["m-u1-priv"], [item["id"] for item in payload["results"]])
        self.assertEqual("session", payload["search_context"]["mode"])
        self.assertEqual("bot-main", payload["search_context"]["bot_id"])
        self.assertEqual("persona-alpha", payload["search_context"]["persona_id"])
        self.assertTrue(payload["search_context"]["auto_resolved"])
        self.assertEqual(["bot_id", "persona_id"], payload["search_context"]["auto_resolved_fields"])

        # Multi-bot DB: querying an empty unknown user window must NOT blindly guess between bot-main and bot-alt
        status_empty, payload_empty = await self._post_search(
            api,
            app,
            {
                "query": "黑胶唱片店",
                "scope": "private",
                "user_id": "u-brand-new",
                "context_mode": "session",
                "top_k": 8,
            },
        )
        self.assertEqual(200, status_empty)
        self.assertEqual("", payload_empty["search_context"]["bot_id"])
        self.assertEqual("", payload_empty["search_context"]["persona_id"])
        self.assertFalse(payload_empty["search_context"]["auto_resolved"])

    async def test_blocked_diagnostics_enrich_metadata_and_preserve_long_content_across_cache(self) -> None:
        service, api, app = self.make_env(embedding_enabled=False)
        now_iso = datetime.now(timezone.utc).isoformat()
        long_content = "这是一条较长的测试记忆内容，用来验证被拦截诊断卡片能够完整保留超过一百二十字的摘要预览，" + ("细节描述" * 45)
        self.assertGreater(len(long_content), 200)

        await service.store.insert_memory(
            MemoryRecord(
                id="m-unrelated-long",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-test-1", name="测试用户甲"),
                object=EntityRef.bot_self("bot-main"),
                scope="private",
                session_id="qq:FriendMessage:u-test-1",
                platform="qq",
                visibility="private_pair",
                owner_bot_id="bot-main",
                lifecycle="stable_memory",
                content=long_content,
                importance=0.9,
                confidence=0.9,
                occurred_at=now_iso,
                created_at=now_iso,
                metadata={"owner_bot_id": "bot-main", "persona_id": "persona-alpha"},
            )
        )

        # First call (cache miss) & second call (cache hit via revalidate_cached_diagnostics)
        for attempt in range(2):
            status, payload = await self._post_search(
                api,
                app,
                {
                    "query": "火箭发射轨迹",
                    "scope": "unknown",
                    "context_mode": "all",
                    "top_k": 8,
                },
            )
            self.assertEqual(200, status)
            blocked_items = [
                item for item in payload["blocked"] if item.get("id") == "m-unrelated-long"
            ]
            self.assertEqual(1, len(blocked_items), f"missing blocked row on attempt {attempt}")
            item = blocked_items[0]
            self.assertEqual("scoring", item["stage"])
            self.assertEqual("keyword_hit_too_weak", item["rule_code"])
            self.assertEqual("private", item["scope"])
            self.assertEqual("conversation_summary", item["memory_type"])
            self.assertEqual(now_iso, item["occurred_at"])
            self.assertEqual(0.0, item["vector_score"])
            self.assertEqual(0, item["keyword_hits"])
            self.assertGreaterEqual(item["keyword_total"], 1)
            self.assertEqual(2, item["keyword_total"])
            self.assertGreater(len(item["content"]), 160)
            self.assertLessEqual(len(item["content"]), 240)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""Regression tests for configurable private_companion_bridge.linkage_search_timeout_seconds."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import companion_linkage as linkage_mod
from astrbot_plugin_memory_companion.core.companion_linkage import (
    CompanionMemoryLinkage,
    REGISTRY_ATTRIBUTE,
    _resolve_provider_timeout_seconds,
    _resolve_query_search_timeout_seconds,
)
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SearchResult
from astrbot_plugin_memory_companion.core.store import MemoryStore


class _FakeRegistry:
    def __init__(self, scope: dict) -> None:
        self.scope = scope
        self.registered: dict[str, dict] = {}

    def register(self, provider_id: str, **kwargs) -> str:
        self.registered[provider_id] = kwargs
        return "reg-timeout-test"

    def unregister(self, _registration_id: str) -> None:
        self.registered.clear()

    def authorize_memory_read(self, _request) -> dict:
        return self.scope


def _build_scope(
    *,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "persona_alpha",
    platform: str = "chat",
) -> dict:
    return {
        "schema": "companion.linked-memory-read.v1",
        "persona_id": persona_id,
        "reader_user_id": user_id,
        "members": [
            {
                "session_id": f"{platform}:FriendMessage:{user_id}",
                "platform": platform,
                "native_account_id": user_id,
                "bot_id": f"internal-{bot_id}",
                "account_id": bot_id,
                "memory_identity": {"owner_bot_id": bot_id, "platform_name": platform},
                "since": None,
            }
        ],
    }


def _make_episodic(record_id: str, content: str, *, occurred_at: str) -> MemoryRecord:
    return MemoryRecord(
        id=record_id,
        memory_type="fact",
        subject=EntityRef(kind="user", id="u1", name="User"),
        object=EntityRef.bot_self("bot1"),
        owner_bot_id="bot1",
        scope="private",
        platform="chat",
        session_id="chat:FriendMessage:u1",
        visibility="private_pair",
        lifecycle="stable_memory",
        content=content,
        occurred_at=occurred_at,
        created_at=occurred_at,
        updated_at=occurred_at,
        metadata={"owner_bot_id": "bot1", "persona_id": "persona_alpha"},
    ).ensure_defaults()


class LinkageSearchTimeoutConfigTests(unittest.IsolatedAsyncioTestCase):
    def test_schema_declares_linkage_search_timeout_seconds_with_safe_default(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        entry = schema["private_companion_bridge"]["items"]["linkage_search_timeout_seconds"]
        self.assertEqual("float", entry["type"])
        self.assertEqual(0.0, entry["default"])
        self.assertEqual(0.0, entry["min"])
        self.assertEqual(8.0, entry["max"])
        self.assertEqual({"min": 0.0, "max": 8.0, "step": 0.1}, entry["slider"])
        self.assertTrue(str(entry.get("description") or "").strip())
        self.assertTrue(str(entry.get("hint") or "").strip())
        self.assertTrue(entry.get("search_aliases"))

    def test_timeout_resolution_bounds_invalid_inputs_and_monkeypatch_compat(self) -> None:
        # 1) Default & unset -> 4.5s (balanced), provider registration timeout -> 6.0s.
        self.assertEqual(4.5, _resolve_query_search_timeout_seconds(None))
        self.assertEqual(4.5, _resolve_query_search_timeout_seconds(ConfigView({})))
        self.assertEqual(6.0, _resolve_provider_timeout_seconds(ConfigView({})))

        # 1b) Aligns with performance.profile tiers (including legacy materialized 3.0 default).
        for profile_name, expected_search, expected_provider in (
            ("eco", 3.5, 5.0),
            ("balanced", 4.5, 6.0),
            ("turbo", 6.0, 7.5),
            ("compat", 6.0, 7.5),
        ):
            for raw_timeout in (None, 0.0, 3.0):
                with self.subTest(profile=profile_name, raw_timeout=raw_timeout):
                    bridge_cfg = {} if raw_timeout is None else {"linkage_search_timeout_seconds": raw_timeout}
                    cfg = ConfigView({"performance": {"profile": profile_name}, "private_companion_bridge": bridge_cfg})
                    self.assertEqual(expected_search, _resolve_query_search_timeout_seconds(cfg))
                    self.assertEqual(expected_provider, _resolve_provider_timeout_seconds(cfg))
                    self.assertLessEqual(_resolve_query_search_timeout_seconds(cfg), 8.0)
                    self.assertLessEqual(_resolve_provider_timeout_seconds(cfg), 10.0)

        # Explicit non-legacy value still overrides turbo profile default.
        cfg_turbo_override = ConfigView(
            {
                "performance": {"profile": "turbo"},
                "private_companion_bridge": {"linkage_search_timeout_seconds": 5.2},
            }
        )
        self.assertEqual(5.2, _resolve_query_search_timeout_seconds(cfg_turbo_override))
        self.assertEqual(6.7, _resolve_provider_timeout_seconds(cfg_turbo_override))

        # 2) Explicit 4.5s works out of the box when hook_request_budget_seconds is auto (0.0) or unset,
        #    and provider registration timeout expands with 1.5s fallback headroom (6.0s).
        cfg_45 = ConfigView(
            {
                "private_companion_bridge": {"linkage_search_timeout_seconds": 4.5},
                "memory_injection": {"hook_request_budget_seconds": 0.0},
            }
        )
        self.assertEqual(4.5, _resolve_query_search_timeout_seconds(cfg_45))
        self.assertEqual(6.0, _resolve_provider_timeout_seconds(cfg_45))

        # Plain nested dict is also supported cleanly.
        self.assertEqual(
            4.5,
            _resolve_query_search_timeout_seconds(
                {"private_companion_bridge": {"linkage_search_timeout_seconds": 4.5}}
            ),
        )

        # 3) Upper-bounded by explicitly configured memory_injection.hook_request_budget_seconds.
        cfg_capped = ConfigView(
            {
                "private_companion_bridge": {"linkage_search_timeout_seconds": 6.0},
                "memory_injection": {"hook_request_budget_seconds": 4.0},
            }
        )
        self.assertEqual(4.0, _resolve_query_search_timeout_seconds(cfg_capped))
        self.assertEqual(5.5, _resolve_provider_timeout_seconds(cfg_capped))

        # Tight explicit hook budget also caps default 4.5s.
        cfg_tight = ConfigView({"memory_injection": {"hook_request_budget_seconds": 2.0}})
        self.assertEqual(2.0, _resolve_query_search_timeout_seconds(cfg_tight))
        self.assertEqual(5.0, _resolve_provider_timeout_seconds(cfg_tight))

        # Legacy top-level hook_request_budget_seconds is honored if nested key is absent.
        cfg_legacy = ConfigView(
            {
                "private_companion_bridge": {"linkage_search_timeout_seconds": 5.5},
                "hook_request_budget_seconds": 4.2,
            }
        )
        self.assertEqual(4.2, _resolve_query_search_timeout_seconds(cfg_legacy))

        # 4) System ceiling (8.0s) and lower bound (0.1s).
        cfg_huge = ConfigView(
            {
                "private_companion_bridge": {"linkage_search_timeout_seconds": 30.0},
                "memory_injection": {"hook_request_budget_seconds": 15.0},
            }
        )
        self.assertEqual(8.0, _resolve_query_search_timeout_seconds(cfg_huge))
        self.assertEqual(9.5, _resolve_provider_timeout_seconds(cfg_huge))

        cfg_tiny = ConfigView({"private_companion_bridge": {"linkage_search_timeout_seconds": 0.02}})
        self.assertEqual(0.1, _resolve_query_search_timeout_seconds(cfg_tiny))

        # 5) Invalid/non-positive/bool values safely fall back to balanced default 4.5s.
        for bad in (0, 0.0, -2.5, "not-a-number", float("nan"), float("inf"), True, False, None):
            with self.subTest(bad=bad):
                cfg_bad = ConfigView({"private_companion_bridge": {"linkage_search_timeout_seconds": bad}})
                self.assertEqual(4.5, _resolve_query_search_timeout_seconds(cfg_bad))

        # 6) Runtime monkeypatching of _QUERY_SEARCH_TIMEOUT_SECONDS stays honored when config is unset or legacy default.
        with patch.object(linkage_mod, "_QUERY_SEARCH_TIMEOUT_SECONDS", 0.15):
            self.assertEqual(0.15, _resolve_query_search_timeout_seconds(ConfigView({})))
            self.assertEqual(
                0.15,
                _resolve_query_search_timeout_seconds(
                    ConfigView({"private_companion_bridge": {"linkage_search_timeout_seconds": 3.0}})
                ),
            )
            # Explicit non-default config still wins over module default.
            self.assertEqual(
                4.5,
                _resolve_query_search_timeout_seconds(
                    ConfigView({"private_companion_bridge": {"linkage_search_timeout_seconds": 4.5}})
                ),
            )

    async def test_linkage_read_honors_configured_timeout_and_registers_headroom(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                target = _make_episodic(
                    "ep_match",
                    "Likes oolong tea with lemon.",
                    occurred_at=(now - timedelta(days=5)).isoformat(timespec="seconds"),
                )
                recent = _make_episodic(
                    "ep_recent",
                    "Chatted about weekend weather.",
                    occurred_at=(now - timedelta(minutes=10)).isoformat(timespec="seconds"),
                )
                await store.insert_memory(target)
                await store.insert_memory(recent)

                async def delayed_search(_query, _ctx, _top_k=8):
                    await asyncio.sleep(0.25)
                    return [SearchResult(memory=target, score=0.95, reason="semantic")], [], {}

                scope = _build_scope()

                # 1) Tight configured timeout (0.12s) times out cleanly and falls back to recent memories.
                registry_tight = _FakeRegistry(scope)
                context_tight = SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry_tight})
                cfg_tight = ConfigView(
                    {
                        "private_companion_bridge": {
                            "enabled": True,
                            "linkage_search_timeout_seconds": 0.12,
                        }
                    }
                )
                service_tight = SimpleNamespace(
                    store=store,
                    config=cfg_tight,
                    search_context_slots=delayed_search,
                )
                linkage_tight = CompanionMemoryLinkage(
                    SimpleNamespace(context=context_tight, service=service_tight)
                )
                self.assertTrue(linkage_tight.register())
                self.assertEqual(5.0, registry_tight.registered["memory_companion"]["timeout_seconds"])
                res_tight = await linkage_tight._read(
                    {"query": "oolong tea", "limit": 1, "max_chars": 2400}
                )
                self.assertEqual(["ep_recent"], [it["id"] for it in res_tight["items"]])

                # 2) Raised timeout (4.5s) lets delayed_search finish and returns semantic hit,
                #    while registering 6.0s outer provider timeout headroom.
                registry_wide = _FakeRegistry(scope)
                context_wide = SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry_wide})
                cfg_wide = ConfigView(
                    {
                        "private_companion_bridge": {
                            "enabled": True,
                            "linkage_search_timeout_seconds": 4.5,
                        },
                        "memory_injection": {"hook_request_budget_seconds": 6.0},
                    }
                )
                service_wide = SimpleNamespace(
                    store=store,
                    config=cfg_wide,
                    search_context_slots=delayed_search,
                )
                linkage_wide = CompanionMemoryLinkage(
                    SimpleNamespace(context=context_wide, service=service_wide)
                )
                self.assertTrue(linkage_wide.register())
                self.assertEqual(6.0, registry_wide.registered["memory_companion"]["timeout_seconds"])
                res_wide = await linkage_wide._read(
                    {"query": "oolong tea", "limit": 1, "max_chars": 2400}
                )
                self.assertEqual(["ep_match"], [it["id"] for it in res_wide["items"]])
            finally:
                store.close()

    async def test_linkage_rerank_sub_timeout_preserves_fused_fts_and_vector_results(self) -> None:
        """Slow/hanging external rerank hits its independent sub-timeout and returns fused FTS+vector hits instead of 0."""
        from astrbot_plugin_memory_companion.core import latency as latency_mod
        from astrbot_plugin_memory_companion.core.models import memory_embedding_text_hash
        from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
        from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory_rerank_fallback.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                target = _make_episodic(
                    "ep_oolong_semantic",
                    "Favorite afternoon drink is roasted oolong tea with fresh lemon slices.",
                    occurred_at=(now - timedelta(days=6)).isoformat(timespec="seconds"),
                )
                recent = _make_episodic(
                    "ep_recent_noise",
                    "Brief comment about clouds outside the window.",
                    occurred_at=(now - timedelta(minutes=5)).isoformat(timespec="seconds"),
                )
                await store.insert_memory(target)
                await store.insert_memory(recent)

                vec_match = [1.0, 0.0, 0.0, 0.0]
                vec_noise = [0.0, 1.0, 0.0, 0.0]
                await store.upsert_memory_embedding(
                    memory_id=target.id,
                    provider_id="stub_emb",
                    text_hash=memory_embedding_text_hash(target),
                    vector=vec_match,
                )
                await store.upsert_memory_embedding(
                    memory_id=recent.id,
                    provider_id="stub_emb",
                    text_hash=memory_embedding_text_hash(recent),
                    vector=vec_noise,
                )

                class _FastEmbedProvider:
                    async def get_embedding(self, _text: str) -> list[float]:
                        return list(vec_match)

                class _HangingRerankProvider:
                    def __init__(self) -> None:
                        self.calls = 0

                    async def rerank(self, query: str, documents: list[str], top_n: int = 8) -> dict:
                        self.calls += 1
                        await asyncio.sleep(5.0)
                        return {"results": []}

                rerank_prov = _HangingRerankProvider()
                engine = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="auto",
                    embedding_enabled=True,
                    embedding_provider=_FastEmbedProvider(),
                    embedding_provider_id="stub_emb",
                    embedding_score_threshold=0.2,
                    rerank_provider=rerank_prov,
                    rerank_provider_id="stub_rerank",
                    rerank_timeout_ms=5000,
                    latency_budget_ms=8000,
                    knowledge_graph_enabled=False,
                )

                async def real_slot_search(query, ctx, top_k=8):
                    return await engine.search_by_slots(
                        query,
                        ctx,
                        slot_limits={"stable_memory": top_k},
                        total_limit=top_k,
                    )

                scope = _build_scope()
                registry = _FakeRegistry(scope)
                context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry})
                cfg = ConfigView(
                    {
                        "performance": {"profile": "turbo"},
                        "private_companion_bridge": {"enabled": True, "linkage_search_timeout_seconds": 1.2},
                    }
                )
                service = SimpleNamespace(
                    store=store,
                    config=cfg,
                    search_context_slots=real_slot_search,
                )
                linkage = CompanionMemoryLinkage(SimpleNamespace(context=context, service=service))
                self.assertTrue(linkage.register())

                # Cap linkage rerank sub-timeout to 0.15s so the 5.0s hanging rerank degrades cleanly
                # well before the 1.2s outer linkage timeout fires.
                with patch.object(latency_mod, "LINKAGE_RERANK_SUB_TIMEOUT_SECONDS", 0.15):
                    started = asyncio.get_running_loop().time()
                    res = await linkage._read(
                        {"query": "oolong tea lemon", "limit": 2, "max_chars": 2400}
                    )
                    elapsed = asyncio.get_running_loop().time() - started

                self.assertLess(elapsed, 0.9, "Rerank sub-timeout must finish well before outer linkage wait_for")
                self.assertEqual(1, rerank_prov.calls)
                self.assertEqual("fallback_basic", engine.last_path_info.get("path"))
                self.assertEqual("latency_budget_spent", engine.last_path_info.get("reason"))
                returned_ids = [it["id"] for it in res["items"]]
                self.assertIn("ep_oolong_semantic", returned_ids)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

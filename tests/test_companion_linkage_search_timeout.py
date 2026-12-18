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
        self.assertEqual(3.0, entry["default"])
        self.assertTrue(str(entry.get("description") or "").strip())
        self.assertTrue(str(entry.get("hint") or "").strip())

    def test_timeout_resolution_bounds_invalid_inputs_and_monkeypatch_compat(self) -> None:
        # 1) Default & unset -> 3.0s, provider registration timeout stays 5.0s.
        self.assertEqual(3.0, _resolve_query_search_timeout_seconds(None))
        self.assertEqual(3.0, _resolve_query_search_timeout_seconds(ConfigView({})))
        self.assertEqual(5.0, _resolve_provider_timeout_seconds(ConfigView({})))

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

        # Tight explicit hook budget also caps default 3.0s.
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

        # 5) Invalid/non-positive/bool values safely fall back to 3.0s.
        for bad in (0, 0.0, -2.5, "not-a-number", float("nan"), float("inf"), True, False, None):
            with self.subTest(bad=bad):
                cfg_bad = ConfigView({"private_companion_bridge": {"linkage_search_timeout_seconds": bad}})
                self.assertEqual(3.0, _resolve_query_search_timeout_seconds(cfg_bad))

        # 6) Runtime monkeypatching of _QUERY_SEARCH_TIMEOUT_SECONDS stays honored when config is unset or default.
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


if __name__ == "__main__":
    unittest.main()

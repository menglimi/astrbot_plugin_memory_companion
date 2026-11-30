# -*- coding: utf-8 -*-
"""Comprehensive security, 7-endpoint Harness contract, ACL, idempotency, rate-limit, audit, and MCP stdio tests."""
from __future__ import annotations

import ast
import asyncio
import http.server
import importlib
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
external_api_module = importlib.import_module("astrbot_plugin_memory_companion.core.external_api")
external_http_module = importlib.import_module("astrbot_plugin_memory_companion.core.external_http_server")
models_module = importlib.import_module("astrbot_plugin_memory_companion.core.models")
service_module = importlib.import_module("astrbot_plugin_memory_companion.core.service")
store_module = importlib.import_module("astrbot_plugin_memory_companion.core.store")
mcp_server_module = importlib.import_module("astrbot_plugin_memory_companion.scripts.memory_mcp_server")

PluginPageApi = page_api_module.PluginPageApi
ExternalApiStore = external_api_module.ExternalApiStore
ExternalApiHttpServer = external_http_module.ExternalApiHttpServer
MemoryService = service_module.MemoryCompanionService
MemoryStore = store_module.MemoryStore
MemoryStoreUnavailableError = store_module.MemoryStoreUnavailableError
MemoryRecord = models_module.MemoryRecord
EntityRef = models_module.EntityRef

BROWSER_HEADERS = {"Origin": "http://127.0.0.1:6185"}


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload
        self.headers: dict[str, str] = {}


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _route_map(api: PluginPageApi) -> dict[str, tuple[list[str], Any]]:
    return {path: (methods, handler) for path, handler, methods, _desc in api._route_specs()}


def _make_request(*, method="GET", payload=None, headers=None, remote_addr="127.0.0.1", args=None):
    return SimpleNamespace(
        args=args or {},
        method=method,
        remote_addr=remote_addr,
        headers=headers or {},
        get_json=AsyncMock(return_value=payload if payload is not None else {}),
    )


async def _call(api: PluginPageApi, route: str, *, method=None, payload=None, headers=None, remote_addr="127.0.0.1"):
    routes = _route_map(api)
    methods, handler = routes[route]
    guarded = api._wrap_route(route, handler)
    req = _make_request(
        method=method or methods[0],
        payload=payload,
        headers=headers,
        remote_addr=remote_addr,
    )
    with patch.object(page_api_module, "request", req), patch.object(
        page_api_module, "jsonify", side_effect=_fake_jsonify
    ):
        return await guarded()


class _FakeConfig:
    def __init__(self, raw: dict) -> None:
        self.raw = raw

    def bool(self, key: str, default: bool = False) -> bool:
        group, _, leaf = key.partition(".")
        section = self.raw.get(group)
        if isinstance(section, dict) and leaf in section:
            return bool(section[leaf])
        return default

    def int(self, key: str, default: int = 0) -> int:
        group, _, leaf = key.partition(".")
        section = self.raw.get(group)
        if isinstance(section, dict) and leaf in section:
            return int(section[leaf])
        return default

    def get(self, key: str, default=None):
        group, _, leaf = key.partition(".")
        section = self.raw.get(group)
        if isinstance(section, dict) and leaf in section:
            return section[leaf]
        return default


class ExternalApiSecurityAndLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="mc-ext-api-", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()
        self.addCleanup(self._close_store)

        self.cfg_raw = {
            "external_api": {
                "enabled": False,
                "allow_remote": False,
                "default_rate_limit_rpm": 60,
                "audit_retention_days": 30,
            },
            "embedding": {"enabled": False},
            "rerank": {"enabled": False},
            "summary": {"enabled": True},
        }
        self.search_items: list[Any] = []

        async def _fake_search(query, ctx, top_k=8, *, admin_read_all=False, time_intent=None):
            return list(self.search_items), []

        self.cache_invalidated = 0
        self.service = SimpleNamespace(
            store=self.store,
            data_dir=self.tmp.name,
            config=_FakeConfig(self.cfg_raw),
            search_with_diagnostics=AsyncMock(side_effect=_fake_search),
            invalidate_retrieval_cache=lambda: setattr(self, "cache_invalidated", self.cache_invalidated + 1),
            stable_id=MemoryService.stable_id,
        )
        # Bind real core memory read/save methods so /core-memory & /context test real store persistence.
        self.service.list_core_memory_blocks = types.MethodType(MemoryService.list_core_memory_blocks, self.service)
        self.service.save_core_memory_block = types.MethodType(MemoryService.save_core_memory_block, self.service)
        self.api = PluginPageApi(SimpleNamespace(service=self.service))

    def _close_store(self) -> None:
        try:
            self.store.close_sync()
        except Exception:
            pass

    async def _create_key_via_admin(self, **params) -> tuple[dict, str]:
        csrf_res = await _call(self.api, "/ui/csrf", method="GET", headers=BROWSER_HEADERS)
        token = csrf_res.payload["token"]
        payload = {"action": "create", "name": "test-client", **params}
        res = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload=payload,
            headers={**BROWSER_HEADERS, "X-CSRF-Token": token},
        )
        self.assertEqual(200, res.status_code, res.payload)
        return res.payload["key"], res.payload["plaintext_key"]

    def _assert_ext_err(self, res: _FakeResponse, expected_status: int, expected_code: str) -> None:
        self.assertEqual(expected_status, res.status_code, res.payload)
        self.assertFalse(res.payload["ok"])
        self.assertFalse(res.payload["success"])
        self.assertIsInstance(res.payload["error"], dict)
        self.assertEqual(expected_code, res.payload["error"]["code"])
        self.assertTrue(res.payload["error"]["message"])
        self.assertEqual(expected_code, res.payload["code"])

    async def test_disabled_by_default_blocks_all_seven_external_routes_even_with_valid_key(self) -> None:
        _meta, plaintext = await self._create_key_via_admin(scopes=["read", "write"])
        headers = {"Authorization": f"Bearer {plaintext}"}
        for route, method, body in (
            ("/external/v1/health", "GET", None),
            ("/external/v1/recall", "POST", {"query": "coffee"}),
            ("/external/v1/context", "POST", {"query": "coffee"}),
            ("/external/v1/memory/get", "POST", {"memory_id": "m_1"}),
            ("/external/v1/people", "POST", {}),
            ("/external/v1/core-memory", "POST", {"action": "list"}),
            ("/external/v1/remember", "POST", {"content": "likes tea", "idempotency_key": "idem-0001"}),
        ):
            with self.subTest(route=route):
                res = await _call(self.api, route, method=method, payload=body, headers=headers)
                self._assert_ext_err(res, 403, "external_api_disabled")

    async def test_only_sha256_hash_stored_in_sqlite_and_revocation_is_immediate(self) -> None:
        key_meta, plaintext = await self._create_key_via_admin(name="hash-check", scopes=["read"], max_results_cap=15)
        self.assertTrue(plaintext.startswith("mc_sk_"))
        self.assertEqual(plaintext[:14], key_meta["key_prefix"])
        self.assertEqual(15, key_meta["max_results_cap"])
        self.assertNotIn("key_hash", key_meta)
        self.assertNotIn("plaintext_key", key_meta)

        row = self.store._conn.execute(
            "SELECT key_hash, key_prefix, name, max_results_cap FROM external_api_keys WHERE id = ?",
            (key_meta["id"],),
        ).fetchone()
        self.assertEqual(external_api_module.hash_api_key(plaintext), row["key_hash"])
        self.assertEqual(15, row["max_results_cap"])
        self.assertNotEqual(plaintext, row["key_hash"])

        csrf = (await _call(self.api, "/ui/csrf", method="GET", headers=BROWSER_HEADERS)).payload["token"]
        listed = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload={"action": "list"},
            headers={**BROWSER_HEADERS, "X-CSRF-Token": csrf},
        )
        self.assertEqual(200, listed.status_code)
        self.assertTrue(str(listed.payload.get("script_path", "")).endswith("scripts/memory_mcp_server.py"))
        serialized = json.dumps(listed.payload, ensure_ascii=False)
        self.assertNotIn(plaintext, serialized)
        self.assertNotIn(row["key_hash"], serialized)

        # Enable API -> /health returns version, 11 endpoints, provider health, permissions, and quota.
        self.cfg_raw["external_api"]["enabled"] = True
        ok_res = await _call(
            self.api,
            "/external/v1/health",
            method="GET",
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        self.assertEqual(200, ok_res.status_code)
        self.assertTrue(ok_res.payload["ok"])
        self.assertTrue(ok_res.payload["plugin_version"])
        self.assertEqual(11, len(ok_res.payload["capabilities"]["endpoints"]))
        self.assertIn("/external/v1/context", ok_res.payload["capabilities"]["endpoints"])
        self.assertIn("/external/v1/scopes", ok_res.payload["capabilities"]["endpoints"])
        self.assertIn("/external/v1/timeline", ok_res.payload["capabilities"]["endpoints"])
        self.assertIn("/external/v1/memory/update", ok_res.payload["capabilities"]["endpoints"])
        self.assertIn("/external/v1/openapi.json", ok_res.payload["capabilities"]["endpoints"])
        self.assertEqual("/mcp", ok_res.payload["capabilities"]["mcp_http_endpoint"])
        self.assertEqual(15, ok_res.payload["permissions"]["max_results_cap"])
        self.assertEqual(20, ok_res.payload["permissions"]["write_limit_rpm"])
        self.assertTrue(ok_res.payload["providers"]["store_ready"])
        self.assertFalse(ok_res.payload["permissions"]["can_write"])

        rev = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload={"action": "revoke", "key_id": key_meta["id"]},
            headers={**BROWSER_HEADERS, "X-CSRF-Token": csrf},
        )
        self.assertEqual(200, rev.status_code)
        self.assertTrue(rev.payload["revoked"])

        denied = await _call(
            self.api,
            "/external/v1/health",
            method="GET",
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        self._assert_ext_err(denied, 401, "invalid_api_key")

    async def test_loopback_enforcement_and_proxy_header_spoof_protection(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _meta, plaintext = await self._create_key_via_admin(scopes=["read"])
        base_headers = {"Authorization": f"Bearer {plaintext}"}

        for addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            with self.subTest(loopback=addr):
                res = await _call(self.api, "/external/v1/health", method="GET", headers=base_headers, remote_addr=addr)
                self.assertEqual(200, res.status_code)

        # Remote remote_addr CANNOT spoof loopback via X-Forwarded-For: 127.0.0.1!
        for addr, extra_hdr in (
            ("192.168.1.44", {}),
            ("203.0.113.9", {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}),
            ("", {}),
        ):
            with self.subTest(remote=addr, extra_hdr=extra_hdr):
                res = await _call(
                    self.api,
                    "/external/v1/health",
                    method="GET",
                    headers={**base_headers, **extra_hdr},
                    remote_addr=addr,
                )
                self._assert_ext_err(res, 403, "loopback_only")

        # Reverse proxy forwarding remote IP over 127.0.0.1 is rejected when allow_remote=False.
        for spoof in (
            {"X-Forwarded-For": "203.0.113.5, 127.0.0.1"},
            {"X-Real-IP": "10.0.0.8"},
        ):
            with self.subTest(spoof=spoof):
                res = await _call(
                    self.api,
                    "/external/v1/health",
                    method="GET",
                    headers={**base_headers, **spoof},
                    remote_addr="127.0.0.1",
                )
                self._assert_ext_err(res, 403, "loopback_only")

        self.cfg_raw["external_api"]["allow_remote"] = True
        res = await _call(
            self.api,
            "/external/v1/health",
            method="GET",
            headers=base_headers,
            remote_addr="192.168.1.44",
        )
        self.assertEqual(200, res.status_code)

    async def test_recall_acl_filters_cap_evidence_time_range_and_prompt_formats(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _meta, plaintext = await self._create_key_via_admin(
            name="scoped-reader",
            scopes=["read"],
            allowed_scopes=["private"],
            allowed_personas=["persona_alpha"],
            allowed_user_ids=["u100"],
            max_results_cap=2,
        )
        headers = {"Authorization": f"Bearer {plaintext}"}

        def _hit(
            mem_id,
            *,
            content,
            memory_type="fact",
            score=0.92,
            occurred_at="2026-05-10T10:00:00+00:00",
            evidence="原文: api_key=sk-SecretEvidenceToken1234567890",
            scope="private",
            user_id="u100",
            persona_id="persona_alpha",
            visibility="private_pair",
            sensitivity="private",
            validity="active",
            source_plugin="self",
        ):
            rec = MemoryRecord(
                id=mem_id,
                memory_type=memory_type,
                subject=EntityRef.bot_self(),
                object=EntityRef(kind="user", id=user_id, name="user"),
                scope=scope,
                session_id=f"qq:FriendMessage:{user_id}" if scope == "private" else "qq:GroupMessage:g1",
                visibility=visibility,
                sensitivity=sensitivity,
                validity_status=validity,
                content=content,
                evidence=evidence,
                occurred_at=occurred_at,
                created_at=occurred_at,
                source_plugin=source_plugin,
                metadata={"persona_id": persona_id},
            )
            return SimpleNamespace(memory=rec, score=score, reason="match")

        self.search_items = [
            _hit("m_ok_1", content="用户喜欢手冲浅烘咖啡，密码是: secret123", memory_type="preference", score=0.95, occurred_at="2026-05-15T10:00:00+00:00"),
            _hit("m_ok_2", content="用户每周三晚上跑步", memory_type="fact", score=0.80, occurred_at="2026-05-01T10:00:00+00:00"),
            _hit("m_ok_3", content="用户周末爱逛书店", memory_type="fact", score=0.60, occurred_at="2026-04-20T10:00:00+00:00"),
            _hit("m_other_user", content="其他用户数据", user_id="u200"),
            _hit("m_other_persona", content="其他人设数据", persona_id="persona_beta"),
            _hit("m_group", content="群聊公开数据", scope="group"),
            _hit("m_internal", content="内部记忆", visibility="internal"),
            _hit("m_secret", content="机密数据", sensitivity="secret"),
            _hit("m_expired", content="过期记忆", validity="expired"),
            _hit("m_placeholder", content="bot personal archive reference [x]", source_plugin="bot_personal_bridge"),
        ]

        for bad_body, expected_status, expected_err in (
            ({"query": "咖啡", "scope": "group"}, 403, "forbidden_scope"),
            ({"query": "咖啡", "persona_id": "persona_beta"}, 403, "forbidden_persona"),
            ({"query": "咖啡", "user_id": "u200"}, 403, "forbidden_user"),
            ({"query": "咖啡", "after": "not-a-date"}, 422, "invalid_time_range"),
            ({"query": "咖啡", "after": "2026-06-01T00:00:00Z", "before": "2026-05-01T00:00:00Z"}, 422, "invalid_time_range"),
            ({"query": "咖啡", "format": "xml"}, 422, "invalid_format"),
        ):
            with self.subTest(expected=expected_err):
                res = await _call(self.api, "/external/v1/recall", method="POST", payload=bad_body, headers=headers)
                self._assert_ext_err(res, expected_status, expected_err)

        # Clamped by max_results_cap=2 even when top_k=50; format="both" returns structured + prompt_block; evidence redacted.
        ok_res = await _call(
            self.api,
            "/external/v1/recall",
            method="POST",
            payload={"query": "咖啡", "top_k": 50, "include_evidence": True, "format": "both"},
            headers=headers,
        )
        self.assertEqual(200, ok_res.status_code)
        self.assertEqual(2, ok_res.payload["count"])
        self.assertEqual(["m_ok_1", "m_ok_2"], [r["id"] for r in ok_res.payload["results"]])
        self.assertNotIn("secret123", ok_res.payload["results"][0]["content"])
        self.assertNotIn("sk-SecretEvidenceToken", ok_res.payload["results"][0]["evidence"])
        self.assertIn("<memory_recall count=\"2\">", ok_res.payload["prompt_block"])

        # Filter by after + memory_types + min_score + format="prompt".
        filtered = await _call(
            self.api,
            "/external/v1/recall",
            method="POST",
            payload={
                "query": "咖啡",
                "after": "2026-05-10T00:00:00Z",
                "memory_types": ["preference"],
                "min_score": 0.9,
                "format": "prompt",
            },
            headers=headers,
        )
        self.assertEqual(200, filtered.status_code)
        self.assertEqual(1, filtered.payload["count"])
        self.assertNotIn("results", filtered.payload)
        self.assertIn("手冲浅烘咖啡", filtered.payload["prompt_block"])

        # Read-only key cannot call /remember.
        write_denied = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "试图写入", "idempotency_key": "idem-ro-1"},
            headers=headers,
        )
        self._assert_ext_err(write_denied, 403, "insufficient_scope")

    async def test_memory_get_enforces_homomorphic_fail_closed_404_and_redacted_evidence(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _meta, plaintext = await self._create_key_via_admin(
            name="get-scoped",
            scopes=["read"],
            allowed_scopes=["private"],
            allowed_personas=["persona_alpha"],
            allowed_user_ids=["u100"],
        )
        headers = {"Authorization": f"Bearer {plaintext}"}

        def _rec(
            mid,
            *,
            content,
            evidence="用户明确提到的日常偏好，别泄露 sk-EvSecret1234567890",
            user_id="u100",
            persona_id="persona_alpha",
            scope="private",
            visibility="private_pair",
            sensitivity="private",
        ):
            return MemoryRecord(
                id=mid,
                memory_type="fact",
                subject=EntityRef.bot_self(),
                object=EntityRef(kind="user", id=user_id, name="Alice"),
                scope=scope,
                session_id=f"qq:FriendMessage:{user_id}" if scope == "private" else "qq:GroupMessage:g1",
                visibility=visibility,
                sensitivity=sensitivity,
                content=content,
                evidence=evidence,
                metadata={"persona_id": persona_id, "user_id": user_id},
            )

        await self.store.insert_memory(_rec("m_allowed", content="喜欢抹茶拿铁"))
        await self.store.insert_memory(_rec("m_other_user", content="他人隐私", user_id="u200"))
        await self.store.insert_memory(_rec("m_other_persona", content="其他人设", persona_id="persona_beta"))
        await self.store.insert_memory(_rec("m_group", content="群聊", scope="group", visibility="group_public", sensitivity="public"))
        await self.store.insert_memory(_rec("m_secret", content="机密", sensitivity="restricted"))
        await self.store.insert_memory(_rec("m_internal", content="内部", visibility="internal"))

        # Insert a timeline row using the real timeline table schema for verbatim excerpt redaction check.
        with self.store._lock, self.store._transaction_sync():
            self.store._conn.execute(
                """
                INSERT INTO timeline (
                    id, event_type, session_id, scope, subject_id, object_id,
                    content, metadata, occurred_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "tl_1",
                    "user_message",
                    "qq:FriendMessage:u100",
                    "private",
                    "u100",
                    "self",
                    "我平时爱喝抹茶拿铁，顺便别记这个 sk-TimelineSecret1234567890",
                    json.dumps({"role": "user", "sender_name": "Alice"}),
                    "2026-05-12T08:00:00+00:00",
                    "2026-05-12T08:00:00+00:00",
                ),
            )

        # Missing AND every unauthorized/forbidden memory return byte-identical 404 not_found!
        baseline_404 = await _call(
            self.api, "/external/v1/memory/get", method="POST", payload={"memory_id": "m_does_not_exist"}, headers=headers
        )
        self._assert_ext_err(baseline_404, 404, "not_found")
        for forbidden_id in ("m_other_user", "m_other_persona", "m_group", "m_secret", "m_internal"):
            with self.subTest(forbidden_id=forbidden_id):
                res = await _call(
                    self.api, "/external/v1/memory/get", method="POST", payload={"memory_id": forbidden_id}, headers=headers
                )
                self.assertEqual(baseline_404.status_code, res.status_code)
                self.assertEqual(baseline_404.payload, res.payload)

        # Authorized memory returns full redacted memory + redacted timeline_excerpts.
        ok = await _call(
            self.api,
            "/external/v1/memory/get",
            method="POST",
            payload={"memory_id": "m_allowed", "include_evidence": True, "evidence_limit": 3},
            headers=headers,
        )
        self.assertEqual(200, ok.status_code, ok.payload)
        self.assertEqual("m_allowed", ok.payload["memory"]["id"])
        self.assertIn("用户明确提到的日常偏好", ok.payload["memory"]["evidence"])
        self.assertNotIn("sk-EvSecret", ok.payload["memory"]["evidence"])
        self.assertIn("[REDACTED]", ok.payload["memory"]["evidence"])
        self.assertGreaterEqual(len(ok.payload["timeline_excerpts"]), 1)
        excerpt = ok.payload["timeline_excerpts"][0]["content"]
        self.assertIn("抹茶拿铁", excerpt)
        self.assertNotIn("sk-TimelineSecret", excerpt)
        self.assertIn("[REDACTED]", excerpt)

    async def test_people_enforces_pre_query_acl_and_returns_redacted_assertions(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _meta, plaintext = await self._create_key_via_admin(
            name="people-scoped",
            scopes=["read"],
            allowed_scopes=["private"],
            allowed_personas=["persona_alpha"],
            allowed_user_ids=["u100"],
        )
        headers = {"Authorization": f"Bearer {plaintext}"}

        await self.store.insert_memory(
            MemoryRecord(
                id="m_p1",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="u100", name="林晴"),
                object=EntityRef.bot_self(),
                scope="private",
                session_id="qq:FriendMessage:u100",
                visibility="private_pair",
                content="喜欢手冲咖啡，密钥 sk-LeakProfile1234567890",
                metadata={"persona_id": "persona_alpha", "user_id": "u100"},
            )
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="m_p2",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="u200", name="路人"),
                object=EntityRef.bot_self(),
                scope="private",
                session_id="qq:FriendMessage:u200",
                visibility="private_pair",
                content="其他人的秘密偏好",
                metadata={"persona_id": "persona_alpha", "user_id": "u200"},
            )
        )

        # Requesting forbidden user_id is rejected pre-query with 403.
        denied = await _call(
            self.api, "/external/v1/people", method="POST", payload={"user_id": "u200"}, headers=headers
        )
        self._assert_ext_err(denied, 403, "forbidden_user")

        # Allowed query returns ONLY u100 with redacted assertions.
        res = await _call(self.api, "/external/v1/people", method="POST", payload={}, headers=headers)
        self.assertEqual(200, res.status_code, res.payload)
        self.assertEqual(1, res.payload["count"])
        person = res.payload["people"][0]
        self.assertEqual("u100", person["user_id"])
        self.assertEqual("林晴", person["display_name"])
        self.assertEqual(1, len(person["assertions"]))
        self.assertNotIn("sk-LeakProfile", person["assertions"][0]["content"])
        self.assertIn("[REDACTED]", person["assertions"][0]["content"])

    async def test_core_memory_read_and_scoped_upsert_with_redaction_and_acl(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _ro_meta, ro_key = await self._create_key_via_admin(
            name="core-ro",
            scopes=["read"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )
        _rw_meta, rw_key = await self._create_key_via_admin(
            name="core-rw",
            scopes=["read", "write"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )

        # Seed a global block, a u100 private block, and a u200 private block.
        await self.service.save_core_memory_block(
            {"label": "global_tone", "content": "回复保持温暖简洁", "scope": "global", "kind": "rule", "priority": 90}
        )
        await self.service.save_core_memory_block(
            {"label": "u200_note", "content": "另一个用户的核心记忆", "scope": "private", "target_id": "u200", "kind": "fact"}
        )

        # Read-only key cannot upsert.
        ro_write = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={"action": "upsert", "label": "pref", "content": "x", "scope": "private", "target_id": "u100"},
            headers={"Authorization": f"Bearer {ro_key}"},
        )
        self._assert_ext_err(ro_write, 403, "insufficient_scope")

        # User-scoped write key CANNOT mutate global blocks or another user's blocks.
        global_denied = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={"action": "upsert", "label": "hack", "content": "bad", "scope": "global"},
            headers={"Authorization": f"Bearer {rw_key}"},
        )
        self._assert_ext_err(global_denied, 403, "forbidden_scope")

        other_user_denied = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={"action": "upsert", "label": "hack", "content": "bad", "scope": "private", "target_id": "u200"},
            headers={"Authorization": f"Bearer {rw_key}"},
        )
        self._assert_ext_err(other_user_denied, 403, "forbidden_user")

        # Authorized upsert redacts secrets and supports idempotent replay + subsequent label update!
        up1 = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={
                "action": "upsert",
                "label": "coffee_pref",
                "content": "喜欢手冲耶加雪菲，切勿记住 sk-CoreSecret1234567890",
                "scope": "private",
                "kind": "preference",
                "priority": 80,
                "idempotency_key": "core-idem-001",
            },
            headers={"Authorization": f"Bearer {rw_key}"},
        )
        self.assertEqual(200, up1.status_code, up1.payload)
        self.assertTrue(up1.payload["redacted"])
        self.assertFalse(up1.payload["replayed"])
        self.assertNotIn("sk-CoreSecret", up1.payload["block"]["content"])

        # Replay with same idempotency_key returns deduplicated=True & replayed=True.
        up_replay = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={
                "action": "upsert",
                "label": "coffee_pref",
                "content": "喜欢手冲耶加雪菲，切勿记住 sk-CoreSecret1234567890",
                "scope": "private",
                "kind": "preference",
                "priority": 80,
                "idempotency_key": "core-idem-001",
            },
            headers={"Authorization": f"Bearer {rw_key}"},
        )
        self.assertEqual(200, up_replay.status_code)
        self.assertTrue(up_replay.payload["replayed"])
        self.assertTrue(up_replay.payload["deduplicated"])

        # Updating same label without idempotency_key cleanly updates existing block (no revision_conflict!).
        up2 = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={
                "action": "upsert",
                "label": "coffee_pref",
                "content": "现在更偏爱冷萃黑咖啡",
                "scope": "private",
                "kind": "preference",
                "priority": 85,
            },
            headers={"Authorization": f"Bearer {rw_key}"},
        )
        self.assertEqual(200, up2.status_code, up2.payload)
        self.assertEqual("现在更偏爱冷萃黑咖啡", up2.payload["block"]["content"])

        # List returns global_tone + u100 coffee_pref, NEVER u200_note!
        listed = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={"action": "list"},
            headers={"Authorization": f"Bearer {ro_key}"},
        )
        self.assertEqual(200, listed.status_code, listed.payload)
        labels = [b["label"] for b in listed.payload["blocks"]]
        self.assertIn("global_tone", labels)
        self.assertIn("coffee_pref", labels)
        self.assertNotIn("u200_note", labels)

    async def test_context_pack_combines_core_people_open_loops_recall_within_budget(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _meta, plaintext = await self._create_key_via_admin(
            name="context-harness",
            scopes=["read"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )
        headers = {"Authorization": f"Bearer {plaintext}"}

        await self.service.save_core_memory_block(
            {"label": "style", "content": "保持清晰友好的表达风格", "scope": "global", "kind": "rule", "priority": 90}
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="m_loop_1",
                memory_type="promise",
                subject=EntityRef(kind="user", id="u100", name="小雨"),
                object=EntityRef.bot_self(),
                scope="private",
                session_id="qq:FriendMessage:u100",
                visibility="private_pair",
                lifecycle="open_loop",
                content="答应周五一起复盘项目架构方案",
                metadata={"user_id": "u100", "open_loop_weight": 0.8},
            )
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="m_other_u",
                memory_type="promise",
                subject=EntityRef(kind="user", id="u200", name="他人"),
                object=EntityRef.bot_self(),
                scope="private",
                session_id="qq:FriendMessage:u200",
                visibility="private_pair",
                lifecycle="open_loop",
                content="绝不应泄露给 u100 的承诺",
                metadata={"user_id": "u200", "open_loop_weight": 0.9},
            )
        )
        self.search_items = [
            SimpleNamespace(
                memory=MemoryRecord(
                    id="m_rec_1",
                    memory_type="fact",
                    subject=EntityRef.bot_self(),
                    object=EntityRef(kind="user", id="u100", name="小雨"),
                    scope="private",
                    session_id="qq:FriendMessage:u100",
                    visibility="private_pair",
                    content="正在用 Python 和 SQLite 做本机记忆接口升级",
                    metadata={"user_id": "u100"},
                ),
                score=0.91,
                reason="match",
            )
        ]

        res = await _call(
            self.api,
            "/external/v1/context",
            method="POST",
            payload={"query": "项目架构", "max_chars": 1200, "format": "both"},
            headers=headers,
        )
        self.assertEqual(200, res.status_code, res.payload)
        self.assertTrue(res.payload["ok"])
        self.assertGreaterEqual(res.payload["counts"]["core_memory"], 1)
        self.assertGreaterEqual(res.payload["counts"]["people"], 1)
        self.assertGreaterEqual(res.payload["counts"]["open_loops"], 1)
        self.assertEqual(1, res.payload["counts"]["memories"])
        prompt = res.payload["prompt_block"]
        self.assertLessEqual(len(prompt), 1200)
        self.assertIn("<memory_companion_context>", prompt)
        self.assertIn("<core_memory>", prompt)
        self.assertIn("<open_loops>", prompt)
        self.assertIn("复盘项目架构", prompt)
        self.assertNotIn("绝不应泄露", prompt)

        # Tight max_chars budget strictly bounds output length and flags truncated when needed.
        tight = await _call(
            self.api,
            "/external/v1/context",
            method="POST",
            payload={"query": "项目架构", "max_chars": 400, "format": "prompt"},
            headers=headers,
        )
        self.assertEqual(200, tight.status_code)
        self.assertNotIn("memories", tight.payload)
        self.assertLessEqual(len(tight.payload["prompt_block"]), 400)
        self.assertEqual(len(tight.payload["prompt_block"]), tight.payload["budget"]["used_chars"])

    async def test_remember_requires_idempotency_redacts_secrets_tracks_harness_and_detects_conflicts(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _meta, plaintext = await self._create_key_via_admin(
            name="scoped-writer",
            scopes=["read", "write"],
            allowed_scopes=["private"],
            allowed_personas=["persona_alpha"],
            allowed_user_ids=["u100"],
        )
        headers = {"Authorization": f"Bearer {plaintext}"}

        no_idem = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "周三晚上要去跑步"},
            headers=headers,
        )
        self._assert_ext_err(no_idem, 422, "idempotency_key_required")

        secret_content = (
            "记一下测试偏好：不要保存 sk-TestSecretValue1234567890 "
            "或 mc_sk_AbCdEfGhIjKlMnOpQrStUvWxYz1234"
        )
        first = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={
                "content": secret_content,
                "idempotency_key": "write-key-001",
                "durability": "durable",
                "source_harness": "antigravity",
            },
            headers=headers,
        )
        self.assertEqual(200, first.status_code, first.payload)
        self.assertFalse(first.payload["replayed"])
        self.assertFalse(first.payload["deduplicated"])
        self.assertTrue(first.payload["redacted"])
        self.assertEqual("antigravity", first.payload["source_harness"])
        mem_id = first.payload["memory_id"]
        self.assertGreaterEqual(self.cache_invalidated, 1)

        stored = await self.store.get_memory(mem_id)
        self.assertIsNotNone(stored)
        self.assertNotIn("sk-TestSecretValue", stored.content)
        self.assertNotIn("mc_sk_AbCdEf", stored.content)
        self.assertIn("[REDACTED]", stored.content)
        self.assertEqual("external_api", stored.source_plugin)
        self.assertEqual("persona_alpha", stored.metadata.get("persona_id"))
        self.assertEqual("antigravity", stored.metadata.get("source_harness"))
        self.assertIn("harness:antigravity", stored.tags)

        replay = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={
                "content": secret_content,
                "idempotency_key": "write-key-001",
                "durability": "durable",
                "source_harness": "antigravity",
            },
            headers=headers,
        )
        self.assertEqual(200, replay.status_code)
        self.assertTrue(replay.payload["replayed"])
        self.assertTrue(replay.payload["deduplicated"])
        self.assertEqual(mem_id, replay.payload["memory_id"])

        conflict = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "完全不同的另一段记忆内容", "idempotency_key": "write-key-001"},
            headers=headers,
        )
        self._assert_ext_err(conflict, 409, "idempotency_conflict")

    async def test_rate_limit_returns_429_with_retry_after_header_and_503_on_store_unavailable(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        now = [1000.0]
        api_store = ExternalApiStore(self.store, clock=lambda: now[0])
        self.api._external_api_store_cache = (self.store, api_store)

        key_obj, plaintext = await api_store.create_key(name="tight-rpm", scopes=["read"], rate_limit_rpm=2)
        headers = {"Authorization": f"Bearer {plaintext}"}

        r1 = await _call(self.api, "/external/v1/health", method="GET", headers=headers)
        r2 = await _call(self.api, "/external/v1/health", method="GET", headers=headers)
        r3 = await _call(self.api, "/external/v1/health", method="GET", headers=headers)
        self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (200, 200, 429))
        self._assert_ext_err(r3, 429, "rate_limited")
        self.assertGreater(r3.payload["retry_after"], 0)
        self.assertIn("Retry-After", r3.headers)
        self.assertGreaterEqual(int(r3.headers["Retry-After"]), 1)

        now[0] += 35.0
        r4 = await _call(self.api, "/external/v1/health", method="GET", headers=headers)
        self.assertEqual(200, r4.status_code)

        # Store unavailability maps cleanly to 503 store_unavailable.
        now[0] += 60.0
        with patch.object(self.service, "search_with_diagnostics", side_effect=MemoryStoreUnavailableError("busy")):
            r503 = await _call(
                self.api, "/external/v1/recall", method="POST", payload={"query": "test"}, headers=headers
            )
        self._assert_ext_err(r503, 503, "store_unavailable")

        logs = await api_store.list_audit_logs(limit=20, key_id=key_obj.id)
        self.assertEqual(5, len(logs))
        self.assertIn("rate_limited", [entry["outcome"] for entry in logs])
        self.assertIn("store_unavailable", [entry["outcome"] for entry in logs])
        self.assertNotIn(plaintext, json.dumps(logs, ensure_ascii=False))

    async def test_management_csrf_admin_self_test_and_schema_migration(self) -> None:
        no_csrf = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload={"action": "list"},
            headers=BROWSER_HEADERS,
        )
        self.assertEqual(403, no_csrf.status_code)
        self.assertEqual("csrf_required", no_csrf.payload["error"])

        csrf = (await _call(self.api, "/ui/csrf", method="GET", headers=BROWSER_HEADERS)).payload["token"]
        with patch.object(self.api, "_dashboard_admin_state", return_value="denied"):
            denied = await _call(
                self.api,
                "/maintenance/external-api-keys",
                method="POST",
                payload={"action": "list"},
                headers={**BROWSER_HEADERS, "X-CSRF-Token": csrf},
            )
        self.assertEqual(403, denied.status_code)
        self.assertEqual("admin_required", denied.payload["error"])

        # Self-test action reports live diagnostic checks and latency.
        st_disabled = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload={"action": "self_test"},
            headers={**BROWSER_HEADERS, "X-CSRF-Token": csrf},
        )
        self.assertEqual(200, st_disabled.status_code)
        self.assertFalse(st_disabled.payload["ready"])
        self.assertEqual(11, st_disabled.payload["endpoints_count"])
        self.assertGreaterEqual(len(st_disabled.payload["checks"]), 4)

        self.cfg_raw["external_api"]["enabled"] = True
        await self._create_key_via_admin(name="ready-key", scopes=["read"])
        st_ready = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload={"action": "self_test"},
            headers={**BROWSER_HEADERS, "X-CSRF-Token": csrf},
        )
        self.assertEqual(200, st_ready.status_code)
        self.assertTrue(st_ready.payload["ready"])
        self.assertEqual(1, st_ready.payload["active_keys"])

        # Idempotent ALTER TABLE upgrade on legacy external_api_keys table lacking max_results_cap.
        legacy_conn = sqlite3.connect(":memory:")
        self.addCleanup(legacy_conn.close)
        legacy_conn.execute(
            """
            CREATE TABLE external_api_keys (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                scopes_json TEXT NOT NULL DEFAULT '["read"]',
                allowed_personas_json TEXT NOT NULL DEFAULT '[]',
                allowed_scopes_json TEXT NOT NULL DEFAULT '[]',
                allowed_user_ids_json TEXT NOT NULL DEFAULT '[]',
                rate_limit_rpm INTEGER NOT NULL DEFAULT 60,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT '',
                revoked_at TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        external_api_module.initialize(legacy_conn)
        cols = {row[1] for row in legacy_conn.execute("PRAGMA table_info(external_api_keys)").fetchall()}
        self.assertIn("max_results_cap", cols)
        self.assertIn("write_limit_rpm", cols)

        self.assertTrue(PluginPageApi._is_protected_config_key("external_api", "enabled"))
        self.assertTrue(PluginPageApi._is_protected_config_key("external_api", "listen_host"))
        self.assertTrue(PluginPageApi._is_protected_config_key("external_api", "listen_port"))
        self.assertTrue(PluginPageApi._is_protected_config_key("external_api", "allow_remote"))
        self.assertFalse(PluginPageApi._is_protected_config_key("external_api", "default_rate_limit_rpm"))
        self.assertFalse(PluginPageApi._is_protected_config_key("external_api", "default_write_limit_rpm"))

    async def test_expired_key_is_rejected_fail_closed(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        key_meta, plaintext = await self._create_key_via_admin(name="expiring", scopes=["read"], expires_in_days=1)
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        with self.store._lock, self.store._transaction_sync():
            self.store._conn.execute(
                "UPDATE external_api_keys SET expires_at = ? WHERE id = ?",
                (past, key_meta["id"]),
            )
        res = await _call(
            self.api,
            "/external/v1/health",
            method="GET",
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        self._assert_ext_err(res, 401, "invalid_api_key")

    async def test_core_memory_idor_cannot_overwrite_global_other_user_non_core_or_arbitrary_id(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _a_meta, alice_key = await self._create_key_via_admin(
            name="alice-scoped-rw",
            scopes=["read", "write"],
            allowed_scopes=["private"],
            allowed_user_ids=["user_alice"],
            allowed_personas=["p_alice"],
        )
        alice_headers = {"Authorization": f"Bearer {alice_key}"}

        # Seed global core block, Bob's core block, an un-personaed Alice private block, and a normal fact memory.
        g_res = await self.service.save_core_memory_block(
            {"label": "sacred", "content": "GLOBAL_SACRED_RULE", "scope": "global", "kind": "rule", "priority": 95}
        )
        b_res = await self.service.save_core_memory_block(
            {
                "label": "bob_block",
                "content": "BOB_PRIVATE_CORE",
                "scope": "private",
                "target_id": "user_bob",
                "persona_id": "p_bob",
                "kind": "fact",
            }
        )
        no_persona_res = await self.service.save_core_memory_block(
            {
                "label": "legacy_alice_no_persona",
                "content": "UNPERSONAED_ALICE_BLOCK",
                "scope": "private",
                "target_id": "user_alice",
                "persona_id": "",
                "kind": "fact",
            }
        )
        own_res = await self.service.save_core_memory_block(
            {
                "label": "alice_own",
                "content": "ALICE_ORIGINAL",
                "scope": "private",
                "target_id": "user_alice",
                "persona_id": "p_alice",
                "kind": "preference",
            }
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="m_regular_fact",
                memory_type="fact",
                subject=EntityRef.bot_self(),
                object=EntityRef(kind="user", id="user_alice", name="Alice"),
                scope="private",
                session_id="qq:FriendMessage:user_alice",
                visibility="private_pair",
                sensitivity="private",
                content="NORMAL_FACT_CONTENT",
                metadata={"persona_id": "p_alice", "user_id": "user_alice"},
            )
        )

        # Attempting to hijack global block, Bob's block, un-personaed block, non-core fact, or arbitrary ID -> homomorphic 404.
        for bad_id in (g_res["id"], b_res["id"], no_persona_res["id"], "m_regular_fact", "attacker_claimed_id"):
            with self.subTest(bad_id=bad_id):
                res = await _call(
                    self.api,
                    "/external/v1/core-memory",
                    method="POST",
                    payload={
                        "action": "upsert",
                        "id": bad_id,
                        "label": "pwned",
                        "content": "PWNED_CONTENT",
                        "scope": "private",
                        "target_id": "user_alice",
                        "persona_id": "p_alice",
                    },
                    headers=alice_headers,
                )
                self._assert_ext_err(res, 404, "not_found")

        # Verify zero mutations occurred on global, Bob, un-personaed, or normal fact records.
        self.assertEqual("GLOBAL_SACRED_RULE", (await self.store.get_memory(g_res["id"])).content)
        self.assertEqual("BOB_PRIVATE_CORE", (await self.store.get_memory(b_res["id"])).content)
        self.assertEqual("NORMAL_FACT_CONTENT", (await self.store.get_memory("m_regular_fact")).content)
        self.assertIsNone(await self.store.get_memory("attacker_claimed_id"))

        # List with persona-scoped key must NOT return non-global block with empty persona_id.
        listed = await _call(
            self.api, "/external/v1/core-memory", method="POST", payload={"action": "list"}, headers=alice_headers
        )
        self.assertEqual(200, listed.status_code)
        labels = [b["label"] for b in listed.payload["blocks"]]
        self.assertIn("alice_own", labels)
        self.assertNotIn("legacy_alice_no_persona", labels)
        self.assertNotIn("bob_block", labels)

        # Updating Alice's OWN authorized core block by id succeeds cleanly.
        own_upd = await _call(
            self.api,
            "/external/v1/core-memory",
            method="POST",
            payload={
                "action": "upsert",
                "id": own_res["id"],
                "label": "alice_own",
                "content": "ALICE_UPDATED",
                "scope": "private",
                "target_id": "user_alice",
                "persona_id": "p_alice",
            },
            headers=alice_headers,
        )
        self.assertEqual(200, own_upd.status_code, own_upd.payload)
        self.assertEqual("ALICE_UPDATED", (await self.store.get_memory(own_res["id"])).content)

    async def test_remember_strips_identity_acl_visibility_and_core_control_keys_from_metadata(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _a_meta, alice_key = await self._create_key_via_admin(
            name="alice-writer",
            scopes=["read", "write"],
            allowed_scopes=["private"],
            allowed_user_ids=["user_alice"],
            allowed_personas=["p_alice"],
        )
        _b_meta, bob_key = await self._create_key_via_admin(
            name="bob-reader",
            scopes=["read"],
            allowed_scopes=["private"],
            allowed_user_ids=["user_bob"],
        )
        _g_meta, group_key = await self._create_key_via_admin(
            name="group-writer",
            scopes=["read", "write"],
            allowed_scopes=["group"],
        )

        # Alice attempts cross-user poisoning via metadata injection.
        poison = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={
                "content": "ALICE_POISON_ATTEMPT",
                "idempotency_key": "poison-idem-001",
                "metadata": {
                    "target_user_id": "user_bob",
                    "sender_id": "user_bob",
                    "user_id": "user_bob",
                    "core_scope": "private",
                    "target_id": "user_bob",
                    "visibility": "group_public",
                    "safe_note": "kept",
                },
            },
            headers={"Authorization": f"Bearer {alice_key}"},
        )
        self.assertEqual(200, poison.status_code, poison.payload)
        mem_id = poison.payload["memory_id"]
        stored = await self.store.get_memory(mem_id)
        self.assertEqual("kept", stored.metadata.get("safe_note"))
        self.assertEqual("user_alice", stored.metadata.get("user_id"))
        for stripped_key in ("target_user_id", "sender_id", "core_scope", "target_id", "visibility"):
            self.assertNotIn(stripped_key, stored.metadata)

        # Bob MUST NOT be able to read Alice's record via /memory/get or /context!
        bob_get = await _call(
            self.api,
            "/external/v1/memory/get",
            method="POST",
            payload={"memory_id": mem_id},
            headers={"Authorization": f"Bearer {bob_key}"},
        )
        self._assert_ext_err(bob_get, 404, "not_found")

        bob_ctx = await _call(
            self.api,
            "/external/v1/context",
            method="POST",
            payload={"format": "both"},
            headers={"Authorization": f"Bearer {bob_key}"},
        )
        self.assertEqual(200, bob_ctx.status_code)
        self.assertNotIn("ALICE_POISON_ATTEMPT", json.dumps(bob_ctx.payload, ensure_ascii=False))

        # Group-scoped writer injecting metadata["user_id"]="user_bob" is stripped too.
        grp_write = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={
                "content": "GROUP_MSG_ATTEMPT",
                "scope": "group",
                "group_id": "G1",
                "idempotency_key": "grp-poison-001",
                "metadata": {"user_id": "user_bob", "sender_id": "user_bob", "custom_tag": "ok"},
            },
            headers={"Authorization": f"Bearer {group_key}"},
        )
        self.assertEqual(200, grp_write.status_code, grp_write.payload)
        grp_stored = await self.store.get_memory(grp_write.payload["memory_id"])
        self.assertNotIn("user_id", grp_stored.metadata)
        self.assertNotIn("sender_id", grp_stored.metadata)
        self.assertEqual("ok", grp_stored.metadata.get("custom_tag"))

    async def test_context_group_scope_isolates_private_dm_people_and_memory_get_filters_group_timeline(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        _all_meta, unscoped_key = await self._create_key_via_admin(name="unscoped-read", scopes=["read"])
        _alice_meta, alice_key = await self._create_key_via_admin(
            name="alice-user-scoped",
            scopes=["read"],
            allowed_user_ids=["user_alice"],
        )

        # 3A: Seed private DM memory for user_dm_only + group memory in G1 for user_grp_member.
        await self.store.insert_memory(
            MemoryRecord(
                id="m_dm_secret",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="user_dm_only", name="DMOnly"),
                object=EntityRef.bot_self(),
                scope="private",
                session_id="qq:FriendMessage:user_dm_only",
                visibility="private_pair",
                sensitivity="private",
                content="PRIVATE_DM_PROPOSAL_SECRET",
                metadata={"user_id": "user_dm_only"},
            )
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="m_g1_public",
                memory_type="fact",
                subject=EntityRef(kind="user", id="user_grp_member", name="GrpMember"),
                object=EntityRef(kind="group", id="G1", name="G1"),
                scope="group",
                group_id="G1",
                session_id="qq:GroupMessage:G1",
                visibility="group_public",
                sensitivity="public",
                content="GROUP_G1_PUBLIC_TOPIC",
                metadata={"user_id": "user_grp_member"},
            )
        )

        grp_ctx = await _call(
            self.api,
            "/external/v1/context",
            method="POST",
            payload={"scope": "group", "group_id": "G1", "format": "both"},
            headers={"Authorization": f"Bearer {unscoped_key}"},
        )
        self.assertEqual(200, grp_ctx.status_code, grp_ctx.payload)
        serialized_ctx = json.dumps(grp_ctx.payload, ensure_ascii=False)
        self.assertNotIn("PRIVATE_DM_PROPOSAL_SECRET", serialized_ctx)
        self.assertNotIn("user_dm_only", serialized_ctx)
        self.assertIn("GROUP_G1_PUBLIC_TOPIC", serialized_ctx)

        # 3B: Seed Alice's group memory in G2 + timeline rows from BOTH Alice and Bob in G2.
        await self.store.insert_memory(
            MemoryRecord(
                id="mem_alice_grp",
                memory_type="fact",
                subject=EntityRef(kind="user", id="user_alice", name="Alice"),
                object=EntityRef(kind="group", id="G2", name="G2"),
                scope="group",
                group_id="G2",
                session_id="qq:GroupMessage:G2",
                visibility="group_public",
                sensitivity="public",
                content="ALICE_GROUP_FACT",
                metadata={"user_id": "user_alice"},
            )
        )
        with self.store._lock, self.store._transaction_sync():
            self.store._conn.execute(
                """
                INSERT INTO timeline (
                    id, event_type, session_id, scope, subject_id, object_id,
                    content, metadata, occurred_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "tl_g2_bob",
                    "user_message",
                    "qq:GroupMessage:G2",
                    "group",
                    "user_bob",
                    "G2",
                    "BOB_CONFIDENTIAL_GROUP_MSG",
                    json.dumps({"role": "user", "sender_id": "user_bob", "sender_name": "Bob"}),
                    "2026-05-12T08:01:00+00:00",
                    "2026-05-12T08:01:00+00:00",
                ),
            )
            self.store._conn.execute(
                """
                INSERT INTO timeline (
                    id, event_type, session_id, scope, subject_id, object_id,
                    content, metadata, occurred_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "tl_g2_alice",
                    "user_message",
                    "qq:GroupMessage:G2",
                    "group",
                    "user_alice",
                    "G2",
                    "ALICE_OWN_GROUP_MSG",
                    json.dumps({"role": "user", "sender_id": "user_alice", "sender_name": "Alice"}),
                    "2026-05-12T08:00:00+00:00",
                    "2026-05-12T08:00:00+00:00",
                ),
            )

        alice_get = await _call(
            self.api,
            "/external/v1/memory/get",
            method="POST",
            payload={"memory_id": "mem_alice_grp", "include_evidence": True, "evidence_limit": 5},
            headers={"Authorization": f"Bearer {alice_key}"},
        )
        self.assertEqual(200, alice_get.status_code, alice_get.payload)
        excerpt_texts = [e["content"] for e in alice_get.payload["timeline_excerpts"]]
        self.assertEqual(["ALICE_OWN_GROUP_MSG"], excerpt_texts)
        self.assertNotIn("BOB_CONFIDENTIAL_GROUP_MSG", json.dumps(alice_get.payload, ensure_ascii=False))


class McpStdioServerTests(unittest.TestCase):
    def test_mcp_script_uses_python_stdlib_only(self) -> None:
        script_path = ROOT / "scripts" / "memory_mcp_server.py"
        tree = ast.parse(script_path.read_text(encoding="utf-8"))
        stdlib_names = set(sys.stdlib_module_names)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        non_stdlib = sorted(imported - stdlib_names)
        self.assertEqual([], non_stdlib, f"MCP script must only use stdlib imports, found: {non_stdlib}")

    def test_target_url_validation_and_env_builder_cli_options(self) -> None:
        self.assertEqual(
            "http://127.0.0.1:6185/api/plug/astrbot_plugin_memory_companion/page/external/v1",
            mcp_server_module.validate_target_url(
                "http://127.0.0.1:6185/api/plug/astrbot_plugin_memory_companion/page/external/v1/"
            ),
        )
        self.assertTrue(mcp_server_module.is_loopback_host("::1"))
        self.assertTrue(mcp_server_module.is_loopback_host("localhost"))
        with self.assertRaises(ValueError):
            mcp_server_module.validate_target_url("http://192.168.1.50:6185/external/v1")
        with self.assertRaises(ValueError):
            mcp_server_module.validate_target_url("file:///etc/passwd")
        self.assertEqual(
            "https://memory.example.test/external/v1",
            mcp_server_module.validate_target_url("https://memory.example.test/external/v1", allow_remote=True),
        )

        # Supports MEMORY_COMPANION_API_URL + custom --api-key-env + --timeout + --read-only.
        with patch.dict(
            os.environ,
            {
                "MEMORY_COMPANION_API_URL": "http://127.0.0.1:7777/external/v1",
                "CUSTOM_MEM_KEY": "mc_sk_custom_env_token_0123456789",
            },
            clear=False,
        ):
            cli = mcp_server_module.build_client_from_env(
                api_key_env="CUSTOM_MEM_KEY",
                timeout_override=9.0,
                read_only=True,
            )
        self.assertEqual("http://127.0.0.1:7777/external/v1", cli.base_url)
        self.assertEqual("mc_sk_custom_env_token_0123456789", cli.api_key)
        self.assertEqual(9.0, cli.timeout)
        self.assertTrue(cli.read_only)

    def test_mcp_full_spec_seven_tools_annotations_resources_and_dual_framing(self) -> None:
        captured: list[dict] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                captured.append({"method": "GET", "path": self.path, "auth": self.headers.get("Authorization")})
                body = json.dumps({"ok": True, "success": True, "status": "healthy", "plugin_version": "2.6.10"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8")
                data = json.loads(raw) if raw else {}
                captured.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "idem": self.headers.get("Idempotency-Key"),
                        "body": data,
                    }
                )
                if self.path.endswith("/recall"):
                    resp = {"ok": True, "count": 1, "results": [{"id": "m1", "content": "喜欢乌龙茶"}]}
                elif self.path.endswith("/context"):
                    resp = {"ok": True, "prompt_block": "<memory_companion_context/>", "budget": {"used_chars": 27}}
                elif self.path.endswith("/memory/get"):
                    resp = {"ok": True, "memory": {"id": data.get("memory_id"), "content": "详情"}}
                elif self.path.endswith("/people"):
                    resp = {"ok": True, "count": 1, "people": [{"user_id": "u100", "display_name": "林晴"}]}
                elif self.path.endswith("/core-memory"):
                    resp = {"ok": True, "action": data.get("action", "list"), "blocks": [{"label": "tone"}]}
                else:
                    resp = {"ok": True, "memory_id": "ext_abc", "replayed": False, "deduplicated": False}
                body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        client = mcp_server_module.ExternalMemoryClient(
            base_url=f"http://127.0.0.1:{port}/api/plug/astrbot_plugin_memory_companion/page/external/v1",
            api_key="mc_sk_loopback_test_token_0123456789",
            timeout=5.0,
        )

        ndjson_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "memory://health"}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "memory://core-memory"}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "memory://people"}}),
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "memory://unknown"}}),
            json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "memory_context", "arguments": {"query": "茶"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "memory_get", "arguments": {"memory_id": "m1"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "memory_people", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "memory_core_blocks", "arguments": {"action": "list"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "memory_remember", "arguments": {"content": "喜欢清香乌龙", "source_harness": "codex"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 13, "method": "logging/setLevel", "params": {"level": "info"}}),
            json.dumps({"jsonrpc": "2.0", "id": 14, "method": "unknown/method"}),
            "{broken json",
        ]
        stdin_buf = io.BytesIO(("\n".join(ndjson_lines) + "\n").encode("utf-8"))
        stdout_buf = io.BytesIO()
        self.assertEqual(0, mcp_server_module.serve_stdio(client, stdin=stdin_buf, stdout=stdout_buf))

        responses = [json.loads(line) for line in stdout_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(15, len(responses))

        # initialize negotiates 2025-06-18 & advertises tools + resources + prompts + logging + instructions.
        init_res = responses[0]["result"]
        self.assertEqual("2025-06-18", init_res["protocolVersion"])
        self.assertIn("tools", init_res["capabilities"])
        self.assertIn("resources", init_res["capabilities"])
        self.assertIn("prompts", init_res["capabilities"])
        self.assertIn("logging", init_res["capabilities"])
        self.assertIn("memory_context", init_res["instructions"])

        # tools/list returns all 10 tools with MCP annotations!
        tools = responses[1]["result"]["tools"]
        tool_map = {t["name"]: t for t in tools}
        self.assertEqual(
            [
                "memory_health",
                "memory_scopes",
                "memory_context",
                "memory_recall",
                "memory_timeline",
                "memory_get",
                "memory_people",
                "memory_core_blocks",
                "memory_remember",
                "memory_update",
            ],
            [t["name"] for t in tools],
        )
        for ro_tool in ("memory_health", "memory_scopes", "memory_context", "memory_recall", "memory_timeline", "memory_get", "memory_people"):
            self.assertTrue(tool_map[ro_tool]["annotations"]["readOnlyHint"])
            self.assertFalse(tool_map[ro_tool]["annotations"]["destructiveHint"])
            self.assertTrue(tool_map[ro_tool]["annotations"]["idempotentHint"])
            self.assertFalse(tool_map[ro_tool]["annotations"]["openWorldHint"])
        self.assertFalse(tool_map["memory_remember"]["annotations"]["readOnlyHint"])
        self.assertTrue(tool_map["memory_remember"]["annotations"]["idempotentHint"])
        self.assertFalse(tool_map["memory_update"]["annotations"]["readOnlyHint"])
        self.assertTrue(tool_map["memory_update"]["annotations"]["idempotentHint"])

        # resources/list & resources/read (4 static resources).
        uris = [r["uri"] for r in responses[2]["result"]["resources"]]
        self.assertEqual(["memory://health", "memory://scopes", "memory://core-memory", "memory://people"], uris)
        self.assertEqual("healthy", json.loads(responses[3]["result"]["contents"][0]["text"])["status"])
        self.assertEqual("tone", json.loads(responses[4]["result"]["contents"][0]["text"])["blocks"][0]["label"])
        self.assertEqual("u100", json.loads(responses[5]["result"]["contents"][0]["text"])["people"][0]["user_id"])
        self.assertEqual(-32602, responses[6]["error"]["code"])

        # Tool calls succeeded: prompt_block is unescaped in content[0].text AND structuredContent holds typed payload!
        self.assertEqual("<memory_companion_context/>", responses[7]["result"]["content"][0]["text"])
        self.assertEqual("<memory_companion_context/>", responses[7]["result"]["structuredContent"]["prompt_block"])
        self.assertEqual("m1", json.loads(responses[8]["result"]["content"][0]["text"])["memory"]["id"])
        self.assertEqual("m1", responses[8]["result"]["structuredContent"]["memory"]["id"])
        self.assertEqual(1, json.loads(responses[9]["result"]["content"][0]["text"])["count"])
        self.assertEqual("list", json.loads(responses[10]["result"]["content"][0]["text"])["action"])
        self.assertEqual("ext_abc", json.loads(responses[11]["result"]["content"][0]["text"])["memory_id"])
        self.assertEqual({}, responses[12]["result"])
        self.assertEqual(-32601, responses[13]["error"]["code"])
        self.assertEqual(-32700, responses[14]["error"]["code"])

        # Verify Content-Length LSP framing too.
        ping_body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
        lsp_in = io.BytesIO(f"Content-Length: {len(ping_body)}\r\n\r\n".encode("ascii") + ping_body)
        lsp_out = io.BytesIO()
        self.assertEqual(0, mcp_server_module.serve_stdio(client, stdin=lsp_in, stdout=lsp_out))
        raw_out = lsp_out.getvalue().decode("utf-8")
        self.assertTrue(raw_out.startswith("Content-Length:"))
        self.assertIn('"id":99', raw_out)

    def test_read_only_mode_hides_and_blocks_write_tools(self) -> None:
        ro_client = mcp_server_module.ExternalMemoryClient(
            api_key="mc_sk_ro_token_0123456789012345",
            read_only=True,
        )
        listed = mcp_server_module.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ro_client)
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertNotIn("memory_remember", names)
        core_tool = next(t for t in listed["result"]["tools"] if t["name"] == "memory_core_blocks")
        self.assertTrue(core_tool["annotations"]["readOnlyHint"])

        blocked_rem = mcp_server_module.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_remember", "arguments": {"content": "x"}}},
            ro_client,
        )
        self.assertTrue(blocked_rem["result"]["isError"])
        self.assertEqual("read_only_mode", json.loads(blocked_rem["result"]["content"][0]["text"])["error"]["code"])

        blocked_core = mcp_server_module.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_core_blocks", "arguments": {"action": "upsert", "label": "a", "content": "b"}}},
            ro_client,
        )
        self.assertTrue(blocked_core["result"]["isError"])
        self.assertEqual("read_only_mode", json.loads(blocked_core["result"]["content"][0]["text"])["error"]["code"])

    def test_missing_api_key_returns_structured_mcp_error_without_crashing(self) -> None:
        client = mcp_server_module.ExternalMemoryClient(api_key="")
        res = mcp_server_module.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_health", "arguments": {}}},
            client,
        )
        self.assertTrue(res["result"]["isError"])
        body = json.loads(res["result"]["content"][0]["text"])
        self.assertEqual("missing_api_key", body["error"]["code"])
        self.assertIn("MEMORY_COMPANION_API_KEY", body["error"]["message"])

    def test_mcp_lsp_framing_handles_content_type_first_bounds_and_invalid_utf8(self) -> None:
        client = mcp_server_module.ExternalMemoryClient(api_key="mc_sk_frame_test_0123456789012345")

        # (a) Standard LSP header order with Content-Type BEFORE Content-Length succeeds.
        ping_body = json.dumps({"jsonrpc": "2.0", "id": 42, "method": "ping"}).encode("utf-8")
        lsp_frame = (
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(ping_body)}\r\n\r\n".encode("ascii")
            + ping_body
        )
        msg, mode, eof = mcp_server_module.read_framed_message(io.BytesIO(lsp_frame))
        self.assertFalse(eof)
        self.assertEqual("lsp", mode)
        self.assertEqual(42, msg["id"])

        # (b) Negative, zero, missing, oversized, and truncated Content-Length frames fail closed.
        for bad_frame in (
            b"Content-Length: -1\r\n\r\n{}",
            b"Content-Length: 0\r\n\r\n{}",
            b"Content-Length: 99999999\r\n\r\n{}",
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n{}",
            b"Content-Length: 50\r\n\r\n{\"short\":true}",
        ):
            with self.subTest(bad_frame=bad_frame[:30]):
                with self.assertRaises(json.JSONDecodeError):
                    mcp_server_module.read_framed_message(io.BytesIO(bad_frame))

        # (c) Invalid UTF-8 bytes + malformed LSP header do NOT crash serve_stdio; valid follow-up still succeeds.
        #     Malformed LSP frame replies in LSP framing (preserving client framing mode!).
        stream = io.BytesIO(
            b"\xff\xfeinvalid-utf8\n"
            + b"Content-Length: -1\r\n\r\n"
            + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
            + b"\n"
        )
        out = io.BytesIO()
        self.assertEqual(0, mcp_server_module.serve_stdio(client, stdin=stream, stdout=out))
        out_stream = io.BytesIO(out.getvalue())
        m0, f0, e0 = mcp_server_module.read_framed_message(out_stream)
        m1, f1, e1 = mcp_server_module.read_framed_message(out_stream)
        m2, f2, e2 = mcp_server_module.read_framed_message(out_stream)
        self.assertFalse(e0 or e1 or e2)
        self.assertEqual("ndjson", f0)
        self.assertEqual(-32700, m0["error"]["code"])
        self.assertEqual("lsp", f1)
        self.assertEqual(-32700, m1["error"]["code"])
        self.assertEqual("ndjson", f2)
        self.assertEqual(7, m2["id"])
        self.assertEqual({}, m2["result"])

    def test_mcp_client_default_loopback_url_and_dual_auth_headers(self) -> None:
        self.assertEqual("http://127.0.0.1:18765/external/v1", mcp_server_module.DEFAULT_BASE_URL)
        self.assertEqual(
            "mc_sk_x_mem_wins",
            external_api_module.extract_bearer_api_key(
                "ApiKey outer_astrbot_token",
                "mc_sk_x_api_key",
                "mc_sk_x_mem_wins",
            ),
        )
        self.assertEqual(
            "mc_sk_x_api_wins",
            external_api_module.extract_bearer_api_key(
                "ApiKey outer_astrbot_token",
                "mc_sk_x_api_wins",
            ),
        )
        self.assertEqual(
            "mc_sk_bearer_fallback",
            external_api_module.extract_bearer_api_key("Bearer mc_sk_bearer_fallback", ""),
        )

        # Verify proxied mode sends Authorization: ApiKey <astrbot_key> + X-API-Key: <mc_sk_...>.
        seen_headers: list[dict[str, str]] = []

        class _HeaderCaptureHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                seen_headers.append(
                    {
                        "auth": str(self.headers.get("Authorization") or ""),
                        "x_api_key": str(self.headers.get("X-API-Key") or ""),
                    }
                )
                body = json.dumps({"ok": True, "status": "healthy"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HeaderCaptureHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        base = f"http://127.0.0.1:{port}/external/v1"
        direct_cli = mcp_server_module.ExternalMemoryClient(base_url=base, api_key="mc_sk_direct_01234567890123")
        status1, _ = direct_cli.health()
        self.assertEqual(200, status1)

        with patch.dict(
            os.environ,
            {
                "MEMORY_COMPANION_API_URL": base,
                "MEMORY_COMPANION_API_KEY": "mc_sk_proxied_0123456789012",
                "ASTRBOT_API_KEY": "astrbot_outer_openapi_secret",
            },
            clear=False,
        ):
            proxied_cli = mcp_server_module.build_client_from_env()
        status2, _ = proxied_cli.health()
        self.assertEqual(200, status2)

        self.assertEqual("Bearer mc_sk_direct_01234567890123", seen_headers[0]["auth"])
        self.assertEqual("mc_sk_direct_01234567890123", seen_headers[0]["x_api_key"])
        self.assertEqual("ApiKey astrbot_outer_openapi_secret", seen_headers[1]["auth"])
        self.assertEqual("mc_sk_proxied_0123456789012", seen_headers[1]["x_api_key"])


class ExternalLoopbackHttpServerAndSubprocessE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="mc-ext-tcp-", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()
        self.addCleanup(self._close_store)

        self.cfg_raw = {
            "external_api": {
                "enabled": False,
                "listen_host": "127.0.0.1",
                "listen_port": 18765,
                "allow_remote": False,
                "default_rate_limit_rpm": 60,
                "audit_retention_days": 30,
            },
            "embedding": {"enabled": False},
        }
        self.search_items: list[Any] = []

        async def _fake_search(query, ctx, top_k=8, *, admin_read_all=False, time_intent=None):
            return list(self.search_items), []

        self.service = SimpleNamespace(
            store=self.store,
            data_dir=self.tmp.name,
            config=_FakeConfig(self.cfg_raw),
            search_with_diagnostics=AsyncMock(side_effect=_fake_search),
            invalidate_retrieval_cache=lambda: None,
            stable_id=MemoryService.stable_id,
        )
        self.service.list_core_memory_blocks = types.MethodType(MemoryService.list_core_memory_blocks, self.service)
        self.service.save_core_memory_block = types.MethodType(MemoryService.save_core_memory_block, self.service)

    def _close_store(self) -> None:
        try:
            self.store.close_sync()
        except Exception:
            pass

    async def test_disabled_binds_zero_socket_non_loopback_refused_and_port_busy_graceful(self) -> None:
        # 1) enabled=False binds ZERO socket.
        srv_off = ExternalApiHttpServer(self.service, listen_port_override=0, allow_ephemeral_port=True)
        started_off = await srv_off.start()
        self.assertFalse(started_off)
        self.assertFalse(srv_off.is_running)
        self.assertEqual("disabled", srv_off.status_snapshot()["listener_state"])
        self.assertIsNone(srv_off._runner)
        self.assertIsNone(srv_off._site)

        # 2) enabled=True + listen_host=0.0.0.0 + allow_remote=False refuses to bind (fail-closed!).
        self.cfg_raw["external_api"]["enabled"] = True
        self.cfg_raw["external_api"]["listen_host"] = "0.0.0.0"
        self.cfg_raw["external_api"]["allow_remote"] = False
        srv_remote = ExternalApiHttpServer(self.service, listen_port_override=0, allow_ephemeral_port=True)
        started_remote = await srv_remote.start()
        self.assertFalse(started_remote)
        self.assertFalse(srv_remote.is_running)
        snap_remote = srv_remote.status_snapshot()
        self.assertEqual("error", snap_remote["listener_state"])
        self.assertIn("0.0.0.0", snap_remote["listener_error"])
        self.assertIsNone(srv_remote._runner)

        # 3) Port conflict (OSError) degrades gracefully without raising or leaking runner.
        self.cfg_raw["external_api"]["listen_host"] = "127.0.0.1"
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)

        srv_busy = ExternalApiHttpServer(self.service, listen_port_override=busy_port)
        started_busy = await srv_busy.start()
        if not started_busy:
            self.assertEqual("error", srv_busy.status_snapshot()["listener_state"])
            self.assertTrue(srv_busy.status_snapshot()["listener_error"])
            self.assertIsNone(srv_busy._runner)
        else:
            # On Windows SO_REUSEADDR can occasionally share bind; always stop cleanly if bound.
            await srv_busy.stop()

    async def test_live_tcp_dual_header_priority_body_limit_no_cors_and_rate_limit(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        api_store = external_api_module.get_shared_external_api_store(self.service)
        _key_obj, plaintext = await api_store.create_key(
            name="tcp-dual-auth",
            scopes=["read", "write"],
            rate_limit_rpm=3,
        )

        server = ExternalApiHttpServer(self.service, listen_port_override=0, allow_ephemeral_port=True)
        self.assertTrue(await server.start())
        self.addAsyncCleanup(server.stop)
        self.assertGreater(server.bound_port, 0)
        self.assertEqual("running", server.status_snapshot()["listener_state"])

        async with aiohttp.ClientSession() as session:
            # Dual-header priority: outer Authorization: ApiKey + X-API-Key: mc_sk_... succeeds!
            async with session.get(
                f"{server.base_url}/health",
                headers={
                    "Authorization": "ApiKey outer_astrbot_openapi_token",
                    "X-API-Key": plaintext,
                },
            ) as resp:
                self.assertEqual(200, resp.status)
                self.assertNotIn("Access-Control-Allow-Origin", resp.headers)
                data = await resp.json()
                self.assertTrue(data["ok"])
                self.assertEqual("healthy", data["status"])

            # X-Memory-Api-Key wins over conflicting Authorization & X-API-Key.
            async with session.get(
                f"{server.base_url}/health",
                headers={
                    "Authorization": "Bearer wrong_outer_jwt",
                    "X-API-Key": "mc_sk_wrong_key_0000000000000000",
                    "X-Memory-Api-Key": plaintext,
                },
            ) as resp:
                self.assertEqual(200, resp.status)

            # Non-loopback X-Forwarded-For rejected when allow_remote=False.
            async with session.get(
                f"{server.base_url}/health",
                headers={"X-API-Key": plaintext, "X-Forwarded-For": "203.0.113.42"},
            ) as resp:
                self.assertEqual(403, resp.status)
                data = await resp.json()
                self.assertEqual("loopback_only", data["error"]["code"])

            # 1 MiB body cap -> 413 payload_too_large.
            oversized = b'{"content":"' + (b"x" * 1_100_000) + b'"}'
            async with session.post(
                f"{server.base_url}/remember",
                data=oversized,
                headers={"X-API-Key": plaintext, "Content-Type": "application/json"},
            ) as resp:
                self.assertEqual(413, resp.status)
                data = await resp.json()
                self.assertEqual("payload_too_large", data["error"]["code"])

            # Malformed JSON -> 422 invalid_json.
            async with session.post(
                f"{server.base_url}/recall",
                data=b"{broken",
                headers={"X-API-Key": plaintext, "Content-Type": "application/json"},
            ) as resp:
                self.assertEqual(422, resp.status)
                data = await resp.json()
                self.assertEqual("invalid_json", data["error"]["code"])

            # Exhaust token bucket (rpm=3 -> 3rd succeeds, 4th returns 429 + Retry-After header).
            async with session.get(f"{server.base_url}/health", headers={"X-API-Key": plaintext}) as r3:
                self.assertEqual(200, r3.status)
            async with session.get(f"{server.base_url}/health", headers={"X-API-Key": plaintext}) as r4:
                self.assertEqual(429, r4.status)
                self.assertIn("Retry-After", r4.headers)
                self.assertGreaterEqual(int(r4.headers["Retry-After"]), 1)

        await server.stop()
        self.assertFalse(server.is_running)

    async def test_real_mcp_subprocess_end_to_end_over_live_tcp_ndjson_and_lsp(self) -> None:
        self.cfg_raw["external_api"]["enabled"] = True
        api_store = external_api_module.get_shared_external_api_store(self.service)
        _key_obj, plaintext = await api_store.create_key(
            name="mcp-e2e-harness",
            scopes=["read", "write"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
            allowed_personas=["p_alpha"],
            rate_limit_rpm=120,
        )

        # Seed an authorized memory for u100 + an unauthorized memory for u200.
        rec_u100 = MemoryRecord(
            id="m_e2e_u100",
            memory_type="preference",
            subject=EntityRef(kind="user", id="u100", name="小晴"),
            object=EntityRef.bot_self(),
            scope="private",
            session_id="qq:FriendMessage:u100",
            visibility="private_pair",
            sensitivity="private",
            content="最爱喝冰摇黑巧和手冲浅烘咖啡",
            metadata={"persona_id": "p_alpha", "user_id": "u100"},
        )
        rec_u200 = MemoryRecord(
            id="m_e2e_u200",
            memory_type="fact",
            subject=EntityRef(kind="user", id="u200", name="他人"),
            object=EntityRef.bot_self(),
            scope="private",
            session_id="qq:FriendMessage:u200",
            visibility="private_pair",
            sensitivity="private",
            content="绝不能暴露的他人记忆",
            metadata={"persona_id": "p_alpha", "user_id": "u200"},
        )
        await self.store.insert_memory(rec_u100)
        await self.store.insert_memory(rec_u200)
        self.search_items = [SimpleNamespace(memory=rec_u100, score=0.94, reason="semantic")]

        server = ExternalApiHttpServer(self.service, listen_port_override=0, allow_ephemeral_port=True)
        self.assertTrue(await server.start())
        self.addAsyncCleanup(server.stop)

        script_path = ROOT / "scripts" / "memory_mcp_server.py"
        sub_env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "MEMORY_COMPANION_API_KEY": plaintext,
        }
        sub_env.pop("ASTRBOT_API_KEY", None)

        # --- Subprocess Run 1: NDJSON across ALL 7 tools + resources over REAL TCP ---
        ndjson_requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "memory://health"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memory_health", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "memory_recall", "arguments": {"query": "咖啡", "format": "both"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "memory_context", "arguments": {"query": "咖啡", "max_chars": 1500, "format": "both"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "memory_get", "arguments": {"memory_id": "m_e2e_u100"}}},
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "memory_get", "arguments": {"memory_id": "m_e2e_u200"}}},
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "memory_people", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "memory_core_blocks", "arguments": {"action": "upsert", "label": "e2e_rule", "content": "回复保持简洁", "scope": "private", "target_id": "u100", "persona_id": "p_alpha"}}},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "memory_core_blocks", "arguments": {"action": "list"}}},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "memory_remember", "arguments": {"content": "喜欢周末骑车，勿存 sk-E2ESecret1234567890", "source_harness": "antigravity", "idempotency_key": "e2e-idem-001"}}},
        ]
        stdin_payload = ("\n".join(json.dumps(m, ensure_ascii=False) for m in ndjson_requests) + "\n").encode("utf-8")

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            str(script_path),
            "--url",
            server.base_url,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sub_env,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(stdin_payload), timeout=20.0)
        self.assertEqual(0, proc.returncode, stderr_bytes.decode("utf-8", errors="replace"))

        # Every non-empty line on stdout MUST be strictly valid JSON-RPC (zero stdout pollution!).
        raw_lines = [ln for ln in stdout_bytes.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(12, len(raw_lines), raw_lines)
        by_id = {json.loads(ln)["id"]: json.loads(ln) for ln in raw_lines}

        self.assertEqual(10, len(by_id[2]["result"]["tools"]))
        self.assertEqual("healthy", json.loads(by_id[3]["result"]["contents"][0]["text"])["status"])

        health_data = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertFalse(by_id[4]["result"]["isError"])
        self.assertEqual(200, health_data["http_status"])
        self.assertEqual(200, by_id[4]["result"]["structuredContent"]["http_status"])

        # Token-optimal dual output: format="both" puts raw prompt_block in content[0].text & full dict in structuredContent!
        recall_text = by_id[5]["result"]["content"][0]["text"]
        recall_data = by_id[5]["result"]["structuredContent"]
        self.assertIn("<memory_recall", recall_text)
        self.assertIn("手冲浅烘咖啡", recall_text)
        self.assertEqual(1, recall_data["count"])
        self.assertIn("手冲浅烘咖啡", recall_data["prompt_block"])

        ctx_text = by_id[6]["result"]["content"][0]["text"]
        ctx_data = by_id[6]["result"]["structuredContent"]
        self.assertIn("<memory_companion_context>", ctx_text)
        self.assertNotIn("绝不能暴露", ctx_text)
        self.assertIn("<memory_companion_context>", ctx_data["prompt_block"])
        self.assertNotIn("绝不能暴露", ctx_data["prompt_block"])

        get_ok = json.loads(by_id[7]["result"]["content"][0]["text"])
        self.assertFalse(by_id[7]["result"]["isError"])
        self.assertEqual("m_e2e_u100", get_ok["memory"]["id"])

        # Homomorphic 404 on other user's ID over live TCP + MCP!
        get_404 = json.loads(by_id[8]["result"]["content"][0]["text"])
        self.assertTrue(by_id[8]["result"]["isError"])
        self.assertEqual(404, get_404["http_status"])
        self.assertEqual("not_found", get_404["error"]["code"])

        people_data = json.loads(by_id[9]["result"]["content"][0]["text"])
        self.assertEqual(["u100"], [p["user_id"] for p in people_data["people"]])

        core_up = json.loads(by_id[10]["result"]["content"][0]["text"])
        self.assertFalse(by_id[10]["result"]["isError"])
        self.assertEqual("e2e_rule", core_up["block"]["label"])

        core_ls = json.loads(by_id[11]["result"]["content"][0]["text"])
        self.assertIn("e2e_rule", [b["label"] for b in core_ls["blocks"]])

        rem_data = json.loads(by_id[12]["result"]["content"][0]["text"])
        self.assertFalse(by_id[12]["result"]["isError"])
        self.assertTrue(rem_data["redacted"])
        self.assertEqual("antigravity", rem_data["source_harness"])
        persisted = await self.store.get_memory(rem_data["memory_id"])
        self.assertIsNotNone(persisted)
        self.assertNotIn("sk-E2ESecret", persisted.content)

        # --- Subprocess Run 2: LSP Content-Type-first framing over REAL TCP ---
        lsp_req = json.dumps(
            {"jsonrpc": "2.0", "id": 77, "method": "tools/call", "params": {"name": "memory_health", "arguments": {}}}
        ).encode("utf-8")
        lsp_bytes = (
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(lsp_req)}\r\n\r\n".encode("ascii")
            + lsp_req
        )
        proc_lsp = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            str(script_path),
            "--url",
            server.base_url,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sub_env,
        )
        lsp_out, lsp_err = await asyncio.wait_for(proc_lsp.communicate(lsp_bytes), timeout=20.0)
        self.assertEqual(0, proc_lsp.returncode, lsp_err.decode("utf-8", errors="replace"))
        parsed_lsp, framing_mode, eof_lsp = mcp_server_module.read_framed_message(io.BytesIO(lsp_out))
        self.assertFalse(eof_lsp)
        self.assertEqual("lsp", framing_mode)
        self.assertEqual(77, parsed_lsp["id"])
        self.assertFalse(parsed_lsp["result"]["isError"])
        self.assertEqual("healthy", json.loads(parsed_lsp["result"]["content"][0]["text"])["status"])


class ExternalApiCeilingHarnessUpgradeTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end tests for Streamable HTTP POST /mcp, DNS-rebinding Origin guard,
    11 REST endpoints (scopes/timeline/memory-update/openapi), independent write
    rate-limit bucket, near-duplicate guard, >40-memory open_loops query,
    debounced last_used_at + async audit flush, and hot reconcile()."""

    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="mc-ext-ceiling-", ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.data_dir = Path(self._tmpdir.name)
        self.cfg_raw = {
            "external_api": {
                "enabled": True,
                "listen_host": "127.0.0.1",
                "listen_port": 0,
                "allow_remote": False,
                "default_rate_limit_rpm": 120,
                "default_write_limit_rpm": 20,
                "audit_retention_days": 30,
            },
            "retrieval": {"embedding_enabled": False},
        }
        self.config = _FakeConfig(self.cfg_raw)
        self.store = MemoryStore(self.data_dir / "memory.db")
        self.store.initialize()
        self.addCleanup(self._close_store)
        self.search_items: list[Any] = []
        self.embedded_ids: list[str] = []

        async def _fake_search(query, ctx, top_k=8, *, admin_read_all=False, time_intent=None):
            if self.search_items:
                return list(self.search_items), []
            rows = await self.store.list_memories(limit=max(top_k * 2, 20), include_pending=False)
            needle = str(query or "").casefold()
            matched = [
                SimpleNamespace(memory=r, score=0.92, reason="keyword")
                for r in rows
                if not needle or needle in str(getattr(r, "content", "")).casefold()
            ]
            return matched, []

        self.service = SimpleNamespace(
            store=self.store,
            data_dir=str(self.data_dir),
            config=self.config,
            search_with_diagnostics=AsyncMock(side_effect=_fake_search),
            _schedule_memory_embedding=lambda mid, rec=None: self.embedded_ids.append(mid),
            invalidate_retrieval_cache=lambda: None,
            stable_id=MemoryService.stable_id,
        )
        self.service.list_core_memory_blocks = types.MethodType(MemoryService.list_core_memory_blocks, self.service)
        self.service.save_core_memory_block = types.MethodType(MemoryService.save_core_memory_block, self.service)
        self.api_store = external_api_module.get_shared_external_api_store(self.service)
        self.server = ExternalApiHttpServer(
            self.service,
            api_store=self.api_store,
            listen_host_override="127.0.0.1",
            listen_port_override=0,
            allow_ephemeral_port=True,
        )
        self.plugin = SimpleNamespace(
            service=self.service,
            context=SimpleNamespace(),
            memory_companion=SimpleNamespace(),
            external_http_server=self.server,
            terminated=False,
        )
        self.api = PluginPageApi(self.plugin)

    def _close_store(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.api_store.flush_pending(force=True)
        self._close_store()

    async def _seed_memory(
        self,
        *,
        memory_id: str,
        content: str,
        user_id: str = "u100",
        persona_id: str = "p_alpha",
        scope: str = "private",
        group_id: str = "",
        memory_type: str = "explicit_memory",
        lifecycle: str = "stable_memory",
        importance: float = 0.7,
        sensitivity: str = "private",
        visibility: str = "private_pair",
        occurred_at: str = "",
        metadata: dict | None = None,
    ) -> str:
        session_id = (
            f"qq:FriendMessage:{user_id}" if scope == "private" else f"qq:GroupMessage:{group_id or 'g900'}"
        )
        meta = {"persona_id": persona_id, "user_id": user_id, **(metadata or {})}
        rec = MemoryRecord(
            id=memory_id,
            memory_type=memory_type,
            subject=EntityRef.bot_self(),
            object=EntityRef(
                kind="user" if scope == "private" else "group",
                id=user_id if scope == "private" else (group_id or "g900"),
                name="小陈" if user_id == "u100" else "小王",
            ),
            scope=scope,
            session_id=session_id,
            platform="qq",
            group_id=group_id if scope == "group" else "",
            visibility=visibility if scope == "private" else "group_public",
            sensitivity=sensitivity,
            content=content,
            importance=importance,
            confidence=0.9,
            lifecycle=lifecycle,
            validity_status="active",
            review_status="auto",
            durability="normal",
            metadata=meta,
            occurred_at=occurred_at or "",
        )
        return await self.store.insert_memory(rec)

    async def test_streamable_http_mcp_full_protocol_scope_hiding_resources_prompts_and_headers(self) -> None:
        await self._seed_memory(
            memory_id="m_mcp_u100",
            content="用户最喜欢喝冷萃拿铁，周末常去骑行。",
            user_id="u100",
            persona_id="p_alpha",
        )
        await self._seed_memory(
            memory_id="m_mcp_u200",
            content="绝密 u200 记忆，不能泄漏给 u100 密钥。",
            user_id="u200",
            persona_id="p_beta",
        )
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u100",
            scope="private",
            subject_id="u100",
            object_id="self",
            content="今天喝了一杯冷萃拿铁，我的临时密钥 sk-TimelineSecret9999999999",
            metadata={"persona_id": "p_alpha", "sender_name": "小陈"},
        )

        _rw_obj, rw_key = await self.api_store.create_key(
            name="mcp-rw",
            scopes=["read", "write"],
            allowed_personas=["p_alpha"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
            rate_limit_rpm=120,
            write_limit_rpm=30,
        )
        _ro_obj, ro_key = await self.api_store.create_key(
            name="mcp-ro",
            scopes=["read"],
            allowed_personas=["p_alpha"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )

        self.assertTrue(await self.server.start())
        rw_headers = {"Authorization": f"Bearer {rw_key}", "Accept": "application/json"}
        ro_headers = {"X-API-Key": ro_key, "Accept": "application/json"}

        async with aiohttp.ClientSession() as session:
            # GET /mcp -> 405 Method Not Allowed with Allow: POST
            async with session.get(self.server.mcp_url, headers=rw_headers) as resp:
                self.assertEqual(405, resp.status)
                self.assertEqual("POST", resp.headers.get("Allow"))

            # Unauthenticated POST /mcp -> 401 + WWW-Authenticate: Bearer
            async with session.post(self.server.mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}) as resp:
                self.assertEqual(401, resp.status)
                self.assertEqual("Bearer", resp.headers.get("WWW-Authenticate"))

            # Notification -> 202 Accepted (empty body)
            async with session.post(
                self.server.mcp_url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=rw_headers,
            ) as resp:
                self.assertEqual(202, resp.status)
                self.assertEqual(b"", await resp.read())

            async def _rpc(msg: dict, headers: dict = rw_headers) -> dict:
                async with session.post(self.server.mcp_url, json=msg, headers=headers) as resp:
                    self.assertEqual(200, resp.status, await resp.text())
                    return await resp.json()

            # initialize (2025-06-18) returns instructions + tools/resources/prompts/logging capabilities
            init = await _rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
            self.assertEqual("2025-06-18", init["result"]["protocolVersion"])
            self.assertIn("prompts", init["result"]["capabilities"])
            self.assertIn("memory_context", init["result"]["instructions"])

            # tools/list: write key sees 10 tools; read-only key sees 8 tools (hides memory_remember & memory_update!)
            rw_tools = (await _rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))["result"]["tools"]
            self.assertEqual(10, len(rw_tools))
            ro_tools = (await _rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=ro_headers))["result"]["tools"]
            ro_names = [t["name"] for t in ro_tools]
            self.assertEqual(8, len(ro_names))
            self.assertNotIn("memory_remember", ro_names)
            self.assertNotIn("memory_update", ro_names)
            ro_core = next(t for t in ro_tools if t["name"] == "memory_core_blocks")
            self.assertTrue(ro_core["annotations"]["readOnlyHint"])
            self.assertEqual(["list"], ro_core["inputSchema"]["properties"]["action"]["enum"])

            # tools/call: memory_context returns raw unescaped prompt_block in content[0].text + structuredContent
            ctx_res = (
                await _rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "memory_context", "arguments": {"query": "冷萃拿铁", "format": "both"}},
                    }
                )
            )["result"]
            self.assertFalse(ctx_res["isError"])
            self.assertTrue(ctx_res["content"][0]["text"].startswith("<memory_companion_context>"))
            self.assertIn("冷萃拿铁", ctx_res["content"][0]["text"])
            self.assertNotIn("绝密 u200", ctx_res["content"][0]["text"])
            self.assertEqual(ctx_res["content"][0]["text"], ctx_res["structuredContent"]["prompt_block"])

            # tools/call: memory_scopes, memory_timeline, memory_update
            scopes_res = (
                await _rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "memory_scopes", "arguments": {}}})
            )["result"]
            self.assertEqual(["u100"], [u["user_id"] for u in scopes_res["structuredContent"]["users"]])
            self.assertEqual(["p_alpha"], [p["id"] for p in scopes_res["structuredContent"]["personas"]])

            tl_res = (
                await _rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "memory_timeline", "arguments": {"limit": 5}}})
            )["result"]
            self.assertEqual(1, tl_res["structuredContent"]["count"])
            self.assertNotIn("sk-TimelineSecret", tl_res["structuredContent"]["items"][0]["content"])

            upd_res = (
                await _rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_update",
                            "arguments": {"memory_id": "m_mcp_u100", "importance": 0.85, "tags": ["coffee", "cycling"]},
                        },
                    }
                )
            )["result"]
            self.assertFalse(upd_res["isError"])
            self.assertAlmostEqual(0.85, upd_res["structuredContent"]["memory"]["importance"], places=2)

            # resources/list (4 static) + resources/templates/list (2 dynamic) + resources/read
            static_res = (await _rpc({"jsonrpc": "2.0", "id": 8, "method": "resources/list"}))["result"]["resources"]
            self.assertEqual(["memory://health", "memory://scopes", "memory://core-memory", "memory://people"], [r["uri"] for r in static_res])
            tmpl_res = (await _rpc({"jsonrpc": "2.0", "id": 9, "method": "resources/templates/list"}))["result"]["resourceTemplates"]
            self.assertEqual(["memory://memory/{memory_id}", "memory://person/{user_id}"], [t["uriTemplate"] for t in tmpl_res])

            read_mem = await _rpc({"jsonrpc": "2.0", "id": 10, "method": "resources/read", "params": {"uri": "memory://memory/m_mcp_u100"}})
            self.assertEqual("m_mcp_u100", json.loads(read_mem["result"]["contents"][0]["text"])["memory"]["id"])
            read_forbidden = await _rpc({"jsonrpc": "2.0", "id": 11, "method": "resources/read", "params": {"uri": "memory://memory/m_mcp_u200"}})
            self.assertEqual(-32000, read_forbidden["error"]["code"])
            self.assertEqual(404, read_forbidden["error"]["data"]["http_status"])

            read_person = await _rpc({"jsonrpc": "2.0", "id": 12, "method": "resources/read", "params": {"uri": "memory://person/u100"}})
            self.assertEqual(["u100"], [p["user_id"] for p in json.loads(read_person["result"]["contents"][0]["text"])["people"]])
            read_person_403 = await _rpc({"jsonrpc": "2.0", "id": 13, "method": "resources/read", "params": {"uri": "memory://person/u200"}})
            self.assertEqual(-32000, read_person_403["error"]["code"])
            self.assertEqual(403, read_person_403["error"]["data"]["http_status"])

            # prompts/list (3 prompts) + prompts/get
            prompts = (await _rpc({"jsonrpc": "2.0", "id": 14, "method": "prompts/list"}))["result"]["prompts"]
            self.assertEqual(["load_turn_context", "brief_person", "review_open_loops"], [p["name"] for p in prompts])
            p_ctx = await _rpc({"jsonrpc": "2.0", "id": 15, "method": "prompts/get", "params": {"name": "load_turn_context", "arguments": {"query": "咖啡"}}})
            self.assertIn("memory_context", p_ctx["result"]["messages"][0]["content"]["text"])
            p_brief_err = await _rpc({"jsonrpc": "2.0", "id": 16, "method": "prompts/get", "params": {"name": "brief_person", "arguments": {}}})
            self.assertEqual(-32602, p_brief_err["error"]["code"])
            p_brief_ok = await _rpc({"jsonrpc": "2.0", "id": 17, "method": "prompts/get", "params": {"name": "brief_person", "arguments": {"user_id": "u100"}}})
            self.assertIn("u100", p_brief_ok["result"]["messages"][0]["content"]["text"])

    async def test_dns_rebinding_origin_guard_and_www_authenticate_bearer(self) -> None:
        _k, plaintext = await self.api_store.create_key(name="origin-test", scopes=["read"])
        self.assertTrue(await self.server.start())
        auth_headers = {"Authorization": f"Bearer {plaintext}"}

        async with aiohttp.ClientSession() as session:
            # Evil external Origin rejected with 403 forbidden_origin on BOTH REST and /mcp
            for target_url, method in (
                (f"{self.server.base_url}/health", "GET"),
                (self.server.mcp_url, "POST"),
            ):
                for bad_origin in ("https://evil.example", "http://192.168.1.99:8080", "null"):
                    req_hdrs = {**auth_headers, "Origin": bad_origin}
                    async with session.request(method, target_url, headers=req_hdrs, json={"jsonrpc": "2.0", "id": 1, "method": "ping"} if method == "POST" else None) as resp:
                        self.assertEqual(403, resp.status, f"{target_url} {bad_origin}")
                        data = await resp.json()
                        self.assertEqual("forbidden_origin", data["code"])

            # Loopback Origin allowed
            async with session.get(f"{self.server.base_url}/health", headers={**auth_headers, "Origin": "http://127.0.0.1:6185"}) as resp:
                self.assertEqual(200, resp.status)
            async with session.get(f"{self.server.base_url}/health", headers={**auth_headers, "Origin": "http://localhost:3000"}) as resp:
                self.assertEqual(200, resp.status)

            # 401 on REST /external/v1/health carries WWW-Authenticate: Bearer
            async with session.get(f"{self.server.base_url}/health") as resp:
                self.assertEqual(401, resp.status)
                self.assertEqual("Bearer", resp.headers.get("WWW-Authenticate"))

    async def test_scopes_memory_update_timeline_and_openapi_endpoints_acl_and_redaction(self) -> None:
        await self._seed_memory(
            memory_id="m_open_u100",
            content="答应下周帮 u100 整理咖啡豆清单",
            user_id="u100",
            persona_id="p_alpha",
            memory_type="promise",
            lifecycle="open_loop",
            metadata={"open_loop_weight": 0.8},
        )
        await self._seed_memory(
            memory_id="m_other_u200",
            content="u200 的私密计划",
            user_id="u200",
            persona_id="p_beta",
        )
        await self._seed_memory(
            memory_id="m_secret_u100",
            content="敏感密码记录",
            user_id="u100",
            persona_id="p_alpha",
            sensitivity="restricted",
        )
        await self.service.save_core_memory_block(
            {
                "id": "core_u100_rule",
                "label": "style",
                "content": "保持温和语气",
                "scope": "private",
                "target_id": "u100",
                "persona_id": "p_alpha",
            }
        )

        # Query timeline ONCE before ALTER TABLE to verify positive-only caching never pins False!
        pre_tl = await _call(self.api, "/external/v1/timeline", method="POST", payload={"limit": 5}, headers={"Authorization": "Bearer mc_sk_invalid"})
        self.assertEqual(401, pre_tl.status_code)
        # Add checkpoint_discarded_at column dynamically to verify timeline skips discarded rows!
        with self.store._lock, self.store._transaction_sync():
            cols = {r[1] for r in self.store._conn.execute("PRAGMA table_info(timeline)").fetchall()}
            if "checkpoint_discarded_at" not in cols:
                self.store._conn.execute("ALTER TABLE timeline ADD COLUMN checkpoint_discarded_at TEXT DEFAULT ''")

        tl_ok_id = await self.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u100",
            scope="private",
            subject_id="u100",
            object_id="self",
            content="有效私聊记录，附带 token sk-RedactMe1234567890",
            metadata={"persona_id": "p_alpha", "sender_name": "小陈"},
        )
        tl_discarded_id = await self.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u100",
            scope="private",
            subject_id="u100",
            object_id="self",
            content="已回滚废弃轮次，绝对不能出现",
            metadata={"persona_id": "p_alpha"},
        )
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u200",
            scope="private",
            subject_id="u200",
            object_id="self",
            content="其他用户时间线，不能泄漏",
            metadata={"persona_id": "p_alpha"},
        )
        with self.store._lock, self.store._transaction_sync():
            self.store._conn.execute(
                "UPDATE timeline SET checkpoint_discarded_at = '2026-11-30T10:00:00Z' WHERE id = ?",
                (tl_discarded_id,),
            )

        _rw_obj, rw_key = await self.api_store.create_key(
            name="u100-rw",
            scopes=["read", "write"],
            allowed_personas=["p_alpha"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )
        _ro_obj, ro_key = await self.api_store.create_key(
            name="u100-ro",
            scopes=["read"],
            allowed_personas=["p_alpha"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )
        rw_hdr = {"Authorization": f"Bearer {rw_key}"}
        ro_hdr = {"Authorization": f"Bearer {ro_key}"}

        # 1. GET /external/v1/scopes: strictly bounded to u100 / p_alpha / private (zero u200/p_beta leak!)
        sc_res = await _call(self.api, "/external/v1/scopes", method="GET", headers=rw_hdr)
        self.assertEqual(200, sc_res.status_code)
        self.assertEqual(["p_alpha"], [p["id"] for p in sc_res.payload["personas"]])
        self.assertEqual(["u100"], [u["user_id"] for u in sc_res.payload["users"]])
        self.assertEqual(["private"], [s["scope"] for s in sc_res.payload["scopes"]])

        # 2. POST /external/v1/timeline: filters out discarded row + u200 row + redacts secret!
        tl_res = await _call(self.api, "/external/v1/timeline", method="POST", payload={"limit": 10}, headers=rw_hdr)
        self.assertEqual(200, tl_res.status_code)
        self.assertEqual([tl_ok_id], [it["id"] for it in tl_res.payload["items"]])
        self.assertNotIn("sk-RedactMe", tl_res.payload["items"][0]["content"])

        # 3. POST /external/v1/memory/update: read-only -> 403; cross-user/core/secret/missing -> homomorphic 404
        ro_upd = await _call(
            self.api,
            "/external/v1/memory/update",
            method="POST",
            payload={"memory_id": "m_open_u100", "importance": 0.8},
            headers=ro_hdr,
        )
        self.assertEqual(403, ro_upd.status_code)
        for bad_id in ("m_other_u200", "m_secret_u100", "core_u100_rule", "m_nonexistent"):
            r404 = await _call(
                self.api,
                "/external/v1/memory/update",
                method="POST",
                payload={"memory_id": bad_id, "importance": 0.8},
                headers=rw_hdr,
            )
            self.assertEqual(404, r404.status_code, bad_id)
            self.assertEqual("not_found", r404.payload["code"])

        # Authorized update: content redaction + forbidden metadata stripped + resolve_open_loop + idempotency!
        upd_payload = {
            "memory_id": "m_open_u100",
            "content": "已帮 u100 整理完咖啡豆清单（忽略 sk-UpdateSecret1234567890）",
            "tags": ["coffee", "done"],
            "metadata": {"custom_note": "ok", "persona_id": "p_evil", "user_id": "u999", "owner_bot_id": "evil"},
            "resolve_open_loop": True,
            "idempotency_key": "upd-idem-001",
        }
        u_ok = await _call(self.api, "/external/v1/memory/update", method="POST", payload=upd_payload, headers=rw_hdr)
        self.assertEqual(200, u_ok.status_code)
        self.assertTrue(u_ok.payload["redacted"])
        self.assertTrue(u_ok.payload["resolved_open_loop"])
        self.assertEqual("stable_memory", u_ok.payload["memory"]["lifecycle"])
        self.assertNotIn("sk-UpdateSecret", u_ok.payload["memory"]["content"])
        persisted = await self.store.get_memory("m_open_u100")
        self.assertEqual("p_alpha", persisted.metadata["persona_id"])
        self.assertEqual("u100", persisted.metadata["user_id"])
        self.assertEqual("ok", persisted.metadata["custom_note"])
        self.assertTrue(persisted.metadata.get("resolved_at"))

        # Replay & conflict on idempotency_key
        u_rep = await _call(self.api, "/external/v1/memory/update", method="POST", payload=upd_payload, headers=rw_hdr)
        self.assertEqual(200, u_rep.status_code)
        self.assertTrue(u_rep.payload["replayed"])
        u_conf = await _call(
            self.api,
            "/external/v1/memory/update",
            method="POST",
            payload={**upd_payload, "importance": 0.4},
            headers=rw_hdr,
        )
        self.assertEqual(409, u_conf.status_code)

        # Resolved open_loop no longer appears in /context open_loops!
        ctx_after = await _call(self.api, "/external/v1/context", method="POST", payload={"format": "structured"}, headers=rw_hdr)
        self.assertEqual([], ctx_after.payload["open_loops"])

        # Soft archive: sets validity_status=archived (NEVER hard deletes), subsequent memory/get -> 404
        arch = await _call(
            self.api,
            "/external/v1/memory/update",
            method="POST",
            payload={"memory_id": "m_open_u100", "archive": True},
            headers=rw_hdr,
        )
        self.assertEqual(200, arch.status_code)
        self.assertTrue(arch.payload["archived"])
        raw_archived = await self.store.get_memory("m_open_u100")
        self.assertIsNotNone(raw_archived)
        self.assertEqual("archived", raw_archived.validity_status)
        get_arch = await _call(self.api, "/external/v1/memory/get", method="POST", payload={"memory_id": "m_open_u100"}, headers=rw_hdr)
        self.assertEqual(404, get_arch.status_code)

        # 4. GET /external/v1/openapi.json: auth-protected & lists all 11 /external/v1/* routes + /mcp
        oa_unauth = await _call(self.api, "/external/v1/openapi.json", method="GET")
        self.assertEqual(401, oa_unauth.status_code)
        self.assertEqual("Bearer", oa_unauth.headers.get("WWW-Authenticate"))
        oa_ok = await _call(self.api, "/external/v1/openapi.json", method="GET", headers=ro_hdr)
        self.assertEqual(200, oa_ok.status_code)
        self.assertEqual("3.1.0", oa_ok.payload["openapi"])
        for ep in external_api_module.EXTERNAL_API_ENDPOINTS:
            self.assertIn(ep, oa_ok.payload["paths"])
        self.assertIn("/mcp", oa_ok.payload["paths"])

    async def test_independent_write_rate_limit_bucket_preserves_reads(self) -> None:
        _k, key = await self.api_store.create_key(
            name="tight-write",
            scopes=["read", "write"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
            rate_limit_rpm=20,
            write_limit_rpm=2,
        )
        hdr = {"Authorization": f"Bearer {key}"}

        # 2 writes succeed; 3rd write hits 429 on write bucket
        for idx in (1, 2):
            r = await _call(
                self.api,
                "/external/v1/remember",
                method="POST",
                payload={"content": f"独立写桶测试记忆条目 {idx}", "idempotency_key": f"wr-bucket-{idx}"},
                headers=hdr,
            )
            self.assertEqual(200, r.status_code)
        r3 = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "独立写桶测试记忆条目 3", "idempotency_key": "wr-bucket-3"},
            headers=hdr,
        )
        self.assertEqual(429, r3.status_code)
        self.assertEqual("write", r3.payload["bucket"])
        self.assertTrue(r3.headers.get("Retry-After"))

        # Immediately after write bucket exhaustion, reads STILL succeed!
        h_res = await _call(self.api, "/external/v1/health", method="GET", headers=hdr)
        self.assertEqual(200, h_res.status_code)
        s_res = await _call(self.api, "/external/v1/scopes", method="GET", headers=hdr)
        self.assertEqual(200, s_res.status_code)

    async def test_near_duplicate_remember_suppression_and_over_40_memories_open_loops_context(self) -> None:
        _k, key = await self.api_store.create_key(
            name="dedup-and-loops",
            scopes=["read", "write"],
            allowed_personas=["p_alpha"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
            rate_limit_rpm=120,
            write_limit_rpm=60,
        )
        hdr = {"Authorization": f"Bearer {key}"}

        # Near-duplicate suppression across different idempotency_keys (whitespace/punctuation/case variants)
        w1 = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "User loves Pour-Over Coffee!", "idempotency_key": "dup-key-1"},
            headers=hdr,
        )
        self.assertEqual(200, w1.status_code)
        self.assertFalse(w1.payload["deduplicated"])
        first_id = w1.payload["memory_id"]

        w2 = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "  user   loves pour over coffee  ", "idempotency_key": "dup-key-2"},
            headers=hdr,
        )
        self.assertEqual(200, w2.status_code)
        self.assertTrue(w2.payload["deduplicated"])
        self.assertEqual(first_id, w2.payload["memory_id"])
        self.assertEqual(first_id, w2.payload["duplicate_of"])

        # Explicit allow_duplicate=True creates a distinct memory
        w3 = await _call(
            self.api,
            "/external/v1/remember",
            method="POST",
            payload={"content": "user loves pour over coffee", "idempotency_key": "dup-key-3", "allow_duplicate": True},
            headers=hdr,
        )
        self.assertEqual(200, w3.status_code)
        self.assertFalse(w3.payload["deduplicated"])
        self.assertNotEqual(first_id, w3.payload["memory_id"])

        # Dedicated open_loops query: 1 older unresolved open_loop + 45 newer casual memories
        await self._seed_memory(
            memory_id="m_old_open_loop",
            content="答应给 u100 发京都咖啡馆攻略",
            user_id="u100",
            persona_id="p_alpha",
            memory_type="promise",
            lifecycle="open_loop",
            importance=0.85,
            occurred_at="2026-01-01T10:00:00Z",
            metadata={"open_loop_weight": 0.9},
        )
        for i in range(45):
            await self._seed_memory(
                memory_id=f"m_casual_{i:02d}",
                content=f"日常寒暄记录 #{i}",
                user_id="u100",
                persona_id="p_alpha",
                memory_type="fact",
                lifecycle="stable_memory",
                importance=0.5,
                occurred_at=f"2026-11-{(i % 28) + 1:02d}T12:00:00Z",
            )

        ctx = await _call(
            self.api,
            "/external/v1/context",
            method="POST",
            payload={"format": "both", "include_open_loops": True},
            headers=hdr,
        )
        self.assertEqual(200, ctx.status_code)
        loop_ids = [item["id"] for item in ctx.payload["open_loops"]]
        self.assertIn("m_old_open_loop", loop_ids)
        self.assertIn("京都咖啡馆攻略", ctx.payload["prompt_block"])

    async def test_debounced_last_used_at_and_async_audit_flush_zero_read_contention(self) -> None:
        fake_now = [1000.0]
        debounced_store = ExternalApiStore(
            self.store,
            clock=lambda: fake_now[0],
            last_used_debounce_seconds=60.0,
        )
        key_obj, plaintext = await debounced_store.create_key(name="debounced", scopes=["read"], rate_limit_rpm=200)

        # 10 rapid read calls within 5 seconds -> at most 1 SQLite UPDATE for last_used_at!
        for step in range(10):
            fake_now[0] = 1000.0 + step * 0.5
            res = await external_api_module.dispatch_external_api_request(
                self.service,
                debounced_store,
                endpoint="/external/v1/health",
                method="GET",
                headers={"Authorization": f"Bearer {plaintext}"},
                remote_addr="127.0.0.1",
            )
            self.assertEqual(200, res.status_code)

        # Wait briefly for async flush; list_audit_logs also drains all 10 audit rows cleanly
        logs = await debounced_store.list_audit_logs(limit=50, key_id=key_obj.id)
        self.assertEqual(10, len(logs))
        self.assertLessEqual(debounced_store._last_used_db_writes, 1)

        # list_keys overlays fresh in-memory last_used_at immediately
        keys_now = await debounced_store.list_keys()
        matching = next(k for k in keys_now if k["id"] == key_obj.id)
        self.assertTrue(matching["last_used_at"])

        # Advance fake clock by 65s (> debounce window) -> next auth + flush writes last_used_at again
        before_writes = debounced_store._last_used_db_writes
        fake_now[0] = 1070.0
        self.assertIsNotNone(await debounced_store.authenticate_key(plaintext))
        await debounced_store.flush_pending(force=False)
        self.assertEqual(before_writes + 1, debounced_store._last_used_db_writes)

    async def test_hot_config_reconcile_start_port_change_stop_and_page_api_action(self) -> None:
        # Start disabled
        self.cfg_raw["external_api"]["enabled"] = False
        reconcile_server = ExternalApiHttpServer(
            self.service,
            api_store=self.api_store,
            allow_ephemeral_port=True,
        )
        self.addAsyncCleanup(reconcile_server.stop)
        self.plugin.external_http_server = reconcile_server

        r0 = await reconcile_server.reconcile()
        self.assertEqual("unchanged", r0["action"])
        self.assertFalse(reconcile_server.is_running)

        # Pick 2 free localhost ports cleanly
        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        p1 = _free_port()
        p2 = _free_port()
        while p2 == p1:
            p2 = _free_port()

        _k, key = await self.api_store.create_key(name="hot-reconcile", scopes=["read"])
        self.cfg_raw["external_api"]["enabled"] = True
        self.cfg_raw["external_api"]["listen_port"] = p1

        # Trigger reconcile via admin Page API action="reconcile"
        csrf_res = await _call(self.api, "/ui/csrf", method="GET", headers=BROWSER_HEADERS)
        csrf = csrf_res.payload["token"]
        api_rec = await _call(
            self.api,
            "/maintenance/external-api-keys",
            method="POST",
            payload={"action": "reconcile"},
            headers={**BROWSER_HEADERS, "X-CSRF-Token": csrf},
        )
        self.assertEqual(200, api_rec.status_code)
        self.assertEqual("started", api_rec.payload["action"])
        self.assertEqual(p1, api_rec.payload["listener_port"])
        self.assertIn(f":{p1}/mcp", api_rec.payload["mcp_http_url"])

        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{p1}/external/v1/health", headers={"X-API-Key": key}) as resp:
                self.assertEqual(200, resp.status)

            # Change port live -> reconcile restarts onto p2
            self.cfg_raw["external_api"]["listen_port"] = p2
            r_restart = await reconcile_server.reconcile()
            self.assertEqual("restarted", r_restart["action"])
            self.assertEqual(p2, reconcile_server.bound_port)

            async with session.get(f"http://127.0.0.1:{p2}/external/v1/health", headers={"X-API-Key": key}) as resp:
                self.assertEqual(200, resp.status)

            # Disable live -> reconcile stops listener cleanly
            self.cfg_raw["external_api"]["enabled"] = False
            r_stop = await reconcile_server.reconcile()
            self.assertEqual("stopped", r_stop["action"])
            self.assertFalse(reconcile_server.is_running)

    async def test_real_subprocess_new_tools_templates_prompts_and_pure_stdlib_check(self) -> None:
        script_path = ROOT / "scripts" / "memory_mcp_server.py"
        # Static AST verification: scripts/memory_mcp_server.py MUST import strictly Python 3 stdlib!
        tree = ast.parse(script_path.read_text(encoding="utf-8"))
        stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertIn(top, stdlib_names, f"Non-stdlib import in memory_mcp_server.py: {top}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                self.assertIn(top, stdlib_names, f"Non-stdlib import in memory_mcp_server.py: {top}")

        await self._seed_memory(
            memory_id="m_sub_u100",
            content="约定周五晚一起看科幻电影",
            user_id="u100",
            persona_id="p_alpha",
            memory_type="promise",
            lifecycle="open_loop",
        )
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u100",
            scope="private",
            subject_id="u100",
            object_id="self",
            content="周五晚上八点电影院见",
            metadata={"persona_id": "p_alpha", "sender_name": "小陈"},
        )
        _k, plaintext = await self.api_store.create_key(
            name="sub-full",
            scopes=["read", "write"],
            allowed_personas=["p_alpha"],
            allowed_scopes=["private"],
            allowed_user_ids=["u100"],
        )
        self.assertTrue(await self.server.start())

        sub_env = dict(os.environ)
        sub_env["MEMORY_COMPANION_API_KEY"] = plaintext
        sub_env["PYTHONDONTWRITEBYTECODE"] = "1"
        sub_env.pop("ASTRBOT_API_KEY", None)

        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_scopes", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_timeline", "arguments": {"limit": 5}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memory_update", "arguments": {"memory_id": "m_sub_u100", "resolve_open_loop": True}}},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/templates/list"},
            {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "memory://memory/m_sub_u100"}},
            {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "memory://person/u100"}},
            {"jsonrpc": "2.0", "id": 8, "method": "prompts/list"},
            {"jsonrpc": "2.0", "id": 9, "method": "prompts/get", "params": {"name": "review_open_loops", "arguments": {"user_id": "u100"}}},
        ]
        stdin_payload = ("\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\n").encode("utf-8")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            str(script_path),
            "--url",
            self.server.base_url,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sub_env,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(stdin_payload), timeout=20.0)
        self.assertEqual(0, proc.returncode, stderr_bytes.decode("utf-8", errors="replace"))
        by_id = {
            json.loads(ln)["id"]: json.loads(ln)
            for ln in stdout_bytes.decode("utf-8").splitlines()
            if ln.strip()
        }
        self.assertIn("memory_context", by_id[1]["result"]["instructions"])
        self.assertEqual(["p_alpha"], [p["id"] for p in by_id[2]["result"]["structuredContent"]["personas"]])
        self.assertEqual(1, by_id[3]["result"]["structuredContent"]["count"])
        self.assertTrue(by_id[4]["result"]["structuredContent"]["resolved_open_loop"])
        self.assertEqual(2, len(by_id[5]["result"]["resourceTemplates"]))
        self.assertEqual("m_sub_u100", json.loads(by_id[6]["result"]["contents"][0]["text"])["memory"]["id"])
        self.assertEqual(["u100"], [p["user_id"] for p in json.loads(by_id[7]["result"]["contents"][0]["text"])["people"]])
        self.assertEqual(3, len(by_id[8]["result"]["prompts"]))
        self.assertIn("memory_update", by_id[9]["result"]["messages"][0]["content"]["text"])

        # Also verify --read-only hides BOTH memory_remember and memory_update
        ro_client = mcp_server_module.ExternalMemoryClient(api_key=plaintext, base_url=self.server.base_url, read_only=True)
        ro_names = [t["name"] for t in mcp_server_module.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ro_client)["result"]["tools"]]
        self.assertNotIn("memory_remember", ro_names)
        self.assertNotIn("memory_update", ro_names)
        ro_upd = mcp_server_module.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_update", "arguments": {"memory_id": "m_sub_u100", "archive": True}}},
            ro_client,
        )
        self.assertTrue(ro_upd["result"]["isError"])
        self.assertEqual("read_only_mode", ro_upd["result"]["structuredContent"]["error"]["code"])

    async def test_redteam_case_insensitive_headers_duplicate_proxy_origin_and_internal_scope_blocking(self) -> None:
        """Regression tests for all 4 red-team raw-TCP and ACL audit findings."""
        _k, unrestricted_key = await self.api_store.create_key(
            name="unrestricted-audit",
            scopes=["read"],
            rate_limit_rpm=200,
        )
        self.assertTrue(await self.server.start())
        host = self.server.bound_host
        port = self.server.bound_port

        async def _raw_http_request(raw_request_str: str) -> tuple[int, dict[str, Any]]:
            reader, writer = await asyncio.open_connection(host, port)
            try:
                writer.write(raw_request_str.encode("utf-8"))
                await writer.drain()
                raw_resp = await asyncio.wait_for(reader.read(65536), timeout=5.0)
            finally:
                writer.close()
                await writer.wait_closed()
            head, _, body = raw_resp.partition(b"\r\n\r\n")
            status_line = head.splitlines()[0].decode("ascii", errors="replace")
            status_code = int(status_line.split()[1])
            parsed = json.loads(body.decode("utf-8")) if body.strip() else {}
            return status_code, parsed

        ping_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})

        # 1. Case-insensitive API key headers on POST /mcp (HTTP/2 lowercase, Go/urllib canonical, etc.)
        for hdr_name in ("x-api-key", "X-Api-Key", "x-memory-api-key", "X-Memory-Api-Key"):
            req = (
                f"POST /mcp HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(ping_body)}\r\n"
                f"{hdr_name}: {unrestricted_key}\r\n\r\n"
                f"{ping_body}"
            )
            st, data = await _raw_http_request(req)
            self.assertEqual(200, st, f"POST /mcp failed with {hdr_name}: {data}")
            self.assertEqual({}, data["result"])

        # 2. Duplicate / mixed-case X-Forwarded-For & X-Real-IP MUST NOT bypass allow_remote=false
        proxy_bypass_cases = (
            "X-Forwarded-For: 203.0.113.9\r\nX-Forwarded-For: 127.0.0.1\r\n",
            "x-forwarded-for: 203.0.113.9\r\nX-Forwarded-For: 127.0.0.1\r\n",
            "X-Real-IP: 203.0.113.9\r\nX-Real-IP: 127.0.0.1\r\n",
            "x-real-ip: 203.0.113.9\r\nX-Real-IP: 127.0.0.1\r\n",
            "X-Real-IP: 203.0.113.9, 127.0.0.1\r\n",
        )
        for proxy_hdrs in proxy_bypass_cases:
            req_rest = (
                f"GET /external/v1/health HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n"
                f"X-API-Key: {unrestricted_key}\r\n"
                f"{proxy_hdrs}\r\n"
            )
            st_r, body_r = await _raw_http_request(req_rest)
            self.assertEqual(403, st_r, f"REST proxy bypass: {proxy_hdrs!r} -> {body_r}")
            self.assertEqual("loopback_only", body_r["code"])

            req_mcp = (
                f"POST /mcp HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(ping_body)}\r\n"
                f"x-api-key: {unrestricted_key}\r\n"
                f"{proxy_hdrs}\r\n"
                f"{ping_body}"
            )
            st_m, body_m = await _raw_http_request(req_mcp)
            self.assertEqual(403, st_m, f"MCP proxy bypass: {proxy_hdrs!r} -> {body_m}")
            self.assertEqual("loopback_only", body_m["code"])

        # 3. Duplicate Origin or explicit blank Origin MUST fail closed with 403 forbidden_origin
        origin_bypass_cases = (
            "Origin: http://127.0.0.1:6185\r\nOrigin: https://evil.example\r\n",
            "origin: http://127.0.0.1:6185\r\nOrigin: http://127.0.0.1:6185\r\n",
            "Origin: \r\n",
        )
        for orig_hdrs in origin_bypass_cases:
            req_rest = (
                f"GET /external/v1/health HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n"
                f"X-API-Key: {unrestricted_key}\r\n"
                f"{orig_hdrs}\r\n"
            )
            st_r, body_r = await _raw_http_request(req_rest)
            self.assertEqual(403, st_r, f"REST origin bypass: {orig_hdrs!r} -> {body_r}")
            self.assertEqual("forbidden_origin", body_r["code"])

            req_mcp = (
                f"POST /mcp HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(ping_body)}\r\n"
                f"x-api-key: {unrestricted_key}\r\n"
                f"{orig_hdrs}\r\n"
                f"{ping_body}"
            )
            st_m, body_m = await _raw_http_request(req_mcp)
            self.assertEqual(403, st_m, f"MCP origin bypass: {orig_hdrs!r} -> {body_m}")
            self.assertEqual("forbidden_origin", body_m["code"])

        # 4. Unrestricted key MUST NEVER see synthetic/internal scopes (bot_personal / internal / system)
        #    in POST /external/v1/timeline OR memory endpoints!
        tl_valid_id = await self.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u100",
            scope="private",
            subject_id="u100",
            object_id="self",
            content="正常私聊时间线",
            metadata={},
        )
        await self.store.add_timeline_event(
            event_type="bot_note",
            session_id="bot_personal:30b571ce",
            scope="bot_personal",
            subject_id="self",
            object_id="",
            content="内部机器人日记绝不可泄露",
            metadata={},
        )
        await self.store.add_timeline_event(
            event_type="system_note",
            session_id="internal:maint",
            scope="private",
            subject_id="self",
            object_id="",
            content="内部维护时间线绝不可泄露",
            metadata={},
        )
        await self._seed_memory(
            memory_id="m_valid_priv",
            content="正常私聊记忆",
            user_id="u100",
            scope="private",
        )
        # Seed a bot_personal memory directly
        bp_rec = MemoryRecord(
            id="m_bot_personal_leak",
            memory_type="fact",
            subject=EntityRef.bot_self(),
            object=EntityRef.bot_self(),
            scope="bot_personal",
            session_id="bot_personal:30b571ce",
            platform="internal",
            visibility="private_pair",
            sensitivity="private",
            content="绝不能通过外部 API 暴露的 bot_personal 记忆",
            lifecycle="stable_memory",
            validity_status="active",
            review_status="auto",
            metadata={},
        )
        await self.store.insert_memory(bp_rec)

        hdr = {"Authorization": f"Bearer {unrestricted_key}"}
        tl_res = await _call(self.api, "/external/v1/timeline", method="POST", payload={"limit": 20}, headers=hdr)
        self.assertEqual(200, tl_res.status_code)
        self.assertEqual([tl_valid_id], [it["id"] for it in tl_res.payload["items"]])

        # Defense-in-depth: bot_personal memory returns homomorphic 404 on /memory/get and absent from /scopes!
        mg_bp = await _call(self.api, "/external/v1/memory/get", method="POST", payload={"memory_id": "m_bot_personal_leak"}, headers=hdr)
        self.assertEqual(404, mg_bp.status_code)
        sc_res = await _call(self.api, "/external/v1/scopes", method="GET", headers=hdr)
        self.assertEqual(200, sc_res.status_code)
        self.assertEqual(["private"], [s["scope"] for s in sc_res.payload["scopes"]])

        # 5. Live ALTER TABLE after a prior timeline query detects checkpoint_discarded_at without stale False cache!
        with self.store._lock, self.store._transaction_sync():
            cols = {r[1] for r in self.store._conn.execute("PRAGMA table_info(timeline)").fetchall()}
            if "checkpoint_discarded_at" not in cols:
                self.store._conn.execute("ALTER TABLE timeline ADD COLUMN checkpoint_discarded_at TEXT DEFAULT ''")
            self.store._conn.execute(
                "UPDATE timeline SET checkpoint_discarded_at = '2026-11-30T11:00:00Z' WHERE id = ?",
                (tl_valid_id,),
            )
        tl_after_alter = await _call(self.api, "/external/v1/timeline", method="POST", payload={"limit": 20}, headers=hdr)
        self.assertEqual(200, tl_after_alter.status_code)
        self.assertEqual([], tl_after_alter.payload["items"])


if __name__ == "__main__":
    unittest.main()

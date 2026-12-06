"""Regression tests for panel API guards, Keyset cursor pagination, FastAPI/web compat,
identity cache/path resolution, schema copy cleanup, and AstrBot 4.30 fallback providers.
"""
from __future__ import annotations

import asyncio
import builtins
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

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

import astrbot_plugin_memory_companion.core.identity as identity_module
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.operations import persist_runtime_config_async
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    decode_time_keyset_cursor,
    encode_time_keyset_cursor,
)

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.headers: dict[str, str] = {}


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class ApiLimitGuardsAndKeysetCursorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(Path(self.tmp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.config_obj = SimpleNamespace(
            raw={"portrait": {}, "memory_summary": {}},
            bool=lambda key, default=False: default,
            int=lambda key, default=0: default,
            float=lambda key, default=0.0: default,
            get=lambda key, default=None: default,
        )
        self.service = SimpleNamespace(
            store=self.store,
            data_dir=self.tmp.name,
            config=self.config_obj,
            migrator=SimpleNamespace(preview=Mock(return_value={"ok": True})),
            preview_portable_data=Mock(return_value={"records": 0}),
        )
        self.api = PluginPageApi(SimpleNamespace(service=self.service))

    async def test_list_endpoints_clamp_extreme_and_negative_limits(self) -> None:
        spy_store = SimpleNamespace(
            recent_injection_logs=AsyncMock(return_value=[]),
            get_memories_by_ids=AsyncMock(return_value={}),
            recent_timeline=AsyncMock(return_value=[]),
            list_relationships=AsyncMock(return_value=[]),
            list_knowledge_edges=AsyncMock(return_value=[]),
            list_cross_window_threads=AsyncMock(return_value=[]),
            list_memory_buckets=AsyncMock(return_value=[]),
            list_memories=AsyncMock(return_value=[]),
            list_person_cards=AsyncMock(return_value={"items": [], "total": 0, "bots": []}),
        )
        api = PluginPageApi(
            SimpleNamespace(
                service=SimpleNamespace(store=spy_store, data_dir="", config=self.config_obj)
            )
        )

        cases = [
            (api.logs, spy_store.recent_injection_logs, {"limit": "999999"}, 200),
            (api.logs, spy_store.recent_injection_logs, {"limit": "-10"}, 1),
            (api.timeline, spy_store.recent_timeline, {"limit": "999999"}, 501),
            (api.timeline, spy_store.recent_timeline, {"limit": "-5"}, 2),
            (api.relations, spy_store.list_relationships, {"limit": "999999"}, 500),
            (api.relations, spy_store.list_relationships, {"limit": "-5"}, 1),
            (api.graph, spy_store.list_knowledge_edges, {"limit": "999999"}, 500),
            (api.graph, spy_store.list_knowledge_edges, {"limit": "-5"}, 1),
            (api.threads, spy_store.list_cross_window_threads, {"limit": "999999"}, 200),
            (api.buckets, spy_store.list_memory_buckets, {"limit": "999999"}, 500),
        ]
        for handler, mock_fn, args, expected_limit in cases:
            mock_fn.reset_mock()
            with patch.object(
                page_api_module, "request", SimpleNamespace(args=args, method="GET")
            ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
                resp = await handler()
            self.assertEqual(200, resp.status_code)
            self.assertEqual(expected_limit, mock_fn.await_args.kwargs["limit"])

        # /memories clamps both limit <= 200 and offset <= 10000
        with patch.object(
            page_api_module,
            "request",
            SimpleNamespace(args={"scope": "all", "limit": "999999", "offset": "999999"}, method="GET"),
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            resp = await api.memories()
        self.assertEqual(200, resp.status_code)
        self.assertEqual(200, resp.payload["limit"])
        self.assertEqual(10000, resp.payload["offset"])
        self.assertEqual(201, spy_store.list_memories.await_args.kwargs["limit"])
        self.assertEqual(10000, spy_store.list_memories.await_args.kwargs["offset"])

        # /people clamps offset <= 10000
        with patch.object(
            page_api_module,
            "request",
            SimpleNamespace(args={"limit": "999999", "offset": "999999"}, method="GET"),
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            resp = await api.people()
        self.assertEqual(200, resp.status_code)
        self.assertEqual(120, spy_store.list_person_cards.await_args.kwargs["limit"])
        self.assertEqual(10000, spy_store.list_person_cards.await_args.kwargs["offset"])

    async def test_memories_and_timeline_keyset_cursor_traversal_and_invalid_cursor_400(self) -> None:
        # Include ties on identical timestamps to verify tie-breaker precision (zero skip/dup).
        for idx in range(15):
            ts = f"2026-11-{(idx // 3) + 1:02d}T12:00:00+00:00"
            await self.store.insert_memory(
                MemoryRecord(
                    id=f"mem-{idx:03d}",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u1"),
                    object=EntityRef(kind="bot", id="bot1"),
                    platform="qq",
                    scope="private",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    source_plugin=page_api_module.PLUGIN_NAME,
                    content=f"记忆 #{idx}",
                    occurred_at=ts,
                    created_at=ts,
                )
            )
            await self.store.add_timeline_event(
                event_type="chat",
                session_id="qq:FriendMessage:u1",
                scope="private",
                subject_id="u1",
                object_id="bot1",
                content=f"时间线 #{idx}",
                occurred_at=ts,
            )

        # Traverse /memories using next_cursor exclusively
        mem_ids: list[str] = []
        cursor = ""
        for _ in range(10):
            args = {"scope": "all", "limit": "4"}
            if cursor:
                args["cursor"] = cursor
            with patch.object(
                page_api_module, "request", SimpleNamespace(args=args, method="GET")
            ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
                resp = await self.api.memories()
            self.assertEqual(200, resp.status_code)
            mem_ids.extend(item["id"] for item in resp.payload["memories"])
            if not resp.payload["has_more"]:
                self.assertIsNone(resp.payload["next_cursor"])
                break
            cursor = resp.payload["next_cursor"]
            self.assertTrue(cursor)
        self.assertEqual(15, len(mem_ids))
        self.assertEqual(15, len(set(mem_ids)))

        # Traverse /timeline using next_cursor exclusively
        tl_ids: list[str] = []
        cursor = ""
        for _ in range(10):
            args = {"limit": "4"}
            if cursor:
                args["cursor"] = cursor
            with patch.object(
                page_api_module, "request", SimpleNamespace(args=args, method="GET")
            ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
                resp = await self.api.timeline()
            self.assertEqual(200, resp.status_code)
            tl_ids.extend(item["id"] for item in resp.payload["items"])
            if not resp.payload["has_more"]:
                self.assertIsNone(resp.payload["next_cursor"])
                break
            cursor = resp.payload["next_cursor"]
            self.assertTrue(cursor)
        self.assertEqual(15, len(tl_ids))
        self.assertEqual(15, len(set(tl_ids)))

        # Invalid cursor returns HTTP 400 on both endpoints
        for handler, extra_args in (
            (self.api.memories, {"scope": "all", "cursor": "not-valid-base64!!!"}),
            (self.api.timeline, {"cursor": "not-valid-base64!!!"}),
        ):
            with patch.object(
                page_api_module, "request", SimpleNamespace(args=extra_args, method="GET")
            ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
                resp = await handler()
            self.assertEqual(400, resp.status_code)
            self.assertIn("cursor", resp.payload["error"])

    async def test_keyset_cursor_tail_pagination_under_15ms_at_45k_rows(self) -> None:
        # Bulk-seed 45,000 memories and 45,000 timeline rows directly into SQLite
        mem_rows = []
        tl_rows = []
        for idx in range(45_000):
            day = (idx % 28) + 1
            hr = (idx // 28) % 24
            mn = (idx // (28 * 24)) % 60
            sec = idx % 60
            ts = f"2026-01-{day:02d}T{hr:02d}:{mn:02d}:{sec:02d}+00:00"
            mem_rows.append(
                (
                    f"m-{idx:06d}",
                    "fact",
                    "user",
                    "u1",
                    "User",
                    "bot",
                    "b1",
                    "Bot",
                    "qq",
                    "private",
                    "qq:FriendMessage:u1",
                    "",
                    "private_pair",
                    "stable_memory",
                    "approved",
                    f"scale memory {idx}",
                    "",
                    ts,
                    ts,
                    ts,
                    page_api_module.PLUGIN_NAME,
                )
            )
            tl_rows.append(
                (
                    f"t-{idx:06d}",
                    "chat",
                    "qq:FriendMessage:u1",
                    "private",
                    "u1",
                    "b1",
                    f"scale timeline {idx}",
                    ts,
                    ts,
                )
            )
        with self.store._lock:
            self.store._conn.executemany(
                """
                INSERT INTO memories (
                    id, memory_type, subject_kind, subject_id, subject_name,
                    object_kind, object_id, object_name, platform, scope,
                    session_id, group_id, visibility, lifecycle, review_status,
                    content, evidence, occurred_at, created_at, updated_at, source_plugin
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                mem_rows,
            )
            self.store._conn.executemany(
                """
                INSERT INTO timeline (
                    id, event_type, session_id, scope,
                    subject_id, object_id, content, occurred_at, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                tl_rows,
            )
            self.store._conn.execute("ANALYZE")
            self.store._conn.commit()

        # Fetch anchor at position 44,940 (tail page of 45k rows)
        with self.store._read_conn_sync() as conn:
            mem_anchor = conn.execute(
                """
                SELECT id, occurred_at, created_at FROM memories
                ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0) DESC,
                         created_at DESC, id DESC
                LIMIT 1 OFFSET 44940
                """
            ).fetchone()
            tl_anchor = conn.execute(
                """
                SELECT id, occurred_at, created_at FROM timeline
                ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0) DESC,
                         created_at DESC, id DESC
                LIMIT 1 OFFSET 44940
                """
            ).fetchone()

        mem_cursor = encode_time_keyset_cursor(
            occurred_at=mem_anchor["occurred_at"],
            created_at=mem_anchor["created_at"],
            row_id=mem_anchor["id"],
        )
        tl_cursor = encode_time_keyset_cursor(
            occurred_at=tl_anchor["occurred_at"],
            created_at=tl_anchor["created_at"],
            row_id=tl_anchor["id"],
        )
        self.assertIsNotNone(decode_time_keyset_cursor(mem_cursor))

        # Warm read connection once, then time tail cursor page strictly (< 15ms)
        await self.store.list_memories(limit=5, cursor=mem_cursor)
        await self.store.recent_timeline(limit=5, cursor=tl_cursor)

        t0 = time.perf_counter()
        mem_tail = await self.store.list_memories(
            limit=50, include_pending=False, source_plugin_exclude="bot_personal_bridge", cursor=mem_cursor
        )
        mem_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        tl_tail = await self.store.recent_timeline(limit=50, cursor=tl_cursor)
        tl_ms = (time.perf_counter() - t1) * 1000.0

        self.assertEqual(50, len(mem_tail))
        self.assertEqual(50, len(tl_tail))
        self.assertLess(mem_ms, 15.0, f"/memories 45k tail cursor took {mem_ms:.2f}ms")
        self.assertLess(tl_ms, 15.0, f"/timeline 45k tail cursor took {tl_ms:.2f}ms")


class AsyncAuditAndOffLoopIOTests(unittest.IsolatedAsyncioTestCase):
    async def test_50_concurrent_atlas_previews_batch_audit_without_winerror32(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            atlas_stub = SimpleNamespace(
                get_preview=AsyncMock(return_value={"items": {"m1": {"snippet": "ok"}}})
            )
            api = PluginPageApi(
                SimpleNamespace(
                    service=SimpleNamespace(
                        store=SimpleNamespace(),
                        data_dir=tmp,
                        config=SimpleNamespace(raw={}),
                    )
                )
            )
            api._atlas_service = lambda: atlas_stub  # type: ignore[method-assign]
            wrapped = api._wrap_route("/atlas/preview", api.atlas_preview)

            async def _one(i: int):
                req = SimpleNamespace(args={"ids": f"m{i}"}, method="GET")
                with patch.object(page_api_module, "request", req), patch.object(
                    page_api_module, "jsonify", side_effect=_fake_jsonify
                ):
                    return await wrapped()

            with patch.object(page_api_module, "PAGE_ACCESS_LOG_ROTATE_BYTES", 512):
                responses = await asyncio.gather(*[_one(i) for i in range(50)])
                await api.flush_audit_log()

            self.assertEqual(50, len(responses))
            self.assertTrue(all(r.status_code == 200 for r in responses))
            log_main = Path(tmp) / "page_access.log"
            log_rot = Path(tmp) / "page_access.log.1"
            self.assertTrue(log_main.exists())
            total_lines = len(log_main.read_text(encoding="utf-8").splitlines())
            if log_rot.exists():
                total_lines += len(log_rot.read_text(encoding="utf-8").splitlines())
            self.assertGreaterEqual(total_lines, 1)

    async def test_import_preview_and_config_save_run_off_event_loop(self) -> None:
        main_tid = threading.get_ident()
        observed_tids: dict[str, int] = {}

        def _preview_sync(path: str):
            observed_tids["livingmemory"] = threading.get_ident()
            return {"ok": True, "path": path}

        def _portable_sync(path: str):
            observed_tids["portable"] = threading.get_ident()
            return {"records": 1, "path": path}

        class _AsyncSaveableConfig(dict):
            config_path = "fake.json"

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.async_saved = 0
                self.sync_saved = 0

            async def save_config_async(self) -> None:
                self.async_saved += 1

            def save_config(self) -> None:
                self.sync_saved += 1

        class _SyncOnlyConfig(dict):
            config_path = "sync.json"

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.save_tid = 0

            def save_config(self) -> None:
                self.save_tid = threading.get_ident()

        async_cfg = _AsyncSaveableConfig({"portrait": {"usage_min_confidence": 0.5}})
        api = PluginPageApi(
            SimpleNamespace(
                service=SimpleNamespace(
                    store=SimpleNamespace(),
                    data_dir="",
                    config=SimpleNamespace(
                        raw=async_cfg,
                        get=lambda k, d=None: d,
                    ),
                    migrator=SimpleNamespace(preview=_preview_sync),
                    preview_portable_data=_portable_sync,
                )
            )
        )

        with patch.object(
            page_api_module, "request", SimpleNamespace(args={"path": ""}, method="GET")
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            res_lm = await api.import_preview()
        self.assertEqual(200, res_lm.status_code)
        self.assertNotEqual(main_tid, observed_tids["livingmemory"])

        with patch.object(
            page_api_module, "request", SimpleNamespace(args={"path": "demo.jsonl"}, method="GET")
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            res_p = await api.data_import_preview()
        self.assertEqual(200, res_p.status_code)
        self.assertNotEqual(main_tid, observed_tids["portable"])

        # save_config_async is preferred when present
        await persist_runtime_config_async(async_cfg, {"portrait": {"usage_min_confidence": 0.7}})
        self.assertEqual(1, async_cfg.async_saved)
        self.assertEqual(0, async_cfg.sync_saved)

        # sync-only save_config falls back to asyncio.to_thread (off the event loop)
        sync_cfg = _SyncOnlyConfig({"a": 1})
        await persist_runtime_config_async(sync_cfg, {"a": 2})
        self.assertNotEqual(main_tid, sync_cfg.save_tid)
        self.assertEqual(2, sync_cfg["a"])


class ConfigNumericValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_coerce_config_value_and_module_update_reject_nan_inf_and_out_of_range(self) -> None:
        raw_cfg = {
            "portrait": {"usage_min_confidence": 0.65, "daily_success_limit_per_person": 3},
        }

        class _Cfg(dict):
            async def save_config_async(self) -> None:
                pass

        cfg_raw = _Cfg(raw_cfg)
        api = PluginPageApi(
            SimpleNamespace(
                service=SimpleNamespace(
                    store=SimpleNamespace(),
                    data_dir="",
                    config=SimpleNamespace(
                        raw=cfg_raw,
                        get=lambda k, d=None: d,
                    ),
                )
            )
        )

        # Direct unit check against slider-only schema (like recall_gate.timeout_seconds 0.3..5.0)
        slider_schema = {
            "type": "float",
            "description": "语义召回门控超时时间",
            "default": 1.2,
            "slider": {"min": 0.3, "max": 5.0, "step": 0.1},
        }
        self.assertEqual(0.3, api._coerce_config_value(0.3, slider_schema))
        self.assertEqual(1.2, api._coerce_config_value("1.2", slider_schema))
        self.assertEqual(5.0, api._coerce_config_value(5.0, slider_schema))
        for bad in (0.1, 999, float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", True, "abc"):
            with self.assertRaises(ValueError) as ctx:
                api._coerce_config_value(bad, slider_schema)
            self.assertIn("语义召回门控超时时间", str(ctx.exception))

        # End-to-end /config/module/update rejects out-of-range & NaN/Infinity with Chinese 400 and leaves config clean
        for bad_val in (-0.1, 1.5, float("nan"), "Infinity", "NaN"):
            req = SimpleNamespace(
                args={},
                method="POST",
                get_json=AsyncMock(
                    return_value={
                        "module": "portrait",
                        "values": {"usage_min_confidence": bad_val},
                    }
                ),
            )
            with patch.object(page_api_module, "request", req), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                resp = await api.config_module_update()
            self.assertEqual(400, resp.status_code, f"expected 400 for {bad_val!r}")
            self.assertIn("智能画像使用置信度", resp.payload["error"])
            # Config remained unpolluted
            self.assertEqual(0.65, cfg_raw["portrait"]["usage_min_confidence"])

        # Valid boundary values persist cleanly
        for ok_val in (0.0, 0.85, 1.0):
            req = SimpleNamespace(
                args={},
                method="POST",
                get_json=AsyncMock(
                    return_value={
                        "module": "portrait",
                        "values": {"usage_min_confidence": ok_val},
                    }
                ),
            )
            with patch.object(page_api_module, "request", req), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                resp = await api.config_module_update()
            self.assertEqual(200, resp.status_code)
            self.assertEqual(ok_val, cfg_raw["portrait"]["usage_min_confidence"])


class QuartFreeWebCompatTests(unittest.TestCase):
    def test_page_api_imports_and_serves_routes_when_quart_is_blocked(self) -> None:
        script = r"""
import asyncio, importlib, json, sys, types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

# Hard-block quart import to simulate a FastAPI-only AstrBot host without quart
sys.modules["quart"] = None

root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from tests.package_bootstrap import bootstrap_package
bootstrap_package()

# Provide minimal astrbot.api.web if not installed in interpreter
try:
    import astrbot.api.web as web_mod
    from starlette.requests import Request as StarletteRequest
    has_real_web = True
except Exception:
    has_real_web = False

page_api_mod = importlib.import_module("astrbot_plugin_memory_companion.page_api")
assert page_api_mod._quart_jsonify is None
assert page_api_mod._quart_request is None
assert page_api_mod.QuartResponse is None

store = SimpleNamespace(
    stats=AsyncMock(return_value={"memories": 3}),
    summary_progress=AsyncMock(return_value={"pending": 0}),
    list_memories=AsyncMock(return_value=[]),
)
service = SimpleNamespace(
    store=store,
    data_dir="",
    config=SimpleNamespace(raw={}, bool=lambda k, d=False: d, get=lambda k, d=None: d),
)
api = page_api_mod.PluginPageApi(SimpleNamespace(service=service))
routes = api._route_specs()
assert len(routes) >= 120, f"expected >=120 routes, got {len(routes)}"

async def _run():
    # Test GET /ui/csrf via astrbot.api.web.request (or fallback)
    if has_real_web:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/plug/astrbot_plugin_memory_companion/page/memories",
            "query_string": b"scope=all&limit=5",
            "headers": [],
            "client": ("127.0.0.1", 12345),
        }
        star_req = StarletteRequest(scope)
        plugin_req = web_mod.PluginRequest(star_req, plugin_name="astrbot_plugin_memory_companion", username="admin")
        with web_mod.bind_request_context(plugin_req):
            resp = await api._wrap_route("/memories", api.memories)()
            assert resp.status_code == 200
            data = json.loads(resp.body.decode("utf-8"))
            assert data["success"] is True
            assert data["limit"] == 5

        # Test POST with JSON body via astrbot.api.web.PluginRequest.json()
        body_bytes = json.dumps({"route": "/memory/delete", "payload": {"id": "m1"}}).encode("utf-8")
        async def _recv():
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        post_scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/plug/astrbot_plugin_memory_companion/page/ui/confirm-nonce",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345),
        }
        post_req = web_mod.PluginRequest(StarletteRequest(post_scope, _recv), username="admin")
        with web_mod.bind_request_context(post_req):
            resp2 = await api._wrap_route("/ui/confirm-nonce", api.ui_confirm_nonce)()
            assert resp2.status_code == 200
            data2 = json.loads(resp2.body.decode("utf-8"))
            assert data2["success"] is True and data2["confirm"].startswith("DELETE:m1:")
    else:
        resp = await api._wrap_route("/ui/csrf", api.ui_csrf)()
        assert resp.status_code == 200
        assert resp.json["success"] is True

asyncio.run(_run())
print("QUART_FREE_OK")
"""
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-c", script, str(ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
        self.assertEqual(0, proc.returncode, proc.stdout + "\n" + proc.stderr)
        self.assertIn("QUART_FREE_OK", proc.stdout)


class IdentityPathCacheAndAtomicWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_alias_cache = dict(identity_module._ALIAS_CACHE)
        self._orig_config_cache = dict(identity_module._CONFIG_CACHE)
        self.addCleanup(self._restore_caches)

    def _restore_caches(self) -> None:
        with identity_module._IDENTITY_CACHE_LOCK:
            identity_module._ALIAS_CACHE.clear()
            identity_module._ALIAS_CACHE.update(self._orig_alias_cache)
            identity_module._CONFIG_CACHE.clear()
            identity_module._CONFIG_CACHE.update(self._orig_config_cache)

    def test_paths_respect_separated_astrbot_root_data_path(self) -> None:
        separated_root = Path(self.tmp.name) / "custom_astrbot_root"
        expected_data = (separated_root / "data").resolve()
        with patch.dict(os.environ, {"ASTRBOT_ROOT": str(separated_root)}):
            cfg_path = Path(identity_module._identity_config_path()).resolve()
            alias_path = Path(identity_module._identity_alias_path()).resolve()
        self.assertIn(expected_data, cfg_path.parents)
        self.assertIn(expected_data, alias_path.parents)
        self.assertEqual("config", cfg_path.parent.name)
        self.assertEqual("identity_alias.json", alias_path.name)

    def test_hot_path_cache_zero_reopen_and_atomic_concurrent_replace(self) -> None:
        cfg_file = Path(self.tmp.name) / "plugin_config.json"
        alias_file = Path(self.tmp.name) / "identity_alias.json"
        cfg_file.write_text(json.dumps({"identity": {"merge_platform_accounts": True}}), encoding="utf-8")
        identity_module.save_identity_aliases({"ou_1": "main_1"}, path=str(alias_file))

        open_counts = {"cfg": 0, "alias": 0}
        real_open = builtins.open

        def _counting_open(file, *args, **kwargs):
            text = str(file)
            if text == str(cfg_file):
                open_counts["cfg"] += 1
            elif text == str(alias_file):
                open_counts["alias"] += 1
            return real_open(file, *args, **kwargs)

        with patch.object(identity_module, "_identity_config_path", return_value=str(cfg_file)), patch.object(
            identity_module, "_identity_alias_path", return_value=str(alias_file)
        ):
            with identity_module._IDENTITY_CACHE_LOCK:
                identity_module._CONFIG_CACHE.update({"path": "", "mtime": None, "size": None, "enabled": False})
                identity_module._ALIAS_CACHE.update({"path": "", "mtime": None, "size": None, "map": {}})

            with patch.object(builtins, "open", side_effect=_counting_open):
                for _ in range(20):
                    self.assertTrue(identity_module.identity_merge_enabled())
                    self.assertEqual("main_1", identity_module.canonical_user_id("ou_1"))

            self.assertEqual(1, open_counts["cfg"], "config file should be opened only once on hot path")
            self.assertEqual(1, open_counts["alias"], "alias file should be opened only once on hot path")

            # Concurrent atomic writes + hot-path reads must never tear JSON or leave .tmp files
            errors: list[Exception] = []
            stop = threading.Event()

            def _reader():
                while not stop.is_set():
                    try:
                        val = identity_module.canonical_user_id("ou_1")
                        if val not in {"main_1", "main_2", "ou_1"}:
                            errors.append(AssertionError(f"unexpected value {val!r}"))
                    except Exception as exc:
                        errors.append(exc)

            readers = [threading.Thread(target=_reader) for _ in range(4)]
            for th in readers:
                th.start()
            try:
                for step in range(12):
                    target_val = "main_2" if step % 2 == 0 else "main_1"
                    identity_module.save_identity_aliases({"ou_1": target_val}, path=str(alias_file))
            finally:
                stop.set()
                for th in readers:
                    th.join(timeout=5)

            self.assertEqual([], errors)
            leftovers = [p.name for p in Path(self.tmp.name).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual([], leftovers)


class SchemaAndAstrBot430FallbackTests(unittest.TestCase):
    def test_schema_user_copy_purified_of_internal_jargon(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        for mod_name, mod in schema.items():
            if not isinstance(mod, dict):
                continue
            for field in ("description", "hint"):
                text = str(mod.get(field) or "")
                self.assertNotIn("P5-B1", text, f"{mod_name}.{field}")
                self.assertNotIn("attestation", text.lower(), f"{mod_name}.{field}")
            for key, item in (mod.get("items") or {}).items():
                if not isinstance(item, dict):
                    continue
                for field in ("description", "hint"):
                    text = str(item.get(field) or "")
                    self.assertNotIn("P5-B1", text, f"{mod_name}.{key}.{field}")
                    self.assertNotIn("attestation", text.lower(), f"{mod_name}.{key}.{field}")
                    self.assertNotIn("degraded", text.lower(), f"{mod_name}.{key}.{field}")

    def test_host_fallback_provider_ids_supports_astrbot_430_agent_and_429_agent_runner(self) -> None:
        ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1")

        # AstrBot 4.30+: agent.config.model.fallback_provider_ids
        svc_430 = MemoryCompanionService.__new__(MemoryCompanionService)
        svc_430.context = SimpleNamespace(
            get_config=lambda umo=None: {
                "agent": {
                    "config": {
                        "model": {
                            "fallback_provider_ids": ["p430-a", "p430-b", "p430-a"],
                        }
                    }
                }
            }
        )
        self.assertEqual(["p430-a", "p430-b"], svc_430._host_fallback_provider_ids(ctx))

        # AstrBot 4.29.x: agent_runner.config.model.fallback_provider_ids still works
        svc_429 = MemoryCompanionService.__new__(MemoryCompanionService)
        svc_429.context = SimpleNamespace(
            get_config=lambda umo=None: {
                "agent_runner": {
                    "config": {
                        "model": {
                            "fallback_provider_ids": ["p429-a", "p429-b"],
                        }
                    }
                }
            }
        )
        self.assertEqual(["p429-a", "p429-b"], svc_429._host_fallback_provider_ids(ctx))

        # When both exist, AstrBot 4.30 agent.* takes precedence
        svc_both = MemoryCompanionService.__new__(MemoryCompanionService)
        svc_both.context = SimpleNamespace(
            get_config=lambda umo=None: {
                "agent": {"config": {"model": {"fallback_provider_ids": ["p-new"]}}},
                "agent_runner": {"config": {"model": {"fallback_provider_ids": ["p-old"]}}},
            }
        )
        self.assertEqual(["p-new"], svc_both._host_fallback_provider_ids(ctx))


class HostCoexistenceAndSecurityGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_quart_starlette_coexistence_large_json_gzip_binary_and_proxy_guard(self) -> None:
        script = r"""
import asyncio, gzip, importlib, json, sys
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from tests.package_bootstrap import bootstrap_package
bootstrap_package()

from quart import Quart, Response as RealQuartResponse
from starlette.responses import Response as RealStarletteResponse

page_api_mod = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_mod.PluginPageApi

async def _run():
    app = Quart(__name__)

    # 1. Outside any Quart or Starlette request context: _WebRequestProxy must NOT raise RuntimeError
    with (
        patch.object(page_api_mod, "astrbot_web_request", None),
        patch.object(page_api_mod, "astrbot_json_response", None),
    ):
        assert page_api_mod.request.method == "GET"
        assert dict(page_api_mod.request.args) == {}
        assert dict(page_api_mod.request.headers) == {}
        assert page_api_mod._is_fastapi_host() is False

    # 2. Quart host + Starlette ALSO installed in venv (AstrBot 4.2x coexistence):
    #    >16KB JSON auto-gzip, _build_binary_response, and send_file(BytesIO) must all
    #    return Quart-compatible responses (NOT StarletteResponse -> HTTP 500).
    big_items = [{"id": f"m_{i}", "content": "记忆内容测试" * 16} for i in range(400)]
    async with app.test_request_context(
        "/api/plug/astrbot_plugin_memory_companion/page/memories",
        headers={"Accept-Encoding": "gzip, deflate"},
    ):
        with (
            patch.object(page_api_mod, "astrbot_web_request", None),
            patch.object(page_api_mod, "astrbot_json_response", None),
        ):
            assert page_api_mod._is_fastapi_host() is False

            gz_resp = PluginPageApi._ok({"memories": big_items})
            assert isinstance(gz_resp, RealQuartResponse), type(gz_resp)
            assert not isinstance(gz_resp, RealStarletteResponse)
            assert gz_resp.headers.get("Content-Encoding") == "gzip"
            assert gz_resp.headers.get("Vary") == "Accept-Encoding"
            made_gz = await app.make_response(gz_resp)
            assert made_gz.status_code == 200
            decoded = json.loads(gzip.decompress(await made_gz.get_data()).decode("utf-8"))
            assert decoded["success"] is True and len(decoded["memories"]) == 400

            bin_resp = page_api_mod._build_binary_response(
                b"\x89PNG\r\n\x1a\n1234", status=200, mimetype="image/png"
            )
            assert isinstance(bin_resp, RealQuartResponse), type(bin_resp)
            made_bin = await app.make_response(bin_resp)
            assert made_bin.status_code == 200
            assert await made_bin.get_data() == b"\x89PNG\r\n\x1a\n1234"

            file_resp = await page_api_mod.send_file(BytesIO(b"photo-bytes"), mimetype="image/png")
            assert not isinstance(file_resp, RealStarletteResponse)
            made_file = await app.make_response(file_resp)
            assert made_file.status_code == 200
            assert await made_file.get_data() == b"photo-bytes"

    # 3. Even when astrbot.api.web IS present in the same venv, an active Quart request
    #    must still select Quart responses (not StarletteResponse).
    async with app.test_request_context(
        "/api/plug/astrbot_plugin_memory_companion/page/stats",
        headers={"Accept-Encoding": "gzip"},
    ):
        assert page_api_mod._is_fastapi_host() is False
        gz_resp2 = PluginPageApi._ok({"memories": big_items})
        assert isinstance(gz_resp2, RealQuartResponse), type(gz_resp2)

    # 4. Active Starlette / FastAPI request (AstrBot 4.30+ with quart installed):
    #    _is_fastapi_host() returns True and >16KB JSON / binary return StarletteResponse.
    try:
        import astrbot.api.web as web_mod
        from starlette.requests import Request as StarletteRequest
    except Exception:
        web_mod = None
        StarletteRequest = None

    if web_mod is not None and StarletteRequest is not None:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/plug/astrbot_plugin_memory_companion/page/memories",
            "query_string": b"",
            "headers": [(b"accept-encoding", b"gzip")],
            "client": ("127.0.0.1", 12345),
        }
        plugin_req = web_mod.PluginRequest(StarletteRequest(scope), username="admin")
        with web_mod.bind_request_context(plugin_req):
            assert page_api_mod._is_fastapi_host() is True
            star_gz = PluginPageApi._ok({"memories": big_items})
            assert isinstance(star_gz, RealStarletteResponse), type(star_gz)
            assert star_gz.headers.get("content-encoding") == "gzip"
            decoded_star = json.loads(gzip.decompress(star_gz.body).decode("utf-8"))
            assert len(decoded_star["memories"]) == 400

            star_bin = page_api_mod._build_binary_response(
                b"icon-bytes", status=200, mimetype="image/png"
            )
            assert isinstance(star_bin, RealStarletteResponse), type(star_bin)

            star_file = await page_api_mod.send_file(BytesIO(b"star-bytes"), mimetype="image/png")
            assert isinstance(star_file, RealStarletteResponse), type(star_file)

asyncio.run(_run())
print("QUART_STARLETTE_COEXIST_OK")
"""
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-c", script, str(ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
        self.assertEqual(0, proc.returncode, proc.stdout + "\n" + proc.stderr)
        self.assertIn("QUART_STARLETTE_COEXIST_OK", proc.stdout)

    async def test_sensitive_read_endpoints_admin_gate_and_all_post_csrf_guard(self) -> None:
        store = SimpleNamespace(
            export_portable_data=AsyncMock(return_value={"memories": []}),
            list_memories=AsyncMock(return_value=[]),
        )
        service = SimpleNamespace(
            store=store,
            data_dir="",
            config=SimpleNamespace(raw={}, bool=lambda k, d=False: d, get=lambda k, d=None: d),
            export_portable_data=AsyncMock(return_value={"memories": [], "people": []}),
            preview_portable_data=lambda path: {"path": path, "count": 0},
            preview_qq_historical_chat=AsyncMock(return_value={"messages": []}),
            audit_preview=AsyncMock(return_value={"items": []}),
            migrator=SimpleNamespace(preview=lambda path="": {"records": 0}),
        )
        api = PluginPageApi(SimpleNamespace(service=service))
        route_map = {path: (handler, methods) for path, handler, methods, _desc in api._route_specs()}

        # Every */preview route plus /data/export and /search/blocked-items must be in UI_SENSITIVE_READ_ENDPOINTS
        self.assertIn("/data/export", page_api_module.UI_SENSITIVE_READ_ENDPOINTS)
        self.assertIn("/search/blocked-items", page_api_module.UI_SENSITIVE_READ_ENDPOINTS)
        for route in route_map:
            if route.endswith("/preview"):
                self.assertIn(route, page_api_module.UI_SENSITIVE_READ_ENDPOINTS, route)

        browser_headers = {"Origin": "http://127.0.0.1:6185"}

        async def _invoke(route: str, method: str, *, headers=None, payload=None, args=None):
            handler, _methods = route_map[route]
            wrapped = api._wrap_route(route, handler)
            req = SimpleNamespace(
                args=args or {},
                method=method,
                headers=headers or {},
                get_json=AsyncMock(return_value=payload if payload is not None else {}),
            )
            with patch.object(page_api_module, "request", req), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                return await wrapped()

        # 1. Browser POST to read-classified routes (/data/export, /search/blocked-items, /search,
        #    /conversation-import/qq/preview, /maintenance/audit/preview) MUST fail 403 csrf_required without CSRF.
        for post_route in (
            "/data/export",
            "/search/blocked-items",
            "/search",
            "/conversation-import/qq/preview",
            "/maintenance/audit/preview",
        ):
            with self.subTest(csrf_route=post_route):
                resp = await _invoke(post_route, "POST", headers=browser_headers, payload={})
                self.assertEqual(403, resp.status_code)
                self.assertEqual("csrf_required", resp.payload["error"])

        # 2. With valid CSRF token, non-admin MUST be rejected with 403 admin_required on
        #    /data/export, /search/blocked-items, and */preview routes (both POST and GET).
        csrf_resp = await _invoke("/ui/csrf", "GET")
        valid_csrf = csrf_resp.payload["token"]
        authed_headers = {**browser_headers, "X-CSRF-Token": valid_csrf}

        with patch.object(api, "_dashboard_admin_state", return_value="denied"):
            for route, method in (
                ("/data/export", "POST"),
                ("/search/blocked-items", "POST"),
                ("/conversation-import/qq/preview", "POST"),
                ("/maintenance/audit/preview", "POST"),
                ("/data/import/preview", "GET"),
                ("/import/livingmemory/preview", "GET"),
                ("/maintenance/summary_orphans/preview", "GET"),
                ("/atlas/preview", "GET"),
            ):
                with self.subTest(admin_route=route, method=method):
                    hdrs = authed_headers if method == "POST" else {}
                    resp = await _invoke(route, method, headers=hdrs, payload={}, args={"path": "x.jsonl"})
                    self.assertEqual(403, resp.status_code)
                    self.assertEqual("admin_required", resp.payload["error"])

        # 3. Admin with valid CSRF token succeeds on /data/export and /search/blocked-items.
        with patch.object(api, "_dashboard_admin_state", return_value="allowed"):
            exp_ok = await _invoke("/data/export", "POST", headers=authed_headers, payload={})
            self.assertEqual(200, exp_ok.status_code)
            self.assertTrue(exp_ok.payload["success"])

            blk_ok = await _invoke(
                "/search/blocked-items",
                "POST",
                headers=authed_headers,
                payload={"search_id": "ms_missing", "rule_code": "acl_denied"},
            )
            self.assertEqual(200, blk_ok.status_code)
            self.assertTrue(blk_ok.payload["success"])

    def test_csrf_tokens_and_confirm_nonces_enforce_1024_capacity_cap(self) -> None:
        api = PluginPageApi(SimpleNamespace(service=SimpleNamespace(store=SimpleNamespace(), data_dir="")))
        issued_tokens = []
        for _ in range(1200):
            tok, _ttl = api._issue_csrf_token()
            issued_tokens.append(tok)
        self.assertEqual(page_api_module.UI_CSRF_MAX_TOKENS, 1024)
        self.assertEqual(1024, len(api._csrf_tokens))
        self.assertNotIn(issued_tokens[0], api._csrf_tokens)
        self.assertNotIn(issued_tokens[175], api._csrf_tokens)
        self.assertIn(issued_tokens[176], api._csrf_tokens)
        self.assertIn(issued_tokens[-1], api._csrf_tokens)

        for idx in range(1200):
            api._issue_confirmation_nonce("/memory/delete", {"id": f"m_{idx}"})
        self.assertEqual(page_api_module.UI_CONFIRM_NONCE_MAX_ENTRIES, 1024)
        self.assertEqual(1024, len(api._confirm_nonces))


if __name__ == "__main__":
    unittest.main()

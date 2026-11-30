"""Page API & fail-closed contract tests for Memory Atlas endpoints."""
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
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi

from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector

BROWSER_HEADERS = {"Origin": "http://127.0.0.1:6185"}


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.headers: dict[str, str] = {}


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _make_request(*, args=None, method: str = "GET", payload=None, headers=None):
    stub = SimpleNamespace(
        args=args or {},
        method=method,
        get_json=AsyncMock(return_value=payload if payload is not None else {}),
    )
    if headers is not None:
        stub.headers = headers
    return stub


class AtlasPageApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name)
        self.store = MemoryStore(self.data_dir / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self._seed_db()

        service = SimpleNamespace(
            store=self.store,
            data_dir=str(self.data_dir),
            config=SimpleNamespace(
                raw={"retrieval": {"embedding_enabled": False}},
                bool=lambda key, default=False: False if key == "retrieval.embedding_enabled" else default,
                int=lambda key, default=0: default,
                get=lambda key, default=None: default,
            ),
        )
        self.plugin = SimpleNamespace(service=service)
        self.api = PluginPageApi(self.plugin)

    def _seed_db(self) -> None:
        with self.store._lock, self.store._conn:
            for idx, (scope, bot_id, text, vec) in enumerate(
                [
                    ("private", "bot1", "私聊钢琴练习记忆", [1.0, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                    ("private", "bot1", "私聊乐谱整理记忆", [0.95, 0.2, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                    ("group", "bot2", "群聊咖啡品鉴记忆", [0.0, 0.0, 1.0, 0.1, 0.0, 0.0, 0.0, 0.0]),
                ]
            ):
                mid = f"m_{idx}"
                rec = MemoryRecord(
                    id=mid,
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id=f"u{idx}", name=f"用户{idx}"),
                    object=EntityRef.bot_self(bot_id),
                    owner_bot_id=bot_id,
                    scope=scope,
                    platform="qq",
                    session_id=f"qq:FriendMessage:u{idx}" if scope == "private" else "qq:GroupMessage:g1",
                    group_id="" if scope == "private" else "g1",
                    visibility="private_pair" if scope == "private" else "group_public",
                    lifecycle="stable_memory",
                    validity_status="active",
                    durability="pinned" if idx == 0 else "normal",
                    importance=0.8 if idx == 0 else 0.5,
                    tags=["钢琴"] if scope == "private" else ["咖啡"],
                    content=text,
                    occurred_at="2026-06-10T08:00:00+00:00",
                    created_at="2026-06-10T08:00:00+00:00",
                )
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "prov1", memory_embedding_text_hash(rec), len(vec), _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )

            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('np1', 'person', 'u0', '阿哲', 'private', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('nt1', 'topic', 'piano', '钢琴', 'private', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('ncue', 'cue', 'cue_x', '内部线索', 'private', 0.5)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, source_memory_id, confidence) "
                "VALUES('ke1', 'np1', 'nt1', 'about_topic', 'private', 'm_0', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, source_memory_id, confidence) "
                "VALUES('ke_cue', 'ncue', 'nt1', 'routes_to_memory_1', 'private', 'm_0', 0.5)"
            )

    async def _call(self, route: str, *, method: str = "GET", args=None, payload=None, headers=None):
        specs = {path: handler for path, handler, _m, _d in self.api._route_specs()}
        guarded = self.api._wrap_route(route, specs[route])
        req = _make_request(args=args, method=method, payload=payload, headers=headers)
        with (
            patch.object(page_api_module, "request", req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            return await guarded()

    def test_atlas_routes_policy_and_contracts(self) -> None:
        read_routes = (
            "/atlas/overview",
            "/atlas/vector-space",
            "/atlas/graph",
            "/atlas/ego",
            "/atlas/probe",
            "/atlas/preview",
        )
        for route in read_routes:
            self.assertIn(route, page_api_module.UI_READ_ENDPOINTS)
            self.assertIn(route, page_api_module.ENDPOINT_FIELD_CONTRACT)
            self.assertEqual("read", self.api._endpoint_policy(route, "GET")["policy"])

        self.assertIn("/atlas/rebuild", page_api_module.UI_WRITE_ENDPOINTS)
        self.assertEqual("write", self.api._endpoint_policy("/atlas/rebuild", "POST")["policy"])

    async def test_atlas_endpoints_end_to_end_and_field_contracts(self) -> None:
        # 1. Overview
        res = await self._call("/atlas/overview")
        self.assertEqual(200, res.status_code)
        self.assertTrue(res.payload["success"])
        data = {k: v for k, v in res.payload.items() if k != "success"}
        self.assertTrue(set(data.keys()).issubset(set(page_api_module.ATLAS_OVERVIEW_FIELDS)))
        self.assertEqual(3, data["embedding_count"])
        self.assertTrue(data["using_cached_embeddings"])

        # 2. Vector space + scope/bot isolation + compact & known_revision 304 short-circuit
        vs_all = await self._call("/atlas/vector-space", args={"mode": "manifold", "compact": "1"})
        self.assertEqual(200, vs_all.status_code)
        self.assertEqual(3, vs_all.payload["count"])
        self.assertNotIn("px", vs_all.payload["columns"])
        self.assertIn("perf_tier", vs_all.payload)
        vs_data = {k: v for k, v in vs_all.payload.items() if k != "success"}
        self.assertTrue(set(vs_data.keys()).issubset(set(page_api_module.ATLAS_VECTOR_SPACE_FIELDS)))

        vs_304 = await self._call(
            "/atlas/vector-space",
            args={"mode": "manifold", "compact": "1", "known_revision": str(vs_all.payload["revision"])},
        )
        self.assertEqual(200, vs_304.status_code)
        self.assertTrue(vs_304.payload["not_modified"])
        self.assertNotIn("columns", vs_304.payload)

        vs_priv = await self._call("/atlas/vector-space", args={"scope": "private", "bot_id": "bot1"})
        self.assertEqual(200, vs_priv.status_code)
        self.assertEqual(2, vs_priv.payload["count"])
        self.assertNotIn("m_2", vs_priv.payload["columns"]["id"])

        # 3. Graph macro + known_revision 304 + cue filtering toggle
        g_default = await self._call("/atlas/graph", args={"tier": "macro"})
        self.assertEqual(200, g_default.status_code)
        g_data = {k: v for k, v in g_default.payload.items() if k != "success"}
        self.assertTrue(set(g_data.keys()).issubset(set(page_api_module.ATLAS_GRAPH_FIELDS)))
        self.assertNotIn("ncue", {n["id"] for n in g_data["nodes"]})

        g_304 = await self._call(
            "/atlas/graph",
            args={"tier": "macro", "known_revision": str(g_data["revision"])},
        )
        self.assertEqual(200, g_304.status_code)
        self.assertTrue(g_304.payload["not_modified"])
        self.assertNotIn("nodes", g_304.payload)

        g_full_cues = await self._call(
            "/atlas/graph", args={"tier": "full", "min_degree": "0", "include_cues": "1"}
        )
        self.assertEqual(200, g_full_cues.status_code)
        self.assertIn("ncue", {n["id"] for n in g_full_cues.payload["nodes"]})

        # 4. Ego validation & query
        ego_bad = await self._call("/atlas/ego")
        self.assertEqual(400, ego_bad.status_code)

        ego_ok = await self._call("/atlas/ego", args={"person_id": "u0", "hops": "1"})
        self.assertEqual(200, ego_ok.status_code)
        self.assertIn("nt1", {n["id"] for n in ego_ok.payload["nodes"]})

        # 5. Probe validation & offline FTS fallback
        probe_bad = await self._call("/atlas/probe")
        self.assertEqual(400, probe_bad.status_code)

        probe_ok = await self._call("/atlas/probe", args={"q": "钢琴", "top_k": "5"})
        self.assertEqual(200, probe_ok.status_code)
        p_data = probe_ok.payload
        self.assertEqual("fts_fallback", p_data["mode"])
        self.assertGreaterEqual(len(p_data["hits"]), 1)

        # 6. Preview
        prev = await self._call("/atlas/preview", args={"ids": "m_0,m_2"})
        self.assertEqual(200, prev.status_code)
        self.assertIn("m_0", prev.payload["items"])
        self.assertIn("m_2", prev.payload["items"])

    async def test_atlas_rebuild_enforces_csrf_in_browser_context(self) -> None:
        blocked = await self._call(
            "/atlas/rebuild",
            method="POST",
            payload={"clear_cache": True},
            headers=BROWSER_HEADERS,
        )
        self.assertEqual(403, blocked.status_code)
        self.assertEqual("csrf_required", blocked.payload["error"])

        csrf_res = await self._call("/ui/csrf", method="GET", headers=BROWSER_HEADERS)
        token = csrf_res.payload["token"]
        allowed = await self._call(
            "/atlas/rebuild",
            method="POST",
            payload={"clear_cache": True},
            headers={**BROWSER_HEADERS, "X-CSRF-Token": token},
        )
        self.assertEqual(200, allowed.status_code)
        self.assertTrue(allowed.payload["rebuilt"])


if __name__ == "__main__":
    unittest.main()

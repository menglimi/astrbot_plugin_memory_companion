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
        self.addCleanup(self._close_atlas_sidecar)

    def _close_atlas_sidecar(self) -> None:
        cached = getattr(self.api, "_atlas_service_cache", None)
        if cached is not None and hasattr(cached[1], "shutdown"):
            cached[1].shutdown()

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

    async def test_performance_tuning_updates_atlas_policy_and_invalidates_cache_immediately(self) -> None:
        from astrbot_plugin_memory_companion.core.performance_tuning import (
            build_performance_config_updates,
            detect_host_hardware,
            resolve_performance_plan,
        )

        hw = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)
        raw_cfg: dict = {"retrieval": {"embedding_enabled": False}}

        async def _get_snapshot():
            return resolve_performance_plan(raw_cfg, hardware=hw).to_api_payload()

        async def _apply_tuning(**kwargs):
            updated, plan = build_performance_config_updates(raw_cfg, hardware=hw, **kwargs)
            raw_cfg.clear()
            raw_cfg.update(updated)
            return plan.to_api_payload(hot_reload={"read_pool_generation": 2})

        self.plugin.service.config.raw = raw_cfg
        self.plugin.service.performance_plan = lambda: resolve_performance_plan(raw_cfg, hardware=hw)
        self.plugin.service.get_performance_tuning_snapshot = _get_snapshot
        self.plugin.service.apply_performance_tuning = _apply_tuning

        # 1. GET /performance/tuning includes the "atlas" group & all 7 atlas.* params
        get_res = await self._call("/performance/tuning", method="GET")
        self.assertEqual(200, get_res.status_code)
        tuning = get_res.payload["tuning"]
        group_ids = [g["id"] for g in tuning["groups"]]
        self.assertIn("atlas", group_ids)
        atlas_keys = {p["key"] for p in tuning["params"] if p["group"] == "atlas"}
        self.assertEqual(
            {
                "atlas.perf_tier",
                "atlas.max_vector_points",
                "atlas.max_clusters",
                "atlas.core_graph_max_nodes",
                "atlas.full_graph_max_nodes",
                "atlas.cache_ttl_seconds",
                "atlas.background_prewarm_enabled",
            },
            atlas_keys,
        )

        # Warm Atlas overview and verify POST /performance/tuning invalidates live Atlas cache immediately
        ov_before = await self._call("/atlas/overview")
        self.assertEqual(200, ov_before.status_code)
        atlas_inst = self.api._atlas_service()
        atlas_inst._vector_mem["stale_key"] = (1, {}, None, 0.0)

        post_res = await self._call(
            "/performance/tuning",
            method="POST",
            payload={
                "profile": "balanced",
                "overrides": {
                    "atlas.perf_tier": "turbo",
                    "atlas.max_vector_points": 16500,
                    "atlas.max_clusters": 12,
                    "atlas.background_prewarm_enabled": False,
                },
            },
        )
        self.assertEqual(200, post_res.status_code)
        self.assertEqual({}, atlas_inst._vector_mem, "POST /performance/tuning must invalidate Atlas in-memory cache")

        ov_after = await self._call("/atlas/overview")
        self.assertEqual(200, ov_after.status_code)
        pt = ov_after.payload["perf_tier"]
        self.assertEqual("turbo", pt["effective_tier"])
        self.assertEqual("turbo", pt["atlas_perf_tier"])
        self.assertEqual(16500, pt["max_stars"])
        self.assertEqual(12, pt["max_clusters"])
        self.assertEqual("on_demand", pt["prewarm_policy"])
        self.assertFalse(pt["background_prewarm_enabled"])

    async def test_atlas_module_update_reconciles_overrides_and_known_policy_guards_not_modified(self) -> None:
        from core.performance_tuning import (
            build_performance_config_updates,
            detect_host_hardware,
            resolve_performance_plan,
        )

        hw = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)
        raw_cfg, _ = build_performance_config_updates(
            {"retrieval": {"embedding_enabled": False}},
            profile="balanced",
            hardware=hw,
        )
        self.plugin.service.config.raw = raw_cfg
        self.plugin.service.performance_plan = lambda: resolve_performance_plan(raw_cfg, hardware=hw)

        def _write_cfg(sections: dict) -> None:
            for k, v in sections.items():
                raw_cfg[k] = v

        self.api._write_plugin_config = _write_cfg  # type: ignore[method-assign]

        # 1. Warm balanced vector & graph endpoints first and capture balanced policy fingerprint
        vs_bal = await self._call("/atlas/vector-space", args={"mode": "manifold", "compact": "1", "allow_stale": "1"})
        g_bal = await self._call("/atlas/graph", args={"tier": "macro", "allow_stale": "1"})
        self.assertEqual(200, vs_bal.status_code)
        self.assertEqual(200, g_bal.status_code)
        fp_bal = vs_bal.payload["perf_tier"]["policy_fingerprint"]
        rev_v = int(vs_bal.payload["revision"])
        rev_g = int(g_bal.payload["revision"])

        # 2. Switch via POST /config/module/update (module="atlas"): perf_tier="eco" + explicit prewarm=True + out-of-range stars
        mod_payload = {
            "module": "atlas",
            "values": {
                "perf_tier": "eco",
                "max_vector_points": 999999,
                "background_prewarm_enabled": True,
            },
        }
        mod_payload["confirm"] = self.api._expected_confirmation("/config/module/update", mod_payload)[0]
        mod_res = await self._call(
            "/config/module/update",
            method="POST",
            payload=mod_payload,
        )
        self.assertEqual(200, mod_res.status_code)

        # Verify performance.applied_atlas_tier & overrides stay 100% consistent (background_prewarm_enabled NOT trapped to False!)
        self.assertEqual("eco", raw_cfg["performance"]["applied_atlas_tier"])
        self.assertIs(True, raw_cfg["performance"]["overrides"].get("atlas.background_prewarm_enabled"))
        plan_after = resolve_performance_plan(raw_cfg, hardware=hw)
        self.assertEqual("eco", plan_after.effective_atlas_tier)
        self.assertIs(True, plan_after.atlas_background_prewarm_enabled)
        self.assertEqual(50000, plan_after.atlas_max_vector_points)
        self.assertEqual("eco", plan_after.overrides.get("atlas.perf_tier"))
        self.assertIs(True, plan_after.overrides.get("atlas.background_prewarm_enabled"))

        ov_after = await self._call("/atlas/overview")
        self.assertEqual(200, ov_after.status_code)
        fp_eco = ov_after.payload["perf_tier"]["policy_fingerprint"]
        self.assertEqual("eco", ov_after.payload["perf_tier"]["effective_tier"])
        self.assertIs(True, ov_after.payload["perf_tier"]["background_prewarm_enabled"])
        self.assertEqual(50000, ov_after.payload["perf_tier"]["max_stars"])
        self.assertNotEqual(fp_bal, fp_eco)

        # 3. Warm new eco snapshots, then simulate stale IndexedDB client sending old balanced known_policy + same revision
        await self._call("/atlas/vector-space", args={"mode": "manifold", "compact": "1", "allow_stale": "1"})
        await self._call("/atlas/graph", args={"tier": "macro", "allow_stale": "1"})

        vs_stale_client = await self._call(
            "/atlas/vector-space",
            args={
                "mode": "manifold",
                "compact": "1",
                "allow_stale": "1",
                "known_revision": str(rev_v),
                "known_policy": fp_bal,
            },
        )
        self.assertEqual(200, vs_stale_client.status_code)
        self.assertFalse(vs_stale_client.payload["not_modified"])
        self.assertEqual(fp_eco, vs_stale_client.payload["perf_tier"]["policy_fingerprint"])

        g_stale_client = await self._call(
            "/atlas/graph",
            args={
                "tier": "macro",
                "allow_stale": "1",
                "known_revision": str(rev_g),
                "known_policy": fp_bal,
            },
        )
        self.assertEqual(200, g_stale_client.status_code)
        self.assertFalse(g_stale_client.payload["not_modified"])
        self.assertEqual(fp_eco, g_stale_client.payload["perf_tier"]["policy_fingerprint"])

        # Matching known_policy still gets fast not_modified=True
        vs_fresh_client = await self._call(
            "/atlas/vector-space",
            args={
                "mode": "manifold",
                "compact": "1",
                "allow_stale": "1",
                "known_revision": str(rev_v),
                "known_policy": fp_eco,
            },
        )
        self.assertTrue(vs_fresh_client.payload["not_modified"])
        g_fresh_client = await self._call(
            "/atlas/graph",
            args={
                "tier": "macro",
                "allow_stale": "1",
                "known_revision": str(rev_g),
                "known_policy": fp_eco,
            },
        )
        self.assertTrue(g_fresh_client.payload["not_modified"])

    async def test_http_gzip_compression_precompressed_wire_cache_compact_graph_and_lazy_preview(self) -> None:
        import gzip
        import json
        import math

        # Seed enough memories & knowledge graph nodes/edges so JSON responses exceed 16KB
        with self.store._lock, self.store._conn:
            for idx in range(180):
                mid = f"m_gz_{idx:03d}"
                c_idx = idx % 3
                vec = [
                    (1.0 if c_idx * 2 <= j < (c_idx + 1) * 2 else 0.02) + 0.01 * math.sin((idx + 1) * (j + 1))
                    for j in range(8)
                ]
                rec = MemoryRecord(
                    id=mid,
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id=f"ug_{idx % 8}", name=f"成员{idx % 8}"),
                    object=EntityRef.bot_self("bot1"),
                    owner_bot_id="bot1",
                    scope="private",
                    platform="qq",
                    session_id=f"qq:FriendMessage:ug_{idx % 8}",
                    group_id="",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    durability="normal",
                    importance=0.65,
                    tags=["钢琴" if c_idx == 0 else ("咖啡" if c_idx == 1 else "摄影")],
                    content=f"这是一段用于验证页面接口透明 Gzip 压缩与预压缩缓存流式直出的测试记忆条目编号 {idx:03d}",
                    occurred_at="2026-06-12T08:00:00+00:00",
                    created_at="2026-06-12T08:00:00+00:00",
                )
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "prov1", memory_embedding_text_hash(rec), 8, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )
            for idx in range(60):
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                    "VALUES(?, 'topic', ?, ?, 'private', 0.85)",
                    (f"nt_gz_{idx}", f"top_gz_{idx}", f"图谱主题节点_{idx:02d}"),
                )
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, source_memory_id, evidence, confidence) "
                    "VALUES(?, 'np1', ?, 'about_topic', 'private', ?, ?, 0.88)",
                    (
                        f"ke_gz_{idx}",
                        f"nt_gz_{idx}",
                        f"m_gz_{idx:03d}",
                        f"用于测试图谱压缩与懒加载证据详情的长段证据摘要文本编号_{idx:02d}_" + ("测试证据" * 8),
                    ),
                )

        async def _extract_bytes(resp) -> bytes:
            if hasattr(resp, "get_data"):
                return await resp.get_data()
            if hasattr(resp, "body"):
                return bytes(resp.body)
            return bytes(getattr(resp, "data", b""))

        # 1. Small response (<16KB) stays uncompressed even when client sends Accept-Encoding: gzip
        ov_res = await self._call("/atlas/overview", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(200, ov_res.status_code)
        self.assertNotEqual("gzip", ov_res.headers.get("Content-Encoding"))
        self.assertTrue(ov_res.payload["success"])

        # 2. Client opting out (gzip;q=0) gets plain uncompressed response even >16KB
        plain_vs = await self._call("/atlas/vector-space", headers={"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(200, plain_vs.status_code)
        self.assertNotEqual("gzip", plain_vs.headers.get("Content-Encoding"))
        self.assertEqual(183, plain_vs.payload["count"])

        # 3. Large >16KB response with Accept-Encoding: gzip compresses transparently & populates http_wire_cache
        gz_vs_1 = await self._call("/atlas/vector-space", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(200, gz_vs_1.status_code)
        self.assertEqual("gzip", gz_vs_1.headers.get("Content-Encoding"))
        self.assertEqual("Accept-Encoding", gz_vs_1.headers.get("Vary"))
        vs_gz_bytes_1 = await _extract_bytes(gz_vs_1)
        vs_raw_1 = gzip.decompress(vs_gz_bytes_1)
        self.assertGreater(len(vs_raw_1), page_api_module.HTTP_GZIP_MIN_BYTES)
        self.assertLess(len(vs_gz_bytes_1), len(vs_raw_1) * 0.5)
        vs_doc_1 = json.loads(vs_raw_1.decode("utf-8"))
        self.assertTrue(vs_doc_1["success"])
        self.assertEqual(183, vs_doc_1["count"])

        gz_g_1 = await self._call(
            "/atlas/graph",
            args={"tier": "full", "min_degree": "0"},
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(200, gz_g_1.status_code)
        self.assertEqual("gzip", gz_g_1.headers.get("Content-Encoding"))
        g_doc_1 = json.loads(gzip.decompress(await _extract_bytes(gz_g_1)).decode("utf-8"))
        self.assertTrue(g_doc_1["success"])
        self.assertTrue(all("is_backbone" in e for e in g_doc_1["edges"]))

        # 4. Cold PluginPageApi instance streams pre-compressed gzip bytes straight from atlas_cache.db
        #    with ZERO zlib.decompress / json.loads of full snapshot blobs!
        self._close_atlas_sidecar()
        cold_api = PluginPageApi(self.plugin)
        self.addCleanup(lambda: cold_api._atlas_service_cache[1].shutdown() if cold_api._atlas_service_cache else None)
        cold_specs = {path: handler for path, handler, _m, _d in cold_api._route_specs()}

        async def _call_cold(route: str, *, args=None, headers=None):
            guarded = cold_api._wrap_route(route, cold_specs[route])
            req = _make_request(args=args, method="GET", headers=headers)
            with (
                patch.object(page_api_module, "request", req),
                patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
            ):
                return await guarded()

        cold_atlas = cold_api._atlas_service()
        with (
            patch.object(
                cold_atlas._sidecar,
                "get_latest_vector_entry",
                side_effect=AssertionError("wire cache hit must NOT decompress/json-parse vector snapshot"),
            ),
            patch.object(
                cold_atlas._sidecar,
                "get_latest_graph_entry",
                side_effect=AssertionError("wire cache hit must NOT decompress/json-parse graph snapshot"),
            ),
        ):
            gz_vs_hit = await _call_cold("/atlas/vector-space", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(200, gz_vs_hit.status_code)
            self.assertEqual("gzip", gz_vs_hit.headers.get("Content-Encoding"))
            self.assertEqual("hit", gz_vs_hit.headers.get("X-Atlas-Wire-Cache"))
            vs_hit_doc = json.loads(gzip.decompress(await _extract_bytes(gz_vs_hit)).decode("utf-8"))
            self.assertTrue(vs_hit_doc["cache_hit"])
            self.assertEqual(183, vs_hit_doc["count"])

            gz_g_hit = await _call_cold(
                "/atlas/graph",
                args={"tier": "full", "min_degree": "0"},
                headers={"Accept-Encoding": "gzip"},
            )
            self.assertEqual(200, gz_g_hit.status_code)
            self.assertEqual("gzip", gz_g_hit.headers.get("Content-Encoding"))
            self.assertEqual("hit", gz_g_hit.headers.get("X-Atlas-Wire-Cache"))
            g_hit_doc = json.loads(gzip.decompress(await _extract_bytes(gz_g_hit)).decode("utf-8"))
            self.assertTrue(g_hit_doc["cache_hit"])
            self.assertGreaterEqual(len(g_hit_doc["edges"]), 60)

        # 5. Compact columnar graph endpoint + lazy /atlas/preview edge evidence contract
        g_cmp = await self._call("/atlas/graph", args={"tier": "full", "min_degree": "0", "compact": "1"})
        self.assertEqual(200, g_cmp.status_code)
        g_cmp_data = {k: v for k, v in g_cmp.payload.items() if k != "success"}
        self.assertTrue(set(g_cmp_data.keys()).issubset(set(page_api_module.ATLAS_GRAPH_FIELDS)))
        self.assertTrue(g_cmp_data["compact"])
        self.assertIn("node_columns", g_cmp_data)
        self.assertIn("edge_columns", g_cmp_data)

        prev_edge = await self._call("/atlas/preview", args={"edge_ids": "ke_gz_0,ke_gz_1"})
        self.assertEqual(200, prev_edge.status_code)
        prev_data = {k: v for k, v in prev_edge.payload.items() if k != "success"}
        self.assertTrue(set(prev_data.keys()).issubset(set(page_api_module.ATLAS_PREVIEW_FIELDS)))
        self.assertIn("ke_gz_0", prev_data["edges"])
        self.assertIn("测试证据", prev_data["edges"]["ke_gz_0"]["evidence"])

    async def test_gzip_json_response_prefers_starlette_when_quart_is_absent(self) -> None:
        import gzip
        import json
        import os
        import subprocess

        class _FakeStarletteResponse:
            def __init__(self, *, content: bytes, status_code: int, media_type: str, headers: dict[str, str]):
                self.body = content
                self.status_code = status_code
                self.media_type = media_type
                self.headers = dict(headers)

        payload_raw = json.dumps({"success": True, "blob": "A" * 20000}).encode("utf-8")
        gz_bytes = gzip.compress(payload_raw, compresslevel=5)

        # 1. Direct unit test: StarletteResponse is preferred even when quart is absent
        with (
            patch.object(page_api_module, "QuartResponse", None),
            patch.object(page_api_module, "StarletteResponse", _FakeStarletteResponse),
        ):
            resp = PluginPageApi._gzip_json_response(gz_bytes, cache_status="hit")
            self.assertIsInstance(resp, _FakeStarletteResponse)
            self.assertEqual(200, resp.status_code)
            self.assertEqual("gzip", resp.headers.get("Content-Encoding"))
            self.assertEqual("Accept-Encoding", resp.headers.get("Vary"))
            self.assertEqual("hit", resp.headers.get("X-Atlas-Wire-Cache"))
            self.assertEqual("application/json; charset=utf-8", resp.media_type)
            self.assertEqual(payload_raw, gzip.decompress(resp.body))

        # 2. Subprocess hard-blocking quart: verifies AstrBot 4.30+ FastAPI host returns real HTTP 200 gzip response
        script = r"""
import asyncio, gzip, importlib, json, sys
from pathlib import Path
from types import SimpleNamespace

sys.modules["quart"] = None
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from tests.package_bootstrap import bootstrap_package
bootstrap_package()

page_api_mod = importlib.import_module("astrbot_plugin_memory_companion.page_api")
assert page_api_mod.QuartResponse is None
assert page_api_mod._quart_request is None

big_payload = {"items": [{"id": f"m_{i}", "text": "x" * 120} for i in range(250)]}
req = SimpleNamespace(args={}, method="GET", headers={"Accept-Encoding": "gzip, deflate"})
orig_req = page_api_mod.request
page_api_mod.request = req
try:
    resp = page_api_mod.PluginPageApi._ok(big_payload)
finally:
    page_api_mod.request = orig_req

assert resp.status_code == 200
assert resp.headers.get("Content-Encoding") == "gzip" or resp.headers.get("content-encoding") == "gzip"
if page_api_mod.StarletteResponse is not None:
    assert isinstance(resp, page_api_mod.StarletteResponse)
raw = gzip.decompress(resp.body)
doc = json.loads(raw.decode("utf-8"))
assert doc["success"] is True and len(doc["items"]) == 250
print("QUART_FREE_GZIP_OK")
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
        self.assertIn("QUART_FREE_GZIP_OK", proc.stdout)

    async def test_gzip_json_response_never_returns_starlette_under_quart_coexistence(self) -> None:
        import os
        import subprocess

        script = r"""
import asyncio, gzip, importlib, json, sys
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

assert isinstance(page_api_mod.request, page_api_mod._WebRequestProxy)
assert not hasattr(page_api_mod, "_RawBytesResponse")

async def _run():
    app = Quart(__name__)
    raw_json = json.dumps({"success": True, "blob": "Z" * 24000}).encode("utf-8")
    gz_bytes = gzip.compress(raw_json, compresslevel=5)

    async with app.test_request_context(
        "/api/plug/astrbot_plugin_memory_companion/page/atlas/vector-space",
        headers={"Accept-Encoding": "gzip, deflate"},
    ):
        with (
            patch.object(page_api_mod, "astrbot_web_request", None),
            patch.object(page_api_mod, "astrbot_json_response", None),
        ):
            assert page_api_mod._is_fastapi_host() is False
            resp = PluginPageApi._gzip_json_response(gz_bytes, cache_status="hit")
            assert isinstance(resp, RealQuartResponse), type(resp)
            assert not isinstance(resp, RealStarletteResponse)
            assert resp.headers.get("Content-Encoding") == "gzip"
            assert resp.headers.get("X-Atlas-Wire-Cache") == "hit"
            made = await app.make_response(resp)
            assert made.status_code == 200
            assert json.loads(gzip.decompress(await made.get_data()).decode("utf-8"))["success"] is True

asyncio.run(_run())
print("ATLAS_QUART_COEXIST_OK")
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
        self.assertIn("ATLAS_QUART_COEXIST_OK", proc.stdout)

    async def test_atlas_api_bot_filter_exposes_attributed_and_unembedded_capsules_with_isolation(self) -> None:
        with self.store._lock, self.store._conn:
            cap_unemb = MemoryRecord(
                id="cap_api_bot1_unemb",
                memory_type="event",
                subject=EntityRef(kind="user", id="u0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="",
                scope="unknown",
                platform="qq",
                session_id="qq:FriendMessage:u0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="durable",
                importance=0.82,
                tags=["京都"],
                metadata={"bot_id": "bot1", "scope": "private", "geo_city": "京都"},
                content="京都塔夜景愿望清单打卡",
                occurred_at="2026-06-11T10:00:00+00:00",
                created_at="2026-06-11T10:00:00+00:00",
            )
            self.store._insert_memory_sync(cap_unemb, _commit=False)

            cap_bot2 = MemoryRecord(
                id="cap_api_bot2_unemb",
                memory_type="event",
                subject=EntityRef(kind="user", id="u2", name="用户2"),
                object=EntityRef.bot_self("bot2"),
                owner_bot_id="bot2",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u2",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="normal",
                importance=0.6,
                tags=["京都"],
                content="Bot2 独立胶囊记忆",
                occurred_at="2026-06-11T10:05:00+00:00",
                created_at="2026-06-11T10:05:00+00:00",
            )
            self.store._insert_memory_sync(cap_bot2, _commit=False)

        vs_b1 = await self._call(
            "/atlas/vector-space",
            args={"scope": "private", "bot_id": "bot1", "allow_stale": "0"},
        )
        self.assertEqual(200, vs_b1.status_code)
        b1_ids = set(vs_b1.payload["columns"]["id"])
        self.assertEqual({"m_0", "m_1", "cap_api_bot1_unemb"}, b1_ids)
        self.assertNotIn("cap_api_bot2_unemb", b1_ids)
        self.assertNotIn("m_2", b1_ids)
        vs_b1_data = {k: v for k, v in vs_b1.payload.items() if k != "success"}
        self.assertTrue(set(vs_b1_data.keys()).issubset(set(page_api_module.ATLAS_VECTOR_SPACE_FIELDS)))

        vs_b2 = await self._call(
            "/atlas/vector-space",
            args={"bot_id": "bot2", "allow_stale": "0"},
        )
        self.assertEqual(200, vs_b2.status_code)
        self.assertEqual({"m_2", "cap_api_bot2_unemb"}, set(vs_b2.payload["columns"]["id"]))


if __name__ == "__main__":
    unittest.main()

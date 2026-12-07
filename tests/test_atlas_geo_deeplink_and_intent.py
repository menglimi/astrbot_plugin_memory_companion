"""Regression tests for Atlas geo_index/geo_name_index and 120s pending Atlas intent handoff."""
from __future__ import annotations

import importlib
import sys
import tempfile
import time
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

from astrbot_plugin_memory_companion.core.atlas_intent import (
    PendingAtlasIntentStore,
    build_geo_indexes,
    merge_geo_indexes_incremental,
    normalize_geo_name_key,
)
from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord
from astrbot_plugin_memory_companion.core.store import MemoryStore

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


class AtlasGeoIndexAndIntentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name)
        self.store = MemoryStore(self.data_dir / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self._seed_memories()

        self.service = SimpleNamespace(
            store=self.store,
            data_dir=str(self.data_dir),
            config=SimpleNamespace(
                raw={"retrieval": {"embedding_enabled": False}},
                bool=lambda key, default=False: False if key == "retrieval.embedding_enabled" else default,
                int=lambda key, default=0: default,
                get=lambda key, default=None: default,
            ),
        )
        self.bridge = MemoryCompanionBridge(self.service)
        self.plugin = SimpleNamespace(service=self.service, memory_companion=self.bridge)
        self.api = PluginPageApi(self.plugin)
        self.addCleanup(self._close_atlas_sidecar)

    def _close_atlas_sidecar(self) -> None:
        cached = getattr(self.api, "_atlas_service_cache", None)
        if cached is not None and hasattr(cached[1], "shutdown"):
            cached[1].shutdown()

    def _seed_memories(self) -> None:
        records = [
            MemoryRecord(
                id="mem_harbor_1",
                scope="private",
                session_id="default:FriendMessage:u1",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                memory_type="event",
                content="傍晚在音乐室练完曲子后一起泡了热茶。",
                durability="durable",
                importance=0.82,
                salience=0.80,
                subject=EntityRef(kind="user", id="u1", name="小海"),
                metadata={
                    "geo_place_id": "place_starport_apt_01",
                    "geo_place_name": "星港公寓",
                    "geo_city": "星港市",
                    "geo_room_name": "音乐室",
                },
            ),
            MemoryRecord(
                id="mem_harbor_2",
                scope="private",
                session_id="default:FriendMessage:u1",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                memory_type="event",
                content="窗台雨声里聊了很久关于未来旅行的计划。",
                durability="normal",
                importance=0.71,
                salience=0.70,
                subject=EntityRef(kind="user", id="u1", name="小海"),
                metadata={
                    "geo_place_id": "place_starport_apt_01",
                    "geo_place_name": "星港公寓",
                    "geo_city": "星港市",
                },
            ),
            MemoryRecord(
                id="mem_harbor_text_only",
                scope="private",
                session_id="default:FriendMessage:u1",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                memory_type="fact",
                content="提到很喜欢星港公寓楼下那家面包店的牛角包。",
                durability="normal",
                importance=0.65,
                salience=0.64,
                subject=EntityRef(kind="user", id="u1", name="小海"),
                metadata={},
            ),
            MemoryRecord(
                id="mem_harbor_archived",
                scope="private",
                session_id="default:FriendMessage:u1",
                visibility="private_pair",
                memory_type="event",
                content="旧归档记录：星港公寓翻新。",
                durability="short",
                lifecycle="archived",
                validity_status="archived",
                importance=0.30,
                salience=0.25,
                subject=EntityRef(kind="user", id="u1", name="小海"),
                metadata={
                    "geo_place_id": "place_starport_apt_01",
                    "geo_place_name": "星港公寓",
                },
            ),
            MemoryRecord(
                id="mem_other_place",
                scope="private",
                session_id="default:FriendMessage:u1",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                memory_type="event",
                content="周末在湖边散步看了日落。",
                durability="normal",
                importance=0.60,
                salience=0.58,
                subject=EntityRef(kind="user", id="u1", name="小海"),
                metadata={
                    "geo_place_id": "place_lake_02",
                    "geo_place_name": "镜月湖",
                    "geo_city": "清溪市",
                },
            ),
        ]
        with self.store._lock, self.store._conn:
            for rec in records:
                self.store._insert_memory_sync(rec, _commit=False)

    def test_pure_geo_index_builders_and_incremental_merge(self) -> None:
        assert normalize_geo_name_key(" 「星港  公寓」 ") == "星港 公寓"
        meta = {
            "m1": {"geo_place_id": "p1", "geo_place_name": "星港公寓", "geo_city": "星港市", "geo_hints": ["音乐室"]},
            "m2": {"geo_place_id": "p1", "geo_place_name": "星港公寓", "geo_city": "星港市"},
            "m3": {"geo_place_id": "p2", "geo_place_name": "镜月湖", "geo_city": "清溪市"},
        }
        geo_idx, name_idx = build_geo_indexes(["m1", "m2", "m3"], meta)
        assert geo_idx == {"p1": ["m1", "m2"], "p2": ["m3"]}
        assert name_idx["星港公寓"] == ["m1", "m2"]
        assert name_idx["星港市"] == ["m1", "m2"]
        assert name_idx["音乐室"] == ["m1"]
        assert name_idx["镜月湖"] == ["m3"]

        # Incremental merge drops m2, keeps m1 & m3, adds m4
        meta_new = dict(meta)
        meta_new["m4"] = {"geo_place_id": "p1", "geo_place_name": "星港公寓", "geo_city": "星港市"}
        merged_geo, merged_name = merge_geo_indexes_incremental(
            geo_idx, name_idx, {"m1", "m3"}, ["m4"], meta_new
        )
        assert merged_geo == {"p1": ["m1", "m4"], "p2": ["m3"]}
        assert merged_name["星港公寓"] == ["m1", "m4"]

    async def test_vector_space_exposes_geo_index_and_geo_name_index(self) -> None:
        req = _make_request(args={"mode": "manifold"}, headers=BROWSER_HEADERS)
        with patch.object(page_api_module, "request", req), patch.object(page_api_module, "jsonify", _fake_jsonify):
            resp = await self.api.atlas_vector_space()
        assert resp.status_code == 200
        body = resp.payload
        assert body["success"] is True
        geo_idx = body["geo_index"]
        name_idx = body["geo_name_index"]
        assert set(geo_idx["place_starport_apt_01"]) == {"mem_harbor_1", "mem_harbor_2"}
        assert "mem_harbor_archived" not in geo_idx["place_starport_apt_01"]
        assert set(name_idx["星港公寓"]) == {"mem_harbor_1", "mem_harbor_2"}
        assert name_idx["镜月湖"] == ["mem_other_place"]
        assert "音乐室" in name_idx and name_idx["音乐室"] == ["mem_harbor_1"]

    async def test_legacy_cached_vector_space_auto_backfills_geo_indexes(self) -> None:
        atlas = self.api._atlas_service()
        first = await atlas.get_vector_space(mode="manifold")
        assert "place_starport_apt_01" in first["geo_index"]

        # Simulate pre-upgrade cached payload lacking geo_index/geo_name_index
        with atlas._mem_lock:
            for k, (rev, payload, basis, updated_at) in list(atlas._vector_mem.items()):
                stripped = dict(payload)
                stripped.pop("geo_index", None)
                stripped.pop("geo_name_index", None)
                atlas._vector_mem[k] = (rev, stripped, basis, updated_at)

        second = await atlas.get_vector_space(mode="manifold")
        assert set(second["geo_index"]["place_starport_apt_01"]) == {"mem_harbor_1", "mem_harbor_2"}
        assert set(second["geo_name_index"]["星港公寓"]) == {"mem_harbor_1", "mem_harbor_2"}

    async def test_bridge_pending_intent_stage_peek_consume_and_http_endpoint(self) -> None:
        assert "/atlas/pending-intent" in page_api_module.UI_READ_ENDPOINTS
        assert "/atlas/pending-intent" in page_api_module.ENDPOINT_FIELD_CONTRACT
        assert "geo_index" in page_api_module.ATLAS_VECTOR_SPACE_FIELDS
        assert "geo_name_index" in page_api_module.ATLAS_VECTOR_SPACE_FIELDS

        # Empty target is rejected cleanly without crashing
        empty_res = self.bridge.set_pending_atlas_intent({})
        assert empty_res["ok"] is False
        assert empty_res["installed"] is True
        assert empty_res["matched_count"] == 0

        # Stage intent via bridge (same-process duck-type contract with companion plugin)
        staged = self.bridge.set_pending_atlas_intent(
            {
                "geo_place_id": "place_starport_apt_01",
                "place_name": "星港公寓",
                "world_id": "world_main",
                "view": "inspect",  # legacy inspect must be auto-upgraded to atlas for geo target
                "dim": "3d",
            },
            ttl_seconds=120.0,
        )
        assert staged["ok"] is True
        assert staged["installed"] is True
        # Matches mem_harbor_1 + mem_harbor_2 (geo metadata) + mem_harbor_text_only (content mentions 星港公寓);
        # excludes archived mem_harbor_archived!
        assert staged["matched_count"] == 3
        assert staged["view"] == "atlas"
        assert staged["dim"] == "3d"

        # HTTP peek=1 reads WITHOUT consuming (used by index.html / people.html trampoline)
        req_peek = _make_request(args={"peek": "1"}, headers=BROWSER_HEADERS)
        with patch.object(page_api_module, "request", req_peek), patch.object(page_api_module, "jsonify", _fake_jsonify):
            peek_resp = await self.api.atlas_pending_intent()
        assert peek_resp.status_code == 200
        assert peek_resp.payload["pending"] is True
        assert peek_resp.payload["intent"]["geo_place_id"] == "place_starport_apt_01"
        assert peek_resp.payload["intent"]["place_name"] == "星港公寓"

        # HTTP consume returns and atomically clears
        req_consume = _make_request(args={}, headers=BROWSER_HEADERS)
        with patch.object(page_api_module, "request", req_consume), patch.object(page_api_module, "jsonify", _fake_jsonify):
            consume_resp = await self.api.atlas_pending_intent()
        assert consume_resp.status_code == 200
        assert consume_resp.payload["pending"] is True
        assert consume_resp.payload["intent"]["intent_id"] == staged["intent_id"]

        # Second consume sees nothing pending
        with patch.object(page_api_module, "request", req_consume), patch.object(page_api_module, "jsonify", _fake_jsonify):
            second_resp = await self.api.atlas_pending_intent()
        assert second_resp.status_code == 200
        assert second_resp.payload["pending"] is False
        assert second_resp.payload["intent"] is None

    def test_pending_intent_ttl_expiry(self) -> None:
        intent_store = PendingAtlasIntentStore()
        res = intent_store.set_intent({"geo_place_id": "place_x", "place_name": "晴空塔"}, ttl_seconds=5.0)
        assert res["ok"] is True
        # Force monotonic expiry
        intent_store._expires_mono = time.monotonic() - 1.0
        assert intent_store.peek_intent() is None
        assert intent_store.consume_intent() is None


if __name__ == "__main__":
    unittest.main()

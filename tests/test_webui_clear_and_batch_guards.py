from __future__ import annotations

import asyncio
from collections import namedtuple
import importlib
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET", headers={})
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

service_mod = importlib.import_module("astrbot_plugin_memory_companion.core.service")
store_mod = importlib.import_module("astrbot_plugin_memory_companion.core.store")
page_api_mod = importlib.import_module("astrbot_plugin_memory_companion.page_api")

MemoryCompanionService = service_mod.MemoryCompanionService
MemoryStore = store_mod.MemoryStore
PluginPageApi = page_api_mod.PluginPageApi


def _make_api(service: object) -> PluginPageApi:
    api = PluginPageApi.__new__(PluginPageApi)
    api.plugin = SimpleNamespace(service=service)
    api._ok = lambda payload: (payload, 200)  # type: ignore[method-assign]
    api._err = lambda message, status=500, extra=None: (  # type: ignore[method-assign]
        {"success": False, "error": message, **(extra or {})},
        status,
    )
    return api


@pytest.mark.asyncio
async def test_memories_batch_invalidates_store_caches_on_mutation() -> None:
    invalidate_calls: list[str] = []

    class FakeStore:
        async def update_memory_lifecycle(self, mid: str, lifecycle: str) -> bool:
            return mid == "m1"

        async def update_memory_payload(self, mid: str, **_kwargs) -> bool:
            return mid == "m1"

        async def delete_memory(self, mid: str) -> bool:
            return mid == "m1"

        def invalidate_registered_caches(self, *, reason: str = "") -> dict[str, int]:
            invalidate_calls.append(reason)
            return {"cleared": 1}

    api = _make_api(SimpleNamespace(store=FakeStore()))

    api._json = AsyncMock(return_value={"action": "archive", "ids": ["m1", "missing"]})
    resp, code = await api.memories_batch()
    assert code == 200
    assert resp["succeeded"] == 1
    assert resp["failed"] == 1

    api._json = AsyncMock(return_value={"action": "set_importance", "ids": ["m1"], "importance": 0.8})
    resp, code = await api.memories_batch()
    assert code == 200
    assert resp["succeeded"] == 1

    api._json = AsyncMock(
        return_value={"action": "delete", "ids": ["m1"], "confirm_delete": True, "confirm_count": 1}
    )
    resp, code = await api.memories_batch()
    assert code == 200
    assert resp["succeeded"] == 1

    api._json = AsyncMock(return_value={"action": "archive", "ids": ["missing"]})
    resp, code = await api.memories_batch()
    assert code == 200
    assert resp["succeeded"] == 0

    assert invalidate_calls == [
        "memories_batch_archive",
        "memories_batch_set_importance",
        "memories_batch_delete",
    ]


@pytest.mark.asyncio
async def test_clear_all_returns_409_when_another_clear_is_inflight() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    clear_calls = 0

    service = MemoryCompanionService.__new__(MemoryCompanionService)

    async def slow_clear() -> dict[str, object]:
        nonlocal clear_calls
        clear_calls += 1
        started.set()
        await release.wait()
        return {"backup": "ok.db", "deleted": {"memories": 3}}

    service.clear_all_memory_data = slow_clear  # type: ignore[method-assign]
    api = _make_api(service)
    api._json = AsyncMock(return_value={"confirm": "CLEAR:all"})

    first_task = asyncio.create_task(api.clear_all())
    await started.wait()

    resp2, code2 = await api.clear_all()
    assert code2 == 409
    assert resp2["success"] is False
    assert "已有清空任务正在执行" in resp2["error"]

    release.set()
    resp1, code1 = await first_task
    assert code1 == 200
    assert clear_calls == 1


@pytest.mark.asyncio
async def test_clear_all_fails_fast_with_400_when_disk_space_insufficient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    store.initialize()
    try:
        assert db_path.is_file()
        assert db_path.stat().st_size > 0

        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        monkeypatch.setattr(
            store_mod.shutil,
            "disk_usage",
            lambda _p: DiskUsage(total=100 * 1024 * 1024, used=99 * 1024 * 1024, free=1024 * 1024),
        )

        with pytest.raises(ValueError, match="磁盘剩余空间不足"):
            store._clear_all_memory_data_sync()

        service = MemoryCompanionService.__new__(MemoryCompanionService)

        async def _clear_via_store():
            return await store.clear_all_memory_data()

        service.clear_all_memory_data = _clear_via_store  # type: ignore[method-assign]
        api = _make_api(service)
        api._json = AsyncMock(return_value={"confirm": "CLEAR:all"})
        resp, code = await api.clear_all()
        assert code == 400
        assert resp["success"] is False
        assert "磁盘剩余空间不足" in resp["error"]
    finally:
        store.close()

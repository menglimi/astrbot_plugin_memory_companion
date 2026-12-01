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
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class LegacyDirtyGroupNameBackfillTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"mode": "basic"}},
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_dry_run_and_apply_clean_legacy_group_names_safely(self) -> None:
        service = self.make_service()
        store = service.store
        dirty = "Group ID: 200001 Name: 测试主群 Avatar: N/A Owner ID: N/A"
        clean_other = "普通正常群名"

        await store.upsert_identity(
            platform="onebot_qq",
            entity=EntityRef(kind="group", id="200001", name="测试主群"),
        )
        # Backfill must be exercised against a legacy dirty row because current writes
        # sanitize new group names before storing them.
        with store._lock, store._transaction_sync():
            store._conn.execute(
                "UPDATE identities SET display_name=? WHERE entity_id='200001'",
                (dirty,),
            )
        await store.upsert_identity(
            platform="onebot_qq",
            entity=EntityRef(kind="group", id="200002", name=clean_other),
        )
        await store.insert_memory(
            MemoryRecord(
                id="m-dirty-1",
                memory_type="stable_fact",
                subject=EntityRef.bot_self("900001"),
                object=EntityRef(kind="group", id="200001", name=dirty),
                scope="group",
                session_id="onebot_qq:GroupMessage:200001",
                group_id="200001",
                visibility="group_public",
                lifecycle="stable_memory",
                content="群内测试记录",
                occurred_at="2026-10-01T00:00:00+00:00",
            )
        )
        await store.upsert_relationship(
            subject=EntityRef(kind="user", id="100001", name="测试用户甲"),
            object=EntityRef(kind="group", id="200001", name=dirty),
            relation_type="member_of_group",
            scope="group",
            session_id="onebot_qq:GroupMessage:200001",
            group_id="200001",
        )

        api = PluginPageApi(SimpleNamespace(service=service))

        # 1. Dry-run preview touches zero rows
        with patch.object(api, "_json", AsyncMock(return_value={"dry_run": True})), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            dry = await api.repair_group_names()
        self.assertEqual(200, dry.status_code)
        d = dry.json["data"]
        self.assertTrue(d["dry_run"])
        self.assertFalse(d["applied"])
        self.assertEqual(3, d["total_candidates"])
        self.assertEqual({"identities": 1, "memories": 1, "relationship_edges": 1}, d["by_table"])
        self.assertEqual("测试主群", d["samples"][0]["after"])

        # Confirm DB untouched
        row_before = store._conn.execute(
            "SELECT display_name FROM identities WHERE entity_id='200001'"
        ).fetchone()
        self.assertEqual(dirty, row_before["display_name"])

        # 2. Apply with auto-backup; response exposes basename only (no raw absolute server path)
        with patch.object(api, "_json", AsyncMock(return_value={"dry_run": False, "backup": True})), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            applied = await api.repair_group_names()
        self.assertEqual(200, applied.status_code)
        res = applied.json["data"]
        self.assertTrue(res["applied"])
        self.assertEqual(3, res["updated_total"])
        self.assertNotIn("backup_path", res)
        backup_file = res.get("backup_file") or ""
        self.assertTrue(backup_file)
        self.assertNotIn("/", backup_file)
        self.assertNotIn("\\", backup_file)
        self.assertNotIn(":", backup_file)

        # Verify all 3 tables cleaned & clean group untouched
        self.assertEqual(
            "测试主群",
            store._conn.execute("SELECT display_name FROM identities WHERE entity_id='200001'").fetchone()[0],
        )
        self.assertEqual(
            clean_other,
            store._conn.execute("SELECT display_name FROM identities WHERE entity_id='200002'").fetchone()[0],
        )
        self.assertEqual(
            "测试主群",
            store._conn.execute("SELECT object_name FROM memories WHERE id='m-dirty-1'").fetchone()[0],
        )
        self.assertEqual(
            "测试主群",
            store._conn.execute("SELECT object_name FROM relationship_edges WHERE object_id='200001'").fetchone()[0],
        )

        # 3. Idempotent second apply run finds 0 candidates and skips creating redundant backups
        with patch.object(store, "backup_async", AsyncMock()) as mock_backup, patch.object(
            api, "_json", AsyncMock(return_value={"dry_run": False, "backup": True})
        ), patch.object(page_api_module, "jsonify", _fake_jsonify):
            second = await api.repair_group_names()
        self.assertEqual(200, second.status_code)
        sec = second.json["data"]
        self.assertFalse(sec["applied"])
        self.assertEqual(0, sec["total_candidates"])
        self.assertEqual(0, sec["updated_total"])
        self.assertNotIn("backup_file", sec)
        mock_backup.assert_not_called()


if __name__ == "__main__":
    unittest.main()

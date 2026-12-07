# -*- coding: utf-8 -*-
"""Regression tests for archive FTS cleanup and bridge-safe CSRF error payload."""
from __future__ import annotations

import importlib
import json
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

bootstrap_package()

if "quart" not in sys.modules:
    quart_stub = types.ModuleType("quart")
    quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    quart_stub.request = SimpleNamespace(args={}, method="GET", headers={})
    quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = quart_stub

from astrbot_plugin_memory_companion.core.store import MemoryStore

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload


def _insert_mem(
    store: MemoryStore,
    memory_id: str,
    *,
    lifecycle: str,
    review_status: str = "approved",
    content: str = "测试记忆正文",
    created_at: str = "2025-01-01T00:00:00+00:00",
    valid_to: str = "",
) -> int:
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO memories(
                id, memory_type, subject_kind, subject_id, subject_name,
                scope, session_id, platform, visibility, lifecycle, validity_status,
                review_status, content, evidence, owner_bot_id, source_plugin,
                metadata, tags, durability, created_at, updated_at, occurred_at, valid_to
            ) VALUES(
                ?, 'fact', 'user', 'u1', '用户',
                'private', 's1', 'aiocqhttp', 'private', ?, 'active',
                ?, ?, '', 'bot1', 'memory_companion',
                '{}', '[]', 'normal', ?, ?, ?, ?
            )
            """,
            (memory_id, lifecycle, review_status, content, created_at, created_at, created_at, valid_to),
        )
        row = store._conn.execute(
            "SELECT rowid AS _fts_rowid, * FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        store._upsert_memory_fts_row(row)
        store._conn.commit()
        return int(row["_fts_rowid"])


class ArchiveFtsCleanupAndCsrfTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "memory_companion.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _fts_rowids(self) -> set[int]:
        with self.store._lock:
            return {
                int(r[0])
                for r in self.store._conn.execute("SELECT rowid FROM memory_fts").fetchall()
            }

    async def test_all_three_archive_paths_delete_memory_fts_rows(self) -> None:
        keep_rid = _insert_mem(
            self.store,
            "m_keep_active",
            lifecycle="stable_memory",
            review_status="approved",
            content="持续保留的活跃记忆",
            created_at="2026-12-01T00:00:00+00:00",
        )
        raw_rid = _insert_mem(
            self.store,
            "m_raw_old",
            lifecycle="raw_event",
            review_status="approved",
            content="过期原始事件记忆",
            created_at="2025-01-01T00:00:00+00:00",
        )
        cand_rid = _insert_mem(
            self.store,
            "m_cand_expired",
            lifecycle="short_term_candidate",
            review_status="pending",
            content="过期候选待审记忆",
            created_at="2025-01-01T00:00:00+00:00",
            valid_to="2025-01-02T00:00:00+00:00",
        )
        stale_rid = _insert_mem(
            self.store,
            "m_stale_pending",
            lifecycle="short_term_candidate",
            review_status="pending",
            content="超时队列待审记忆",
            created_at="2025-02-01T00:00:00+00:00",
        )
        with self.store._lock:
            self.store._conn.execute(
                """
                INSERT INTO review_queue(id, memory_id, reason, status, created_at, updated_at)
                VALUES('rq_stale_1', 'm_stale_pending', 'low_confidence', 'pending',
                       '2025-02-01T00:00:00+00:00', '2025-02-01T00:00:00+00:00')
                """
            )
            self.store._conn.commit()

        self.assertEqual({keep_rid, raw_rid, cand_rid, stale_rid}, self._fts_rowids())

        # Path 1: archive_raw_events_older_than
        n1 = await self.store.archive_raw_events_older_than("2025-06-01T00:00:00+00:00", limit=100)
        self.assertEqual(1, n1)
        self.assertNotIn(raw_rid, self._fts_rowids())
        self.assertIn(keep_rid, self._fts_rowids())

        # Path 2: archive_expired_pending_candidates
        n2 = await self.store.archive_expired_pending_candidates("2025-01-15T00:00:00+00:00", limit=100)
        self.assertEqual(1, n2)
        self.assertNotIn(cand_rid, self._fts_rowids())
        self.assertIn(keep_rid, self._fts_rowids())

        # Path 3: archive_stale_pending_memories
        n3 = await self.store.archive_stale_pending_memories("2025-06-01T00:00:00+00:00", limit=100)
        self.assertEqual(1, n3)
        self.assertNotIn(stale_rid, self._fts_rowids())
        self.assertEqual({keep_rid}, self._fts_rowids())

    def test_csrf_required_response_preserves_code_in_message_for_iframe_bridge(self) -> None:
        with patch.object(page_api_module, "jsonify", side_effect=_FakeResp):
            resp = PluginPageApi._csrf_required_response()
        self.assertEqual(403, resp.status_code)
        self.assertEqual("csrf_required", resp.payload["error"])
        self.assertIn("csrf_required", resp.payload["message"])
        self.assertIn("CSRF", resp.payload["message"])


if __name__ == "__main__":
    unittest.main()

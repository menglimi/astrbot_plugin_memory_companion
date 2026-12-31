from __future__ import annotations

import importlib
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = types.SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.microscope_remediation import (
    classify_remediation,
)
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi
UI_READ_ENDPOINTS = page_api_module.UI_READ_ENDPOINTS
UI_WRITE_ENDPOINTS = page_api_module.UI_WRITE_ENDPOINTS


class _CaseInsensitiveHeaders(dict):
    def get(self, key, default=None):
        if key in self:
            return super().get(key, default)
        target = str(key).lower()
        for k, v in self.items():
            if str(k).lower() == target:
                return v
        return default


class _FakeResponse:
    """Minimal jsonify stand-in so tests run identically with or without Quart installed."""

    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload

    async def get_json(self):
        return self.payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class MicroscopeBlockedDrilldownAndRemediationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self._tmp.name)
        self.cfg = {
            "retrieval": {"mode": "basic", "embedding_enabled": False},
            "visibility": {
                "allow_self_timeline_everywhere": True,
                "allow_group_public_in_private": False,
                "enable_acl_rules": True,
                "hide_pending_review": True,
            },
            "scope_control": {
                "private_recall_enabled": True,
                "group_recall_enabled": True,
                "private_topology_enabled": True,
                "group_topology_enabled": True,
            },
            "context_orchestration": {"enabled": True},
            "memory_tools": {"enable_query_progress": False},
        }
        self.service = MemoryCompanionService(
            context=None,
            config=self.cfg,
            plugin_root=ROOT,
            data_dir=self.data_dir,
        )
        self.api = PluginPageApi(
            types.SimpleNamespace(service=self.service, context=None, config=self.cfg)
        )

    async def asyncTearDown(self) -> None:
        try:
            self.service.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _post(
        self,
        path: str,
        route_fn,
        payload: dict,
        *,
        headers: dict | None = None,
    ) -> tuple[int, dict]:
        fake_req = types.SimpleNamespace(
            args={},
            method="POST",
            path=path,
            headers=_CaseInsensitiveHeaders(headers or {}),
            remote_addr="127.0.0.1",
            get_json=AsyncMock(return_value=payload),
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            resp = await route_fn()
        if isinstance(resp, tuple):
            resp_obj, status = resp[0], int(resp[1])
        else:
            resp_obj, status = resp, int(getattr(resp, "status_code", 200))
        data = await resp_obj.get_json()
        return status, data

    async def _seed(self, record: MemoryRecord) -> MemoryRecord:
        record.ensure_defaults()
        await self.service.store.insert_memory(record)
        return record

    async def test_filter_visible_candidates_respects_admin_read_all(self) -> None:
        owned = MemoryRecord(
            id="mem_admin_bot_owned",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id="u_alpha", name="Alpha"),
            scope="private",
            session_id="qq:private:u_alpha",
            platform="onebot_qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="Alpha prefers pour-over Ethiopian coffee in the morning.",
            importance=0.88,
            owner_bot_id="bot_alpha",
            metadata={"owner_bot_id": "bot_alpha", "persona_id": "persona_alpha"},
        ).ensure_defaults()

        ctx = SessionContext(scope="unknown", platform="webchat", bot_id="", persona_id="")
        admin_engine = RetrievalEngine(
            self.service.store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
        )
        visible, blocked = await admin_engine.filter_visible_candidates([owned], ctx)
        self.assertEqual([item.memory.id for item in visible], ["mem_admin_bot_owned"])
        self.assertEqual(blocked, [])

        non_admin_engine = RetrievalEngine(
            self.service.store,
            VisibilityPolicy(admin_read_all=False, enable_acl_rules=True),
            retrieval_mode="basic",
        )
        visible_non_admin, blocked_non_admin = await non_admin_engine.filter_visible_candidates([owned], ctx)
        self.assertEqual(visible_non_admin, [])
        self.assertEqual(len(blocked_non_admin), 1)
        self.assertIn(blocked_non_admin[0]["rule_code"], {"other_platform", "owner_bot_context_missing"})

    async def test_blocked_items_drilldown_pagination_filter_and_2200_item_speed(self) -> None:
        past_iso = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
        await self._seed(
            MemoryRecord(
                id="mem_exp_01",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_100", name="Alice"),
                scope="private",
                session_id="qq:private:u_100",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                valid_to=past_iso,
                content="Alice collects mechanical fountain pens and ink bottles.",
                importance=0.85,
                owner_bot_id="bot_one",
            )
        )
        await self._seed(
            MemoryRecord(
                id="mem_bot_only_01",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_100", name="Alice"),
                scope="private",
                session_id="qq:private:u_100",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="Alice enjoys nocturnal astronomy and star maps.",
                importance=0.82,
                owner_bot_id="bot_one",
                metadata={"owner_bot_id": "bot_one", "persona_id": "luna"},
            )
        )
        await self._seed(
            MemoryRecord(
                id="mem_profile_missing_01",
                memory_type="user_profile",
                subject=EntityRef(kind="user", id="u_100", name="Alice"),
                scope="private",
                session_id="qq:private:u_100",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="Alice prefers quiet acoustic guitar music.",
                importance=0.80,
                metadata={"extractor": "rule_profile_v1", "profile_dimension": "preference"},
            )
        )

        # Admin mode: bot-owned memory must NOT be blocked by owner_bot_context_missing,
        # while validity=expired and profile_state_missing ARE indexed and drillable.
        status, data = await self._post(
            "/search",
            self.api.search,
            {"query": "Alice fountain pens acoustic guitar", "context_mode": "all", "top_k": 8},
        )
        self.assertEqual(status, 200)
        search_id = data["search_id"]
        self.assertTrue(search_id.startswith("ms_"))
        self.assertNotIn("owner_bot_context_missing", data["blocked_index_counts"])
        self.assertGreaterEqual(data["blocked_index_counts"].get("validity=expired", 0), 1)
        self.assertGreaterEqual(data["blocked_index_counts"].get("profile_state_missing", 0), 1)

        agg = next(b for b in data["blocked"] if b.get("rule_code") == "prefiltered_out_of_search_range")
        bd_by_code = {row["code"]: row for row in agg["breakdown"]}
        self.assertTrue(bd_by_code["validity=expired"]["drillable"])
        self.assertEqual(bd_by_code["validity=expired"]["remediation_category"], "lifecycle")
        self.assertTrue(bd_by_code["profile_state_missing"]["drillable"])

        # Drill down into validity=expired bucket
        drill_status, drill_data = await self._post(
            "/search/blocked-items",
            self.api.search_blocked_items,
            {"search_id": search_id, "rule_code": "validity=expired", "offset": 0, "limit": 10},
        )
        self.assertEqual(drill_status, 200)
        self.assertFalse(drill_data["expired_snapshot"])
        self.assertEqual([item["id"] for item in drill_data["items"]], ["mem_exp_01"])
        self.assertEqual(drill_data["items"][0]["remediation_category"], "lifecycle")
        action_kinds = [a["kind"] for a in drill_data["items"][0]["suggested_actions"]]
        self.assertIn("reactivate", action_kinds)

        # Expired snapshot graceful handling
        miss_status, miss_data = await self._post(
            "/search/blocked-items",
            self.api.search_blocked_items,
            {"search_id": "ms_nonexistent", "rule_code": "validity=expired", "offset": 0, "limit": 10},
        )
        self.assertEqual(miss_status, 200)
        self.assertTrue(miss_data["expired_snapshot"])

        # Performance gate: 2,200 excluded entries in one bucket paginate in < 50ms.
        synthetic_entries = [
            {"id": "mem_exp_01" if i == 42 else f"mem_missing_{i}", "reason": "owner_bot_context_missing", "stage": "lifecycle"}
            for i in range(2200)
        ]
        big_sid = self.api._store_blocked_snapshot(
            query="perf_check",
            blocked_index={"owner_bot_context_missing": synthetic_entries},
            search_context={"mode": "session"},
        )
        t0 = time.perf_counter()
        page_status, page_data = await self._post(
            "/search/blocked-items",
            self.api.search_blocked_items,
            {"search_id": big_sid, "rule_code": "owner_bot_context_missing", "offset": 40, "limit": 15},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(page_status, 200)
        self.assertEqual(page_data["total"], 2200)
        self.assertTrue(page_data["has_more"])
        self.assertEqual([item["id"] for item in page_data["items"]], ["mem_exp_01"])
        self.assertLess(elapsed_ms, 50.0, f"Paginated drill-down took {elapsed_ms:.2f}ms (budget <50ms)")

        # Keyword filter q narrows directly to matching record
        filter_status, filter_data = await self._post(
            "/search/blocked-items",
            self.api.search_blocked_items,
            {"search_id": big_sid, "rule_code": "owner_bot_context_missing", "offset": 0, "limit": 15, "q": "fountain pens"},
        )
        self.assertEqual(filter_status, 200)
        self.assertEqual(filter_data["matched_total"], 1)
        self.assertEqual(filter_data["items"][0]["id"], "mem_exp_01")

    async def test_remediate_reactivate_closes_pending_review_queue_row(self) -> None:
        await self._seed(
            MemoryRecord(
                id="mem_react_pending_01",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_react", name="Dana"),
                scope="private",
                session_id="qq:private:u_react",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="short_term_candidate",
                review_status="pending",
                content="Dana collects vintage vinyl records.",
                importance=0.80,
            )
        )
        now = datetime.now(timezone.utc).isoformat()
        with self.service.store._lock:
            self.service.store._conn.execute(
                "INSERT INTO review_queue(id, memory_id, reason, status, created_at, updated_at) "
                "VALUES (?, ?, 'pending_review', 'pending', ?, ?)",
                ("review_react_pending_01", "mem_react_pending_01", now, now),
            )
            self.service.store._conn.commit()

        st, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_react_pending_01", "action": "reactivate"},
        )

        self.assertEqual(st, 200)
        with self.service.store._lock:
            row = self.service.store._conn.execute(
                "SELECT status FROM review_queue WHERE memory_id=?",
                ("mem_react_pending_01",),
            ).fetchone()
        self.assertEqual("auto", row["status"])

    async def test_remediate_reactivate_moves_excluded_to_selected_and_reverts_cleanly(self) -> None:
        past_iso = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        await self._seed(
            MemoryRecord(
                id="mem_fix_exp",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_200", name="Bob"),
                scope="private",
                session_id="qq:private:u_200",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                valid_to=past_iso,
                content="Bob practices watercolor landscape painting every Sunday.",
                importance=0.86,
            )
        )
        await self._seed(
            MemoryRecord(
                id="mem_fix_prof",
                memory_type="user_profile",
                subject=EntityRef(kind="user", id="u_200", name="Bob"),
                scope="private",
                session_id="qq:private:u_200",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="Bob loves watercolor sketchbooks and cedar pencils.",
                importance=0.84,
                metadata={"extractor": "rule_profile_v1", "profile_dimension": "preference"},
            )
        )

        # Before remediation: both are blocked
        st_before, before_data = await self._post(
            "/search",
            self.api.search,
            {
                "query": "Bob watercolor painting sketchbooks",
                "context_mode": "all",
                "top_k": 8,
                "focus_memory_id": "mem_fix_exp",
            },
        )
        self.assertEqual(st_before, 200)
        self.assertEqual([r["id"] for r in before_data["results"]], [])
        self.assertEqual(before_data["focus_status"]["outcome"], "blocked")
        self.assertEqual(before_data["focus_status"]["rule_code"], "validity=expired")

        # Remediate both via POST /memory/remediate
        st_exp, rem_exp = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_fix_exp", "action": "reactivate", "reason_code": "validity=expired"},
        )
        self.assertEqual(st_exp, 200)
        prev_exp = rem_exp["previous_state"]
        self.assertEqual(prev_exp["valid_to"], past_iso)

        st_prof, rem_prof = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_fix_prof", "action": "reactivate", "reason_code": "profile_state_missing"},
        )
        self.assertEqual(st_prof, 200)
        prev_prof = rem_prof["previous_state"]

        # Re-run simulation: both move from Excluded -> Selected immediately (cache invalidated!)
        st_after, after_data = await self._post(
            "/search",
            self.api.search,
            {
                "query": "Bob watercolor painting sketchbooks",
                "context_mode": "all",
                "top_k": 8,
                "focus_memory_id": "mem_fix_exp",
            },
        )
        self.assertEqual(st_after, 200)
        hit_ids = {r["id"] for r in after_data["results"]}
        self.assertIn("mem_fix_exp", hit_ids)
        self.assertIn("mem_fix_prof", hit_ids)
        self.assertEqual(after_data["focus_status"]["outcome"], "hit")

        # Revert both and verify original excluded state is restored bit-for-bit
        st_rev1, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_fix_exp", "action": "revert", "previous_state": prev_exp},
        )
        self.assertEqual(st_rev1, 200)
        st_rev2, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_fix_prof", "action": "revert", "previous_state": prev_prof},
        )
        self.assertEqual(st_rev2, 200)

        st_reverted, reverted = await self._post(
            "/search",
            self.api.search,
            {
                "query": "Bob watercolor painting sketchbooks",
                "context_mode": "all",
                "top_k": 8,
                "focus_memory_id": "mem_fix_exp",
            },
        )
        self.assertEqual(st_reverted, 200)
        self.assertEqual(reverted["results"], [])
        self.assertEqual(reverted["focus_status"]["outcome"], "blocked")

    async def test_remediate_promote_important_allow_direct_mention_and_open_loop_renewal(self) -> None:
        old_created = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        await self._seed(
            MemoryRecord(
                id="mem_open_loop_old",
                memory_type="open_loop",
                subject=EntityRef(kind="user", id="u_300", name="Carol"),
                scope="private",
                session_id="qq:private:u_300",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="open_loop",
                content="Carol promised to share the hiking trail map next weekend.",
                importance=0.55,
                created_at=old_created,
                occurred_at=old_created,
            )
        )
        await self._seed(
            MemoryRecord(
                id="mem_restricted_01",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_300", name="Carol"),
                scope="private",
                session_id="qq:private:u_300",
                platform="onebot_qq",
                visibility="internal",
                sayability="indirect",
                lifecycle="stable_memory",
                sensitivity="restricted",
                content="Carol is planning a surprise concert trip.",
                importance=0.45,
                salience=0.40,
                durability="normal",
                metadata={"mention_policy": "avoid_unless_asked"},
            )
        )

        # Open loop reactivation renews valid_to into the future
        st_ol, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_open_loop_old", "action": "reactivate"},
        )
        self.assertEqual(st_ol, 200)
        refreshed_ol = await self.service.store.get_memory("mem_open_loop_old")
        self.assertTrue(bool(refreshed_ol.valid_to))

        # Promote important sets pinned + >= 0.90 importance/salience + no_decay + clears expired valid_to
        expired_pin_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        await self._seed(
            MemoryRecord(
                id="mem_expired_for_pin",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_300", name="Carol"),
                scope="private",
                session_id="qq:FriendMessage:u_300",
                platform="onebot_qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                valid_to=expired_pin_ts,
                content="Carol prefers green oolong tea in winter.",
                importance=0.50,
            )
        )
        st_pin_exp, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_expired_for_pin", "action": "promote_important"},
        )
        self.assertEqual(st_pin_exp, 200)
        promoted_exp = await self.service.store.get_memory("mem_expired_for_pin")
        self.assertEqual(promoted_exp.durability, "pinned")
        self.assertEqual(promoted_exp.validity_status, "active")
        self.assertEqual(promoted_exp.valid_to, "")

        st_pin, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_restricted_01", "action": "promote_important"},
        )
        self.assertEqual(st_pin, 200)
        pinned = await self.service.store.get_memory("mem_restricted_01")
        self.assertEqual(pinned.durability, "pinned")
        self.assertGreaterEqual(pinned.importance, 0.90)
        self.assertGreaterEqual(pinned.salience, 0.90)
        self.assertEqual(pinned.metadata.get("decay_mode"), "no_decay")
        self.assertEqual(pinned.metadata.get("memory_tier"), "important")

        # Allow direct mention clears restricted sensitivity & avoid_unless_asked & upgrades sayability
        st_mention, _ = await self._post(
            "/memory/remediate",
            self.api.memory_remediate,
            {"id": "mem_restricted_01", "action": "allow_direct_mention"},
        )
        self.assertEqual(st_mention, 200)
        relaxed = await self.service.store.get_memory("mem_restricted_01")
        self.assertEqual(relaxed.sayability, "direct")
        self.assertEqual(relaxed.sensitivity, "private")
        self.assertEqual(relaxed.visibility, "private_pair")
        self.assertEqual(relaxed.metadata.get("mention_policy"), "direct")

    async def test_remediate_csrf_guard_and_validation_contracts(self) -> None:
        self.assertIn("/search/blocked-items", UI_READ_ENDPOINTS)
        self.assertIn("/memory/remediate", UI_WRITE_ENDPOINTS)

        st_missing, _ = await self._post("/memory/remediate", self.api.memory_remediate, {"action": "reactivate"})
        self.assertEqual(st_missing, 400)
        st_bad, _ = await self._post("/memory/remediate", self.api.memory_remediate, {"id": "mem_x", "action": "drop_table"})
        self.assertEqual(st_bad, 400)
        st_not_found, _ = await self._post("/memory/remediate", self.api.memory_remediate, {"id": "mem_missing", "action": "reactivate"})
        self.assertEqual(st_not_found, 404)

        # CSRF check via _wrap_route for browser Origin header
        wrapped = self.api._wrap_route("/memory/remediate", self.api.memory_remediate)
        st_csrf, _ = await self._post(
            "/memory/remediate",
            wrapped,
            {"id": "mem_missing", "action": "reactivate"},
            headers={"Origin": "http://localhost:6185"},
        )
        self.assertEqual(st_csrf, 403)

        # Classification coverage for Cat A/B/C
        cat_a = classify_remediation("acl_denied")
        cat_b = classify_remediation("validity=expired")
        cat_c = classify_remediation("slot_capped:self_timeline")
        self.assertEqual(cat_a["category"], "context")
        self.assertIn("open_acl", [a["kind"] for a in cat_a["actions"]])
        self.assertEqual(cat_b["category"], "lifecycle")
        self.assertIn("reactivate", [a["kind"] for a in cat_b["actions"]])
        self.assertEqual(cat_c["category"], "ranking")
        self.assertIn("promote_important", [a["kind"] for a in cat_c["actions"]])
        self.assertIn("open_config", [a["kind"] for a in cat_c["actions"]])


if __name__ == "__main__":
    unittest.main()

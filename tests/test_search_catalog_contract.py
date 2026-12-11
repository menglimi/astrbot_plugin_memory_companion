"""CI Guard Gates 1, 2, 3, and 6 (backend) for unified search catalog & federated search."""
from __future__ import annotations

import importlib
import json
import re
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

from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.performance_tuning import PERFORMANCE_PARAMS
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector

PANEL_DIR = ROOT / "pages" / "记忆面板"
SCHEMA_PATH = ROOT / "_conf_schema.json"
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


def _walk_schema_leaves(schema: dict, *, include_invisible: bool = False) -> list[tuple[str, str, dict, int]]:
    leaves: list[tuple[str, str, dict, int]] = []

    def _visit(mod_id: str, node: dict, prefix: str, depth: int) -> None:
        if not isinstance(node, dict):
            return
        if not include_invisible and node.get("invisible") is True:
            return
        if node.get("type") == "object" and isinstance(node.get("items"), dict):
            for k, child in node["items"].items():
                child_key = f"{prefix}.{k}" if prefix else str(k)
                _visit(mod_id, child, child_key, depth + 1)
            return
        if prefix:
            leaves.append((mod_id, f"{mod_id}.{prefix}", node, depth))

    for mod_id, mod_meta in schema.items():
        if not isinstance(mod_meta, dict):
            continue
        if not include_invisible and mod_meta.get("invisible") is True:
            continue
        items = mod_meta.get("items")
        if isinstance(items, dict):
            for k, child in items.items():
                _visit(mod_id, child, str(k), 1)
    return leaves


class SearchCatalogAndFederatedBackendTests(unittest.IsolatedAsyncioTestCase):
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
            # 1) Projected vector memory + exact ID target
            rec_exact = MemoryRecord(
                id="mem_exact_42",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u_0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="pinned",
                importance=0.92,
                tags=["咖啡", "手冲"],
                content="周末一起去试了手冲咖啡，最喜欢水洗耶加雪菲。",
                occurred_at="2026-06-15T10:00:00+00:00",
                created_at="2026-06-15T10:00:00+00:00",
            )
            self.store._insert_memory_sync(rec_exact, _commit=False)
            vec0 = [1.0, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (rec_exact.id, "prov1", memory_embedding_text_hash(rec_exact), len(vec0), _pack_embedding_vector(vec0), rec_exact.created_at, rec_exact.created_at),
            )

            # 2) Off-canvas memory (NO embedding row) with tag-only keyword
            rec_unprojected = MemoryRecord(
                id="mem_unproj_99",
                memory_type="preference",
                subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u_0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="normal",
                importance=0.85,
                tags=["过敏源", "花生"],
                content="吃火锅时必须避开坚果酱料，严格忌口。",
                occurred_at="2026-06-16T12:00:00+00:00",
                created_at="2026-06-16T12:00:00+00:00",
            )
            self.store._insert_memory_sync(rec_unprojected, _commit=False)

            # 3) External memory with source_plugin
            rec_ext_a = MemoryRecord(
                id="mem_ext_weather",
                memory_type="fact",
                subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="external",
                platform="qq",
                session_id="qq:FriendMessage:u_0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="normal",
                importance=0.6,
                tags=["天气"],
                content="外部天气插件提醒明天带伞。",
                source_plugin="plugin_weather",
                occurred_at="2026-06-17T08:00:00+00:00",
                created_at="2026-06-17T08:00:00+00:00",
            )
            rec_ext_b = MemoryRecord(
                id="mem_ext_notes",
                memory_type="fact",
                subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="external",
                platform="qq",
                session_id="qq:FriendMessage:u_0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="normal",
                importance=0.6,
                tags=["备忘"],
                content="外部笔记插件同步了会议纪要。",
                source_plugin="plugin_notes",
                occurred_at="2026-06-17T09:00:00+00:00",
                created_at="2026-06-17T09:00:00+00:00",
            )
            self.store._insert_memory_sync(rec_ext_a, _commit=False)
            self.store._insert_memory_sync(rec_ext_b, _commit=False)

            # 4) 60 people (>48 pagination cap): 60th person has low weight so would miss page 1
            now_iso = "2026-06-17T10:00:00+00:00"
            for idx in range(60):
                uid = f"u_person_{idx:03d}"
                weight = 90 - idx if idx < 59 else 10
                display = "林深见鹿" if idx == 59 else f"联系人{idx:03d}"
                address = "深鹿" if idx == 59 else ""
                self.store._conn.execute(
                    "INSERT INTO person_weights(bot_id, platform, user_id, weight, base, correction, band, source, confidence, components, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("bot1", "qq", uid, weight, float(weight), 0, "close" if weight >= 45 else "acquaintance", "auto", 1.0, "{}", now_iso, now_iso),
                )
                self.store._conn.execute(
                    "INSERT INTO identities(id, platform, entity_kind, entity_id, display_name, role, aliases, profile, confidence, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"id_{uid}",
                        "qq",
                        "user",
                        uid,
                        display,
                        "user",
                        json.dumps([address] if address else [], ensure_ascii=False),
                        json.dumps({"relation_address": address, "relation_label": "好友" if idx == 59 else "群友"}, ensure_ascii=False),
                        0.9,
                        now_iso,
                        now_iso,
                    ),
                )

            # 5) Knowledge nodes & edges
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('n_piano', 'topic', 'piano', '古典钢琴', 'private', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('n_user0', 'person', 'u_0', '阿哲', 'private', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, source_memory_id, confidence) "
                "VALUES('e_1', 'n_user0', 'n_piano', 'likes', 'private', 'mem_exact_42', 0.9)"
            )

    async def test_gate1_gate2_gate3_search_catalog_ssot_dedup_latency_and_zero_dead_links(self) -> None:
        """Gate 1/2/3: /ui-search-catalog covers 100% schema (with decay-key dedup), 14 atlas defaults, 19 perf params, 0 dead links, <25ms warm cache."""
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(headers=BROWSER_HEADERS)
        ):
            resp1 = await self.api.ui_search_catalog()
            self.assertEqual(resp1.status_code, 200)
            payload = resp1.payload.get("data", resp1.payload)

            # Warm cache timing (<25ms; normally <2ms)
            t0 = time.perf_counter()
            resp2 = await self.api.ui_search_catalog()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(resp2.status_code, 200)
            self.assertLess(elapsed_ms, 25.0, f"Warm /ui-search-catalog cache too slow: {elapsed_ms:.2f}ms")

        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        all_leaves = _walk_schema_leaves(schema, include_invisible=True)
        leaves = _walk_schema_leaves(schema, include_invisible=False)
        invisible_keys = {full_key for _, full_key, meta, _ in all_leaves if meta.get("invisible") is True}
        self.assertGreater(len(leaves), 250)
        self.assertIn("conversation_memory.group_capture_engagement_only", invisible_keys)
        for _, full_key, meta, depth in leaves:
            self.assertLessEqual(depth, 2, f"Schema nesting depth exceeded 2: {full_key}")
            self.assertTrue(str(meta.get("description") or "").strip(), f"Empty description: {full_key}")

        schema_fields = payload["schema_fields"]
        perf_params = payload["performance_params"]
        atlas_defaults = payload["atlas_defaults"]
        views = payload["views"]
        actions = payload["actions"]
        perf_profile = payload["performance_profile"]

        self.assertLessEqual(int(payload.get("schema_max_depth", 99)), 2)

        fields_by_key = {e["key"]: e for e in schema_fields}
        perf_by_key = {e["key"]: e for e in perf_params}
        atlas_def_by_key = {e["key"]: e for e in atlas_defaults}
        actions_by_key = {e["key"]: e for e in actions}
        views_by_key = {e.get("key") or e.get("view_id") or e.get("id"): e for e in views}

        # Gate 1: 100% visible schema leaf coverage accounting for duplicate decay key logical dedup, 0 invisible entries
        for inv_key in sorted(invisible_keys):
            self.assertNotIn(inv_key, fields_by_key, f"invisible:true key must be excluded from /ui-search-catalog: {inv_key}")
            self.assertNotIn(inv_key, payload.get("deduplicated_aliases", {}))

        dedup_map = page_api_module.SCHEMA_DUPLICATE_KEY_CANONICAL_MAP
        for dup_key, canonical_key in dedup_map.items():
            self.assertNotIn(dup_key, fields_by_key, f"Duplicate decay key must be deduplicated in catalog: {dup_key}")
            self.assertIn(canonical_key, fields_by_key, f"Canonical decay key missing: {canonical_key}")
            self.assertIn(dup_key, fields_by_key[canonical_key].get("aliases", []), f"Legacy alias missing on {canonical_key}")
            self.assertEqual(payload["deduplicated_aliases"].get(dup_key), canonical_key)

        for mod_id, full_key, _meta, _depth in leaves:
            expected_key = dedup_map.get(full_key, full_key)
            self.assertIn(expected_key, fields_by_key, f"Schema leaf missing from /ui-search-catalog: {full_key}")
            item = fields_by_key[expected_key]
            self.assertTrue(item.get("title"), f"Missing title for {expected_key}")
            self.assertIn("hot_reload", item)
            expected_protected = self.api._is_protected_config_key(mod_id, full_key.split(".", 1)[1])
            if expected_key == full_key:
                self.assertEqual(
                    bool(item.get("protected")),
                    bool(expected_protected),
                    f"Protected flag mismatch on {full_key}",
                )

        # Gate 2: All 14 ATLAS_DISPLAY_FACTORY_DEFAULTS + all 19 PERFORMANCE_PARAMS + performance.profile + core actions
        self.assertEqual(len(atlas_defaults), len(page_api_module.ATLAS_DISPLAY_FACTORY_DEFAULTS))
        for def_key in page_api_module.ATLAS_DISPLAY_FACTORY_DEFAULTS:
            cat_key = f"atlas_defaults.{def_key}"
            self.assertIn(cat_key, atlas_def_by_key, f"Missing Atlas default setting in catalog: {cat_key}")
            entry = atlas_def_by_key[cat_key]
            self.assertEqual(entry.get("setting"), def_key)
            self.assertTrue(entry.get("title"))
            self.assertTrue(entry.get("aliases"))
            self.assertTrue(entry.get("dom_id"))

        self.assertEqual(len(PERFORMANCE_PARAMS), 19)
        self.assertEqual(len(perf_params), 19)
        for p in PERFORMANCE_PARAMS:
            self.assertIn(p.key, perf_by_key, f"Missing performance param: {p.key}")
            self.assertEqual(perf_by_key[p.key].get("focus_target"), f"param:{p.key}")
            self.assertEqual(fields_by_key[p.key].get("perf_param_key"), p.key)

        self.assertEqual(perf_profile.get("key"), "performance.profile")
        self.assertEqual(perf_profile.get("view_id"), "performance")
        self.assertEqual(perf_profile.get("focus_target"), "perfTierGrid")

        has_readiness_tour = (PANEL_DIR / "companion-tour.js").is_file()
        required_actions = [
            "atlas.defaults",
            "people.merge_legacy_bots",
            "appearance.dark_mode",
            "appearance.density",
            "brand-icon.customize",
            "acl.matrix",
            "acl.window",
            "chatimport.telegram",
            "maintenance.health_clinic",
        ]
        if has_readiness_tour:
            required_actions.extend(["overview.readiness", "overview.tour"])
        for required_action in required_actions:
            self.assertIn(required_action, actions_by_key, f"Missing required core action: {required_action}")
        clinic_action = actions_by_key["maintenance.health_clinic"]
        self.assertIn("6 项只读诊断探针", clinic_action.get("desc", ""))
        self.assertIn("防出戏", clinic_action.get("aliases", ()))
        self.assertIn("一键归档", clinic_action.get("aliases", ()))

        if "recall_gate" in schema:
            self.assertIn("recall_gate.mode", fields_by_key)
        if isinstance(schema.get("portrait"), dict) and "portrait_allow_owner_sensitivity_override" in (
            schema["portrait"].get("items") or {}
        ):
            self.assertIn("portrait.portrait_allow_owner_sensitivity_override", fields_by_key)
        self.assertGreaterEqual(len(views_by_key), 17)

        # Inline controls strictly limited to safe UI preferences only
        expected_inline_controls = {"dark_mode", "density", "atlas_dim_mode"}
        if has_readiness_tour:
            expected_inline_controls.add("readiness_bar")
        self.assertEqual(
            {c["id"] for c in payload["inline_controls"]},
            expected_inline_controls,
        )

        # Verify no stale "12 项底层参数" text in catalog
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("12 项底层参数", serialized)

        # Gate 3: Zero dead links across all catalog entries
        dom_sources = [
            p.read_text(encoding="utf-8")
            for p in sorted(PANEL_DIR.glob("*.js")) + sorted(PANEL_DIR.glob("*.html"))
            if p.name != "search-engine.js"
        ]
        combined_dom = "\n".join(dom_sources)
        real_dom_ids = set(re.findall(r'\bid\s*=\s*["\']([A-Za-z0-9_-]+)["\']', combined_dom))
        real_dom_ids.update(re.findall(r'\b(?:id|action|input)\s*:\s*["\']([A-Za-z0-9_-]+)["\']', combined_dom))
        real_studio_sections = set(re.findall(r'data-studio-section\s*=\s*["\']([A-Za-z0-9_-]+)["\']', combined_dom))

        app_js = (PANEL_DIR / "app.js").read_text(encoding="utf-8")
        defined_views = set(re.findall(r'defineView\(\s*["\']([a-z0-9_-]+)["\']', app_js))
        defined_views.update({"overview", "inspect", "core", "review", "portrait", "botlife", "atlas", "microscope", "synergy", "companion", "external", "chatimport", "migrate", "queue", "quarantine", "processed", "config", "prompts", "performance", "acl", "people"})

        all_routable = list(views) + list(actions) + list(atlas_defaults) + list(perf_params) + [perf_profile]
        for entry in all_routable:
            vid = str(entry.get("view_id") or "")
            if vid:
                self.assertIn(vid, defined_views, f"Dead view_id in {entry['key']}: {vid}")
            ft = str(entry.get("focus_target") or "")
            if not ft:
                continue
            if ft.startswith(("tier:", "group:", "param:", "dim:", "tab:", "focus:")):
                continue
            if ft in {"batch", "brand-icon"}:
                continue
            self.assertTrue(
                ft in real_dom_ids or ft in real_studio_sections,
                f"Dead focus_target in /ui-search-catalog entry {entry['key']}: {ft}",
            )

    async def test_gate6_unified_search_fuzz_exact_id_multiterm_tags_60_people_and_nodes(self) -> None:
        """Gate 6 (backend): /search/unified fuzz safety, #ID exact hit, multi-term AND, tags, >48 people cap, knowledge nodes."""
        fuzz_inputs = [
            "",
            "   ",
            "%_%\\",
            '"*()-:^ AND OR NOT NEAR',
            "'' OR 1=1--",
            "###",
            "@@@",
            "SELECT * FROM memories; --",
        ]
        for q in fuzz_inputs:
            with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
                page_api_module, "request", _make_request(args={"q": q, "limit": "6"}, headers=BROWSER_HEADERS)
            ):
                resp = await self.api.search_unified()
                self.assertEqual(resp.status_code, 200, f"Fuzz query failed: {q!r}")
                self.assertTrue(resp.payload.get("success"))

        # Exact #ID hit (with in_atlas_vector=True)
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(args={"q": "#mem_exact_42", "types": "memory"}, headers=BROWSER_HEADERS)
        ):
            resp = await self.api.search_unified()
            data = resp.payload.get("data", resp.payload)
            self.assertTrue(data["exact_id_hit"])
            self.assertTrue(any(m["id"] == "mem_exact_42" and m["in_atlas_vector"] is True for m in data["memories"]))

        # Multi-term AND query
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(args={"q": "手冲咖啡 耶加雪菲", "types": "memory"}, headers=BROWSER_HEADERS)
        ):
            resp = await self.api.search_unified()
            mems = resp.payload.get("data", resp.payload)["memories"]
            self.assertTrue(any(m["id"] == "mem_exact_42" for m in mems))

        # Tag-only search hitting off-canvas memory (in_atlas_vector=False)
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(args={"q": "花生", "types": "memory"}, headers=BROWSER_HEADERS)
        ):
            resp = await self.api.search_unified()
            mems = resp.payload.get("data", resp.payload)["memories"]
            self.assertTrue(any(m["id"] == "mem_unproj_99" and m["in_atlas_vector"] is False for m in mems))

        # Breaks 48-person pagination cap: 60th person ("林深见鹿" / alias "深鹿")
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(args={"q": "林深见鹿", "types": "person"}, headers=BROWSER_HEADERS)
        ):
            resp = await self.api.search_unified()
            people = resp.payload.get("data", resp.payload)["people"]
            self.assertTrue(any(p["user_id"] == "u_person_059" for p in people), f"60th person not found: {people}")

        # ASCII query supplies people_pinyin_candidates pool for client-side pinyin match
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(args={"q": "lsjl", "types": "person"}, headers=BROWSER_HEADERS)
        ):
            resp = await self.api.search_unified()
            cands = resp.payload.get("data", resp.payload).get("people_pinyin_candidates", [])
            self.assertTrue(any(p["user_id"] == "u_person_059" for p in cands))

        # Knowledge nodes with computed degree
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(args={"q": "古典钢琴", "types": "node"}, headers=BROWSER_HEADERS)
        ):
            resp = await self.api.search_unified()
            nodes = resp.payload.get("data", resp.payload)["nodes"]
            self.assertTrue(any(n["node_id"] == "n_piano" and n["degree"] >= 1 for n in nodes))

    async def test_memories_source_plugin_filter_and_multiterm_tags(self) -> None:
        """/memories filters accurately by source_plugin, tags, #ID, and multi-term AND without SQL/LIKE injection."""
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"scope": "external", "source_plugin": "plugin_weather"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.memories()
            self.assertEqual(resp.status_code, 200)
            items = resp.payload.get("data", resp.payload)["memories"]
            ids = [it["id"] for it in items]
            self.assertEqual(ids, ["mem_ext_weather"])

        # Tags match + #ID strip
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"scope": "all", "q": "#mem_unproj_99"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.memories()
            self.assertEqual(resp.status_code, 200)
            ids = [it["id"] for it in resp.payload.get("data", resp.payload)["memories"]]
            self.assertEqual(ids, ["mem_unproj_99"])

        # Multi-term AND + tag match in /memories
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"scope": "all", "q": "手冲咖啡 耶加雪菲"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.memories()
            self.assertEqual(resp.status_code, 200)
            ids = [it["id"] for it in resp.payload.get("data", resp.payload)["memories"]]
            self.assertEqual(ids, ["mem_exact_42"])

    async def test_atlas_probe_fts_fallback_returns_in_canvas_and_survives_fuzz(self) -> None:
        """Atlas probe uses real memory_fts + #ID fallback, reports in_canvas accurately, and survives FTS5 fuzz."""
        # Seed a second 8D embedding (so 8D count=2 strictly dominates) + a legacy 3D embedding excluded from the 8D canvas
        with self.store._lock, self.store._conn:
            rec_dom_2 = MemoryRecord(
                id="mem_exact_43",
                memory_type="fact",
                subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u_0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="normal",
                importance=0.7,
                tags=["咖啡"],
                content="第二天又去尝试了瑰夏手冲。",
                occurred_at="2026-06-15T12:00:00+00:00",
                created_at="2026-06-15T12:00:00+00:00",
            )
            self.store._insert_memory_sync(rec_dom_2, _commit=False)
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    rec_dom_2.id,
                    "prov1",
                    memory_embedding_text_hash(rec_dom_2),
                    8,
                    _pack_embedding_vector([0.9, 0.2, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0]),
                    rec_dom_2.created_at,
                    rec_dom_2.created_at,
                ),
            )
            rec_legacy_dim = MemoryRecord(
                id="mem_legacy_offcanvas",
                memory_type="fact",
                subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                object=EntityRef.bot_self("bot1"),
                owner_bot_id="bot1",
                scope="private",
                platform="qq",
                session_id="qq:FriendMessage:u_0",
                group_id="",
                visibility="private_pair",
                lifecycle="stable_memory",
                validity_status="active",
                durability="normal",
                importance=0.6,
                tags=["旧维度"],
                content="旧模型3D向量未进入当前主维度画布的记忆。",
                occurred_at="2026-06-14T08:00:00+00:00",
                created_at="2026-06-14T08:00:00+00:00",
            )
            self.store._insert_memory_sync(rec_legacy_dim, _commit=False)
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    rec_legacy_dim.id,
                    "prov1",
                    memory_embedding_text_hash(rec_legacy_dim),
                    3,
                    _pack_embedding_vector([0.5, 0.5, 0.5]),
                    rec_legacy_dim.created_at,
                    rec_legacy_dim.created_at,
                ),
            )

        # Pending-embedding memory is now safely attached to the 3D star sea (in_canvas=True)
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"q": "#mem_unproj_99", "top_k": "5"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.atlas_probe()
            self.assertEqual(resp.status_code, 200)
            hits = resp.payload.get("data", resp.payload)["hits"]
            self.assertTrue(any(h["memory_id"] == "mem_unproj_99" and h["in_canvas"] is True for h in hits), f"hits={hits}")

        # Genuinely off-canvas legacy-dim memory reports in_canvas=False
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"q": "#mem_legacy_offcanvas", "top_k": "5"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.atlas_probe()
            self.assertEqual(resp.status_code, 200)
            hits = resp.payload.get("data", resp.payload)["hits"]
            self.assertTrue(any(h["memory_id"] == "mem_legacy_offcanvas" and h["in_canvas"] is False for h in hits), f"hits={hits}")

        # Projected memory queried by content -> in_canvas: True
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"q": "耶加雪菲", "top_k": "5"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.atlas_probe()
            self.assertEqual(resp.status_code, 200)
            hits = resp.payload.get("data", resp.payload)["hits"]
            self.assertTrue(any(h["memory_id"] == "mem_exact_42" and h["in_canvas"] is True for h in hits), f"hits={hits}")

        # FTS5 operator fuzz never throws 500
        for fuzz in ['"*()-:^ AND OR NOT NEAR', "%_%\\", "((("]:
            with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
                page_api_module,
                "request",
                _make_request(args={"q": fuzz, "top_k": "5"}, headers=BROWSER_HEADERS),
            ):
                resp = await self.api.atlas_probe()
                self.assertEqual(resp.status_code, 200, f"Atlas probe crashed on fuzz {fuzz!r}")

    async def test_p0_16_unified_search_and_atlas_probe_exclude_internal_pending_and_archive_refs(self) -> None:
        """[P0-16] /search/unified and /atlas/probe must unconditionally filter visibility=internal, pending, and is_archive_ref=1."""
        with self.store._lock, self.store._conn:
            for rec in (
                MemoryRecord(
                    id="mem_internal_secret",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                    object=EntityRef.bot_self("bot1"),
                    owner_bot_id="bot1",
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_0",
                    visibility="internal",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="绝密内部词条 p016_secret_tok",
                    tags=["p016_secret_tok"],
                    occurred_at="2026-06-18T10:00:00+00:00",
                    created_at="2026-06-18T10:00:00+00:00",
                ),
                MemoryRecord(
                    id="mem_internal_upper",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                    object=EntityRef.bot_self("bot1"),
                    owner_bot_id="bot1",
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_0",
                    visibility="INTERNAL",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="大写内部词条 p016_secret_tok",
                    occurred_at="2026-06-18T10:01:00+00:00",
                    created_at="2026-06-18T10:01:00+00:00",
                ),
                MemoryRecord(
                    id="mem_archive_stub",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                    object=EntityRef.bot_self("bot1"),
                    owner_bot_id="bot1",
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_0",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="Bot personal archive reference [p016_secret_tok]",
                    occurred_at="2026-06-18T10:02:00+00:00",
                    created_at="2026-06-18T10:02:00+00:00",
                ),
                MemoryRecord(
                    id="mem_pending_secret",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                    object=EntityRef.bot_self("bot1"),
                    owner_bot_id="bot1",
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_0",
                    visibility="private_pair",
                    review_status="pending",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="待复核词条 p016_secret_tok",
                    occurred_at="2026-06-18T10:03:00+00:00",
                    created_at="2026-06-18T10:03:00+00:00",
                ),
                MemoryRecord(
                    id="mem_public_visible",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_0", name="阿哲"),
                    object=EntityRef.bot_self("bot1"),
                    owner_bot_id="bot1",
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_0",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="正常公开词条 p016_secret_tok",
                    occurred_at="2026-06-18T10:04:00+00:00",
                    created_at="2026-06-18T10:04:00+00:00",
                ),
            ):
                self.store._insert_memory_sync(rec, _commit=False)
            archive_flag = self.store._conn.execute(
                "SELECT is_archive_ref FROM memories WHERE id = ?", ("mem_archive_stub",)
            ).fetchone()[0]
            self.assertEqual(int(archive_flag), 1)

        forbidden_ids = {"mem_internal_secret", "mem_internal_upper", "mem_archive_stub", "mem_pending_secret"}

        # 1) Full-text / LIKE search in /search/unified
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"q": "p016_secret_tok", "types": "memory", "limit": "10"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.search_unified()
            mems = resp.payload.get("data", resp.payload)["memories"]
            ids = [m["id"] for m in mems]
            self.assertEqual(ids, ["mem_public_visible"])

        # 2) Direct #ID exact-path lookup in /search/unified must ALSO reject internal/pending/archive_ref
        for fid in sorted(forbidden_ids):
            with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
                page_api_module,
                "request",
                _make_request(args={"q": f"#{fid}", "types": "memory"}, headers=BROWSER_HEADERS),
            ):
                resp = await self.api.search_unified()
                data = resp.payload.get("data", resp.payload)
                self.assertEqual(data["memories"], [], f"Forbidden memory leaked by #ID in /search/unified: {fid}")
                self.assertFalse(data["exact_id_hit"])

        # 3) /atlas/probe FTS & #ID fallback must ALSO reject internal/pending/archive_ref
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(args={"q": "p016_secret_tok", "top_k": "10"}, headers=BROWSER_HEADERS),
        ):
            resp = await self.api.atlas_probe()
            hit_ids = {h["memory_id"] for h in resp.payload.get("data", resp.payload)["hits"]}
            self.assertIn("mem_public_visible", hit_ids)
            self.assertTrue(hit_ids.isdisjoint(forbidden_ids), f"Forbidden memories leaked in /atlas/probe: {hit_ids}")

        for fid in sorted(forbidden_ids):
            with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
                page_api_module,
                "request",
                _make_request(args={"q": f"#{fid}", "top_k": "5"}, headers=BROWSER_HEADERS),
            ):
                resp = await self.api.atlas_probe()
                hit_ids = {h["memory_id"] for h in resp.payload.get("data", resp.payload)["hits"]}
                self.assertNotIn(fid, hit_ids, f"Forbidden memory leaked by #ID in /atlas/probe: {fid}")

        # 4) /ui-search-catalog includes migrate.livingmemory matching search-engine.js
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module,
            "request",
            _make_request(headers=BROWSER_HEADERS),
        ):
            cat_resp = await self.api.ui_search_catalog()
            cat_actions = {a["key"] for a in cat_resp.payload.get("data", cat_resp.payload)["actions"]}
            self.assertIn("migrate.livingmemory", cat_actions)

    async def test_p1_3_unified_search_strict_bot_isolation_cap_id_and_geo_metadata(self) -> None:
        """[P1-3] Ctrl+K unified search: strict bot_id isolation (0 leak to Bot B), __empty__/__all__, cap_ ID, and geo_* metadata."""
        bot_a = "38890001"
        bot_b = "99990002"
        with self.store._lock, self.store._conn:
            records = [
                MemoryRecord(
                    id="cap_kyoto_wish_01",
                    memory_type="event",
                    subject=EntityRef(kind="user", id="u_a", name="主人A"),
                    object=EntityRef.bot_self(bot_a),
                    owner_bot_id=bot_a,
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_a",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="傍晚河边看落日 CROSS_BOT_PROBE_913",
                    tags=["旅行"],
                    metadata={"geo_city": "京都", "geo_place_id": "place_kamo_01"},
                    occurred_at="2026-06-19T10:00:00+00:00",
                    created_at="2026-06-19T10:00:00+00:00",
                ),
                MemoryRecord(
                    id="cap_place_only_02",
                    memory_type="event",
                    subject=EntityRef(kind="user", id="u_a", name="主人A"),
                    object=EntityRef.bot_self(bot_a),
                    owner_bot_id=bot_a,
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_a",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="一起挂了木牌许愿",
                    tags=["心愿"],
                    metadata={"geo_place_name": "清水寺"},
                    occurred_at="2026-06-19T10:01:00+00:00",
                    created_at="2026-06-19T10:01:00+00:00",
                ),
                MemoryRecord(
                    id="cap_room_only_03",
                    memory_type="event",
                    subject=EntityRef(kind="user", id="u_a", name="主人A"),
                    object=EntityRef.bot_self(bot_a),
                    owner_bot_id=bot_a,
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_a",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="整理了手账本与明信片",
                    tags=["日常"],
                    metadata={"geo_room_name": "阁楼书房"},
                    occurred_at="2026-06-19T10:02:00+00:00",
                    created_at="2026-06-19T10:02:00+00:00",
                ),
                MemoryRecord(
                    id="mem_bot_b_01",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_b", name="用户B"),
                    object=EntityRef.bot_self(bot_b),
                    owner_bot_id=bot_b,
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_b",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="Bot B 自己的记忆 CROSS_BOT_PROBE_913",
                    tags=["测试B"],
                    occurred_at="2026-06-19T10:03:00+00:00",
                    created_at="2026-06-19T10:03:00+00:00",
                ),
                MemoryRecord(
                    id="mem_orphan_01",
                    memory_type="fact",
                    subject=EntityRef(kind="user", id="u_x", name="孤儿"),
                    object=EntityRef.bot_self(""),
                    owner_bot_id="",
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u_x",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    validity_status="active",
                    content="无归属孤儿记忆 CROSS_BOT_PROBE_913",
                    tags=["孤儿"],
                    metadata={"geo_city": "京都"},
                    occurred_at="2026-06-19T10:04:00+00:00",
                    created_at="2026-06-19T10:04:00+00:00",
                ),
            ]
            for rec in records:
                self.store._insert_memory_sync(rec, _commit=False)

        async def _query(q: str, bot_id: str = "") -> dict:
            args = {"q": q, "types": "memory", "limit": "10"}
            if bot_id:
                args["bot_id"] = bot_id
            with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
                page_api_module, "request", _make_request(args=args, headers=BROWSER_HEADERS)
            ):
                resp = await self.api.search_unified()
                self.assertEqual(resp.status_code, 200)
                return resp.payload.get("data", resp.payload)

        # 1) Strict bot_id isolation: Bot B sees ONLY Bot B (0 Bot A, 0 unattributed orphan!)
        b_res = await _query("CROSS_BOT_PROBE_913", bot_id=bot_b)
        self.assertEqual([m["id"] for m in b_res["memories"]], ["mem_bot_b_01"])

        # Bot A sees ONLY Bot A (0 Bot B, 0 unattributed orphan!)
        a_res = await _query("CROSS_BOT_PROBE_913", bot_id=bot_a)
        self.assertEqual([m["id"] for m in a_res["memories"]], ["cap_kyoto_wish_01"])

        # __empty__ sees ONLY unattributed orphan
        empty_res = await _query("CROSS_BOT_PROBE_913", bot_id="__empty__")
        self.assertEqual([m["id"] for m in empty_res["memories"]], ["mem_orphan_01"])

        # __all__ and empty bot_id see all 3
        all_res = await _query("CROSS_BOT_PROBE_913", bot_id="__all__")
        self.assertEqual({m["id"] for m in all_res["memories"]}, {"cap_kyoto_wish_01", "mem_bot_b_01", "mem_orphan_01"})
        default_res = await _query("CROSS_BOT_PROBE_913", bot_id="")
        self.assertEqual({m["id"] for m in default_res["memories"]}, {"cap_kyoto_wish_01", "mem_bot_b_01", "mem_orphan_01"})

        # 2) Exact cap_ ID hit (both bare cap_... and #cap_...) + strict Bot B isolation
        for q_id in ("cap_kyoto_wish_01", "#cap_kyoto_wish_01"):
            hit_a = await _query(q_id, bot_id=bot_a)
            self.assertTrue(hit_a["exact_id_hit"], f"Expected exact_id_hit for {q_id}")
            self.assertEqual([m["id"] for m in hit_a["memories"]], ["cap_kyoto_wish_01"])
            hit_b = await _query(q_id, bot_id=bot_b)
            self.assertFalse(hit_b["exact_id_hit"])
            self.assertEqual(hit_b["memories"], [])

        # 3) Metadata geo_city / geo_place_name / geo_room_name / geo_place_id hits even when absent from content/tags
        city_a = await _query("京都", bot_id=bot_a)
        self.assertEqual([m["id"] for m in city_a["memories"]], ["cap_kyoto_wish_01"])
        city_b = await _query("京都", bot_id=bot_b)
        self.assertEqual(city_b["memories"], [], "Bot B must not see Bot A or orphan京都 memories")

        place_a = await _query("清水寺", bot_id=bot_a)
        self.assertEqual([m["id"] for m in place_a["memories"]], ["cap_place_only_02"])

        room_a = await _query("阁楼书房", bot_id=bot_a)
        self.assertEqual([m["id"] for m in room_a["memories"]], ["cap_room_only_03"])

        pid_a = await _query("place_kamo_01", bot_id=bot_a)
        self.assertEqual([m["id"] for m in pid_a["memories"]], ["cap_kyoto_wish_01"])

    async def test_invisible_exclusion_render_config_dom_parity_and_summary_top3_ranking(self) -> None:
        """Contract guard: 0 invisible entries in catalog, 100% schema_fields match renderConfig() DOM, and thinking/coalesce keys hit Top-3."""
        import shutil
        import subprocess

        # 1) Unconditionally verify thinking_mode & group_coalesce_* aliases in backend UI_SEARCH_FIELD_EXTRA_ALIASES
        extra_aliases = page_api_module.UI_SEARCH_FIELD_EXTRA_ALIASES
        for full_key in (
            "memory_summary.thinking_mode",
            "memory_summary.group_coalesce_quiet_seconds",
            "memory_summary.group_coalesce_max_wait_seconds",
        ):
            self.assertIn(full_key, extra_aliases, f"Missing UI_SEARCH_FIELD_EXTRA_ALIASES entry: {full_key}")
            self.assertTrue(len(extra_aliases[full_key]) >= 5, f"Too few aliases for {full_key}")

        thinking_aliases = set(extra_aliases["memory_summary.thinking_mode"])
        for req in ("思考模式", "低思考", "省流思考", "reasoning"):
            self.assertIn(req, thinking_aliases, f"memory_summary.thinking_mode missing alias: {req}")

        for coal_key in (
            "memory_summary.group_coalesce_quiet_seconds",
            "memory_summary.group_coalesce_max_wait_seconds",
        ):
            coal_aliases = set(extra_aliases[coal_key])
            for req in ("群聊合批", "批量总结", "合批等待"):
                self.assertIn(req, coal_aliases, f"{coal_key} missing alias: {req}")

        # 2) Live /ui-search-catalog + /config/schema
        with patch.object(page_api_module, "jsonify", _fake_jsonify), patch.object(
            page_api_module, "request", _make_request(headers=BROWSER_HEADERS)
        ):
            cat_resp = await self.api.ui_search_catalog()
            self.assertEqual(cat_resp.status_code, 200)
            live_catalog = cat_resp.payload.get("data", cat_resp.payload)

            cfg_resp = await self.api.config_schema()
            self.assertEqual(cfg_resp.status_code, 200)
            live_cfg = cfg_resp.payload.get("data", cfg_resp.payload)

        live_fields = live_catalog["schema_fields"]
        live_field_keys = {e["key"] for e in live_fields}
        self.assertNotIn("conversation_memory.group_capture_engagement_only", live_field_keys)
        self.assertNotIn(
            "group_capture_engagement_only",
            (live_cfg["schema"].get("conversation_memory", {}).get("items") or {}),
        )

        # Synthetic invisible entry is also filtered out by _walk_schema_leaves_with_depth
        synthetic_leaves = PluginPageApi._walk_schema_leaves_with_depth(
            {
                "visible_flag": {"type": "bool", "description": "可见开关"},
                "legacy_hidden": {"type": "bool", "description": "废弃开关", "invisible": True},
                "hidden_group": {
                    "type": "object",
                    "invisible": True,
                    "items": {"nested_hidden": {"type": "string", "description": "隐藏子项"}},
                },
            }
        )
        self.assertEqual([rel for rel, _, _, _ in synthetic_leaves], ["visible_flag"])

        # 3) Build fixture-augmented catalog (ensuring thinking_mode & group_coalesce_* keys are always tested even on standalone branch)
        real_schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        ms_items = real_schema.get("memory_summary", {}).get("items", {})
        has_live_phase2 = all(
            k in ms_items
            for k in ("thinking_mode", "group_coalesce_quiet_seconds", "group_coalesce_max_wait_seconds")
        )

        fixture_schema = json.loads(json.dumps(real_schema))
        fixture_ms = fixture_schema.setdefault("memory_summary", {}).setdefault("items", {})
        fixture_ms.setdefault(
            "thinking_mode",
            {
                "description": "总结思考强度",
                "hint": "控制阶段性记忆总结的推理思考档位：low（推荐）、off（关闭思考）、inherit（沿用默认）。",
                "type": "string",
                "default": "low",
                "options": ["low", "off", "inherit"],
                "labels": ["低档思考（推荐，兼顾质量与省流）", "关闭思考（最低延迟）", "沿用模型默认配置"],
            },
        )
        fixture_ms.setdefault(
            "group_coalesce_quiet_seconds",
            {
                "description": "活跃群静默合批等待（秒）",
                "hint": "活跃群聊持续聊天时等待静默该秒数再合批总结；0 表示关闭。",
                "type": "int",
                "default": 180,
            },
        )
        fixture_ms.setdefault(
            "group_coalesce_max_wait_seconds",
            {
                "description": "活跃群合批最长等待（秒）",
                "hint": "活跃群动态合批时超过该秒数强制触发总结。",
                "type": "int",
                "default": 600,
            },
        )
        self.api._search_catalog_cache = None
        with patch.object(self.api, "_load_config_schema", return_value=fixture_schema):
            fixture_catalog = self.api._build_ui_search_catalog_payload()
        self.api._search_catalog_cache = None

        # 4) Verify via Node: 100% of live schema_fields match [data-config-field="<field_key>"] in views.config.render()
        #    AND Top-3 search ranking of thinking_mode & group_coalesce_* keys using backend ui_search_catalog payload + search-engine.js!
        node_bin = shutil.which("node")
        if node_bin is not None:
            probe_payload = {
                "panelDir": str(PANEL_DIR),
                "liveSchema": live_cfg["schema"],
                "liveSchemaFields": live_fields,
                "fixtureSchemaFields": fixture_catalog["schema_fields"],
                "hasLivePhase2": has_live_phase2,
            }
            node_script = r"""
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");

const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const engine = require(path.join(payload.panelDir, "search-engine.js"));
const appSource = fs.readFileSync(path.join(payload.panelDir, "app.js"), "utf8");

const sIdx = appSource.indexOf("视图：模块配置");
const eIdx = appSource.indexOf("视图：权限拓扑");
const slice = appSource.slice(appSource.lastIndexOf("/*", sIdx), appSource.lastIndexOf("/*", eIdx));

const views = {};
const state = { view: "config", group: "settings", theme: "light", mode: "standard", configSchema: null, configModule: "" };
vm.runInNewContext(slice, {
  window: { MemorySearchEngine: engine, setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: false }) },
  navigator: { platform: "Win32", userAgent: "Win64" },
  document: { activeElement: null, contains: () => true, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, body: { appendChild: () => {} } },
  requestAnimationFrame: (fn) => fn(),
  prefersReducedMotion: () => false,
  state,
  NAV: [],
  VIEWS: views,
  defineView: (id, cfg) => { views[id] = Object.assign({ id }, cfg); },
  $: () => null,
  $$: () => [],
  esc: engine.escapeHtml,
  compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
  clip: (v) => String(v ?? ""),
  fmtInt: (v) => String(v),
  icon: () => "",
  card: (_t, _s, b) => b || "",
  emptyState: () => "",
  apiGet: async () => ({}),
  apiPost: async () => ({}),
  withBusy: async (_t, fn) => fn(),
  toast: () => {},
  invalidatePool: () => {},
  syncPalette: () => {},
  go: async () => {},
});

// Render every module and collect [data-config-field="..."]
const renderedByModule = new Map();
for (const modId of Object.keys(payload.liveSchema)) {
  state.configModule = modId;
  const html = views.config.render({ schema: payload.liveSchema, values: {}, protected_keys: [], protected_modules: [] });
  const found = new Set();
  for (const m of html.matchAll(/data-config-field="([^"]+)"/g)) {
    found.add(m[1]);
  }
  renderedByModule.set(modId, found);
}

const missingDom = [];
for (const f of payload.liveSchemaFields) {
  const modSet = renderedByModule.get(f.module_id);
  if (!modSet || !modSet.has(f.field_key)) {
    missingDom.push(`${f.module_id}.${f.field_key}`);
  }
}
assert.deepEqual(missingDom, [], `schema_fields missing [data-config-field] in renderConfig(): ${missingDom.join(", ")}`);
assert.equal(
  (renderedByModule.get("conversation_memory") || new Set()).has("group_capture_engagement_only"),
  false,
  "invisible group_capture_engagement_only must NOT be rendered in DOM"
);

// Top-3 ranking verification on backend catalog payload fed into MemorySearchEngine
function verifyPhase2Top3(fields, label) {
  const idx = engine.prepare(fields, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.module_label,
    getAliases: (it) => it.aliases,
    getPriority: () => 12,
  });
  const queries = [
    ["思考模式", ["memory_summary.thinking_mode"]],
    ["低思考", ["memory_summary.thinking_mode"]],
    ["省流思考", ["memory_summary.thinking_mode"]],
    ["reasoning", ["memory_summary.thinking_mode"]],
    ["thinking_mode", ["memory_summary.thinking_mode"]],
    ["群聊合批", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
    ["批量总结", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
    ["合批等待", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
    ["group_coalesce_quiet_seconds", ["memory_summary.group_coalesce_quiet_seconds"]],
    ["group_coalesce_max_wait_seconds", ["memory_summary.group_coalesce_max_wait_seconds"]],
  ];
  for (const [q, expected] of queries) {
    const top3 = engine.search(idx, q, { limit: 5 }).slice(0, 3).map((h) => h.item.key);
    assert.ok(
      top3.some((k) => expected.includes(k)),
      `[${label}] query "${q}" Top-3 expected one of [${expected.join(", ")}], got [${top3.join(", ")}]`
    );
  }
}

verifyPhase2Top3(payload.fixtureSchemaFields, "fixture_catalog");
if (payload.hasLivePhase2) {
  verifyPhase2Top3(payload.liveSchemaFields, "live_catalog");
}
"""
            res = subprocess.run(
                [node_bin, "-e", node_script],
                input=json.dumps(probe_payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()

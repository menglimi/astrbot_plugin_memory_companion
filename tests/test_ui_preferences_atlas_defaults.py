# -*- coding: utf-8 -*-
"""Tests for backend-persisted 14 Memory Atlas startup display defaults (/ui-preferences)."""
from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

import astrbot_plugin_memory_companion.page_api as page_api_module  # noqa: E402
from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.page_api import (  # noqa: E402
    ATLAS_DISPLAY_FACTORY_DEFAULTS,
    PluginPageApi,
    normalize_atlas_defaults,
)


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload: dict) -> _FakeResponse:
    return _FakeResponse(payload)


class UiPreferencesAtlasDefaultsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        service = types.SimpleNamespace(
            config=ConfigView({}),
            data_dir=self.data_dir,
        )
        plugin = types.SimpleNamespace(service=service)
        self.api = PluginPageApi(plugin)

    def _call_with_json(self, body: dict):
        fake_req = types.SimpleNamespace(
            args={},
            headers={},
            method="POST",
            get_json=None,
        )

        async def _get_json(silent: bool = True):
            return body

        fake_req.get_json = _get_json
        return fake_req

    async def test_route_method_split_preserved(self) -> None:
        specs = {route: methods for route, _handler, methods, _desc in self.api._route_specs()}
        self.assertEqual(["GET"], specs["/ui-preferences"])
        self.assertEqual(["POST"], specs["/ui-preferences/save"])

    async def test_get_returns_factory_defaults_initially(self) -> None:
        with patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            resp = await self.api.ui_preferences()
        self.assertEqual(200, resp.status_code)
        data = resp.payload
        self.assertEqual(ATLAS_DISPLAY_FACTORY_DEFAULTS, data["atlas_defaults"])
        self.assertEqual(14, len(data["atlas_defaults"]))
        self.assertFalse(data["atlas_defaults_saved"])
        self.assertEqual("", data["atlas_star_colorway"])

    async def test_save_all_14_defaults_persists_and_syncs_colorway(self) -> None:
        custom = {
            "dim_mode": "3d",
            "view_mode": "graph",
            "projection_mode": "pca",
            "graph_tier": "full",
            "star_colorway": "obsidian_gold",
            "stage_theme": "dark",
            "show_nebula": False,
            "show_hulls": False,
            "motion_enabled": False,
            "edge_style": "crisp",
            "edge_brightness": 1.45,
            "label_density": "dense",
            "color_by": "emotion",
            "perf_tier": "balanced",
        }
        fake_req = self._call_with_json({"atlas_defaults": custom})
        with (
            patch.object(page_api_module, "request", fake_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            save_resp = await self.api.ui_preferences_save()
            get_resp = await self.api.ui_preferences()

        self.assertEqual(200, save_resp.status_code)
        self.assertTrue(save_resp.payload["atlas_defaults_saved"])
        self.assertEqual(custom, save_resp.payload["atlas_defaults"])
        self.assertEqual("obsidian_gold", save_resp.payload["atlas_star_colorway"])

        self.assertEqual(200, get_resp.status_code)
        self.assertEqual(custom, get_resp.payload["atlas_defaults"])
        self.assertTrue(get_resp.payload["atlas_defaults_saved"])
        self.assertEqual("obsidian_gold", get_resp.payload["atlas_star_colorway"])

        # Top-level atlas_star_colorway update syncs back into saved atlas_defaults
        sync_req = self._call_with_json({"atlas_star_colorway": "classic"})
        with (
            patch.object(page_api_module, "request", sync_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            sync_resp = await self.api.ui_preferences_save()
            after_sync = await self.api.ui_preferences()
        self.assertEqual(200, sync_resp.status_code)
        self.assertEqual("observatory", after_sync.payload["atlas_defaults"]["star_colorway"])

    async def test_reset_via_null_and_reset_flag_restores_factory_defaults(self) -> None:
        # Save custom defaults first
        save_req = self._call_with_json(
            {"atlas_defaults": {"dim_mode": "3d", "label_density": "sparse", "star_colorway": "spectrum"}}
        )
        with (
            patch.object(page_api_module, "request", save_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            r1 = await self.api.ui_preferences_save()
        self.assertEqual(200, r1.status_code)
        self.assertEqual("3d", r1.payload["atlas_defaults"]["dim_mode"])

        # 1) Reset via atlas_defaults: null
        null_req = self._call_with_json({"atlas_defaults": None})
        with (
            patch.object(page_api_module, "request", null_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            r_null = await self.api.ui_preferences_save()
            g_null = await self.api.ui_preferences()
        self.assertEqual(200, r_null.status_code)
        self.assertFalse(r_null.payload["atlas_defaults_saved"])
        self.assertEqual(ATLAS_DISPLAY_FACTORY_DEFAULTS, g_null.payload["atlas_defaults"])
        self.assertEqual("", g_null.payload["atlas_star_colorway"])

        # Save again, then 2) Reset via reset_atlas_defaults: true
        save_req2 = self._call_with_json({"atlas_defaults": {"view_mode": "graph", "perf_tier": "eco"}})
        reset_req = self._call_with_json({"reset_atlas_defaults": True})
        with (
            patch.object(page_api_module, "request", save_req2),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            await self.api.ui_preferences_save()
        with (
            patch.object(page_api_module, "request", reset_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            r_reset = await self.api.ui_preferences_save()
            g_reset = await self.api.ui_preferences()
        self.assertEqual(200, r_reset.status_code)
        self.assertFalse(r_reset.payload["atlas_defaults_saved"])
        self.assertEqual(ATLAS_DISPLAY_FACTORY_DEFAULTS, g_reset.payload["atlas_defaults"])

    async def test_strict_validation_rejects_invalid_payloads(self) -> None:
        bad_cases = [
            {"atlas_defaults": "not-a-dict"},
            {"atlas_defaults": {"unknown_key": "x"}},
            {"atlas_defaults": {"dim_mode": "4d"}},
            {"atlas_defaults": {"view_mode": "timeline"}},
            {"atlas_defaults": {"projection_mode": "tsne"}},
            {"atlas_defaults": {"graph_tier": "ego"}},
            {"atlas_defaults": {"star_colorway": "neon_rainbow"}},
            {"atlas_defaults": {"stage_theme": "sepia"}},
            {"atlas_defaults": {"show_nebula": "yes"}},
            {"atlas_defaults": {"show_hulls": 1}},
            {"atlas_defaults": {"motion_enabled": 0}},
            {"atlas_defaults": {"edge_style": "glow"}},
            {"atlas_defaults": {"edge_brightness": True}},
            {"atlas_defaults": {"edge_brightness": 0.1}},
            {"atlas_defaults": {"edge_brightness": 2.5}},
            {"atlas_defaults": {"label_density": "ultra"}},
            {"atlas_defaults": {"color_by": "random"}},
            {"atlas_defaults": {"perf_tier": "turbo"}},
            {"reset_atlas_defaults": "true"},
        ]
        for bad in bad_cases:
            req = self._call_with_json(bad)
            with (
                patch.object(page_api_module, "request", req),
                patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
            ):
                res = await self.api.ui_preferences_save()
            status = res[1] if isinstance(res, tuple) else res.status_code
            self.assertEqual(400, status, f"Expected 400 for invalid payload {bad!r}, got {res!r}")

    async def test_corrupt_disk_file_falls_back_gracefully(self) -> None:
        pref_path = self.data_dir / "ui_preferences.json"
        pref_path.write_text(
            json.dumps(
                {
                    "atlas_defaults": {
                        "dim_mode": "3d",
                        "edge_brightness": 999,
                        "bogus": "ignored",
                        "show_nebula": "corrupt",
                    }
                }
            ),
            encoding="utf-8",
        )
        with patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            resp = await self.api.ui_preferences()
        self.assertEqual(200, resp.status_code)
        ad = resp.payload["atlas_defaults"]
        self.assertEqual("3d", ad["dim_mode"])
        self.assertEqual(1.0, ad["edge_brightness"])
        self.assertTrue(ad["show_nebula"])
        self.assertNotIn("bogus", ad)

        norm, err = normalize_atlas_defaults({"star_colorway": "classic"}, strict=True)
        self.assertIsNone(err)
        self.assertEqual("observatory", norm["star_colorway"])

    async def test_show_hulls_defaults_off_and_migrates_legacy_v1_preferences(self) -> None:
        self.assertFalse(ATLAS_DISPLAY_FACTORY_DEFAULTS["show_hulls"])

        # Legacy v1 disk file without atlas_defaults_v had old factory default show_hulls=True.
        pref_path = self.data_dir / "ui_preferences.json"
        pref_path.write_text(
            json.dumps(
                {
                    "atlas_defaults": {
                        "dim_mode": "3d",
                        "show_hulls": True,
                        "show_nebula": True,
                    }
                }
            ),
            encoding="utf-8",
        )
        with patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            migrated = await self.api.ui_preferences()
        self.assertEqual(200, migrated.status_code)
        self.assertEqual(2, migrated.payload["atlas_defaults_v"])
        self.assertEqual("3d", migrated.payload["atlas_defaults"]["dim_mode"])
        self.assertFalse(migrated.payload["atlas_defaults"]["show_hulls"])

        # Explicit v2 save with show_hulls=True must be respected permanently.
        enable_req = self._call_with_json({"atlas_defaults": {"show_hulls": True}})
        with (
            patch.object(page_api_module, "request", enable_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
        ):
            saved_resp = await self.api.ui_preferences_save()
            after_resp = await self.api.ui_preferences()
        self.assertEqual(200, saved_resp.status_code)
        self.assertTrue(saved_resp.payload["atlas_defaults"]["show_hulls"])
        self.assertTrue(after_resp.payload["atlas_defaults"]["show_hulls"])
        disk_obj = json.loads(pref_path.read_text(encoding="utf-8"))
        self.assertEqual(2, disk_obj.get("atlas_defaults_v"))


if __name__ == "__main__":
    unittest.main()

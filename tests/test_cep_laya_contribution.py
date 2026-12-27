"""Tests for declarative CEP v2.5 laya_center contribution hook and standalone lifecycle."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.cep_laya_contribution import (
    COMPANION_HOST_PLUGIN_ID,
    CONTRIBUTION_EXTENSION_ID,
    CONTRIBUTION_PLUGIN_ID,
    CONTRIBUTION_SLOT,
    LAYA_SWITCH_SPECS,
    attach_companion_laya_contribution,
    build_laya_center_contribution_payload,
    detach_companion_laya_contribution,
    on_companion_cep_ready,
    register_laya_center_contribution,
    unregister_laya_center_contribution,
)
from astrbot_plugin_memory_companion.core.config import ConfigView


class CepLayaContributionTests(unittest.TestCase):
    def test_cep_v2_noop_and_v25_registration_and_unregister(self) -> None:
        cfg = ConfigView(
            {
                "recall_gate": {"mode": "auto"},
                "memory_capture": {"write_gate_engine": "auto_jev", "write_gate_async_timeout_seconds": 5.0},
                "memory_summary": {"worthiness_gate_enabled": True},
                "private_companion_bridge": {"enable_p5_b1_bridge_gate": True},
                "retrieval": {"temporal_llm_fallback_enabled": True},
            }
        )
        old_host = SimpleNamespace(register=lambda *a, **kw: "reg_1")
        self.assertIsNone(register_laya_center_contribution(old_host, config=cfg))

        captured: dict = {}

        class _CepV25Host:
            def register_contribution(self, extension_id, *, slot, section_id, title, fields=(), get_values=None, **kwargs):
                captured["extension_id"] = extension_id
                captured["slot"] = slot
                captured["section_id"] = section_id
                captured["title"] = title
                captured["fields"] = list(fields)
                captured["values"] = get_values() if callable(get_values) else {}
                return {"ok": True, "handle": f"{extension_id}:{section_id}"}

            def unregister_contribution(self, handle):
                captured["unregistered"] = handle

        host25 = _CepV25Host()
        handle = register_laya_center_contribution(host25, config=cfg)
        self.assertIsNotNone(handle)
        self.assertEqual(CONTRIBUTION_PLUGIN_ID, CONTRIBUTION_EXTENSION_ID)
        self.assertEqual("astrbot_plugin_memory_companion", captured["extension_id"])
        self.assertEqual(CONTRIBUTION_SLOT, captured["slot"])
        self.assertEqual(8, len(LAYA_SWITCH_SPECS))
        self.assertEqual(8, len(captured["fields"]))
        self.assertEqual(8, len(captured["values"]))
        self.assertEqual("auto", captured["values"]["recall_gate_mode"])
        self.assertEqual("auto_jev", captured["values"]["write_gate_engine"])
        self.assertEqual(5.0, captured["values"]["write_gate_async_timeout_seconds"])
        self.assertTrue(captured["values"]["summary_worthiness_gate_enabled"])
        self.assertTrue(captured["values"]["enable_p5_b1_bridge_gate"])
        self.assertTrue(captured["values"]["temporal_llm_fallback_enabled"])
        unregister_laya_center_contribution(host25, handle)
        self.assertEqual(handle, captured["unregistered"])

    def test_laya_switch_specs_exact_conf_schema_parity_and_safe_bool_coercion(self) -> None:
        schema = json.loads((Path(ROOT) / "_conf_schema.json").read_text(encoding="utf-8"))
        for spec in LAYA_SWITCH_SPECS:
            section, field_key = spec["config_key"].split(".", 1)
            entry = (schema.get(section) or {}).get("items", {}).get(field_key)
            self.assertIsNotNone(entry, msg=f"missing _conf_schema.json key: {spec['config_key']}")
            self.assertEqual(entry.get("default"), spec["default"], msg=f"default mismatch: {spec['config_key']}")
            if spec["type"] == "enum":
                self.assertEqual(
                    list(entry.get("options") or []),
                    [opt["value"] for opt in spec["options"]],
                    msg=f"options mismatch: {spec['config_key']}",
                )
            elif spec["type"] == "number":
                self.assertEqual(float(entry["min"]), float(spec["min"]), msg=f"min mismatch: {spec['config_key']}")
                self.assertEqual(float(entry["max"]), float(spec["max"]), msg=f"max mismatch: {spec['config_key']}")

        # Safe boolean coercion: string "false"/"0"/"off"/"no" MUST coerce to False (never bool("false")==True!)
        str_cfg = {
            "private_companion_bridge": {
                "enable_p5_b1_recall_gate": "false",
                "enable_p5_b1_bridge_gate": "0",
            },
            "memory_summary": {"worthiness_gate_enabled": "off"},
            "retrieval": {"temporal_llm_fallback_enabled": "no"},
        }
        payload = build_laya_center_contribution_payload(str_cfg)
        self.assertFalse(payload["values"]["enable_p5_b1_recall_gate"])
        self.assertFalse(payload["values"]["enable_p5_b1_bridge_gate"])
        self.assertFalse(payload["values"]["summary_worthiness_gate_enabled"])
        self.assertFalse(payload["values"]["temporal_llm_fallback_enabled"])

    def test_star_discovery_guards_root_dir_and_legacy_unregister_fallback(self) -> None:
        cfg = ConfigView({"recall_gate": {"mode": "auto"}})
        old_host = SimpleNamespace(register=lambda *a, **kw: "reg_1")
        star_captured: dict = {}
        ignored_calls: list[str] = []

        class _IgnoredExtApi:
            def __init__(self, label: str) -> None:
                self._label = label

            def register_contribution(self, *args, **kwargs):
                ignored_calls.append(self._label)
                return {"ok": True, "contribution_id": f"{self._label}:wrong"}

        class _LiveExtApi:
            def register_contribution(self, extension_id, *, slot, section_id, title, fields=(), get_values=None, plugin=None, plugin_id="", **kwargs):
                if plugin is None or plugin_id != CONTRIBUTION_PLUGIN_ID:
                    return {"ok": False, "error": "extension_credential_required"}
                star_captured["extension_id"] = extension_id
                star_captured["plugin"] = plugin
                star_captured["plugin_id"] = plugin_id
                return {"ok": True, "contribution_id": f"{extension_id}:{slot}:{section_id}"}

            def unregister_contribution(self, cid, *, plugin=None, plugin_id=""):
                star_captured["unregistered"] = cid
                star_captured["unregistered_plugin"] = plugin
                star_captured["unregistered_plugin_id"] = plugin_id
                return True

        live_api = _LiveExtApi()
        fake_ctx = SimpleNamespace(
            get_all_stars=lambda: [
                SimpleNamespace(
                    name=COMPANION_HOST_PLUGIN_ID,
                    activated=False,
                    star_cls=SimpleNamespace(extension_api=_IgnoredExtApi("inactive")),
                ),
                SimpleNamespace(
                    name="astrbot_plugin_other",
                    activated=True,
                    star_cls=SimpleNamespace(extension_api=_IgnoredExtApi("other")),
                ),
                SimpleNamespace(
                    root_dir_name=COMPANION_HOST_PLUGIN_ID,
                    name="private_companion",
                    activated=True,
                    star_cls=SimpleNamespace(extension_api=live_api),
                ),
            ]
        )
        fake_plugin = SimpleNamespace(context=fake_ctx)
        fake_linkage = SimpleNamespace(
            _registry=old_host,
            _service=SimpleNamespace(config=cfg, write_gates=None),
            plugin=fake_plugin,
        )
        attached = attach_companion_laya_contribution(fake_linkage)
        self.assertEqual([], ignored_calls)
        self.assertIsNotNone(attached)
        self.assertEqual("astrbot_plugin_memory_companion:laya_center:laya_gates", attached["contribution_id"])
        self.assertIs(fake_plugin, star_captured["plugin"])
        detach_companion_laya_contribution(fake_linkage)
        self.assertEqual("astrbot_plugin_memory_companion:laya_center:laya_gates", star_captured["unregistered"])
        self.assertIs(fake_plugin, star_captured["unregistered_plugin"])

        legacy_captured: dict = {}

        class _LegacyCepV25Host:
            def register_contribution(self, extension_id, *, slot, section_id, title, fields=(), get_values=None, **kwargs):
                legacy_captured["registered_ext"] = extension_id
                return {"ok": True, "contribution_id": f"{extension_id}:{slot}:{section_id}"}

            def unregister_extension(self, token_or_id, *, extension_token="", host_grant_authority=None):
                legacy_captured["unregistered_ext"] = token_or_id
                return True

        legacy_host = _LegacyCepV25Host()
        legacy_handle = register_laya_center_contribution(legacy_host, config=cfg)
        self.assertIsNotNone(legacy_handle)
        self.assertTrue(unregister_laya_center_contribution(legacy_host, legacy_handle, plugin=fake_plugin))
        self.assertEqual("astrbot_plugin_memory_companion", legacy_captured["unregistered_ext"])

    def test_standalone_on_companion_cep_ready_and_plugin_terminate_cleanup(self) -> None:
        cfg = ConfigView({"recall_gate": {"mode": "auto"}})
        captured: dict = {}

        class _StandaloneApi:
            def register_contribution(self, extension_id, *, slot, section_id, title, fields=(), get_values=None, extension_token="", plugin=None, plugin_id="", **kwargs):
                captured["extension_id"] = extension_id
                captured["extension_token"] = extension_token
                captured["plugin"] = plugin
                return {"ok": True, "contribution_id": f"{extension_id}:{slot}:{section_id}"}

            def unregister_contribution(self, cid, *, extension_token="", plugin=None, plugin_id=""):
                captured["unregistered"] = cid
                captured["unregistered_token"] = extension_token
                captured["unregistered_plugin"] = plugin
                return True

        api = _StandaloneApi()
        linkage = SimpleNamespace(_registry=None, _service=SimpleNamespace(config=cfg, write_gates=None), plugin=None)
        handle = on_companion_cep_ready(api, linkage=linkage, extension_token="ext_tok_demo")
        self.assertIsNotNone(handle)
        self.assertEqual("ext_tok_demo", captured["extension_token"])
        # detach_companion_laya_contribution MUST forward the persisted extension_token!
        detach_companion_laya_contribution(linkage)
        self.assertEqual("ext_tok_demo", captured["unregistered_token"])
        self.assertEqual("astrbot_plugin_memory_companion:laya_center:laya_gates", captured["unregistered"])

        from astrbot_plugin_memory_companion.main import MemoryCompanionPlugin

        plugin_stub = MemoryCompanionPlugin.__new__(MemoryCompanionPlugin)
        plugin_stub._terminated = False
        plugin_stub.companion_linkage = None
        plugin_stub.context = None
        plugin_stub.service = SimpleNamespace(
            config=cfg,
            write_gates=None,
            aclose=AsyncMock(),
            shutdown_evidence=lambda: {"store": {}},
        )
        plugin_stub.memory_companion = SimpleNamespace(deactivate=lambda: None)
        captured.clear()
        plugin_handle = plugin_stub.on_companion_cep_ready(api)
        self.assertIsNotNone(plugin_handle)
        self.assertIs(api, plugin_stub._standalone_cep_host)
        # Calling on_companion_cep_ready(None) MUST be a safe no-op that preserves the active handle
        self.assertIsNone(plugin_stub.on_companion_cep_ready(None))
        self.assertIs(api, plugin_stub._standalone_cep_host)
        self.assertNotIn("unregistered", captured)
        asyncio.run(plugin_stub.terminate())
        self.assertIsNone(plugin_stub._standalone_cep_host)
        self.assertIsNone(plugin_stub._standalone_cep_handle)
        self.assertEqual("astrbot_plugin_memory_companion:laya_center:laya_gates", captured["unregistered"])
        self.assertIs(plugin_stub, captured["unregistered_plugin"])


if __name__ == "__main__":
    unittest.main()
